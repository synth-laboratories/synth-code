"""One compare-and-set writer per run. Derived views never confer execution rights."""
from __future__ import annotations

import time
from dataclasses import dataclass

from ..agent_accounts import Connection, by_provider
from ..agent_labels import SIGN_IN_REQUIRED
from .storage import Local, canonical, decode, key


@dataclass(frozen=True)
class Head:
    project: str
    run: str
    generation: str | None
    position: int | None
    revision: int
    availability: int = 0

    @property
    def scope(self):
        return key([self.project, self.run, self.generation])

    @property
    def epoch(self):
        return key([self.scope, self.position, self.availability])


class Session:
    def __init__(self, local: Local, *, generation=None, clock=time.time):
        self.local = local
        self.client = local.client
        self.generation = generation
        self.clock = clock

    def snapshot(self):
        if self.local.get(self.local.binding_name).get("revoked"):
            raise ValueError("advisor_disconnected")
        packet = self.client.companion("view")
        head = Head(self.local.project, self.client.run, packet.get("generation"),
                    packet.get("position"), packet["revision"], packet.get("availability", 0))
        if self.generation is not None and head.generation != self.generation:
            raise ValueError("session_disconnected")
        state = decode(packet["state"])
        if not state:
            state.update(schema=1, scope=head.scope)
        if state.get("scope") != head.scope or state.get("schema") != 1:
            raise ValueError("session_changed")
        from .questions import compact, project
        state = compact(state)
        if proposal := packet.get("question"):
            project(state, head, proposal)
        return head, state

    def apply(self, reduce, *, expected=None):
        """A reducer is deterministic and never performs an external effect. Retry only a lost CAS."""
        epoch = None
        now = int(self.clock())
        for _ in range(8):
            head, data = self.snapshot()
            if epoch is not None and head.epoch != epoch:
                raise ValueError("revision_changed")
            if expected is not None and expected != head.epoch:
                raise ValueError("revision_changed")
            epoch = head.epoch
            original = canonical(data)
            result = reduce(data, head, now)
            if canonical(data) == original:
                return result
            from .questions import compact
            encoded = canonical(compact(data))
            if len(encoded) > 45056 or len(canonical(encoded.decode())) > 60000:
                raise ValueError("session_view_full")
            reply = self.client.companion("update_view", expected=head.revision, position=head.position,
                                          generation=head.generation, state=encoded.decode())
            if not reply.get("conflict"):
                return result
        raise ValueError("session_busy")


# Project reason, journal receipt and next action without echoing provider payloads.
_REASONS = {
    "provider.paused": ("inference_paused", "inspect_access"),
    "provider.signed_out": ("signed_out", "inspect_access"),
    "provider.not_connected": ("not_connected", "inspect_access"),
    "provider.refused": ("provider_denied", "inspect_access"),
    "provider.failed": ("inference_failed", "inspect_receipt"),
    "effect.in_doubt": ("effect_unconfirmed", "reconcile"),
    "effect.refused": ("effect_declined", "inspect_receipt"),
    "effect.denied": ("effect_declined", "inspect_receipt"),
    "effect.failed": ("effect_failed", "inspect_receipt"),
    "input.not_delivered": ("input_skipped", "inspect_current_turn"),
    "wake.skipped": ("wake_skipped", "inspect_checkpoint"),
    "wake.superseded": ("wake_superseded", "inspect_checkpoint"),
    "core.wake.blocked": ("wake_blocked", "inspect_access"),
    "wake.blocked": ("wake_blocked", "inspect_access"),
    "node.blocked": ("child_blocked", "inspect_child"),
    "delegation.refused": ("delegation_limit_reached", "inspect_child"),
    "turn.failed": ("turn_failed", "inspect_receipt"),
    "advisor.interrupted": ("review_interrupted", "inspect_budget"),
    "advisor.refused": ("review_blocked", "inspect_access"),
}


_CHECKPOINT = {
    "exhausted": ("exhausted", "inspect_budget"),
    "message_limit": ("message_limit", "inspect_budget"),
    "pending_reconciliation": ("pending_settlement", "reconcile"),
}
_REFUSAL = {
    "advisor_owner_disconnected": ("owner_disconnected", "inspect_binding"),
    "advisor_stale_turn": ("superseded_review", "inspect_checkpoint"),
    "advisor_context_withdrawn": ("review_context_withheld", "inspect_checkpoint"),
    "advisor_pending_reconciliation": ("pending_settlement", "reconcile"),
    "advisor_quota_exhausted": _CHECKPOINT["exhausted"],
    "advisor_cap_exhausted": _CHECKPOINT["exhausted"],
}
_CLOSED = frozenset({
    "effect.succeeded", "turn.finished", "provider.resumed", "input.admitted", "node.closed", "wake.fired",
})


def _reference(kind, body):
    domain = kind.split(".")[0]
    if kind == "core.wake.blocked":
        domain = "wake"
    # The input queue journals the submission's id. Advice wakes carry wake_id.
    field = {"input": "id", "wake": "wake_id"}.get(domain, domain)
    value = body.get(field, body.get(domain))
    if type(value) in (str, int):
        return domain, value
    return None


def _checkpoint_reason(outcome):
    if outcome == "queued":
        return None
    if isinstance(outcome, str) and outcome in _CHECKPOINT:
        return _CHECKPOINT[outcome]
    return "review_blocked", "inspect_checkpoint"


def _pause_reason(pause):
    """Only a resume ends a pause for a used allowance, and only the account ends a wait for its sign-in."""
    if pause.get("reason") != SIGN_IN_REQUIRED:
        return _REASONS["provider.paused"]
    account = by_provider(str(pause.get("provider")))
    by_key = account is not None and account.connection is Connection.API_KEY
    return _REASONS["provider.not_connected" if by_key else "provider.signed_out"]


def recovery(events, *, healthy=False, current=None):
    """Only an incident's own resolution or a superseding review can retire it."""
    resolved = set()
    if current is None:
        current = next((e for e in reversed(events) if e.get("kind") == "advisor.checkpoint"
                        and isinstance(e.get("payload"), dict)), {})
    checkpoint = current.get("seq")
    turn = current.get("payload", {}).get("turn")
    for event in reversed(events):
        body, kind = event.get("payload"), event.get("kind")
        if not isinstance(body, dict) or not isinstance(kind, str):
            continue
        if (kind.startswith("advisor.") and checkpoint is not None
                and (event["seq"] < checkpoint or (turn and body.get("turn") != turn))):
            continue
        ref = _reference(kind, body)
        if kind in _CLOSED:
            if ref is not None:
                resolved.add(ref)
            continue
        if ref in resolved:
            continue
        info = _pause_reason(body) if kind == "provider.paused" else _REASONS.get(kind)
        if kind == "advisor.checkpoint":
            info = _checkpoint_reason(body.get("outcome"))
        if kind == "advisor.refused" and isinstance(body.get("reason"), str):
            info = _REFUSAL.get(body["reason"], info)
        if info:
            return {"reason": info[0], "receipt": event.get("seq"), "action": info[1]}
    return {"reason": "healthy" if healthy else "unobserved", "receipt": None, "action": None}


def _current_checkpoint(bound):
    seq = bound.get("checkpoint_seq")
    if type(seq) is int and seq > 0:
        return {"seq": seq, "kind": "advisor.checkpoint",
                "payload": {"turn": bound.get("review_turn"), "outcome": bound.get("checkpoint_outcome")}}
    return None


def summarize(client, owner, bound):
    """Bounded observations for a particular run. Suppress payloads and user content."""
    cursor = owner["cursor"]
    recent = []
    after = max(0, cursor - 150)
    for _ in range(5):
        if after >= cursor:
            break
        page = client.page(after)
        if not page:
            break
        for item in page:
            if item["seq"] <= after:
                raise ValueError("event_cursor_stalled")
            after = item["seq"]
            if after <= cursor:
                recent.append(item)
    activity = []
    for row in owner.get("side_activity", []):
        entry = {k: row.get(k) for k in ("role", "turn", "phase", "model")}
        for extra in ("wake_reason", "monitor_scope", "next_scheduled"):
            if row.get(extra) is not None:
                entry[extra] = row[extra]
        activity.append(entry)
    current = _current_checkpoint(bound)
    if current and (not recent or current["seq"] < recent[0]["seq"]):
        recent.insert(0, current)
    summary = {"cursor": cursor, "phase": owner["phase"], "activity": activity,
               "recovery": recovery(recent, healthy=bool(recent) and after >= cursor, current=current)}
    from .panels import side_agent_provenance

    open_subagents = sum(
        1 for n in owner.get("nodes", ())
        if isinstance(n, dict) and n.get("class") == "subagent" and n.get("state") == "open"
    )
    owner_status = dict(owner)
    if open_subagents and "delegation_open" not in owner_status:
        owner_status["delegation_open"] = open_subagents
    provenance = side_agent_provenance(owner_status)
    if provenance is not None:
        summary["side_provenance"] = provenance
        summary["delegation_capacity"] = provenance["delegation_capacity"]
    checkpoint = bound.get("checkpoint_seq") or cursor
    reviewing = any(a["phase"] == "running" and a["role"] == "advisor"
                    and a["turn"] == bound.get("review_turn") for a in activity)
    pending = owner.get("pending_effects", ())
    paused = owner.get("provider_pauses", ())
    if any(e["phase"] == "in_doubt" for e in pending):
        effect = next(e for e in pending if e["phase"] == "in_doubt")
        reason = ("effect_unconfirmed", effect["proposed_seq"], "reconcile")
    elif bound.get("budget", {}).get("held_micros", 0) and not reviewing:
        receipt = next((e["seq"] for e in reversed(recent) if e["seq"] >= checkpoint
                        and e["kind"] in {"advisor.interrupted", "advisor.reserved"}), checkpoint)
        reason = ("pending_settlement", receipt, "reconcile")
    elif bound.get("context_withheld"):
        reason = ("review_context_withheld", checkpoint, "inspect_checkpoint")
    elif (bound.get("checkpoint_outcome") == "pending_reconciliation"
          and summary["recovery"]["receipt"] == checkpoint):
        reason = ("review_not_queued", checkpoint, "inspect_checkpoint")
    elif paused:
        pause = max(paused, key=lambda p: p["seq"])
        word, action = _pause_reason(pause)
        reason = (word, pause["seq"], action)
    elif any(n.get("state") == "blocked" for n in owner.get("nodes", ())):
        reason = ("child_blocked", cursor, "inspect_child")
    elif any(a["phase"] in {"unknown", "refused"} for a in activity):
        reason = ("side_result_unavailable", cursor, "inspect_receipt")
    elif any(a["phase"] == "awaiting_approval" for a in activity):
        reason = ("awaiting_approval", cursor, "inspect_approval")
    else:
        return summary
    summary["recovery"] = dict(zip(("reason", "receipt", "action"), reason, strict=True))
    return summary
