"""Fail-closed policy configuration validation and fault classification for `synth-code.toml`.

Surfaces explicit configuration errors naming the missing or invalid `[temper.permissions]`
section instead of obscuring them behind generic provider adapter failures.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "POLICY_CONFIG_INVALID_CODE",
    "POLICY_PERMISSIONS_MISSING_CODE",
    "PolicyConfigError",
    "classify_policy_fault",
    "load_policy_toml",
    "validate_policy_toml",
]

POLICY_PERMISSIONS_MISSING_CODE = "missing_permissions_section"
POLICY_CONFIG_INVALID_CODE = "policy_config_invalid"

_ALLOWED_GRANT_KEYS: frozenset[str] = frozenset({"queue", "wake", "interrupt"})
_PERMISSIONS_SECTION = "temper.permissions"


class PolicyConfigError(ValueError):
    """Typed fail-closed configuration error for missing or invalid policy sections."""

    def __init__(self, code: str, detail: str, *, section: str = _PERMISSIONS_SECTION) -> None:
        self.code = code
        self.section = section
        self.detail = detail
        super().__init__(detail)

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "section": self.section,
            "detail": self.detail,
        }


def validate_policy_toml(text: str, *, source: str = "synth-code.toml") -> dict[str, Any]:
    """Validate `synth-code.toml` policy text fail-closed, requiring `[temper.permissions]`."""
    if not isinstance(text, str):
        raise PolicyConfigError(
            POLICY_CONFIG_INVALID_CODE,
            f"Policy configuration in {source} must be UTF-8 TOML text.",
        )
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PolicyConfigError(
            POLICY_CONFIG_INVALID_CODE,
            f"Invalid policy configuration in {source}: TOML parse error ({exc}).",
        ) from exc

    temper = parsed.get("temper")
    if not isinstance(temper, Mapping):
        raise PolicyConfigError(
            POLICY_PERMISSIONS_MISSING_CODE,
            f"Policy configuration in {source} is missing required [temper] and [temper.permissions] sections.",
            section=_PERMISSIONS_SECTION,
        )

    permissions = temper.get("permissions")
    if permissions is None:
        raise PolicyConfigError(
            POLICY_PERMISSIONS_MISSING_CODE,
            f"Policy configuration in {source} is missing the required [temper.permissions] section.",
            section=_PERMISSIONS_SECTION,
        )
    if not isinstance(permissions, Mapping):
        raise PolicyConfigError(
            POLICY_CONFIG_INVALID_CODE,
            f"Policy configuration in {source} has an invalid [temper.permissions] section: expected a TOML table.",
            section=_PERMISSIONS_SECTION,
        )

    for role_name, grants in permissions.items():
        if not isinstance(grants, Mapping):
            raise PolicyConfigError(
                POLICY_CONFIG_INVALID_CODE,
                f"Policy configuration in {source} has an invalid [temper.permissions.{role_name}] entry: expected a table.",
                section=f"{_PERMISSIONS_SECTION}.{role_name}",
            )
        unknown = sorted(set(grants) - _ALLOWED_GRANT_KEYS)
        if unknown:
            raise PolicyConfigError(
                POLICY_CONFIG_INVALID_CODE,
                f"Policy configuration in {source} has unknown keys in [temper.permissions.{role_name}]: {', '.join(unknown)}.",
                section=f"{_PERMISSIONS_SECTION}.{role_name}",
            )
        for grant_key, targets in grants.items():
            if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
                raise PolicyConfigError(
                    POLICY_CONFIG_INVALID_CODE,
                    f"Policy configuration in {source} has invalid [temper.permissions.{role_name}].{grant_key}: expected a list of role names.",
                    section=f"{_PERMISSIONS_SECTION}.{role_name}",
                )

    return parsed


def load_policy_toml(path: Path) -> dict[str, Any]:
    """Read and validate a `synth-code.toml` policy file fail-closed."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PolicyConfigError(
            POLICY_CONFIG_INVALID_CODE,
            f"Could not read policy configuration {path}: {exc}.",
        ) from exc
    return validate_policy_toml(text, source=path.name)


def classify_policy_fault(fault: Mapping[str, Any] | None) -> str | None:
    """Return a specific configuration message when a turn fault stems from missing/invalid policy permissions."""
    if not isinstance(fault, Mapping):
        return None
    code = fault.get("code")
    cause = fault.get("cause")
    cause_text = cause if isinstance(cause, str) else ""
    lowered = cause_text.lower()

    missing_permissions = (
        code == POLICY_PERMISSIONS_MISSING_CODE
        or "missing field `permissions`" in lowered
        or "missing required [temper.permissions]" in lowered
        or "missing required [temper] and [temper.permissions]" in lowered
        or "missing the required [temper.permissions]" in lowered
    )
    if missing_permissions:
        return "Policy configuration error: missing required [temper.permissions] section in synth-code.toml"

    if code in {POLICY_CONFIG_INVALID_CODE, "temper_config_invalid", "temper_config_out_of_bounds"}:
        if "permissions" in lowered:
            return "Policy configuration error: invalid [temper.permissions] section in synth-code.toml"
        return "Policy configuration error: invalid synth-code.toml configuration"

    if "invalid_messaging_policy" in lowered:
        return "Policy configuration error: invalid [temper.permissions] section in synth-code.toml"

    return None
