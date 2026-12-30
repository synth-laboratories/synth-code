"""Read-only queue and receipts from the attached journal, newest first."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Any

from . import research_comparison
from .cells import fit_cells, sanitize_text
from .history_wire import owner_steer_record
from .image_input import IMAGE_PATH, is_slash_command
from .limits import LIMITS
from .paste_blob import readable_draft
from .render_types import Row
from .renderer_events import EventKind
from .terminal_handoffs import links
from .type_ahead import TypeAheadEntry, TypeAheadRoute, WithdrawOutcome, WithdrawPath

__all__ = ["Receipt", "local_receipt", "receipt_history", "withdrawn_text"]

# Event labels describe just the transition that was committed. A steer reaching
# a request, its delivery, a review and the resulting decision are separate.
_EVENTS = {
    EventKind.INPUT_QUEUED: "Queued",
    EventKind.INPUT_WITHDRAWN: "Withdrawn",
    EventKind.INPUT_ADMITTED: "Admitted",
    EventKind.INPUT_QUARANTINED: "Quarantined",
    EventKind.INPUT_NOT_DELIVERED: "Not delivered",
    EventKind.TURN_STEER_REFUSED: "Steer refused",
    EventKind.AGENT_MESSAGE: "Agent message",
    EventKind.AGENT_MESSAGE_REFUSED: "Message refused",
    EventKind.AGENT_STALLED: "Agent stalled",
    EventKind.ADVISOR_REVIEW_FINISHED: "Review finished",
    EventKind.ADVISOR_REVIEW_INCOMPLETE: "Review incomplete",
    EventKind.ADVISOR_HANDOFF_INCLUDED: "Handoff included",
    EventKind.ADVISOR_HANDOFF_RESOLVED: "Handoff resolved",
    EventKind.ADVISOR_DECISION_ADVANCED: "Advance recorded",
    EventKind.ADVISOR_DECISION_BLOCKED: "Advance blocked",
    EventKind.RESEARCH_COMPARISON: "Comparison recorded",
    EventKind.RESEARCH_COMPARISON_REJECTED: "Comparison rejected",
    EventKind.PROVIDER_PAUSED: "Provider paused",
    EventKind.PROVIDER_RESUMED: "Provider resumed",
}
_WARNINGS = frozenset({
    EventKind.INPUT_QUARANTINED, EventKind.INPUT_NOT_DELIVERED, EventKind.TURN_STEER_REFUSED,
    EventKind.AGENT_MESSAGE_REFUSED, EventKind.AGENT_STALLED, EventKind.ADVISOR_REVIEW_INCOMPLETE,
    EventKind.ADVISOR_DECISION_BLOCKED, EventKind.RESEARCH_COMPARISON_REJECTED,
})


@dataclass(frozen=True, slots=True)
class Receipt:
    identity: tuple[str, str]
    label: str
    detail: str
    warning: bool = False
    withdrawn: str | None = None

    def row(self, width: int, selected: bool) -> Row:
        style = "selection" if selected else "error" if self.warning else "muted"
        prefix = "› " if selected else "  "
        return Row(style, fit_cells(prefix + self.label, width))


def _short(value: object) -> str:
    return " ".join(sanitize_text(value).split()) if isinstance(value, str) else ""


def _record(event: Mapping[str, Any]) -> Receipt | None:
    kind = event["kind"]
    data = event["payload"]
    label = _EVENTS.get(kind)
    warning = kind in _WARNINGS
    if kind in research_comparison.KINDS:
        comparison = research_comparison.item(event)
        if comparison is None:
            return None
        return Receipt(("event", str(event["seq"])), f"#{event['seq']}  {label}",
                       _short(comparison.get("label")) or label, warning)
    if kind == EventKind.INPUT_STEER_STEP_INCLUDED:
        if owner_steer_record(event) is None:
            return None
        label = "Included in step"
    elif kind == EventKind.INPUT_STEERED:
        outcome = data.get("outcome")
        if data.get("delivery") == "turn_only" and owner_steer_record(event) is None and outcome == "delivered":
            return None
        if outcome == "delivered":
            label = "Delivered"
        elif outcome in ("expired", "rejected", "not_delivered"):
            label, warning = "Not delivered", True
        else:
            return None
    if label is None:
        return None
    seq = str(event["seq"])
    # Refer back to the exact event, without copying tool payloads, prompts or
    # arbitrary agent messages into the receipt.
    target = _short(data.get("target")) or _short(data.get("to"))
    turn = _short(event.get("turn"))
    operation = _short(data.get("operation")) or _short(data.get("id"))
    disposition = _short(data.get("disposition")) if kind == EventKind.ADVISOR_HANDOFF_RESOLVED else ""
    if kind == EventKind.ADVISOR_DECISION_BLOCKED:
        disposition = {
            "decision_missing": "Decision missing",
            "review_pending": "Review pending",
            "disposition_pending": "Awaiting Core reply",
            "disposition_does_not_support_advance": "No Core approval",
            "evidence_stale": "Stale evidence",
            "deadline_expired": "Deadline expired",
            "advisor_abstained": "Advisor abstained",
            "advisor_does_not_support_advance": "No advance recommended",
        }.get(_short(data.get("reason")), "")
    if kind in (EventKind.ADVISOR_HANDOFF_INCLUDED, EventKind.ADVISOR_HANDOFF_RESOLVED):
        request = data.get("request_seq")
        if type(request) is int and request > 0:
            target = f"Request #{request}"
    if disposition == "accepted" and kind == EventKind.ADVISOR_HANDOFF_RESOLVED:
        effect = data.get("effect_seq")
        valid = type(request) is int and type(effect) is int and 0 < request < effect < event["seq"]
        linked = f"effect #{effect}" if valid else "no effect ID"
        disposition = f"Accepted · {linked}"
    # The runtime often admits a prompt as a turn bearing the same ID.
    identities = (turn, operation) if operation != turn else (turn,)
    detail = " · ".join(filter(None, (disposition.replace("_", " "), target, *identities)))
    withdrawn = None
    if (kind == EventKind.INPUT_WITHDRAWN and data.get("status") == "withdrawn"
            and data.get("target") == "core" and data.get("steering") is None
            and data.get("delivery") != "turn_only" and isinstance(data.get("id"), str)):
        withdrawn = data["id"]
    return Receipt(("event", seq), f"#{seq}  {label}", detail or f"/event {seq}", warning, withdrawn)


def _plain_text(value: object) -> str:
    """Recalling a journal string must not turn it into a command or file attachment."""
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > LIMITS.user_message_bytes_max:
        return ""
    if sanitize_text(value, expand_tabs=False) != value or readable_draft(value) != value:
        return ""
    if is_slash_command(value) or IMAGE_PATH.search(value):
        return ""
    return value


def local_receipt(result: WithdrawOutcome) -> Receipt | None:
    """Local outbox removals have no server journal entry."""
    entry = result.entry
    if result.path is not WithdrawPath.LOCAL or entry.route is not TypeAheadRoute.QUEUE:
        return None
    if text := _plain_text(entry.text):
        return Receipt(("local", entry.identity), "Withdrawn · local", text)
    return None


def receipt_history(
    waiting: Sequence[TypeAheadEntry], timeline: Sequence[Mapping[str, Any]], *, limit: int,
    recovered: Sequence[Mapping[str, Any]] = (),
    local: Sequence[Receipt] = (),
) -> list[Receipt]:
    """Keep /withdraw numbering, even when the first entry does not wait."""
    rows = []
    for number, entry in enumerate(waiting, 1):
        if entry.waits:
            route = "Steer" if entry.route is TypeAheadRoute.STEER else "Next"
            preview = _short(readable_draft(entry.text))
            rows.append(Receipt(("queue", entry.identity), f"{route} {number} · {preview}", preview))
    rows.extend(local)
    tail = timeline[-LIMITS.diagnostic_events_max:]
    floor = tail[0]["seq"] if len(timeline) > len(tail) else 0
    recent = {event["seq"]: event for event in recovered if event["seq"] >= floor}
    recent.update((event["seq"], event) for event in tail)
    events = [recent[seq] for seq in sorted(recent)]
    linked = links(events)
    remaining = limit
    for event in reversed(events):
        if not remaining:
            break
        seq = event["seq"]
        if link := linked.get(seq):
            receipt = Receipt(("event", str(seq)), f"#{seq}  {link.label}", link.detail, link.warning)
        else:
            receipt = _record(event)
        if receipt is not None:
            rows.append(receipt)
            remaining -= 1
    if remaining and len(timeline) > LIMITS.diagnostic_events_max:
        earlier = islice(reversed(timeline), LIMITS.diagnostic_events_max, None)
        rows.extend(islice((item for event in earlier if (item := _record(event)) is not None), remaining))
    return rows


def withdrawn_text(row: Receipt, timeline: Sequence[Mapping[str, Any]]) -> str:
    """Only an exact, withdrawn plain message to Core may become a new draft."""
    if row.identity[0] == "local":
        return _plain_text(row.detail)
    if not row.withdrawn:
        return ""
    sequence = int(row.identity[1])
    confirmed = False
    text = ""
    for event in reversed(timeline):
        source = event["payload"]
        if source.get("id") != row.withdrawn:
            continue
        if event["kind"] == EventKind.INPUT_WITHDRAWN:
            if confirmed or event["seq"] != sequence or _record(event) != row:
                return ""
            confirmed = True
        if event["kind"] == EventKind.INPUT_RECEIVED:
            if not confirmed or text:
                return ""
            parts = source.get("parts")
            if (source.get("from") != "owner" or source.get("target") != "core"
                    or source.get("delivery") == "turn_only" or event["seq"] >= sequence
                    or not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], Mapping)
                    or parts[0].get("type") != "text"):
                return ""
            text = _plain_text(parts[0].get("text"))
            if not text:
                return ""
        if event["kind"] == EventKind.INPUT_QUEUED and event["seq"] > sequence:
            return ""
        if event["kind"] in (
            EventKind.INPUT_ADMITTED, EventKind.INPUT_STEERED, EventKind.INPUT_STEER_STEP_INCLUDED,
            EventKind.INPUT_QUARANTINED, EventKind.INPUT_NOT_DELIVERED,
        ):
            return ""
    return text
