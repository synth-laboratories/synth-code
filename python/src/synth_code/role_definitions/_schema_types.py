"""Enums, constants, typed errors, and boundary validators for role definitions (SUB-596)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any

__all__ = (
    "COMPUTE_SUBMIT_TOOLS",
    "DEFAULT_HARNESS",
    "DEFAULT_SERVICE_TIER",
    "POLICY_EDIT_TOOLS",
    "ROLE_DEFINITION_SCHEMA_VERSION",
    "DrawerGroup",
    "DrawerPlacement",
    "LifecycleKind",
    "RoleConflictError",
    "RoleDefinitionError",
    "RoleErrorCode",
    "RoleNotFoundError",
    "RoleOrigin",
    "WakeKind",
    "drawer_placement_for_group",
    "drawer_shortcut_for_group",
)

ROLE_DEFINITION_SCHEMA_VERSION = "synth-role-definition/v1"
DEFAULT_HARNESS = "Synth Code"
DEFAULT_SERVICE_TIER = "standard"

POLICY_EDIT_TOOLS: frozenset[str] = frozenset(
    {
        "replace_file",
        "write_file",
        "edit_file",
        "apply_patch",
        "edit_policy",
        "update_profile",
    }
)
COMPUTE_SUBMIT_TOOLS: frozenset[str] = frozenset(
    {
        "workspace_evaluate",
        "job_submit",
        "submit_job",
        "run_compute",
        "launch_eval",
    }
)

ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
IDENTIFIER_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.:/-]{0,127}$")
VALID_EFFORTS: frozenset[str] = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
VALID_TIERS: frozenset[str] = frozenset({"standard", "fast", "priority", "flex"})


class DrawerGroup(StrEnum):
    """Canonical UI and runtime grouping for a role definition."""

    PRIMARY = "primary"
    SIDE_AGENT = "side_agent"
    SUBAGENT = "subagent"


class DrawerPlacement(StrEnum):
    """Exact drawer slot derived strictly from ``DrawerGroup``."""

    MAIN = "main"
    RIGHT_DRAWER_F2 = "right_drawer_f2"
    LEFT_DRAWER_F3 = "left_drawer_f3"


class WakeKind(StrEnum):
    """Supported wake trigger kinds for a declarative role."""

    DIRECT_INPUT = "direct_input"
    EVENT = "event"
    SIGNAL = "signal"
    CADENCE = "cadence"
    DELEGATION = "delegation"


class LifecycleKind(StrEnum):
    """Execution lifetime semantics for a role."""

    SESSION_BOUND = "session_bound"
    PERSISTENT_SIDE = "persistent_side"
    EPHEMERAL_TASK = "ephemeral_task"


class RoleOrigin(StrEnum):
    """Authoritative source origin of a role definition."""

    BUILTIN = "builtin"
    USER_TEMPLATE = "user_template"
    USER = "user"
    PROJECT = "project"
    PLUGIN = "plugin"


class RoleErrorCode(StrEnum):
    """Structured error codes for role definition parsing, registration, and lookup."""

    INVALID_FIELD = "invalid_field"
    MISSING_FIELD = "missing_field"
    UNKNOWN_FIELD = "unknown_field"
    SCHEMA_VERSION_UNSUPPORTED = "schema_version_unsupported"
    CONFLICTING_TOOL_POLICY = "conflicting_tool_policy"
    LIFECYCLE_TOOL_VIOLATION = "lifecycle_tool_violation"
    INVALID_DELEGATION_LIMITS = "invalid_delegation_limits"
    ROLE_NOT_FOUND = "role_not_found"
    ROLE_ALREADY_EXISTS = "role_already_exists"
    IMMUTABLE_CORE_INVARIANT = "immutable_core_invariant"


class RoleDefinitionError(ValueError):
    """Typed boundary error raised when a role definition violates its contract."""

    def __init__(
        self,
        code: RoleErrorCode,
        detail: str,
        *,
        role_id: str | None = None,
        field_name: str | None = None,
    ) -> None:
        self.code = code
        self.detail = detail
        self.role_id = role_id
        self.field_name = field_name
        prefix = f"[{code.value}]"
        if role_id:
            prefix = f"{prefix} role={role_id}"
        if field_name:
            prefix = f"{prefix} field={field_name}"
        super().__init__(f"{prefix}: {detail}")


class RoleNotFoundError(RoleDefinitionError):
    """Raised when resolving an unknown role ID; never silently falls back to Core."""

    def __init__(self, role_id: str) -> None:
        super().__init__(
            RoleErrorCode.ROLE_NOT_FOUND,
            f"Role {role_id!r} is not registered",
            role_id=role_id,
            field_name="role_id",
        )


class RoleConflictError(RoleDefinitionError):
    """Raised when registering a duplicate role ID without explicit replacement."""

    def __init__(self, role_id: str) -> None:
        super().__init__(
            RoleErrorCode.ROLE_ALREADY_EXISTS,
            f"Role {role_id!r} is already registered",
            role_id=role_id,
            field_name="role_id",
        )


def drawer_placement_for_group(drawer_group: DrawerGroup) -> DrawerPlacement:
    """Map a ``DrawerGroup`` to its single canonical UI drawer slot."""
    if drawer_group is DrawerGroup.PRIMARY:
        return DrawerPlacement.MAIN
    if drawer_group is DrawerGroup.SIDE_AGENT:
        return DrawerPlacement.RIGHT_DRAWER_F2
    if drawer_group is DrawerGroup.SUBAGENT:
        return DrawerPlacement.LEFT_DRAWER_F3
    raise RoleDefinitionError(
        RoleErrorCode.INVALID_FIELD,
        f"Unsupported drawer_group {drawer_group!r}",
        field_name="drawer_group",
    )


def drawer_shortcut_for_group(drawer_group: DrawerGroup) -> str | None:
    """Return the keyboard shortcut bound to ``drawer_group`` (F2 side agents, F3 subagents)."""
    if drawer_group is DrawerGroup.SIDE_AGENT:
        return "F2"
    if drawer_group is DrawerGroup.SUBAGENT:
        return "F3"
    if drawer_group is DrawerGroup.PRIMARY:
        return None
    raise RoleDefinitionError(
        RoleErrorCode.INVALID_FIELD,
        f"Unsupported drawer_group {drawer_group!r}",
        field_name="drawer_group",
    )


def reject_unknown_keys(
    payload: Mapping[str, Any], allowed: frozenset[str], *, role_id: str | None, context: str
) -> None:
    unknown = sorted(set(payload.keys()) - allowed)
    if unknown:
        raise RoleDefinitionError(
            RoleErrorCode.UNKNOWN_FIELD,
            f"Unknown field(s) in {context}: {', '.join(unknown)}",
            role_id=role_id,
            field_name=unknown[0],
        )


def require_non_empty_str(value: Any, field_name: str, *, role_id: str | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"{field_name} must be a non-empty string",
            role_id=role_id,
            field_name=field_name,
        )
    return value.strip()


def require_bool(value: Any, field_name: str, *, role_id: str | None = None) -> bool:
    if type(value) is not bool:
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"{field_name} must be a bool, got {type(value).__name__}",
            role_id=role_id,
            field_name=field_name,
        )
    return value


def require_non_negative_int(value: Any, field_name: str, *, role_id: str | None = None) -> int:
    if type(value) is not int or value < 0:
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"{field_name} must be a non-negative integer",
            role_id=role_id,
            field_name=field_name,
        )
    return value


def validate_identifier_tuple(
    values: Sequence[str], field_name: str, *, role_id: str | None = None
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"{field_name} must be a sequence of identifier strings",
            role_id=role_id,
            field_name=field_name,
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        item = require_non_empty_str(raw, field_name, role_id=role_id)
        if IDENTIFIER_RE.fullmatch(item) is None:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Invalid identifier {item!r} in {field_name}",
                role_id=role_id,
                field_name=field_name,
            )
        if item in seen:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Duplicate identifier {item!r} in {field_name}",
                role_id=role_id,
                field_name=field_name,
            )
        seen.add(item)
        cleaned.append(item)
    return tuple(cleaned)
