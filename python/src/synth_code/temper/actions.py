"""The typed action a local DAG node runs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .errors import (
    TemperValidationError,
    freeze_json_value,
    normalize_enum,
    thaw_json_value,
    validate_semantic_id,
)

__all__ = ["ActionKind", "ActionSpec"]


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


def _reject_unknown_fields(raw: Mapping[str, Any], allowed: set[str], label: str) -> None:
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "target": self.target,
            "parameters": thaw_json_value(self.parameters),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ActionSpec:
        _reject_unknown_fields(raw, {"kind", "target", "parameters"}, "action")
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
