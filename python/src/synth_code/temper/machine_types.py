"""Closed enums and typed value specs for Temper state machines (SUB-635)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from .errors import (
    TEMPER_LIMITS,
    TemperValidationError,
    freeze_json_value,
    normalize_enum,
    thaw_json_value,
    validate_non_empty_text,
    validate_positive_int,
    validate_semantic_id,
)

__all__ = [
    "ActionKind",
    "ActionSpec",
    "AutomationKind",
    "CapabilityGrant",
    "ComputeBudget",
    "GuardOp",
    "GuardSpec",
    "MachineLifecycle",
    "StateSpec",
    "TransitionDisposition",
    "TransitionLimit",
    "TransitionSpec",
    "reject_unknown_fields",
]


class AutomationKind(StrEnum):
    """Top-level Temper automation kind."""

    STATE_MACHINE = "state_machine"
    STREAM = "stream"
    CRON = "cron"
    EVENT_TRIGGER = "event_trigger"
    DAG = "dag"


class ActionKind(StrEnum):
    """Closed vocabulary of actions a Temper transition or trigger may invoke."""

    WAKE_AGENT = "wake_agent"
    SEND_MESSAGE = "send_message"
    UPDATE_PANEL = "update_panel"
    RUN_JOB = "run_job"
    RUN_DAG = "run_dag"
    EMIT_EVENT = "emit_event"
    NOTIFY_OWNER = "notify_owner"
    BLOCK = "block"
    NOOP = "noop"


class GuardOp(StrEnum):
    """Closed predicate operator vocabulary for transition and trigger guards."""

    EQ = "eq"
    NE = "ne"
    GT = "gt"
    GE = "ge"
    LT = "lt"
    LE = "le"
    IN = "in"
    CONTAINS = "contains"
    EXISTS = "exists"


class CapabilityGrant(StrEnum):
    """Closed capability grant vocabulary checked before activation and revision."""

    READ_JOURNAL = "read_journal"
    WAKE_AGENT = "wake_agent"
    MESSAGE_AGENT = "message_agent"
    UPDATE_PANEL = "update_panel"
    RUN_JOB = "run_job"
    EMIT_EVENT = "emit_event"
    NOTIFY_OWNER = "notify_owner"
    WORKSPACE_READ = "workspace_read"
    WORKSPACE_WRITE = "workspace_write"


class MachineLifecycle(StrEnum):
    """Authoritative runtime lifecycle of a Temper state machine."""

    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    LIMIT_REACHED = "limit_reached"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TransitionDisposition(StrEnum):
    """Explicit durable disposition recorded for every evaluated transition."""

    APPLIED = "applied"
    LIMIT_REACHED = "limit_reached"
    GUARD_FALSE = "guard_false"
    NO_MATCH = "no_match"
    BLOCKED = "blocked"
    DEDUPLICATED = "deduplicated"
    REFUSED_INACTIVE = "refused_inactive"


_ACTION_REQUIRED_GRANTS: Final[Mapping[ActionKind, frozenset[CapabilityGrant]]] = MappingProxyType(
    {
        ActionKind.WAKE_AGENT: frozenset({CapabilityGrant.WAKE_AGENT}),
        ActionKind.SEND_MESSAGE: frozenset({CapabilityGrant.MESSAGE_AGENT}),
        ActionKind.UPDATE_PANEL: frozenset({CapabilityGrant.UPDATE_PANEL}),
        ActionKind.RUN_JOB: frozenset({CapabilityGrant.RUN_JOB}),
        ActionKind.RUN_DAG: frozenset({CapabilityGrant.RUN_JOB}),
        ActionKind.EMIT_EVENT: frozenset({CapabilityGrant.EMIT_EVENT}),
        ActionKind.NOTIFY_OWNER: frozenset({CapabilityGrant.NOTIFY_OWNER}),
        ActionKind.BLOCK: frozenset(),
        ActionKind.NOOP: frozenset(),
    }
)


def reject_unknown_fields(raw: Mapping[str, Any], allowed: set[str], label: str) -> None:
    """Enforce deny_unknown_fields on deserialized Temper contract records."""
    if not isinstance(raw, Mapping):
        raise TemperValidationError(
            f"invalid_{label}",
            "validation",
            f"{label} must be a mapping (got {type(raw).__name__}).",
        )
    extra = sorted(set(raw.keys()) - allowed)
    if extra:
        raise TemperValidationError(
            f"unknown_{label}_fields",
            "validation",
            f"{label} received unknown fields: {extra}.",
            context={"unknown_fields": extra},
        )


def _resolve_dotted_field(payload: Mapping[str, Any], field_path: str) -> tuple[bool, Any]:
    """Resolve a dotted field path without coercing missing keys to defaults."""
    current: Any = payload
    for part in field_path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


@dataclass(frozen=True, slots=True)
class GuardSpec:
    """Typed predicate evaluated against an event payload without coercing missing values."""

    field: str
    op: GuardOp
    value: Any = None

    def __post_init__(self) -> None:
        clean_field = validate_semantic_id(self.field, "guard.field")
        clean_op = normalize_enum(self.op, GuardOp, "guard.op")
        frozen_value = freeze_json_value(self.value, field_name="guard.value")
        if clean_op in {GuardOp.GT, GuardOp.GE, GuardOp.LT, GuardOp.LE}:
            if isinstance(frozen_value, bool) or not isinstance(frozen_value, (int, float)):
                raise TemperValidationError(
                    "invalid_guard_value",
                    "validation",
                    f"Numeric comparison guard {clean_op.value!r} requires a finite number.",
                )
        if clean_op is GuardOp.IN and not isinstance(frozen_value, tuple):
            raise TemperValidationError(
                "invalid_guard_value",
                "validation",
                "Guard operator 'in' requires a sequence of candidate values.",
            )
        object.__setattr__(self, "field", clean_field)
        object.__setattr__(self, "op", clean_op)
        object.__setattr__(self, "value", frozen_value)

    def evaluate(self, payload: Mapping[str, Any]) -> bool:
        """Evaluate guard against payload; missing measurements never coerce to zero."""
        found, observed = _resolve_dotted_field(payload, self.field)
        if self.op is GuardOp.EXISTS:
            expected = True if self.value is None else bool(self.value)
            return found is expected
        if not found or observed is None:
            return False
        if self.op is GuardOp.EQ:
            return type(observed) is type(self.value) and observed == self.value
        if self.op is GuardOp.NE:
            return not (type(observed) is type(self.value) and observed == self.value)
        if self.op in {GuardOp.GT, GuardOp.GE, GuardOp.LT, GuardOp.LE}:
            if isinstance(observed, bool) or not isinstance(observed, (int, float)):
                return False
            if self.op is GuardOp.GT:
                return observed > self.value
            if self.op is GuardOp.GE:
                return observed >= self.value
            if self.op is GuardOp.LT:
                return observed < self.value
            return observed <= self.value
        if self.op is GuardOp.IN:
            return observed in self.value
        if self.op is GuardOp.CONTAINS:
            if isinstance(observed, str) and isinstance(self.value, str):
                return self.value in observed
            if isinstance(observed, Sequence) and not isinstance(observed, (str, bytes)):
                return self.value in observed
            return False
        raise TemperValidationError(
            "invalid_guard_op",
            "validation",
            f"Unsupported guard operator {self.op!r}.",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "op": self.op.value,
            "value": thaw_json_value(self.value),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> GuardSpec:
        reject_unknown_fields(raw, {"field", "op", "value"}, "guard")
        if "field" not in raw or "op" not in raw:
            raise TemperValidationError(
                "missing_guard_field",
                "validation",
                "GuardSpec requires 'field' and 'op'.",
            )
        return cls(field=raw["field"], op=raw["op"], value=raw.get("value"))


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """Declarative typed action invoked when a transition or trigger fires."""

    kind: ActionKind
    target: str
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        clean_kind = normalize_enum(self.kind, ActionKind, "action.kind")
        clean_target = validate_semantic_id(self.target, "action.target")
        if not isinstance(self.parameters, Mapping):
            raise TemperValidationError(
                "invalid_action_parameters",
                "validation",
                "action.parameters must be a mapping.",
            )
        frozen_params = freeze_json_value(self.parameters, field_name="action.parameters")
        object.__setattr__(self, "kind", clean_kind)
        object.__setattr__(self, "target", clean_target)
        object.__setattr__(self, "parameters", frozen_params)

    def required_capabilities(self) -> frozenset[CapabilityGrant]:
        return _ACTION_REQUIRED_GRANTS[self.kind]

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "target": self.target,
            "parameters": thaw_json_value(self.parameters),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ActionSpec:
        reject_unknown_fields(raw, {"kind", "target", "parameters"}, "action")
        if "kind" not in raw or "target" not in raw:
            raise TemperValidationError(
                "missing_action_field",
                "validation",
                "ActionSpec requires 'kind' and 'target'.",
            )
        return cls(
            kind=raw["kind"],
            target=raw["target"],
            parameters=raw.get("parameters", {}),
        )


@dataclass(frozen=True, slots=True)
class StateSpec:
    """One named state in a Temper state machine."""

    name: str
    terminal: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        clean_name = validate_semantic_id(self.name, "state.name")
        if type(self.terminal) is not bool:
            raise TemperValidationError(
                "invalid_state_terminal",
                "validation",
                "state.terminal must be a boolean.",
            )
        clean_desc = validate_non_empty_text(
            self.description,
            "state.description",
            allow_empty=True,
        )
        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "description", clean_desc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "terminal": self.terminal,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> StateSpec:
        reject_unknown_fields(raw, {"name", "terminal", "description"}, "state")
        if "name" not in raw:
            raise TemperValidationError(
                "missing_state_name",
                "validation",
                "StateSpec requires 'name'.",
            )
        return cls(
            name=raw["name"],
            terminal=raw.get("terminal", False),
            description=raw.get("description", ""),
        )


@dataclass(frozen=True, slots=True)
class TransitionSpec:
    """One declarative edge in a Temper state machine."""

    from_state: str
    to_state: str
    on_event: str
    action: ActionSpec
    guard: GuardSpec | None = None
    description: str = ""

    def __post_init__(self) -> None:
        clean_from = validate_semantic_id(self.from_state, "transition.from_state")
        clean_to = validate_semantic_id(self.to_state, "transition.to_state")
        clean_event = validate_semantic_id(self.on_event, "transition.on_event")
        if not isinstance(self.action, ActionSpec):
            raise TemperValidationError(
                "invalid_transition_action",
                "validation",
                "transition.action must be an ActionSpec.",
            )
        if self.guard is not None and not isinstance(self.guard, GuardSpec):
            raise TemperValidationError(
                "invalid_transition_guard",
                "validation",
                "transition.guard must be a GuardSpec or None.",
            )
        clean_desc = validate_non_empty_text(
            self.description,
            "transition.description",
            allow_empty=True,
        )
        object.__setattr__(self, "from_state", clean_from)
        object.__setattr__(self, "to_state", clean_to)
        object.__setattr__(self, "on_event", clean_event)
        object.__setattr__(self, "description", clean_desc)

    def signature(self) -> str:
        guard_suffix = f" [if {self.guard.field} {self.guard.op.value}]" if self.guard else ""
        return (
            f"{self.from_state} --({self.on_event}{guard_suffix})--> "
            f"{self.to_state} [{self.action.kind.value}:{self.action.target}]"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_state": self.from_state,
            "to_state": self.to_state,
            "on_event": self.on_event,
            "action": self.action.to_dict(),
            "guard": self.guard.to_dict() if self.guard is not None else None,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TransitionSpec:
        reject_unknown_fields(
            raw,
            {"from_state", "to_state", "on_event", "action", "guard", "description"},
            "transition",
        )
        required = ("from_state", "to_state", "on_event", "action")
        missing = [k for k in required if k not in raw]
        if missing:
            raise TemperValidationError(
                "missing_transition_field",
                "validation",
                f"TransitionSpec missing required fields: {missing}.",
            )
        guard_raw = raw.get("guard")
        return cls(
            from_state=raw["from_state"],
            to_state=raw["to_state"],
            on_event=raw["on_event"],
            action=ActionSpec.from_dict(raw["action"]),
            guard=GuardSpec.from_dict(guard_raw) if guard_raw is not None else None,
            description=raw.get("description", ""),
        )


@dataclass(frozen=True, slots=True)
class TransitionLimit:
    """Finite transition cap bounding runtime execution and cycle hazards."""

    max_transitions: int
    max_per_state_visits: int | None = None

    def __post_init__(self) -> None:
        clean_max = validate_positive_int(
            self.max_transitions,
            "limit.max_transitions",
            maximum=TEMPER_LIMITS.transition_limit_cap,
        )
        clean_visits: int | None = None
        if self.max_per_state_visits is not None:
            clean_visits = validate_positive_int(
                self.max_per_state_visits,
                "limit.max_per_state_visits",
                maximum=clean_max,
            )
        object.__setattr__(self, "max_transitions", clean_max)
        object.__setattr__(self, "max_per_state_visits", clean_visits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_transitions": self.max_transitions,
            "max_per_state_visits": self.max_per_state_visits,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TransitionLimit:
        reject_unknown_fields(raw, {"max_transitions", "max_per_state_visits"}, "limit")
        if "max_transitions" not in raw:
            raise TemperValidationError(
                "missing_limit_field",
                "validation",
                "TransitionLimit requires 'max_transitions'.",
            )
        return cls(
            max_transitions=raw["max_transitions"],
            max_per_state_visits=raw.get("max_per_state_visits"),
        )


@dataclass(frozen=True, slots=True)
class ComputeBudget:
    """Declared compute ceiling reviewed before activation."""

    max_runs: int = 100
    max_concurrent: int = 1
    max_wall_seconds: int = 3600

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_runs", validate_positive_int(self.max_runs, "budget.max_runs"))
        object.__setattr__(
            self,
            "max_concurrent",
            validate_positive_int(
                self.max_concurrent,
                "budget.max_concurrent",
                maximum=TEMPER_LIMITS.event_concurrency_cap_max,
            ),
        )
        object.__setattr__(
            self,
            "max_wall_seconds",
            validate_positive_int(self.max_wall_seconds, "budget.max_wall_seconds"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_runs": self.max_runs,
            "max_concurrent": self.max_concurrent,
            "max_wall_seconds": self.max_wall_seconds,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ComputeBudget:
        reject_unknown_fields(
            raw, {"max_runs", "max_concurrent", "max_wall_seconds"}, "compute_budget"
        )
        return cls(
            max_runs=raw.get("max_runs", 100),
            max_concurrent=raw.get("max_concurrent", 1),
            max_wall_seconds=raw.get("max_wall_seconds", 3600),
        )
