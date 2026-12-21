"""Long-lived subagent delegation round tracking and concurrency accounting (SUB-585).

Guarantees across 50+ delegation rounds:
- Closed, completed, failed, and refused subagent nodes NEVER count against active
  concurrency limits.
- Fresh round dispatches explicitly clear stale goals from earlier rounds so old goals
  never bleed into later dispatches.
- Child launch outcomes are strictly separated into ``ADMITTED``, ``REFUSED`` (rejected at
  admission; never occupies a concurrency slot), and ``FAILED`` (admitted child whose
  execution subsequently errored; closes and releases its slot).
- Finding deliveries and Core ``[used:<node>]`` / ``[deferred:<node>]`` acknowledgments
  are tracked per node across arbitrarily many rounds.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .agents import AgentPanels

__all__ = [
    "CoreAcknowledgment",
    "DelegationRefusal",
    "DelegationRoundTracker",
    "LaunchDisposition",
    "RoundDispatchResult",
    "SubagentLaunchRecord",
]

_ACK_PATTERN = re.compile(r"\[(used|deferred):([a-zA-Z0-9_.-]+)\]")
_FAILED_STATUSES = frozenset({"errored", "failed"})
_REFUSED_STATUSES = frozenset({"refused"})


class LaunchDisposition(StrEnum):
    """Explicit lifecycle classification for a subagent launch attempt."""

    ADMITTED = "admitted"
    REFUSED = "refused"
    FAILED = "failed"


class CoreAcknowledgment(StrEnum):
    """Core's observed acknowledgment of a subagent finding."""

    NONE = "none"
    SENT = "sent"
    DELIVERED = "delivered"
    USED = "used"
    DEFERRED = "deferred"


class DelegationRefusal(ValueError):
    """Typed refusal for invalid delegation tracker configuration or arguments."""

    def __init__(self, code: str, cause: str) -> None:
        self.code = code
        self.cause = cause
        super().__init__(f"{code}: {cause}")


@dataclass(frozen=True, slots=True)
class SubagentLaunchRecord:
    """Immutable record for one delegated subagent launch."""

    node_id: str
    round_index: int
    goal: str
    disposition: LaunchDisposition
    closed: bool
    reason: str | None = None
    finding_seq: int | None = None
    finding_summary: str = ""
    acknowledgment: CoreAcknowledgment = CoreAcknowledgment.NONE


@dataclass(frozen=True, slots=True)
class RoundDispatchResult:
    """Outcome of dispatching one round's assignments."""

    round_index: int
    admitted: tuple[SubagentLaunchRecord, ...]
    refused: tuple[SubagentLaunchRecord, ...]
    cleared_stale_goals: tuple[str, ...]


class DelegationRoundTracker:
    """Tracks multi-round subagent concurrency, stale-goal clearing, and Core acknowledgments."""

    def __init__(
        self,
        *,
        max_concurrent: int = 4,
        panels: AgentPanels | None = None,
    ) -> None:
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise DelegationRefusal("invalid_max_concurrent", "max_concurrent must be a positive int")
        self.max_concurrent = max_concurrent
        self._panels = panels
        self._current_round: int = 0
        self._pending_goals: dict[str, str] = {}
        self._records: dict[str, SubagentLaunchRecord] = {}
        self._refusals: list[SubagentLaunchRecord] = []

    @property
    def current_round(self) -> int:
        return self._current_round

    @property
    def pending_goals(self) -> Mapping[str, str]:
        return dict(self._pending_goals)

    def active_nodes(self) -> tuple[str, ...]:
        """Only open, admitted subagent nodes count against active concurrency limits."""
        return tuple(
            node_id
            for node_id, rec in self._records.items()
            if rec.disposition is LaunchDisposition.ADMITTED and not rec.closed
        )

    @property
    def active_count(self) -> int:
        return len(self.active_nodes())

    @property
    def closed_count(self) -> int:
        return sum(1 for rec in self._records.values() if rec.closed)

    @property
    def admitted_count(self) -> int:
        return sum(
            1
            for rec in self._records.values()
            if rec.disposition in {LaunchDisposition.ADMITTED, LaunchDisposition.FAILED}
        )

    @property
    def failed_count(self) -> int:
        return sum(1 for rec in self._records.values() if rec.disposition is LaunchDisposition.FAILED)

    @property
    def refused_count(self) -> int:
        return len(self._refusals)

    def get(self, node_id: str) -> SubagentLaunchRecord | None:
        return self._records.get(node_id)

    def refusals(self) -> tuple[SubagentLaunchRecord, ...]:
        return tuple(self._refusals)

    def stage_goal(self, slot_name: str, goal: str) -> None:
        """Stage a draft goal for the current round (cleared automatically on next round)."""
        if not isinstance(slot_name, str) or not slot_name.strip():
            raise DelegationRefusal("invalid_slot_name", "slot_name must be a non-empty string")
        self._pending_goals[slot_name.strip()] = goal

    def begin_round(self, round_index: int) -> tuple[str, ...]:
        """Start a fresh delegation round, explicitly clearing any stale goals from prior rounds."""
        if type(round_index) is not int or round_index < 1:
            raise DelegationRefusal("invalid_round_index", "round_index must be a positive int")
        if round_index < self._current_round:
            raise DelegationRefusal(
                "non_monotonic_round",
                f"round_index {round_index} precedes current round {self._current_round}",
            )
        cleared = tuple(sorted(self._pending_goals))
        self._pending_goals.clear()
        self._current_round = round_index
        return cleared

    def admit_launch(
        self,
        node_id: str,
        goal: str,
        *,
        round_index: int | None = None,
    ) -> SubagentLaunchRecord:
        """Attempt to admit one subagent launch against active-only concurrency limits.

        Closed/completed/failed/refused nodes never count against ``max_concurrent``.
        Refused launches return a closed ``LaunchDisposition.REFUSED`` record and never
        occupy a concurrency slot.
        """
        target_round = self._current_round if round_index is None else round_index
        if type(target_round) is not int or target_round < 1:
            raise DelegationRefusal("invalid_round_index", "round_index must be a positive int")
        if not isinstance(node_id, str) or not node_id.strip():
            rec = SubagentLaunchRecord(
                node_id=str(node_id),
                round_index=target_round,
                goal="",
                disposition=LaunchDisposition.REFUSED,
                closed=True,
                reason="invalid_node_id",
            )
            self._refusals.append(rec)
            return rec
        cleaned_id = node_id.strip()
        cleaned_goal = goal.strip() if isinstance(goal, str) else ""
        if not cleaned_goal:
            rec = SubagentLaunchRecord(
                node_id=cleaned_id,
                round_index=target_round,
                goal="",
                disposition=LaunchDisposition.REFUSED,
                closed=True,
                reason="empty_goal",
            )
            self._refusals.append(rec)
            return rec
        existing = self._records.get(cleaned_id)
        if existing is not None and not existing.closed:
            rec = SubagentLaunchRecord(
                node_id=cleaned_id,
                round_index=target_round,
                goal="",
                disposition=LaunchDisposition.REFUSED,
                closed=True,
                reason="duplicate_active_node",
            )
            self._refusals.append(rec)
            return rec
        if self.active_count >= self.max_concurrent:
            rec = SubagentLaunchRecord(
                node_id=cleaned_id,
                round_index=target_round,
                goal="",
                disposition=LaunchDisposition.REFUSED,
                closed=True,
                reason="open_subagents_lte",
            )
            self._refusals.append(rec)
            return rec

        admitted = SubagentLaunchRecord(
            node_id=cleaned_id,
            round_index=target_round,
            goal=cleaned_goal,
            disposition=LaunchDisposition.ADMITTED,
            closed=False,
        )
        self._records[cleaned_id] = admitted
        self._pending_goals[cleaned_id] = cleaned_goal
        return admitted

    def dispatch_round(
        self,
        round_index: int,
        assignments: Sequence[tuple[str, str]],
    ) -> RoundDispatchResult:
        """Clear stale goals from prior rounds and admit each assignment in ``assignments``."""
        cleared = self.begin_round(round_index)
        admitted: list[SubagentLaunchRecord] = []
        refused: list[SubagentLaunchRecord] = []
        for node_id, goal in assignments:
            rec = self.admit_launch(node_id, goal, round_index=round_index)
            if rec.disposition is LaunchDisposition.ADMITTED:
                admitted.append(rec)
            else:
                refused.append(rec)
        return RoundDispatchResult(
            round_index=round_index,
            admitted=tuple(admitted),
            refused=tuple(refused),
            cleared_stale_goals=cleared,
        )

    def observe(self, event: Mapping[str, Any]) -> None:
        """Observe one durable journal event and optionally forward it to ``AgentPanels``."""
        if self._panels is not None:
            self._panels.observe(dict(event))
        kind = event.get("kind")
        data = event.get("payload")
        if not isinstance(kind, str) or not isinstance(data, Mapping):
            return
        seq = event.get("seq") if type(event.get("seq")) is int else None

        if kind == "node.opened" and data.get("class") == "subagent":
            node_id = data.get("node")
            if isinstance(node_id, str) and node_id:
                goal = str(data.get("goal") or "")
                round_idx = data.get("round") if type(data.get("round")) is int else self._current_round
                self._records[node_id] = SubagentLaunchRecord(
                    node_id=node_id,
                    round_index=max(1, round_idx),
                    goal=goal,
                    disposition=LaunchDisposition.ADMITTED,
                    closed=False,
                )
        elif kind in {"node.refused", "delegation.refused"}:
            node_id = str(data.get("node") or "")
            reason = str(data.get("reason") or data.get("cause") or "refused")
            rec = SubagentLaunchRecord(
                node_id=node_id,
                round_index=max(1, self._current_round),
                goal="",
                disposition=LaunchDisposition.REFUSED,
                closed=True,
                reason=reason,
            )
            self._refusals.append(rec)
        elif kind == "node.closed":
            node_id = data.get("node")
            if isinstance(node_id, str) and node_id in self._records:
                current = self._records[node_id]
                status_raw = str(data.get("status") or "").lower()
                disposition = current.disposition
                if status_raw in _FAILED_STATUSES:
                    disposition = LaunchDisposition.FAILED
                elif status_raw in _REFUSED_STATUSES:
                    disposition = LaunchDisposition.REFUSED
                self._pending_goals.pop(node_id, None)
                self._records[node_id] = replace(
                    current,
                    disposition=disposition,
                    closed=True,
                    reason=str(data.get("summary") or status_raw or current.reason or "") or None,
                )
        elif kind == "agent.message":
            sender, recipient, summary = data.get("from"), data.get("to"), str(data.get("summary") or "")
            if (
                isinstance(sender, str)
                and recipient == "core"
                and summary
                and sender in self._records
                and self._records[sender].disposition is LaunchDisposition.ADMITTED
            ):
                current = self._records[sender]
                self._records[sender] = replace(
                    current,
                    finding_seq=seq,
                    finding_summary=summary,
                    acknowledgment=CoreAcknowledgment.SENT,
                )
        elif kind == "turn.reserved" and data.get("role") == "core":
            inbox_seqs = {
                row["event"]
                for row in (data.get("inbox") or ())
                if isinstance(row, Mapping) and type(row.get("event")) is int
            }
            if inbox_seqs:
                for node_id, rec in list(self._records.items()):
                    if rec.finding_seq in inbox_seqs and rec.acknowledgment is CoreAcknowledgment.SENT:
                        self._records[node_id] = replace(rec, acknowledgment=CoreAcknowledgment.DELIVERED)
        elif kind == "step.requested":
            inbox_seqs = {s for s in (data.get("inbox_events") or ()) if type(s) is int}
            if inbox_seqs:
                for node_id, rec in list(self._records.items()):
                    if rec.finding_seq in inbox_seqs and rec.acknowledgment is CoreAcknowledgment.SENT:
                        self._records[node_id] = replace(rec, acknowledgment=CoreAcknowledgment.DELIVERED)
        elif kind == "message.completed" and data.get("role") == "core" and data.get("phase") == "final":
            text = str(data.get("text") or "")
            for decision, node_id in _ACK_PATTERN.findall(text):
                rec = self._records.get(node_id)
                if rec is not None and rec.acknowledgment is not CoreAcknowledgment.NONE:
                    ack = CoreAcknowledgment.USED if decision == "used" else CoreAcknowledgment.DEFERRED
                    self._records[node_id] = replace(rec, acknowledgment=ack)

    def round_records(self, round_index: int) -> tuple[SubagentLaunchRecord, ...]:
        return tuple(rec for rec in self._records.values() if rec.round_index == round_index)
