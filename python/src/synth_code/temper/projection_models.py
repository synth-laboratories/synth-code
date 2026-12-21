"""Immutable read-model types shared by Desktop (SUB-642) and TUI (SUB-643) projections."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from .dag import DagRunStatus, NodeStatus
from .errors import (
    TEMPER_LIMITS,
    TemperControlRefusalError,
    normalize_enum,
    validate_non_empty_text,
    validate_semantic_id,
    validate_timestamp_ms,
)
from .machine import (
    AutomationKind,
    CapabilityGrant,
    MachineLifecycle,
    StateSpec,
    TransitionSpec,
)
from .streams import StreamHealth

__all__ = [
    "TEMPER_PROJECTION_SCHEMA",
    "AutomationDetailView",
    "AutomationDrawerProjection",
    "AutomationDrawerRow",
    "ControlAction",
    "ControlAvailability",
    "HistoryEntryView",
    "OutputRefView",
    "StateMachineView",
    "StatusBadgeKind",
    "TriggerView",
]

TEMPER_PROJECTION_SCHEMA: Final[str] = "synth.temper-projection.v1"


class StatusBadgeKind(StrEnum):
    """Closed compact badge classification shared by Desktop and TUI drawers."""

    LIVE = "live"
    WATCHING = "watching"
    DUE = "due"
    PAUSED = "paused"
    FAILED = "failed"
    LIMIT_REACHED = "limit_reached"


class ControlAction(StrEnum):
    """Canonical automation controls exposed in both Desktop and TUI detail views."""

    PAUSE = "pause"
    RESUME = "resume"
    RUN_NOW = "run_now"
    CANCEL = "cancel"
    INSPECT = "inspect"
    EDIT = "edit"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True)
class AutomationDrawerRow:
    """Compact drawer row shared verbatim across Desktop and TUI surfaces."""

    id: str
    label: str
    kind: AutomationKind
    target_summary: str
    status_kind: StatusBadgeKind
    status_badge: str
    next_wake_ms: int | None = None
    active_alert: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", validate_semantic_id(self.id, "row.id"))
        object.__setattr__(
            self,
            "label",
            validate_non_empty_text(
                self.label, "row.label", max_chars=TEMPER_LIMITS.label_chars_max
            ),
        )
        object.__setattr__(self, "kind", normalize_enum(self.kind, AutomationKind, "row.kind"))
        object.__setattr__(
            self,
            "target_summary",
            validate_non_empty_text(self.target_summary, "row.target_summary", allow_empty=True),
        )
        object.__setattr__(
            self,
            "status_kind",
            normalize_enum(self.status_kind, StatusBadgeKind, "row.status_kind"),
        )
        object.__setattr__(
            self, "status_badge", validate_non_empty_text(self.status_badge, "row.status_badge")
        )
        if self.next_wake_ms is not None:
            object.__setattr__(
                self, "next_wake_ms", validate_timestamp_ms(self.next_wake_ms, "row.next_wake_ms")
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind.value,
            "target_summary": self.target_summary,
            "status_kind": self.status_kind.value,
            "status_badge": self.status_badge,
            "next_wake_ms": self.next_wake_ms,
            "active_alert": self.active_alert,
        }


@dataclass(frozen=True, slots=True)
class ControlAvailability:
    """One control's availability with an explicit refusal code and reason when unavailable."""

    action: ControlAction
    allowed: bool
    refusal_code: str | None = None
    refusal_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "action", normalize_enum(self.action, ControlAction, "control.action")
        )
        if not self.allowed:
            object.__setattr__(
                self,
                "refusal_code",
                validate_semantic_id(self.refusal_code or "control_unavailable", "refusal_code"),
            )
            object.__setattr__(
                self,
                "refusal_reason",
                validate_non_empty_text(
                    self.refusal_reason or "Action is unavailable in current state.",
                    "refusal_reason",
                ),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "allowed": self.allowed,
            "refusal_code": self.refusal_code,
            "refusal_reason": self.refusal_reason,
        }


@dataclass(frozen=True, slots=True)
class StateMachineView:
    """Expanded state-machine structure and transition budget projection."""

    states: tuple[StateSpec, ...]
    current_state: str
    lifecycle: MachineLifecycle
    transitions: tuple[TransitionSpec, ...]
    transition_count: int
    transition_limit: int | None
    limit_reached: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "states": [s.to_dict() for s in self.states],
            "current_state": self.current_state,
            "lifecycle": self.lifecycle.value,
            "transitions": [t.to_dict() for t in self.transitions],
            "transition_count": self.transition_count,
            "transition_limit": self.transition_limit,
            "limit_reached": self.limit_reached,
        }


@dataclass(frozen=True, slots=True)
class TriggerView:
    """Expanded view of one trigger (cron, event, or stream) bound to an automation."""

    trigger_id: str
    kind: str
    summary: str
    next_wake_ms: int | None = None
    next_wake_label: str | None = None
    cooldown_ms: int = 0
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger_id": self.trigger_id,
            "kind": self.kind,
            "summary": self.summary,
            "next_wake_ms": self.next_wake_ms,
            "next_wake_label": self.next_wake_label,
            "cooldown_ms": self.cooldown_ms,
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class HistoryEntryView:
    """Unified history row across state transitions, cron wakes, event triggers, and DAG nodes."""

    seq: int
    timestamp_ms: int
    kind: str
    summary: str
    disposition: str
    from_state: str | None = None
    to_state: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp_ms": self.timestamp_ms,
            "kind": self.kind,
            "summary": self.summary,
            "disposition": self.disposition,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class OutputRefView:
    """Recent output or linked panel entry surfaced in the expanded detail view."""

    ref_id: str
    kind: str
    label: str
    summary: str
    timestamp_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "kind": self.kind,
            "label": self.label,
            "summary": self.summary,
            "timestamp_ms": self.timestamp_ms,
        }


@dataclass(frozen=True, slots=True)
class AutomationDetailView:
    """Full expanded detail view shared verbatim by Desktop and TUI clients."""

    row: AutomationDrawerRow
    revision: int
    spec_digest: str
    owner_role: str
    grants: tuple[CapabilityGrant, ...] = ()
    state_machine: StateMachineView | None = None
    stream_health: StreamHealth | None = None
    stream_cursor: int | None = None
    dag_status: DagRunStatus | None = None
    dag_node_statuses: Mapping[str, NodeStatus] = field(default_factory=dict)
    triggers: tuple[TriggerView, ...] = ()
    next_wake_ms: int | None = None
    next_wake_label: str | None = None
    history: tuple[HistoryEntryView, ...] = ()
    recent_outputs: tuple[OutputRefView, ...] = ()
    linked_panels: tuple[str, ...] = ()
    controls: tuple[ControlAvailability, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "dag_node_statuses",
            MappingProxyType(dict(self.dag_node_statuses)),
        )

    def control_for(self, action: ControlAction) -> ControlAvailability:
        for item in self.controls:
            if item.action is action:
                return item
        raise TemperControlRefusalError(
            automation_id=self.row.id,
            action=action.value,
            refusal_code="control_not_declared",
            reason=f"Control {action.value!r} was not declared in projection.",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "row": self.row.to_dict(),
            "revision": self.revision,
            "spec_digest": self.spec_digest,
            "owner_role": self.owner_role,
            "grants": [g.value for g in self.grants],
            "state_machine": (
                self.state_machine.to_dict() if self.state_machine is not None else None
            ),
            "stream_health": self.stream_health.value if self.stream_health is not None else None,
            "stream_cursor": self.stream_cursor,
            "dag_status": self.dag_status.value if self.dag_status is not None else None,
            "dag_node_statuses": {k: v.value for k, v in self.dag_node_statuses.items()},
            "triggers": [t.to_dict() for t in self.triggers],
            "next_wake_ms": self.next_wake_ms,
            "next_wake_label": self.next_wake_label,
            "history": [h.to_dict() for h in self.history],
            "recent_outputs": [o.to_dict() for o in self.recent_outputs],
            "linked_panels": list(self.linked_panels),
            "controls": [c.to_dict() for c in self.controls],
        }


@dataclass(frozen=True, slots=True)
class AutomationDrawerProjection:
    """Single canonical read model consumed by both Desktop and TUI."""

    observed_at_ms: int
    rows: tuple[AutomationDrawerRow, ...]
    details_by_id: Mapping[str, AutomationDetailView]
    schema_version: str = TEMPER_PROJECTION_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "observed_at_ms", validate_timestamp_ms(self.observed_at_ms, "observed_at_ms")
        )
        object.__setattr__(self, "details_by_id", MappingProxyType(dict(self.details_by_id)))

    def detail(self, automation_id: str) -> AutomationDetailView | None:
        return self.details_by_id.get(automation_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "observed_at_ms": self.observed_at_ms,
            "rows": [r.to_dict() for r in self.rows],
            "details_by_id": {k: v.to_dict() for k, v in self.details_by_id.items()},
        }
