"""The one vocabulary for interaction preferences: keys, values, layers, scopes and refusals.

Presentation only. Authority, grant, spend, execution and routing keys are refused by name, so a
preference can never widen what an agent may do.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import assert_never

__all__ = [
    "ALLOWED_PREFERENCE_DOMAINS",
    "PRECEDENCE_ORDER",
    "PREFERENCE_VALUES",
    "SYSTEM_DEFAULT_PREFERENCES",
    "Density",
    "DisplayMode",
    "Length",
    "Ordering",
    "Placement",
    "PreferenceAuthorityForbiddenError",
    "PreferenceConflictError",
    "PreferenceError",
    "PreferenceKey",
    "PreferenceLayer",
    "PreferenceRefusal",
    "PreferenceScope",
    "PreferenceStorageError",
    "PreferenceValidationError",
    "ReportingUnits",
    "Timing",
    "decode_settings",
    "layer_scope",
    "validate_preference_key",
    "validate_preference_key_value",
]


class PreferenceKey(StrEnum):
    TIMING = "timing"
    LENGTH = "length"
    ORDERING = "ordering"
    DENSITY = "density"
    PLACEMENT = "placement"
    REPORTING_UNITS = "reporting_units"
    DISPLAY_MODE = "display_mode"


class Timing(StrEnum):
    QUIET = "quiet"
    BATCH = "batch"
    ASK_NOW = "ask_now"


class Length(StrEnum):
    CONCISE = "concise"
    STANDARD = "standard"
    DETAILED = "detailed"


class Ordering(StrEnum):
    COMPARISON_FIRST = "comparison_first"
    SUMMARY_FIRST = "summary_first"
    EVIDENCE_FIRST = "evidence_first"


class Density(StrEnum):
    COMPACT = "compact"
    COMFORTABLE = "comfortable"


class Placement(StrEnum):
    FLOATING = "floating"
    TILED = "tiled"
    INLINE = "inline"
    REX = "rex"


class ReportingUnits(StrEnum):
    ORIGINAL = "original"
    THOUSANDS = "thousands"
    MILLIONS = "millions"


class DisplayMode(StrEnum):
    TEXT = "text"
    CHART = "chart"
    PAIRED = "paired"


PREFERENCE_VALUES: Mapping[PreferenceKey, type[StrEnum]] = {
    PreferenceKey.TIMING: Timing,
    PreferenceKey.LENGTH: Length,
    PreferenceKey.ORDERING: Ordering,
    PreferenceKey.DENSITY: Density,
    PreferenceKey.PLACEMENT: Placement,
    PreferenceKey.REPORTING_UNITS: ReportingUnits,
    PreferenceKey.DISPLAY_MODE: DisplayMode,
}
ALLOWED_PREFERENCE_DOMAINS: dict[str, tuple[str, ...]] = {
    key.value: tuple(value.value for value in values) for key, values in PREFERENCE_VALUES.items()
}
SYSTEM_DEFAULT_PREFERENCES: Mapping[PreferenceKey, StrEnum] = {
    PreferenceKey.TIMING: Timing.BATCH,
    PreferenceKey.LENGTH: Length.STANDARD,
    PreferenceKey.ORDERING: Ordering.SUMMARY_FIRST,
    PreferenceKey.DENSITY: Density.COMFORTABLE,
    PreferenceKey.PLACEMENT: Placement.TILED,
    PreferenceKey.REPORTING_UNITS: ReportingUnits.ORIGINAL,
    PreferenceKey.DISPLAY_MODE: DisplayMode.TEXT,
}


class PreferenceScope(StrEnum):
    """Where a value applies: this interaction, this project, or everywhere."""

    INTERACTION = "interaction"
    PROJECT = "project"
    DEFAULT = "default"


class PreferenceLayer(StrEnum):
    ACCESSIBILITY_PIN = "accessibility_pin"
    HUMAN_PIN = "human_pin"
    INTERACTION = "interaction"
    EXPLICIT_CORRECTION = "explicit_correction"
    PROJECT_SETTING = "project_setting"
    USER_DEFAULT = "user_default"
    ADAPTED_SUGGESTION = "adapted_suggestion"
    SYSTEM_DEFAULT = "system_default"
    # Read-only provenance of a default restored by an undo or a project reset (never writable).
    UNDO = "undo"
    RESET = "reset"


PRECEDENCE_ORDER: tuple[PreferenceLayer, ...] = (
    PreferenceLayer.ACCESSIBILITY_PIN,
    PreferenceLayer.HUMAN_PIN,
    PreferenceLayer.INTERACTION,
    PreferenceLayer.EXPLICIT_CORRECTION,
    PreferenceLayer.PROJECT_SETTING,
    PreferenceLayer.USER_DEFAULT,
    PreferenceLayer.ADAPTED_SUGGESTION,
)


def layer_scope(layer: PreferenceLayer) -> PreferenceScope:
    match layer:
        case PreferenceLayer.INTERACTION:
            return PreferenceScope.INTERACTION
        case (
            PreferenceLayer.ACCESSIBILITY_PIN
            | PreferenceLayer.HUMAN_PIN
            | PreferenceLayer.EXPLICIT_CORRECTION
            | PreferenceLayer.PROJECT_SETTING
            | PreferenceLayer.ADAPTED_SUGGESTION
        ):
            return PreferenceScope.PROJECT
        case (
            PreferenceLayer.USER_DEFAULT
            | PreferenceLayer.SYSTEM_DEFAULT
            | PreferenceLayer.UNDO
            | PreferenceLayer.RESET
        ):
            return PreferenceScope.DEFAULT
        case _:
            assert_never(layer)


class PreferenceRefusal(StrEnum):
    AUTHORITY_FORBIDDEN = "preference_authority_forbidden"
    CHANGED = "preference_changed"
    INVALID_FLAG = "invalid_flag"
    INVALID_INTERACTION = "invalid_interaction"
    INVALID_KEY = "invalid_key"
    INVALID_LAYER = "invalid_layer"
    INVALID_PROJECT_ID = "invalid_project_id"
    INVALID_REASON = "invalid_reason"
    INVALID_VALUE = "invalid_preference_value"
    LAYER_NOT_WRITABLE = "layer_not_writable"
    SETTINGS_EMPTY = "empty_preference"
    SETTINGS_NOT_OBJECT = "preference_object_required"
    STORE_CORRUPT = "store_corrupt"
    STORE_MIGRATION_REQUIRED = "store_migration_required"
    STORE_NOT_REGULAR = "store_not_regular"
    STORE_PATH_INVALID = "store_path_invalid"
    STORE_SCHEMA_MISMATCH = "store_schema_mismatch"
    STORE_SYMLINK = "store_symlink_refused"
    STORE_UNKNOWN_FIELD = "store_unknown_field"
    STORE_UNREADABLE = "store_unreadable"
    UNKNOWN_KEY = "unknown_preference_key"


class PreferenceError(ValueError):
    """Base typed error for interaction preference operations."""

    def __init__(self, code: PreferenceRefusal, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code.value}: {detail}")


class PreferenceValidationError(PreferenceError):
    """A key, layer, scope id or value outside the closed vocabulary."""


class PreferenceAuthorityForbiddenError(PreferenceValidationError):
    """An authority, grant, spending, execution or routing key."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            PreferenceRefusal.AUTHORITY_FORBIDDEN,
            f"preference key {key!r} belongs to a forbidden authority/grant/spending/execution/routing domain",
        )


class PreferenceConflictError(PreferenceError):
    """Another client changed this scope after the caller read it."""

    def __init__(self, *, expected: int, found: int) -> None:
        super().__init__(PreferenceRefusal.CHANGED, f"expected revision {expected}, found {found}")


class PreferenceStorageError(PreferenceError):
    """A store file that is damaged, unsafe or from another version. It is left untouched."""


_FORBIDDEN_AUTHORITY_TOKENS: frozenset[str] = frozenset(
    {
        "admin",
        "allowlist",
        "approval",
        "approvals",
        "approve",
        "auth",
        "authority",
        "autonomy",
        "billing",
        "budget",
        "cap",
        "capability",
        "capabilities",
        "command",
        "commands",
        "cost",
        "credential",
        "credentials",
        "delete",
        "docker",
        "egress",
        "escalate",
        "escalation",
        "exec",
        "execute",
        "execution",
        "filesystem",
        "grant",
        "grants",
        "guard",
        "limit",
        "limits",
        "model",
        "models",
        "network",
        "payment",
        "permission",
        "permissions",
        "policy",
        "privilege",
        "privileges",
        "provider",
        "providers",
        "quota",
        "route",
        "router",
        "routing",
        "sandbox",
        "scope",
        "secret",
        "secrets",
        "shell",
        "spawn",
        "spend",
        "spending",
        "subagent",
        "sudo",
        "token",
        "tokens",
        "tool",
        "tools",
        "usd",
        "write",
    }
)

_KEY_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")



def _is_authority_key(normalized: str) -> bool:
    lowered = normalized.lower()
    if any(token in _FORBIDDEN_AUTHORITY_TOKENS for token in _KEY_TOKEN_SPLIT_RE.split(lowered)):
        return True
    return any(
        fragment in lowered
        for fragment in ("authority", "grant", "spend", "budget", "exec", "rout", "permiss", "approv", "sandbox")
    )


def validate_preference_key(key: str) -> PreferenceKey:
    if not isinstance(key, str) or not key.strip() or "\x00" in key:
        raise PreferenceValidationError(PreferenceRefusal.INVALID_KEY, "preference key must be a non-empty string")
    normalized = key.strip()
    if normalized in ALLOWED_PREFERENCE_DOMAINS:
        return PreferenceKey(normalized)
    if _is_authority_key(normalized):
        raise PreferenceAuthorityForbiddenError(normalized)
    raise PreferenceValidationError(
        PreferenceRefusal.UNKNOWN_KEY,
        f"unsupported preference key {normalized!r}; allowed keys: {', '.join(sorted(ALLOWED_PREFERENCE_DOMAINS))}",
    )


def validate_preference_key_value(key: str, value: str) -> tuple[PreferenceKey, StrEnum]:
    parsed = validate_preference_key(key)
    allowed = ALLOWED_PREFERENCE_DOMAINS[parsed]
    if not isinstance(value, str) or value not in allowed:
        raise PreferenceValidationError(
            PreferenceRefusal.INVALID_VALUE,
            f"invalid value {value!r} for {parsed.value!r}; allowed: {', '.join(allowed)}",
        )
    return parsed, PREFERENCE_VALUES[parsed](value)


def decode_settings(raw: object) -> dict[PreferenceKey, StrEnum]:
    """One client request's ``{key: value}`` object, or a typed refusal."""
    if not isinstance(raw, Mapping):
        raise PreferenceValidationError(
            PreferenceRefusal.SETTINGS_NOT_OBJECT, "preference settings must be an object"
        )
    return dict(validate_preference_key_value(key, value) for key, value in raw.items())
