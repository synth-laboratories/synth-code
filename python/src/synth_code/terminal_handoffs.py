"""Read-only, owner-scoped links between decisions, projections and later source facts."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from .client import Client
from .history_wire import owner_steer_record
from .limits import LIMITS
from .limits_python import LIMITS as PY_LIMITS
from .renderer_events import EventKind

Event = Mapping[str, Any]
Head = tuple[str, str]
_WINDOW = LIMITS.diagnostic_events_max
_MAX_DEPENDENCIES = PY_LIMITS.terminal_handoff_dependencies  # src/handoff_decision.rs, DecisionBinding
_PAGES = (_WINDOW + LIMITS.client_event_page_rows - 1) // LIMITS.client_event_page_rows
_FIELDS = {
    EventKind.SOURCE_FACT: ("source", "kind"),
    EventKind.ADVISOR_HANDOFF_INCLUDED: ("request_seq",),
    EventKind.ADVISOR_HANDOFF_RESOLVED: ("request_seq", "disposition", "effect_seq"),
    EventKind.ADVISOR_REVIEW_FINISHED: ("message_seq",),
    EventKind.ADVISOR_REVIEW_INCOMPLETE: (),
    EventKind.ADVISOR_DECISION_ADVANCED: ("binding_seq", "decision_id", "review_seq"),
    EventKind.ADVISOR_DECISION_BLOCKED: ("reason",),
}


def _compact(event: Event) -> Event | None:
    """Drop prompts, model output, evidence contents and arbitrary panel text at the read boundary."""
    kind, data = event["kind"], event["payload"]
    if kind in (EventKind.INPUT_STEER_STEP_INCLUDED, EventKind.INPUT_STEERED):
        # The display snapshot omits step inclusion. A claim alone never proves delivery.
        steer = owner_steer_record(event)
        if steer is None:
            return None
        fields = {"operation": steer.operation, "delivery": "turn_only"}
        if kind == EventKind.INPUT_STEERED:
            fields["outcome"] = data["outcome"]
        return {"seq": event["seq"], "kind": kind, "turn": steer.turn, "payload": fields}
    if kind == EventKind.ADVISOR_DECISION_OPENED:
        binding = data.get("binding")
        if not isinstance(binding, Mapping) or not isinstance(binding.get("dependencies"), list):
            return None
        if len(binding["dependencies"]) > _MAX_DEPENDENCIES:
            raise ValueError("Oversize decision binding")
        selected = {"binding": {
            "decision_id": binding.get("decision_id"),
            "dependencies": [{key: dep.get(key) for key in ("source", "kind", "seq")}
                             for dep in binding["dependencies"] if isinstance(dep, Mapping)],
        }}
    elif kind == "panel.updated":
        projection = data.get("handoff_projection")
        if not isinstance(projection, Mapping):
            return None
        selected = {"source": data.get("source"), "op": data.get("op"),
                    "handoff_projection": {k: projection.get(k) for k in ("producer_seq", "message_seq")}}
    elif kind in _FIELDS:
        selected = {key: data[key] for key in _FIELDS[kind] if key in data}
    else:
        return None
    return {"seq": event["seq"], "kind": kind, "payload": selected}


def _read(client: Client, through: int) -> list[Event]:
    """Recover non-display events omitted from a cold transcript. Never move the live cursor."""
    after = max(0, through - _WINDOW)
    result = []
    for _ in range(_PAGES):
        page = client.page(after)
        if not page:
            break
        for event in page:
            if event["run"] != client.run or event["seq"] != after + 1:
                raise ValueError("Receipt history gap")
            after = event["seq"]
            if (row := _compact(event)) is not None:
                result.append(row)
            if after == through:
                return result
    raise ValueError("Incomplete receipt history")


@dataclass(slots=True)
class HandoffWindow:
    """One asynchronous read per owner history snapshot. Discard results from an old connection."""

    rows: Sequence[Event] = ()
    notice: str = ""
    revision: int = 0
    _key: tuple[str, int, int] | None = None
    _pending: Future[list[Event]] | None = None
    _discard: bool = False

    @property
    def loading(self) -> bool:
        return self._pending is not None and not self._discard

    def refresh(
        self, client: Client, *, active: bool, through: int | None, gaps: int, live: bool,
        submit: Callable[..., Future[list[Event]]],
    ) -> None:
        key = (client.run, through, gaps) if through and live and client.viewer is None else None
        if key != self._key or (not active and self.notice):
            if self.rows:
                self.revision += 1
            self._key, self.rows, self.notice = None, (), ""
            self._discard = self._pending is not None
        if self._pending is not None:
            if not self._pending.done():
                return
            answer, self._pending = self._pending, None
            if not self._discard:
                try:
                    self.rows = answer.result()
                    self.revision += 1
                    self.notice = ""
                except (OSError, ValueError):
                    self.notice = "Partial history"
        if active and key is not None and self._key is None:
            self._key, self._discard, self.notice = key, False, "Loading receipts"
            self._pending = submit(_read, client, through)


def _head(data: Event) -> Head | None:
    source, kind = data.get("source"), data.get("kind")
    if isinstance(source, str) and source and isinstance(kind, str) and kind:
        return source, kind
    return None


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


@dataclass(frozen=True, slots=True)
class Link:
    label: str
    detail: str
    warning: bool = False


def links(events: Sequence[Event]) -> dict[int, Link]:
    """Only a later fact of the bound source AND kind makes an earlier receipt historical."""
    heads: dict[Head, int] = {}
    facts: dict[int, Head] = {}
    bindings: dict[int, Event] = {}
    for event in events:
        seq, kind, data = event["seq"], event["kind"], event["payload"]
        if kind == EventKind.SOURCE_FACT and (head := _head(data)):
            heads[head] = seq
            facts[seq] = head
        elif kind == EventKind.ADVISOR_DECISION_OPENED and isinstance(data.get("binding"), Mapping):
            bindings[seq] = data["binding"]
    result: dict[int, Link] = {}
    prior_advances: dict[int, list[int]] = {}
    for event in events:
        seq, kind, data = event["seq"], event["kind"], event["payload"]
        if kind == EventKind.ADVISOR_DECISION_ADVANCED:
            binding_seq = data.get("binding_seq")
            if not _positive(binding_seq) or binding_seq >= seq:
                continue
            binding = bindings.get(binding_seq)
            if not binding or not data.get("decision_id") or binding.get("decision_id") != data["decision_id"]:
                continue
            deps = binding.get("dependencies")
            if not isinstance(deps, list) or len(deps) > _MAX_DEPENDENCIES:
                continue
            for dep in deps:
                if not isinstance(dep, Mapping) or not _positive(dep.get("seq")) or dep["seq"] >= binding_seq:
                    continue
                head = _head(dep)
                if not head or (dep["seq"] in facts and facts[dep["seq"]] != head):
                    continue
                new = heads.get(head, 0)
                if new > seq:
                    result[seq] = Link("Advance · recheck", f"New evidence #{new}", True)
                    affected = prior_advances.setdefault(new, [])
                    if not affected or affected[-1] != seq:
                        affected.append(seq)
                    detail = f"Recheck advance #{seq}" if len(affected) == 1 else f"Recheck {len(affected)} advances"
                    result[new] = Link("Evidence updated", detail, True)
        elif kind == "panel.updated":
            projection = data.get("handoff_projection")
            if not isinstance(projection, Mapping) or data.get("op") not in ("mounted", "revised"):
                continue
            producer, message = projection.get("producer_seq"), projection.get("message_seq")
            if not _positive(producer) or not _positive(message) or not producer < message < seq:
                continue
            head = facts.get(producer)
            if not head or head[0] != data.get("source"):
                continue
            if heads[head] > producer:
                result[seq] = Link("Panel · recheck", f"Source #{producer} → #{heads[head]}", True)
                result.setdefault(heads[head], Link("Evidence updated", f"Recheck panel #{seq}", True))
            else:
                label = "Panel mounted" if data["op"] == "mounted" else "Panel revised"
                detail = f"Source #{producer} · Message #{message}"
                if affected := prior_advances.get(producer):
                    check = f"#{affected[0]}" if len(affected) == 1 else f"{len(affected)} advances"
                    detail = f"Recheck {check} · {detail}"
                result[seq] = Link(label, detail)
    return result
