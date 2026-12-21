"""Declarative Temper AutomationSpec and deterministic pre-activation validation (SUB-635)."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from .errors import (
    TEMPER_LIMITS,
    TemperValidationError,
    normalize_enum,
    sha256_digest,
    validate_non_empty_text,
    validate_positive_int,
    validate_semantic_id,
)
from .machine_types import (
    AutomationKind,
    CapabilityGrant,
    ComputeBudget,
    StateSpec,
    TransitionLimit,
    TransitionSpec,
    reject_unknown_fields,
)

__all__ = [
    "TEMPER_MACHINE_SCHEMA",
    "AutomationSpec",
    "ValidationReport",
    "validate_automation_spec",
]

TEMPER_MACHINE_SCHEMA: Final[str] = "synth.temper-machine.v1"


@dataclass(frozen=True, slots=True)
class AutomationSpec:
    """Versioned declarative Temper state-machine automation specification."""

    automation_id: str
    label: str
    initial_state: str
    states: tuple[StateSpec, ...]
    transitions: tuple[TransitionSpec, ...]
    limit: TransitionLimit | None = None
    grants: frozenset[CapabilityGrant] = frozenset()
    compute_budget: ComputeBudget = field(default_factory=ComputeBudget)
    schema_version: str = TEMPER_MACHINE_SCHEMA
    revision: int = 1
    kind: AutomationKind = AutomationKind.STATE_MACHINE
    owner_role: str = "owner"
    target_summary: str = ""
    trigger_summaries: tuple[str, ...] = ()
    linked_panels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != TEMPER_MACHINE_SCHEMA:
            raise TemperValidationError(
                "unsupported_schema_version",
                "validation",
                f"Expected schema_version {TEMPER_MACHINE_SCHEMA!r} (got {self.schema_version!r}).",
            )
        clean_id = validate_semantic_id(self.automation_id, "automation_id")
        clean_label = validate_non_empty_text(
            self.label, "label", max_chars=TEMPER_LIMITS.label_chars_max
        )
        clean_initial = (
            validate_semantic_id(self.initial_state, "initial_state")
            if self.initial_state
            else ""
        )
        clean_rev = validate_positive_int(self.revision, "revision")
        clean_kind = normalize_enum(self.kind, AutomationKind, "kind")
        clean_owner = validate_semantic_id(self.owner_role, "owner_role")
        clean_target = validate_non_empty_text(
            self.target_summary, "target_summary", allow_empty=True
        )
        clean_states = tuple(self.states)
        if any(not isinstance(s, StateSpec) for s in clean_states):
            raise TemperValidationError(
                "invalid_states", "validation", "states must contain only StateSpec instances."
            )
        clean_transitions = tuple(self.transitions)
        if any(not isinstance(t, TransitionSpec) for t in clean_transitions):
            raise TemperValidationError(
                "invalid_transitions",
                "validation",
                "transitions must contain only TransitionSpec instances.",
            )
        if self.limit is not None and not isinstance(self.limit, TransitionLimit):
            raise TemperValidationError(
                "invalid_limit", "validation", "limit must be a TransitionLimit or None."
            )
        if not isinstance(self.compute_budget, ComputeBudget):
            raise TemperValidationError(
                "invalid_compute_budget",
                "validation",
                "compute_budget must be a ComputeBudget instance.",
            )
        clean_grants = frozenset(
            normalize_enum(grant, CapabilityGrant, "grants") for grant in self.grants
        )
        clean_triggers = tuple(
            validate_non_empty_text(t, "trigger_summaries") for t in self.trigger_summaries
        )
        if len(clean_triggers) > TEMPER_LIMITS.triggers_per_automation_max:
            raise TemperValidationError(
                "too_many_triggers",
                "validation",
                f"trigger_summaries exceeds limit of {TEMPER_LIMITS.triggers_per_automation_max}.",
            )
        clean_panels = tuple(
            validate_semantic_id(panel, "linked_panels") for panel in self.linked_panels
        )
        if len(clean_panels) > TEMPER_LIMITS.linked_panels_max:
            raise TemperValidationError(
                "too_many_linked_panels",
                "validation",
                f"linked_panels exceeds limit of {TEMPER_LIMITS.linked_panels_max}.",
            )
        object.__setattr__(self, "automation_id", clean_id)
        object.__setattr__(self, "label", clean_label)
        object.__setattr__(self, "initial_state", clean_initial)
        object.__setattr__(self, "revision", clean_rev)
        object.__setattr__(self, "kind", clean_kind)
        object.__setattr__(self, "owner_role", clean_owner)
        object.__setattr__(self, "target_summary", clean_target)
        object.__setattr__(self, "states", clean_states)
        object.__setattr__(self, "transitions", clean_transitions)
        object.__setattr__(self, "grants", clean_grants)
        object.__setattr__(self, "trigger_summaries", clean_triggers)
        object.__setattr__(self, "linked_panels", clean_panels)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "automation_id": self.automation_id,
            "label": self.label,
            "revision": self.revision,
            "kind": self.kind.value,
            "owner_role": self.owner_role,
            "target_summary": self.target_summary,
            "initial_state": self.initial_state,
            "states": [s.to_dict() for s in self.states],
            "transitions": [t.to_dict() for t in self.transitions],
            "limit": self.limit.to_dict() if self.limit is not None else None,
            "grants": sorted(g.value for g in self.grants),
            "compute_budget": self.compute_budget.to_dict(),
            "trigger_summaries": list(self.trigger_summaries),
            "linked_panels": list(self.linked_panels),
        }

    def content_digest(self) -> str:
        """Canonical SHA-256 digest bound to the exact immutable spec content."""
        return sha256_digest(self.to_dict())

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AutomationSpec:
        allowed = {
            "schema_version",
            "automation_id",
            "label",
            "revision",
            "kind",
            "owner_role",
            "target_summary",
            "initial_state",
            "states",
            "transitions",
            "limit",
            "grants",
            "compute_budget",
            "trigger_summaries",
            "linked_panels",
        }
        reject_unknown_fields(raw, allowed, "automation_spec")
        required = ("automation_id", "label", "initial_state", "states", "transitions")
        missing = [k for k in required if k not in raw]
        if missing:
            raise TemperValidationError(
                "missing_spec_field",
                "validation",
                f"AutomationSpec missing required fields: {missing}.",
            )
        limit_raw = raw.get("limit")
        budget_raw = raw.get("compute_budget")
        return cls(
            schema_version=raw.get("schema_version", TEMPER_MACHINE_SCHEMA),
            automation_id=raw["automation_id"],
            label=raw["label"],
            revision=raw.get("revision", 1),
            kind=raw.get("kind", AutomationKind.STATE_MACHINE),
            owner_role=raw.get("owner_role", "owner"),
            target_summary=raw.get("target_summary", ""),
            initial_state=raw["initial_state"],
            states=tuple(StateSpec.from_dict(s) for s in raw["states"]),
            transitions=tuple(TransitionSpec.from_dict(t) for t in raw["transitions"]),
            limit=TransitionLimit.from_dict(limit_raw) if limit_raw is not None else None,
            grants=frozenset(
                normalize_enum(g, CapabilityGrant, "grants") for g in raw.get("grants", ())
            ),
            compute_budget=(
                ComputeBudget.from_dict(budget_raw) if budget_raw is not None else ComputeBudget()
            ),
            trigger_summaries=tuple(raw.get("trigger_summaries", ())),
            linked_panels=tuple(raw.get("linked_panels", ())),
        )


@dataclass(frozen=True, slots=True)
class ValidationReport:
    """Deterministic pre-activation validation receipt bound to a spec digest."""

    automation_id: str
    spec_digest: str
    reachable_states: tuple[str, ...]
    terminal_states: tuple[str, ...]
    has_cycles: bool
    required_grants: frozenset[CapabilityGrant]


def _detect_cycles(
    state_names: Sequence[str],
    adjacency: Mapping[str, tuple[str, ...]],
) -> bool:
    """Three-color DFS detecting any directed cycle (including self-loops)."""
    color: dict[str, int] = {name: 0 for name in state_names}

    def dfs(node: str) -> bool:
        color[node] = 1
        for nxt in adjacency[node]:
            nxt_color = color[nxt]
            if nxt_color == 1:
                return True
            if nxt_color == 0 and dfs(nxt):
                return True
        color[node] = 2
        return False

    return any(color[name] == 0 and dfs(name) for name in state_names)


def validate_automation_spec(
    spec: AutomationSpec,
    *,
    allowed_grants: frozenset[CapabilityGrant] | None = None,
) -> ValidationReport:
    """Deterministically validate a Temper AutomationSpec before activation."""
    if not isinstance(spec, AutomationSpec):
        raise TemperValidationError("invalid_spec", "validation", "Expected an AutomationSpec.")
    if not spec.states:
        raise TemperValidationError(
            "missing_states",
            "validation",
            "AutomationSpec must declare at least two states (initial and terminal).",
        )
    if len(spec.states) > TEMPER_LIMITS.states_max:
        raise TemperValidationError(
            "too_many_states",
            "validation",
            f"AutomationSpec exceeds max states ({TEMPER_LIMITS.states_max}).",
        )
    if len(spec.transitions) > TEMPER_LIMITS.transitions_max:
        raise TemperValidationError(
            "too_many_transitions",
            "validation",
            f"AutomationSpec exceeds max transitions ({TEMPER_LIMITS.transitions_max}).",
        )

    states_by_name: dict[str, StateSpec] = {}
    for state in spec.states:
        if state.name in states_by_name:
            raise TemperValidationError(
                "duplicate_state",
                "validation",
                f"Duplicate state name {state.name!r} in automation {spec.automation_id!r}.",
            )
        states_by_name[state.name] = state

    if not spec.initial_state or spec.initial_state not in states_by_name:
        raise TemperValidationError(
            "missing_initial_state",
            "validation",
            f"Initial state {spec.initial_state!r} is missing from declared states.",
        )
    if states_by_name[spec.initial_state].terminal:
        raise TemperValidationError(
            "terminal_initial_state",
            "validation",
            f"Initial state {spec.initial_state!r} cannot be marked terminal.",
        )

    terminal_states = tuple(s.name for s in spec.states if s.terminal)
    if not terminal_states:
        raise TemperValidationError(
            "missing_terminal_state",
            "validation",
            f"Automation {spec.automation_id!r} must declare at least one terminal state.",
        )

    outgoing: dict[str, list[str]] = {name: [] for name in states_by_name}
    required_grants: set[CapabilityGrant] = set()
    for idx, transition in enumerate(spec.transitions):
        if transition.from_state not in states_by_name:
            raise TemperValidationError(
                "unknown_transition_source",
                "validation",
                f"Transition[{idx}] references unknown from_state {transition.from_state!r}.",
            )
        if transition.to_state not in states_by_name:
            raise TemperValidationError(
                "unknown_transition_target",
                "validation",
                f"Transition[{idx}] references unknown to_state {transition.to_state!r}.",
            )
        if states_by_name[transition.from_state].terminal:
            raise TemperValidationError(
                "terminal_state_has_outgoing_transition",
                "validation",
                f"Terminal state {transition.from_state!r} cannot have outgoing transitions.",
            )
        outgoing[transition.from_state].append(transition.to_state)
        required_grants.update(transition.action.required_capabilities())

    missing_grants = sorted(g.value for g in (required_grants - set(spec.grants)))
    if missing_grants:
        raise TemperValidationError(
            "undeclared_action_capabilities",
            "validation",
            f"Transition actions require undeclared grants: {missing_grants}.",
            context={"missing_grants": missing_grants},
        )

    if allowed_grants is not None:
        widened = sorted(g.value for g in (set(spec.grants) - set(allowed_grants)))
        if widened:
            raise TemperValidationError(
                "permission_widening",
                "validation",
                f"Automation {spec.automation_id!r} requests widened grants outside ceiling: {widened}.",
                context={"widened_grants": widened},
            )

    visited: set[str] = {spec.initial_state}
    queue: deque[str] = deque([spec.initial_state])
    while queue:
        current = queue.popleft()
        for nxt in outgoing[current]:
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)

    unreachable = [s.name for s in spec.states if s.name not in visited]
    if unreachable:
        raise TemperValidationError(
            "unreachable_state",
            "validation",
            f"Unreachable state(s) from initial state {spec.initial_state!r}: {unreachable}.",
            context={"unreachable_states": unreachable},
        )

    dead_ends = [s.name for s in spec.states if not s.terminal and not outgoing[s.name]]
    if dead_ends:
        raise TemperValidationError(
            "non_terminal_dead_end",
            "validation",
            f"Non-terminal state(s) have no outgoing transitions: {dead_ends}.",
            context={"dead_end_states": dead_ends},
        )

    adjacency = {name: tuple(targets) for name, targets in outgoing.items()}
    has_cycles = _detect_cycles(tuple(states_by_name.keys()), adjacency)
    if has_cycles and spec.limit is None:
        raise TemperValidationError(
            "unbounded_cycle_hazard",
            "validation",
            f"Automation {spec.automation_id!r} contains a cycle without an explicit TransitionLimit.",
        )

    return ValidationReport(
        automation_id=spec.automation_id,
        spec_digest=spec.content_digest(),
        reachable_states=tuple(s.name for s in spec.states),
        terminal_states=terminal_states,
        has_cycles=has_cycles,
        required_grants=frozenset(required_grants),
    )
