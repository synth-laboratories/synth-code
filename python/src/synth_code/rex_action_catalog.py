"""Versioned, discoverable typed Rex action catalog, compositions, data-only overrides, and Lua lifecycle.

Implements SUB-453:
- Single versioned typed action catalog (`SCHEMA_VERSION = "synth.rex-action-catalog.v1"`)
  shared across trusted Lua, Rex command palette, keybindings, Rex CLI JSON
  (`export_cli_json()`), and MCP tool schemas (`export_mcp_tools()`).
- Composable actions (`ActionStep`, `ComposedAction`), profiles (`ActionProfile`),
  modes, and keybindings (`KeyBinding`) with strict parameter validation, capability
  gating (`MissingCapabilityError`), local-only enforcement (`RemoteContextRefusedError`),
  observational preview (`preview_action`, `preview_composition`), and explicit conflict
  resolution (`ConflictStrategy`: `refuse`, `override`, `namespace`).
- Strict trust boundary: arbitrary user Lua belongs only in the owner's trusted Rex
  config directory; project override files (`load_project_overrides`) are pure JSON/TOML
  data, default OFF (`ProjectOverridesDisabledError` unless explicitly enabled and
  previewed), scoped to one project, and refuse code evaluation, shell fragments,
  environment expansion, raw credentials, permission/grant mutations, stale schema
  versions, and malformed config input with distinct typed errors.
- Reversible module management (`RexModuleManager`): `install`, `reload`, `disable`,
  `enable_safe_mode`, and `restore`/`uninstall`, preserving unrelated user lines in
  `init.lua` and validating generated Lua via `luac -p` and isolated `rex config check`.
- Independent-process CLI entrypoint (`python -m synth_code.rex_action_catalog --json`).
"""

from __future__ import annotations

import argparse
import copy
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from .limits import LIMITS

__all__ = [
    "ALL_BUILTIN_CAPABILITIES",
    "BUILTIN_ACTION_NAMES",
    "MANAGED_BEGIN_MARKER",
    "MANAGED_END_MARKER",
    "MODULE_FILENAME",
    "SCHEMA_VERSION",
    "ActionCatalog",
    "ActionConflictError",
    "ActionNotFoundError",
    "ActionParamSpec",
    "ActionParamType",
    "ActionPreview",
    "ActionProfile",
    "ActionSpec",
    "ActionStep",
    "ActionValidationError",
    "CodeEvalRefusedError",
    "ComposedAction",
    "CompositionExecutionResult",
    "CompositionPreview",
    "ConflictResolution",
    "ConflictStrategy",
    "CredentialInConfigRefusedError",
    "EnvExpansionRefusedError",
    "KeyBinding",
    "KeyBindingConflictError",
    "LuaValidationError",
    "LuaVerificationResult",
    "MalformedActionConfigError",
    "MissingCapabilityError",
    "ModuleLifecycleResult",
    "PermissionMutationRefusedError",
    "ProjectOverridePreview",
    "ProjectOverrides",
    "ProjectOverridesDisabledError",
    "RemoteContextRefusedError",
    "RexActionCatalogError",
    "RexConfigCheckResult",
    "RexExecutionContext",
    "RexModuleManager",
    "RexModuleStateError",
    "ShellFragmentRefusedError",
    "StaleSchemaVersionError",
    "StepExecutionReceipt",
    "build_parser",
    "default_action_catalog",
    "default_local_context",
    "execute_composition",
    "load_project_overrides",
    "lua_quote",
    "main",
    "preview_action",
    "preview_composition",
    "preview_project_overrides",
]

SCHEMA_VERSION = "synth.rex-action-catalog.v1"
MODULE_FILENAME = "synth_code_actions.lua"
STATE_FILENAME = "synth_code_actions.state.json"
MANAGED_BEGIN_MARKER = "-- synth-code-rex-actions:begin"
MANAGED_END_MARKER = "-- synth-code-rex-actions:end"

_ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){1,3}$")
_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MODE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_KEY_SPEC_RE = re.compile(r"^[a-z0-9+_-]{1,48}$")
_LUA_MODULE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")

_VALID_PARAM_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object"})
_VALID_SIDE_EFFECTS = frozenset({"none", "ui_local", "session_local", "diagnostic", "interaction"})
_DATA_EXTENSIONS = frozenset({".json", ".toml"})
_CODE_EXTENSIONS = frozenset({".lua", ".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".ts", ".rb", ".pl"})

_ALLOWED_OVERRIDE_TOP_KEYS = frozenset(
    {"schema_version", "project_id", "actions", "keybindings", "profiles", "modes"}
)
_ALLOWED_COMPOSED_KEYS = frozenset({"name", "title", "steps", "mode", "project_id", "description"})
_ALLOWED_STEP_KEYS = frozenset({"action", "args"})
_ALLOWED_KEYBINDING_KEYS = frozenset({"key", "action", "args", "mode", "project_id", "description"})
_ALLOWED_PROFILE_KEYS = frozenset(
    {"name", "title", "mode", "project_id", "actions", "keybindings", "description"}
)

# Security boundary refusal sets & patterns (data-only project overrides).
_CODE_EVAL_KEYS = frozenset(
    {
        "lua",
        "lua_code",
        "lua_source",
        "code",
        "script",
        "eval",
        "exec",
        "expr",
        "expression",
        "fn",
        "function",
        "run",
        "handler",
        "callback",
        "hook_code",
        "module_source",
        "dofile",
        "loadstring",
    }
)
_CODE_EVAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bloadstring\s*\("),
    re.compile(r"\bloadfile\s*\("),
    re.compile(r"\bdofile\s*\("),
    re.compile(r"\bload\s*\("),
    re.compile(r"\bfunction\s*\("),
    re.compile(r"\beval\s*\("),
    re.compile(r"\bexec\s*\("),
    re.compile(r"\bos\.execute\s*\("),
    re.compile(r"\bio\.popen\s*\("),
    re.compile(r"\brequire\s*\("),
    re.compile(r"\brex\.exec\s*\("),
    re.compile(r"\brex\.call\s*\("),
    re.compile(r"\b__import__\s*\("),
    re.compile(r"\bsubprocess\."),
)

_PERMISSION_MUTATION_KEYS = frozenset(
    {
        "permission",
        "permissions",
        "grant",
        "grants",
        "trust",
        "trust_rule",
        "trust_rules",
        "resume_trust",
        "approve",
        "approval",
        "approvals",
        "auto_approve",
        "allow_shell",
        "allow_network",
        "allow_exec",
        "capabilities_override",
        "capability_grants",
        "elevate",
        "privilege",
        "privileges",
        "policy",
        "policy_override",
        "sandbox",
        "sandbox_mode",
        "bypass",
        "bypass_approvals",
        "spend_cap",
        "budget",
        "budget_override",
    }
)
_PERMISSION_MUTATION_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bresume\.trust\b", re.IGNORECASE),
    re.compile(
        r"\b(?:auto_approve|approve_request|grant_permission|set_permission|set_budget|disable_sandbox|elevate_privilege|allow_shell|raw_rex_do)\b",
        re.IGNORECASE,
    ),
)

_CREDENTIAL_KEY_TOKENS = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "passwd",
    "private_key",
    "client_secret",
    "access_key",
    "auth_header",
    "authorization",
    "bearer",
    "credential",
    "ssh_key",
    "signing_key",
)
_CREDENTIAL_PREFIXES = (
    "sk-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "AKIA",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "AIza",
)
_CREDENTIAL_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bBasic\s+[A-Za-z0-9+/=]{8,}", re.IGNORECASE),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE),
    re.compile(
        r"(?:^|[^A-Za-z0-9_])(?:"
        + "|".join(re.escape(prefix) for prefix in _CREDENTIAL_PREFIXES)
        + r")[A-Za-z0-9_-]{12,}"
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}"),
)

_SHELL_FRAGMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\$\("),
    re.compile(r"`"),
    re.compile(r"&&|\|\|"),
    re.compile(r"[;|><]"),
    re.compile(r"[\r\n]"),
    re.compile(r"\b(?:ba|z|da|a)?sh\s+-c\b", re.IGNORECASE),
    re.compile(r"\bcmd(?:\.exe)?\s+/c\b", re.IGNORECASE),
    re.compile(r"\bpowershell(?:\.exe)?\b", re.IGNORECASE),
)

_ENV_EXPANSION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*[^}]*\}"),
    re.compile(r"(?<!\$)\$[A-Za-z_][A-Za-z0-9_]*"),
    re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%"),
    re.compile(r"\bos\.getenv\s*\("),
)


class ActionParamType(StrEnum):
    """Supported typed parameter kinds for Rex catalog actions."""

    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    ARRAY = "array"
    OBJECT = "object"


class ConflictStrategy(StrEnum):
    """Explicit conflict resolution policy for composed actions and keybindings."""

    REFUSE = "refuse"
    OVERRIDE = "override"
    NAMESPACE = "namespace"


# ---------------------------------------------------------------- errors


class RexActionCatalogError(ValueError):
    """Base typed error for Rex action catalog, overrides, and module lifecycle."""

    default_code: str = "rex_action_catalog_error"
    default_stage: str = "catalog"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        stage: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code or self.default_code
        self.stage = stage or self.default_stage
        self.detail = detail
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "stage": self.stage,
            "detail": self.detail,
        }
        if self.details:
            payload["details"] = dict(self.details)
        return payload


class ActionNotFoundError(RexActionCatalogError):
    """Raised when an action name does not exist in the catalog."""

    default_code = "action_not_found"
    default_stage = "catalog"


class ActionValidationError(RexActionCatalogError):
    """Raised when action parameters, types, choices, or composition structure fail validation."""

    default_code = "action_validation_failed"
    default_stage = "validation"


class MissingCapabilityError(RexActionCatalogError):
    """Raised when the Rex execution context lacks required server capabilities."""

    default_code = "missing_capability"
    default_stage = "capability"

    def __init__(
        self,
        action: str,
        missing_capabilities: Sequence[str],
        detail: str | None = None,
    ) -> None:
        missing = tuple(sorted(dict.fromkeys(missing_capabilities)))
        message = detail or (
            f"Action {action!r} requires missing Rex capabilities: {', '.join(missing)}"
        )
        super().__init__(
            message,
            details={"action": action, "missing_capabilities": list(missing)},
        )
        self.action = action
        self.missing_capabilities = missing


class RemoteContextRefusedError(RexActionCatalogError):
    """Raised when a local-only action is invoked against a remote Rex context (`ctx.server`)."""

    default_code = "remote_context_refused"
    default_stage = "context"

    def __init__(self, action: str, server: str) -> None:
        super().__init__(
            f"Action {action!r} is local-only and refuses remote Rex context server {server!r}",
            details={"action": action, "server": server},
        )
        self.action = action
        self.server = server


class KeyBindingConflictError(RexActionCatalogError):
    """Raised when a keybinding collides with an existing binding under `refuse` strategy."""

    default_code = "keybinding_conflict"
    default_stage = "keybinding"

    def __init__(
        self,
        *,
        key: str,
        mode: str | None,
        existing_target: str,
        new_target: str,
    ) -> None:
        scoped = f"{mode}/{key}" if mode else key
        super().__init__(
            f"Keybinding conflict for {scoped!r}: already bound to {existing_target!r}, "
            f"cannot bind {new_target!r} without explicit conflict strategy",
            details={
                "key": key,
                "mode": mode,
                "existing_target": existing_target,
                "new_target": new_target,
            },
        )
        self.key = key
        self.mode = mode
        self.existing_target = existing_target
        self.new_target = new_target


class ActionConflictError(RexActionCatalogError):
    """Raised when a composed action or profile name collides under `refuse` strategy."""

    default_code = "action_conflict"
    default_stage = "composition"


class ProjectOverridesDisabledError(RexActionCatalogError):
    """Raised when project overrides are loaded while disabled or unpreviewed."""

    default_code = "project_overrides_disabled"
    default_stage = "project_overrides"


class CodeEvalRefusedError(RexActionCatalogError):
    """Raised when a data-only project override attempts Lua or code evaluation."""

    default_code = "code_eval_refused"
    default_stage = "project_overrides"


class ShellFragmentRefusedError(RexActionCatalogError):
    """Raised when a project override contains shell operators, pipes, or subshells."""

    default_code = "shell_fragment_refused"
    default_stage = "project_overrides"


class EnvExpansionRefusedError(RexActionCatalogError):
    """Raised when a project override attempts environment variable expansion."""

    default_code = "env_expansion_refused"
    default_stage = "project_overrides"


class CredentialInConfigRefusedError(RexActionCatalogError):
    """Raised when a project override contains raw credentials or secret tokens."""

    default_code = "credential_in_config_refused"
    default_stage = "project_overrides"


class PermissionMutationRefusedError(RexActionCatalogError):
    """Raised when a project override attempts to mutate permissions, grants, or trust."""

    default_code = "permission_mutation_refused"
    default_stage = "project_overrides"


class StaleSchemaVersionError(RexActionCatalogError):
    """Raised when a config file declares an unsupported or stale schema version."""

    default_code = "stale_schema_version"
    default_stage = "project_overrides"


class MalformedActionConfigError(RexActionCatalogError):
    """Raised when a project override or action config file is structurally malformed."""

    default_code = "malformed_action_config"
    default_stage = "project_overrides"


class LuaValidationError(RexActionCatalogError):
    """Raised when generated Lua fails `luac -p` or `rex config check` validation."""

    default_code = "lua_validation_failed"
    default_stage = "lifecycle"


class RexModuleStateError(RexActionCatalogError):
    """Raised when the Rex config directory or managed files violate safety invariants."""

    default_code = "rex_module_state_error"
    default_stage = "lifecycle"


# ---------------------------------------------------------------- helpers


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def lua_quote(value: str, *, field_name: str = "value") -> str:
    """Return a safely escaped Lua double-quoted literal, refusing control characters."""
    if not isinstance(value, str):
        raise ActionValidationError(f"{field_name} must be a string")
    if len(value) > LIMITS.provider_tool_preview_line_bytes:
        raise ActionValidationError(f"{field_name} exceeds maximum Lua string length")
    if _has_control_chars(value):
        raise ActionValidationError(f"{field_name} contains forbidden control characters")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _lua_literal(value: Any, *, field_name: str = "value") -> str:
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return lua_quote(value, field_name=field_name)
    if isinstance(value, (list, tuple)):
        items = ", ".join(_lua_literal(item, field_name=field_name) for item in value)
        return "{ " + items + " }" if items else "{}"
    if isinstance(value, Mapping):
        entries = []
        for k in sorted(value):
            key_str = str(k)
            entries.append(f"[{lua_quote(key_str, field_name=field_name)}] = {_lua_literal(value[k], field_name=key_str)}")
        return "{ " + ", ".join(entries) + " }" if entries else "{}"
    raise ActionValidationError(f"Unsupported Lua literal type for {field_name}: {type(value).__name__}")


def _check_param_type(value: Any, param_type: str) -> bool:
    if param_type == "string":
        return isinstance(value, str)
    if param_type == "boolean":
        return isinstance(value, bool)
    if param_type == "integer":
        return type(value) is int
    if param_type == "number":
        return type(value) in (int, float)
    if param_type == "array":
        return isinstance(value, (list, tuple))
    if param_type == "object":
        return isinstance(value, Mapping)
    return False


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_conflict_strategy(strategy: ConflictStrategy | str) -> ConflictStrategy:
    if isinstance(strategy, ConflictStrategy):
        return strategy
    try:
        return ConflictStrategy(str(strategy))
    except ValueError as exc:
        raise ActionValidationError(
            f"Unsupported conflict strategy {strategy!r}; expected one of: refuse, override, namespace"
        ) from exc


# ---------------------------------------------------------------- catalog specs


@dataclass(frozen=True, slots=True)
class ActionParamSpec:
    """Typed parameter specification for a catalog action."""

    name: str
    param_type: str
    required: bool = False
    default: Any = None
    choices: tuple[Any, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _PARAM_NAME_RE.match(self.name):
            raise ActionValidationError(f"Invalid parameter name: {self.name!r}")
        normalized_type = self.param_type.value if isinstance(self.param_type, ActionParamType) else self.param_type
        if normalized_type not in _VALID_PARAM_TYPES:
            raise ActionValidationError(
                f"Unsupported param_type {self.param_type!r} for parameter {self.name!r}"
            )
        object.__setattr__(self, "param_type", normalized_type)
        if not isinstance(self.choices, tuple):
            object.__setattr__(self, "choices", tuple(self.choices))
        for choice in self.choices:
            if not _check_param_type(choice, self.param_type):
                raise ActionValidationError(
                    f"Choice {choice!r} for parameter {self.name!r} does not match type {self.param_type!r}"
                )
        if self.default is not None:
            if not _check_param_type(self.default, self.param_type):
                raise ActionValidationError(
                    f"Default {self.default!r} for parameter {self.name!r} does not match type {self.param_type!r}"
                )
            if self.choices and self.default not in self.choices:
                raise ActionValidationError(
                    f"Default {self.default!r} for parameter {self.name!r} is not in choices {self.choices!r}"
                )

    def validate_value(self, value: Any, *, action_name: str) -> Any:
        if value is None:
            if self.required:
                raise ActionValidationError(
                    f"Action {action_name!r} requires non-null parameter {self.name!r}",
                    details={"action": action_name, "param": self.name},
                )
            return None
        if not _check_param_type(value, self.param_type):
            raise ActionValidationError(
                f"Action {action_name!r} parameter {self.name!r} expects type {self.param_type!r}, "
                f"got {type(value).__name__}",
                details={"action": action_name, "param": self.name, "expected_type": self.param_type},
            )
        if isinstance(value, str) and _has_control_chars(value):
            raise ActionValidationError(
                f"Action {action_name!r} parameter {self.name!r} contains forbidden control characters",
                details={"action": action_name, "param": self.name},
            )
        if self.choices and value not in self.choices:
            raise ActionValidationError(
                f"Action {action_name!r} parameter {self.name!r} value {value!r} not in allowed choices {list(self.choices)!r}",
                details={"action": action_name, "param": self.name, "choices": list(self.choices)},
            )
        return copy.deepcopy(value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "param_type": self.param_type,
            "required": self.required,
            "default": copy.deepcopy(self.default),
            "choices": list(self.choices),
            "description": self.description,
        }

    def to_json_schema(self) -> dict[str, Any]:
        schema: dict[str, Any] = {"type": self.param_type}
        if self.description:
            schema["description"] = self.description
        if self.choices:
            schema["enum"] = list(self.choices)
        if self.default is not None:
            schema["default"] = copy.deepcopy(self.default)
        return schema


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """Versioned typed catalog specification for one Synth Code Rex action."""

    name: str
    title: str
    version: str
    params: tuple[ActionParamSpec, ...] = ()
    result_schema: Mapping[str, Any] = field(default_factory=dict)
    required_capabilities: tuple[str, ...] = ()
    side_effect: str = "ui_local"
    previewable: bool = True
    supports_remote: bool = False
    category: str = "Synth Code"
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _ACTION_NAME_RE.match(self.name):
            raise ActionValidationError(f"Invalid catalog action name: {self.name!r}")
        if not isinstance(self.title, str) or not self.title.strip() or _has_control_chars(self.title):
            raise ActionValidationError(f"Invalid title for action {self.name!r}")
        if not isinstance(self.version, str) or not self.version.strip():
            raise ActionValidationError(f"Invalid version for action {self.name!r}")
        if self.side_effect not in _VALID_SIDE_EFFECTS:
            raise ActionValidationError(f"Invalid side_effect {self.side_effect!r} for action {self.name!r}")
        if not isinstance(self.params, tuple):
            object.__setattr__(self, "params", tuple(self.params))
        seen: set[str] = set()
        for param in self.params:
            if param.name in seen:
                raise ActionValidationError(f"Duplicate parameter {param.name!r} in action {self.name!r}")
            seen.add(param.name)
        if not isinstance(self.required_capabilities, tuple):
            object.__setattr__(self, "required_capabilities", tuple(self.required_capabilities))

    @property
    def lua_name(self) -> str:
        """Non-dotted Rex Lua action identifier (`rex.action` rejects dotted names)."""
        return self.name.replace(".", "_")

    @property
    def param_map(self) -> dict[str, ActionParamSpec]:
        return {param.name: param for param in self.params}

    def validate_args(self, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        raw = dict(args or {})
        by_name = self.param_map
        unknown = sorted(set(raw) - set(by_name))
        if unknown:
            raise ActionValidationError(
                f"Action {self.name!r} received unknown parameter(s): {', '.join(unknown)}",
                details={"action": self.name, "unknown_params": unknown},
            )
        resolved: dict[str, Any] = {}
        for param in self.params:
            if param.name in raw:
                resolved[param.name] = param.validate_value(raw[param.name], action_name=self.name)
            elif param.required:
                raise ActionValidationError(
                    f"Action {self.name!r} missing required parameter {param.name!r}",
                    details={"action": self.name, "missing_param": param.name},
                )
            elif param.default is not None:
                resolved[param.name] = copy.deepcopy(param.default)
            else:
                resolved[param.name] = None
        return resolved

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "lua_name": self.lua_name,
            "title": self.title,
            "version": self.version,
            "category": self.category,
            "description": self.description,
            "params": [param.to_dict() for param in self.params],
            "result_schema": copy.deepcopy(dict(self.result_schema)),
            "required_capabilities": list(self.required_capabilities),
            "side_effect": self.side_effect,
            "previewable": self.previewable,
            "supports_remote": self.supports_remote,
        }

    def to_mcp_tool(self) -> dict[str, Any]:
        properties = {param.name: param.to_json_schema() for param in self.params}
        required = [param.name for param in self.params if param.required]
        input_schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if required:
            input_schema["required"] = required
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description or self.title,
            "inputSchema": input_schema,
            "outputSchema": copy.deepcopy(dict(self.result_schema)),
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.side_effect == "none",
                "destructiveHint": False,
                "idempotentHint": self.side_effect in {"none", "diagnostic"},
                "openWorldHint": False,
            },
            "x-synth-code": {
                "schema_version": SCHEMA_VERSION,
                "lua_name": self.lua_name,
                "version": self.version,
                "required_capabilities": list(self.required_capabilities),
                "side_effect": self.side_effect,
                "previewable": self.previewable,
                "supports_remote": self.supports_remote,
            },
        }


# ---------------------------------------------------------------- built-in catalog


def _builtin_action_specs() -> tuple[ActionSpec, ...]:
    return (
        ActionSpec(
            name="synth_code.open_panel",
            title="Synth Code: Open Panel",
            version="1.0.0",
            description="Open a Synth Code UI panel in a local Rex split.",
            params=(
                ActionParamSpec(
                    name="panel",
                    param_type="string",
                    required=True,
                    choices=("context", "jobs", "diff", "trace", "evidence", "terminal", "approvals"),
                    description="Target Synth Code panel identifier.",
                ),
                ActionParamSpec(
                    name="direction",
                    param_type="string",
                    required=False,
                    default="right",
                    choices=("right", "left", "above", "below"),
                    description="Split direction relative to the active block.",
                ),
                ActionParamSpec(
                    name="focus",
                    param_type="boolean",
                    required=False,
                    default=True,
                    description="Whether to move Rex focus to the opened panel.",
                ),
                ActionParamSpec(
                    name="ratio",
                    param_type="integer",
                    required=False,
                    default=50,
                    description="Split ratio percentage for the opened panel.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "opened": {"type": "boolean"},
                    "panel": {"type": "string"},
                    "direction": {"type": "string"},
                    "block_id": {"type": "string"},
                },
                "required": ["opened", "panel"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.session.new_split", "rex.block.focus"),
            side_effect="ui_local",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.float_comparison",
            title="Synth Code: Float Comparison",
            version="1.0.0",
            description="Float a side-by-side or stacked comparison overlay for two local references.",
            params=(
                ActionParamSpec(
                    name="left_ref",
                    param_type="string",
                    required=True,
                    description="Baseline reference identifier for comparison.",
                ),
                ActionParamSpec(
                    name="right_ref",
                    param_type="string",
                    required=True,
                    description="Candidate reference identifier for comparison.",
                ),
                ActionParamSpec(
                    name="layout",
                    param_type="string",
                    required=False,
                    default="side_by_side",
                    choices=("side_by_side", "stacked", "unified"),
                    description="Comparison layer layout mode.",
                ),
                ActionParamSpec(
                    name="focus",
                    param_type="boolean",
                    required=False,
                    default=True,
                    description="Whether to focus the floated comparison layer.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "floated": {"type": "boolean"},
                    "left_ref": {"type": "string"},
                    "right_ref": {"type": "string"},
                    "layout": {"type": "string"},
                    "layer_id": {"type": "string"},
                },
                "required": ["floated", "layout"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.layers.float", "rex.session.new_split"),
            side_effect="ui_local",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.detach_panel",
            title="Synth Code: Detach Panel",
            version="1.0.0",
            description="Detach an open Synth Code panel into a separate local Rex window.",
            params=(
                ActionParamSpec(
                    name="panel",
                    param_type="string",
                    required=True,
                    choices=("context", "jobs", "diff", "trace", "evidence", "terminal", "approvals"),
                    description="Open panel identifier to detach.",
                ),
                ActionParamSpec(
                    name="keep_open",
                    param_type="boolean",
                    required=False,
                    default=True,
                    description="Keep the detached window open when its process exits.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "detached": {"type": "boolean"},
                    "panel": {"type": "string"},
                    "window_id": {"type": "string"},
                },
                "required": ["detached", "panel"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.layers.detach",),
            side_effect="ui_local",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.reattach_panel",
            title="Synth Code: Reattach Panel",
            version="1.0.0",
            description="Reattach a detached Synth Code panel back into the active local session.",
            params=(
                ActionParamSpec(
                    name="panel",
                    param_type="string",
                    required=True,
                    choices=("context", "jobs", "diff", "trace", "evidence", "terminal", "approvals"),
                    description="Detached panel identifier to reattach.",
                ),
                ActionParamSpec(
                    name="direction",
                    param_type="string",
                    required=False,
                    default="right",
                    choices=("right", "left", "above", "below"),
                    description="Target split direction for the reattached panel.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "reattached": {"type": "boolean"},
                    "panel": {"type": "string"},
                    "block_id": {"type": "string"},
                },
                "required": ["reattached", "panel"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.layers.reattach", "rex.session.new_split"),
            side_effect="ui_local",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.return_focus",
            title="Synth Code: Return Focus",
            version="1.0.0",
            description="Return Rex focus to the previously focused block in focus history.",
            params=(
                ActionParamSpec(
                    name="window_id",
                    param_type="string",
                    required=False,
                    default=None,
                    description="Optional Rex window identifier filter.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "reversed": {"type": "boolean"},
                    "block_id": {"type": "string"},
                },
                "required": ["reversed"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.focus_history.reverse",),
            side_effect="ui_local",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.doctor",
            title="Synth Code: Rex Doctor",
            version="1.0.0",
            description="Run read-only preflight diagnostics for the local Rex integration.",
            params=(
                ActionParamSpec(
                    name="verbose",
                    param_type="boolean",
                    required=False,
                    default=False,
                    description="Include extended check metadata in output.",
                ),
                ActionParamSpec(
                    name="format",
                    param_type="string",
                    required=False,
                    default="json",
                    choices=("json", "text"),
                    description="Diagnostic output format.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean"},
                    "status": {"type": "string"},
                    "checks": {"type": "array"},
                },
                "required": ["ok", "status"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.config.check",),
            side_effect="none",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.privacy_status",
            title="Synth Code: Privacy Status",
            version="1.0.0",
            description="Inspect local OS privacy permissions relevant to Rex automation.",
            params=(
                ActionParamSpec(
                    name="format",
                    param_type="string",
                    required=False,
                    default="json",
                    choices=("json", "text"),
                    description="Privacy status output format.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "supported": {"type": "boolean"},
                    "services": {"type": "object"},
                },
                "required": ["supported"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.privacy.inspect",),
            side_effect="none",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.resume_session",
            title="Synth Code: Resume Session",
            version="1.0.0",
            description="Resume an existing local Synth Code run in a Rex session.",
            params=(
                ActionParamSpec(
                    name="run_id",
                    param_type="string",
                    required=True,
                    description="Local Synth Code run identifier to resume.",
                ),
                ActionParamSpec(
                    name="focus",
                    param_type="boolean",
                    required=False,
                    default=True,
                    description="Focus the resumed session block after attaching.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "resumed": {"type": "boolean"},
                    "run_id": {"type": "string"},
                    "session_id": {"type": "string"},
                },
                "required": ["resumed", "run_id"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.session.attach",),
            side_effect="session_local",
            previewable=True,
            supports_remote=False,
        ),
        ActionSpec(
            name="synth_code.answer_question",
            title="Synth Code: Answer Question",
            version="1.0.0",
            description="Submit an operator response to an active Synth Code question prompt.",
            params=(
                ActionParamSpec(
                    name="question_id",
                    param_type="string",
                    required=True,
                    description="Pending question identifier.",
                ),
                ActionParamSpec(
                    name="answer",
                    param_type="string",
                    required=True,
                    description="Operator-supplied answer text.",
                ),
                ActionParamSpec(
                    name="confirm",
                    param_type="boolean",
                    required=False,
                    default=False,
                    description="Whether the operator explicitly confirmed the response.",
                ),
            ),
            result_schema={
                "type": "object",
                "properties": {
                    "answered": {"type": "boolean"},
                    "question_id": {"type": "string"},
                },
                "required": ["answered", "question_id"],
                "additionalProperties": False,
            },
            required_capabilities=("rex.ui.input", "rex.bridge.dispatch"),
            side_effect="session_local",
            previewable=True,
            supports_remote=False,
        ),
    )


_BUILTIN_SPECS: tuple[ActionSpec, ...] = _builtin_action_specs()
BUILTIN_ACTION_NAMES: tuple[str, ...] = tuple(spec.name for spec in _BUILTIN_SPECS)
ALL_BUILTIN_CAPABILITIES: frozenset[str] = frozenset(
    cap for spec in _BUILTIN_SPECS for cap in spec.required_capabilities
)


# ---------------------------------------------------------------- context & compositions


@dataclass(frozen=True, slots=True)
class RexExecutionContext:
    """Execution context for validating, previewing, or running Rex actions."""

    session_id: str | None = None
    block_id: str | None = None
    server: str | None = None
    origin: str = "palette"
    mode: str | None = None
    project_id: str | None = None
    capabilities: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.capabilities, frozenset):
            object.__setattr__(self, "capabilities", frozenset(self.capabilities))


def default_local_context(
    *,
    session_id: str = "session:00000000-0000-0000-0000-000000000001",
    block_id: str = "block:00000000-0000-0000-0000-000000000002",
    capabilities: Sequence[str] | frozenset[str] | None = None,
    origin: str = "palette",
    mode: str | None = None,
    project_id: str | None = None,
) -> RexExecutionContext:
    """Create a local Rex execution context with built-in capabilities unless restricted."""
    caps = ALL_BUILTIN_CAPABILITIES if capabilities is None else frozenset(capabilities)
    return RexExecutionContext(
        session_id=session_id,
        block_id=block_id,
        server=None,
        origin=origin,
        mode=mode,
        project_id=project_id,
        capabilities=caps,
    )


@dataclass(frozen=True, slots=True)
class ActionStep:
    """Single typed action invocation inside a `ComposedAction`."""

    action: str
    args: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.action, str) or not _ACTION_NAME_RE.match(self.action):
            raise ActionValidationError(f"Invalid step action name: {self.action!r}")
        if not isinstance(self.args, Mapping):
            raise ActionValidationError(f"Step args for {self.action!r} must be a mapping")
        object.__setattr__(self, "args", copy.deepcopy(dict(self.args)))

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "args": copy.deepcopy(dict(self.args))}


@dataclass(frozen=True, slots=True)
class ComposedAction:
    """Ordered composition of typed catalog actions scoped to an optional mode and project."""

    name: str
    title: str
    steps: tuple[ActionStep, ...]
    mode: str | None = None
    project_id: str | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _ACTION_NAME_RE.match(self.name):
            raise ActionValidationError(f"Invalid composed action name: {self.name!r}")
        if not isinstance(self.title, str) or not self.title.strip() or _has_control_chars(self.title):
            raise ActionValidationError(f"Invalid title for composed action {self.name!r}")
        if not isinstance(self.steps, tuple):
            object.__setattr__(self, "steps", tuple(self.steps))
        if not self.steps:
            raise ActionValidationError(f"Composed action {self.name!r} must declare at least one step")
        if len(self.steps) > LIMITS.rex_pick_choices_max:
            raise ActionValidationError(f"Composed action {self.name!r} exceeds maximum step count")
        if self.mode is not None and (not isinstance(self.mode, str) or not _MODE_NAME_RE.match(self.mode)):
            raise ActionValidationError(f"Invalid mode {self.mode!r} for composed action {self.name!r}")
        if self.project_id is not None and (
            not isinstance(self.project_id, str) or not _SLUG_RE.match(self.project_id)
        ):
            raise ActionValidationError(f"Invalid project_id {self.project_id!r} for composed action {self.name!r}")

    @property
    def lua_name(self) -> str:
        return self.name.replace(".", "_")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "lua_name": self.lua_name,
            "title": self.title,
            "steps": [step.to_dict() for step in self.steps],
            "mode": self.mode,
            "project_id": self.project_id,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class KeyBinding:
    """Typed keybinding mapping a Rex key chord (optionally mode-scoped) to an action."""

    key: str
    action: str
    args: Mapping[str, Any] = field(default_factory=dict)
    mode: str | None = None
    project_id: str | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not _KEY_SPEC_RE.match(self.key):
            raise ActionValidationError(f"Invalid key specification: {self.key!r}")
        if not isinstance(self.action, str) or not _ACTION_NAME_RE.match(self.action):
            raise ActionValidationError(f"Invalid target action for keybinding {self.key!r}: {self.action!r}")
        if not isinstance(self.args, Mapping):
            raise ActionValidationError(f"Keybinding args for {self.key!r} must be a mapping")
        object.__setattr__(self, "args", copy.deepcopy(dict(self.args)))
        if self.mode is not None and (not isinstance(self.mode, str) or not _MODE_NAME_RE.match(self.mode)):
            raise ActionValidationError(f"Invalid mode {self.mode!r} for keybinding {self.key!r}")
        if self.project_id is not None and (
            not isinstance(self.project_id, str) or not _SLUG_RE.match(self.project_id)
        ):
            raise ActionValidationError(f"Invalid project_id {self.project_id!r} for keybinding {self.key!r}")

    @property
    def rex_key(self) -> str:
        return f"{self.mode}/{self.key}" if self.mode else self.key

    @property
    def target_lua_name(self) -> str:
        return self.action.replace(".", "_")

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "rex_key": self.rex_key,
            "action": self.action,
            "target_lua_name": self.target_lua_name,
            "args": copy.deepcopy(dict(self.args)),
            "mode": self.mode,
            "project_id": self.project_id,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class ActionProfile:
    """Named bundle of composed actions and keybindings scoped to an optional mode/project."""

    name: str
    title: str
    mode: str | None = None
    project_id: str | None = None
    actions: tuple[ComposedAction, ...] = ()
    keybindings: tuple[KeyBinding, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _SLUG_RE.match(self.name):
            raise ActionValidationError(f"Invalid profile name: {self.name!r}")
        if not isinstance(self.title, str) or not self.title.strip() or _has_control_chars(self.title):
            raise ActionValidationError(f"Invalid profile title for {self.name!r}")
        if self.mode is not None and (not isinstance(self.mode, str) or not _MODE_NAME_RE.match(self.mode)):
            raise ActionValidationError(f"Invalid mode {self.mode!r} for profile {self.name!r}")
        if self.project_id is not None and (
            not isinstance(self.project_id, str) or not _SLUG_RE.match(self.project_id)
        ):
            raise ActionValidationError(f"Invalid project_id {self.project_id!r} for profile {self.name!r}")
        if not isinstance(self.actions, tuple):
            object.__setattr__(self, "actions", tuple(self.actions))
        if not isinstance(self.keybindings, tuple):
            object.__setattr__(self, "keybindings", tuple(self.keybindings))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "mode": self.mode,
            "project_id": self.project_id,
            "actions": [action.to_dict() for action in self.actions],
            "keybindings": [binding.to_dict() for binding in self.keybindings],
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class ConflictResolution:
    """Record describing how a name or keybinding registration was resolved."""

    kind: str  # "action" | "keybinding"
    strategy: ConflictStrategy
    conflict_detected: bool
    original_key: str
    resolved_key: str
    replaced_target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "strategy": self.strategy.value,
            "conflict_detected": self.conflict_detected,
            "original_key": self.original_key,
            "resolved_key": self.resolved_key,
            "replaced_target": self.replaced_target,
        }


@dataclass(frozen=True, slots=True)
class ActionPreview:
    """Strictly observational preview of one catalog action (zero side effects)."""

    schema_version: str
    action: str
    title: str
    resolved_args: Mapping[str, Any]
    required_capabilities: tuple[str, ...]
    side_effect: str
    previewable: bool
    supports_remote: bool
    executed: bool = False
    side_effects_applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "action": self.action,
            "title": self.title,
            "resolved_args": copy.deepcopy(dict(self.resolved_args)),
            "required_capabilities": list(self.required_capabilities),
            "side_effect": self.side_effect,
            "previewable": self.previewable,
            "supports_remote": self.supports_remote,
            "executed": self.executed,
            "side_effects_applied": self.side_effects_applied,
        }


@dataclass(frozen=True, slots=True)
class CompositionPreview:
    """Strictly observational preview of a multi-step `ComposedAction` (zero side effects)."""

    schema_version: str
    name: str
    title: str
    mode: str | None
    project_id: str | None
    steps: tuple[ActionPreview, ...]
    required_capabilities: tuple[str, ...]
    side_effects: tuple[str, ...]
    executed: bool = False
    side_effects_applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "title": self.title,
            "mode": self.mode,
            "project_id": self.project_id,
            "steps": [step.to_dict() for step in self.steps],
            "required_capabilities": list(self.required_capabilities),
            "side_effects": list(self.side_effects),
            "executed": self.executed,
            "side_effects_applied": self.side_effects_applied,
        }


@dataclass(frozen=True, slots=True)
class StepExecutionReceipt:
    """Execution result for a single step within an executed composition."""

    step_index: int
    action: str
    resolved_args: Mapping[str, Any]
    result: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "action": self.action,
            "resolved_args": copy.deepcopy(dict(self.resolved_args)),
            "result": copy.deepcopy(dict(self.result)),
        }


@dataclass(frozen=True, slots=True)
class CompositionExecutionResult:
    """Execution receipt for a validated `ComposedAction`."""

    schema_version: str
    name: str
    title: str
    mode: str | None
    project_id: str | None
    steps: tuple[StepExecutionReceipt, ...]
    conflict_resolutions: tuple[ConflictResolution, ...] = ()
    ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "title": self.title,
            "mode": self.mode,
            "project_id": self.project_id,
            "ok": self.ok,
            "steps": [step.to_dict() for step in self.steps],
            "conflict_resolutions": [res.to_dict() for res in self.conflict_resolutions],
        }


# ---------------------------------------------------------------- default local dispatcher


def _default_local_dispatch(
    spec: ActionSpec,
    resolved_args: Mapping[str, Any],
    context: RexExecutionContext,
) -> dict[str, Any]:
    """Deterministic schema-conforming local execution stub when no live Rex bridge is supplied."""
    name = spec.name
    if name == "synth_code.open_panel":
        return {
            "opened": True,
            "panel": resolved_args["panel"],
            "direction": resolved_args["direction"],
            "block_id": context.block_id or "block:local",
        }
    if name == "synth_code.float_comparison":
        return {
            "floated": True,
            "left_ref": resolved_args["left_ref"],
            "right_ref": resolved_args["right_ref"],
            "layout": resolved_args["layout"],
            "layer_id": "layer:comparison",
        }
    if name == "synth_code.detach_panel":
        return {
            "detached": True,
            "panel": resolved_args["panel"],
            "window_id": "window:detached",
        }
    if name == "synth_code.reattach_panel":
        return {
            "reattached": True,
            "panel": resolved_args["panel"],
            "block_id": context.block_id or "block:reattached",
        }
    if name == "synth_code.return_focus":
        return {
            "reversed": True,
            "block_id": context.block_id or "block:previous",
        }
    if name == "synth_code.doctor":
        return {
            "ok": True,
            "status": "ok",
            "checks": [],
        }
    if name == "synth_code.privacy_status":
        return {
            "supported": True,
            "services": {},
        }
    if name == "synth_code.resume_session":
        return {
            "resumed": True,
            "run_id": resolved_args["run_id"],
            "session_id": context.session_id or "session:local",
        }
    if name == "synth_code.answer_question":
        return {
            "answered": True,
            "question_id": resolved_args["question_id"],
        }
    return {"ok": True, "action": name}


# ---------------------------------------------------------------- ActionCatalog


class ActionCatalog:
    """Versioned typed Rex action catalog with compositions, profiles, keybindings, and exports."""

    def __init__(self, actions: Sequence[ActionSpec] | None = None) -> None:
        self.schema_version = SCHEMA_VERSION
        specs = _BUILTIN_SPECS if actions is None else tuple(actions)
        self._actions: dict[str, ActionSpec] = {}
        for spec in specs:
            if spec.name in self._actions:
                raise ActionValidationError(f"Duplicate built-in action spec: {spec.name!r}")
            self._actions[spec.name] = spec
        self._composed: dict[str, ComposedAction] = {}
        self._profiles: dict[str, ActionProfile] = {}
        self._keybindings: dict[tuple[str | None, str], KeyBinding] = {}

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return tuple(self._actions[name] for name in sorted(self._actions))

    def describe_action(self, name: str) -> ActionSpec:
        spec = self._actions.get(name)
        if spec is None:
            raise ActionNotFoundError(f"Unknown Rex catalog action: {name!r}", details={"action": name})
        return spec

    def list_composed(
        self,
        *,
        mode: str | None = None,
        project_id: str | None = None,
    ) -> tuple[ComposedAction, ...]:
        results = []
        for name in sorted(self._composed):
            composed = self._composed[name]
            if mode is not None and composed.mode not in (None, mode):
                continue
            if project_id is not None and composed.project_id not in (None, project_id):
                continue
            results.append(composed)
        return tuple(results)

    def get_composed(self, name: str) -> ComposedAction:
        composed = self._composed.get(name)
        if composed is None:
            raise ActionNotFoundError(
                f"Unknown composed Rex action: {name!r}", details={"action": name}
            )
        return composed

    def list_keybindings(
        self,
        *,
        mode: str | None = None,
        project_id: str | None = None,
    ) -> tuple[KeyBinding, ...]:
        items = []
        for _, binding in sorted(
            self._keybindings.items(), key=lambda pair: (pair[0][0] or "", pair[0][1])
        ):
            if mode is not None and binding.mode not in (None, mode):
                continue
            if project_id is not None and binding.project_id not in (None, project_id):
                continue
            items.append(binding)
        return tuple(items)

    def list_profiles(self) -> tuple[ActionProfile, ...]:
        return tuple(self._profiles[name] for name in sorted(self._profiles))

    def _validate_context(self, spec: ActionSpec, context: RexExecutionContext | None) -> None:
        if context is None:
            return
        if context.server and not spec.supports_remote:
            raise RemoteContextRefusedError(spec.name, context.server)
        missing = [cap for cap in spec.required_capabilities if cap not in context.capabilities]
        if missing:
            raise MissingCapabilityError(spec.name, missing)

    def validate_action(
        self,
        action_name: str,
        args: Mapping[str, Any] | None = None,
        *,
        context: RexExecutionContext | None = None,
    ) -> tuple[ActionSpec, dict[str, Any]]:
        spec = self.describe_action(action_name)
        self._validate_context(spec, context)
        resolved = spec.validate_args(args)
        return spec, resolved

    def validate_composition(
        self,
        composed: ComposedAction | str,
        *,
        context: RexExecutionContext | None = None,
    ) -> list[tuple[ActionSpec, dict[str, Any]]]:
        target = self.get_composed(composed) if isinstance(composed, str) else composed
        validated: list[tuple[ActionSpec, dict[str, Any]]] = []
        for step in target.steps:
            spec, resolved = self.validate_action(step.action, step.args, context=context)
            validated.append((spec, resolved))
        return validated

    def register_composed(
        self,
        composed: ComposedAction,
        *,
        conflict_strategy: ConflictStrategy | str = ConflictStrategy.REFUSE,
        namespace: str | None = None,
    ) -> tuple[ComposedAction, ConflictResolution]:
        strategy = _normalize_conflict_strategy(conflict_strategy)
        # Validate every step against catalog types/choices before mutating registry.
        self.validate_composition(composed)

        original_name = composed.name
        if original_name in self._actions:
            if strategy is ConflictStrategy.NAMESPACE:
                ns = self._resolve_namespace(namespace, composed.project_id, composed.mode)
                renamed_name = self._namespace_action_name(ns, original_name)
                if renamed_name in self._actions or renamed_name in self._composed:
                    raise ActionConflictError(
                        f"Namespaced action {renamed_name!r} already exists",
                        details={"name": renamed_name},
                    )
                stored = ComposedAction(
                    name=renamed_name,
                    title=composed.title,
                    steps=composed.steps,
                    mode=composed.mode,
                    project_id=composed.project_id,
                    description=composed.description,
                )
                self._composed[stored.name] = stored
                return stored, ConflictResolution(
                    kind="action",
                    strategy=strategy,
                    conflict_detected=True,
                    original_key=original_name,
                    resolved_key=stored.name,
                    replaced_target=None,
                )
            raise ActionConflictError(
                f"Composed action {original_name!r} conflicts with built-in catalog action",
                details={"name": original_name},
            )

        existing = self._composed.get(original_name)
        if existing is None:
            self._composed[original_name] = composed
            return composed, ConflictResolution(
                kind="action",
                strategy=strategy,
                conflict_detected=False,
                original_key=original_name,
                resolved_key=original_name,
            )

        if strategy is ConflictStrategy.REFUSE:
            raise ActionConflictError(
                f"Composed action {original_name!r} already exists; use explicit conflict strategy",
                details={"name": original_name},
            )
        if strategy is ConflictStrategy.OVERRIDE:
            self._composed[original_name] = composed
            return composed, ConflictResolution(
                kind="action",
                strategy=strategy,
                conflict_detected=True,
                original_key=original_name,
                resolved_key=original_name,
                replaced_target=existing.title,
            )
        # ConflictStrategy.NAMESPACE
        ns = self._resolve_namespace(namespace, composed.project_id, composed.mode)
        renamed_name = self._namespace_action_name(ns, original_name)
        if renamed_name in self._actions or renamed_name in self._composed:
            raise ActionConflictError(
                f"Namespaced composed action {renamed_name!r} already exists",
                details={"name": renamed_name},
            )
        stored = ComposedAction(
            name=renamed_name,
            title=composed.title,
            steps=composed.steps,
            mode=composed.mode,
            project_id=composed.project_id,
            description=composed.description,
        )
        self._composed[stored.name] = stored
        return stored, ConflictResolution(
            kind="action",
            strategy=strategy,
            conflict_detected=True,
            original_key=original_name,
            resolved_key=stored.name,
        )

    def bind_key(
        self,
        binding: KeyBinding,
        *,
        conflict_strategy: ConflictStrategy | str = ConflictStrategy.REFUSE,
        namespace: str | None = None,
    ) -> tuple[KeyBinding, ConflictResolution]:
        strategy = _normalize_conflict_strategy(conflict_strategy)
        # Validate target action exists (built-in or registered composed) and args are valid.
        if binding.action in self._actions:
            self.validate_action(binding.action, binding.args)
        elif binding.action in self._composed:
            if binding.args:
                raise ActionValidationError(
                    f"Keybinding to composed action {binding.action!r} does not accept extra args"
                )
        else:
            raise ActionNotFoundError(
                f"Keybinding {binding.rex_key!r} references unknown action {binding.action!r}",
                details={"key": binding.rex_key, "action": binding.action},
            )

        slot = (binding.mode, binding.key)
        existing = self._keybindings.get(slot)
        if existing is None:
            self._keybindings[slot] = binding
            return binding, ConflictResolution(
                kind="keybinding",
                strategy=strategy,
                conflict_detected=False,
                original_key=binding.rex_key,
                resolved_key=binding.rex_key,
            )

        if strategy is ConflictStrategy.REFUSE:
            raise KeyBindingConflictError(
                key=binding.key,
                mode=binding.mode,
                existing_target=existing.action,
                new_target=binding.action,
            )
        if strategy is ConflictStrategy.OVERRIDE:
            self._keybindings[slot] = binding
            return binding, ConflictResolution(
                kind="keybinding",
                strategy=strategy,
                conflict_detected=True,
                original_key=binding.rex_key,
                resolved_key=binding.rex_key,
                replaced_target=existing.action,
            )
        # ConflictStrategy.NAMESPACE -> place in namespaced mode so both bindings remain reachable.
        ns = self._resolve_namespace(namespace, binding.project_id, binding.mode)
        ns_mode = f"{ns}_{binding.mode}" if binding.mode else ns
        ns_mode = re.sub(r"[^a-z0-9_-]", "_", ns_mode.lower())
        new_slot = (ns_mode, binding.key)
        if new_slot in self._keybindings:
            raise KeyBindingConflictError(
                key=binding.key,
                mode=ns_mode,
                existing_target=self._keybindings[new_slot].action,
                new_target=binding.action,
            )
        namespaced = KeyBinding(
            key=binding.key,
            action=binding.action,
            args=binding.args,
            mode=ns_mode,
            project_id=binding.project_id,
            description=binding.description,
        )
        self._keybindings[new_slot] = namespaced
        return namespaced, ConflictResolution(
            kind="keybinding",
            strategy=strategy,
            conflict_detected=True,
            original_key=binding.rex_key,
            resolved_key=namespaced.rex_key,
        )

    def register_profile(
        self,
        profile: ActionProfile,
        *,
        conflict_strategy: ConflictStrategy | str = ConflictStrategy.REFUSE,
        namespace: str | None = None,
    ) -> list[ConflictResolution]:
        strategy = _normalize_conflict_strategy(conflict_strategy)
        ns = namespace or profile.name
        # Atomic staging: snapshot current state before applying profile so any refusal leaves catalog clean.
        saved_composed = dict(self._composed)
        saved_bindings = dict(self._keybindings)
        saved_profiles = dict(self._profiles)
        resolutions: list[ConflictResolution] = []
        action_name_map: dict[str, str] = {}
        try:
            for composed in profile.actions:
                stored, res = self.register_composed(
                    composed, conflict_strategy=strategy, namespace=ns
                )
                action_name_map[composed.name] = stored.name
                resolutions.append(res)
            for binding in profile.keybindings:
                remapped_action = action_name_map.get(binding.action, binding.action)
                effective_binding = (
                    binding
                    if remapped_action == binding.action
                    else KeyBinding(
                        key=binding.key,
                        action=remapped_action,
                        args=binding.args,
                        mode=binding.mode,
                        project_id=binding.project_id,
                        description=binding.description,
                    )
                )
                _, res = self.bind_key(
                    effective_binding, conflict_strategy=strategy, namespace=ns
                )
                resolutions.append(res)
            self._profiles[profile.name] = profile
        except Exception:
            self._composed = saved_composed
            self._keybindings = saved_bindings
            self._profiles = saved_profiles
            raise
        return resolutions

    def apply_project_overrides(
        self,
        overrides: ProjectOverrides,
        *,
        conflict_strategy: ConflictStrategy | str = ConflictStrategy.REFUSE,
    ) -> list[ConflictResolution]:
        """Apply validated, explicitly enabled & previewed `ProjectOverrides` atomically."""
        if not overrides.enabled or not overrides.previewed:
            raise ProjectOverridesDisabledError(
                "Project overrides must be explicitly enabled and previewed before applying"
            )
        strategy = _normalize_conflict_strategy(conflict_strategy)
        ns = overrides.project_id
        saved_composed = dict(self._composed)
        saved_bindings = dict(self._keybindings)
        saved_profiles = dict(self._profiles)
        resolutions: list[ConflictResolution] = []
        action_name_map: dict[str, str] = {}
        try:
            for composed in overrides.actions:
                stored, res = self.register_composed(
                    composed, conflict_strategy=strategy, namespace=ns
                )
                action_name_map[composed.name] = stored.name
                resolutions.append(res)
            for binding in overrides.keybindings:
                remapped_action = action_name_map.get(binding.action, binding.action)
                effective_binding = (
                    binding
                    if remapped_action == binding.action
                    else KeyBinding(
                        key=binding.key,
                        action=remapped_action,
                        args=binding.args,
                        mode=binding.mode,
                        project_id=binding.project_id,
                        description=binding.description,
                    )
                )
                _, res = self.bind_key(
                    effective_binding, conflict_strategy=strategy, namespace=ns
                )
                resolutions.append(res)
            for profile in overrides.profiles:
                resolutions.extend(
                    self.register_profile(profile, conflict_strategy=strategy, namespace=ns)
                )
        except Exception:
            self._composed = saved_composed
            self._keybindings = saved_bindings
            self._profiles = saved_profiles
            raise
        return resolutions

    def preview_action(
        self,
        action_name: str,
        args: Mapping[str, Any] | None = None,
        *,
        context: RexExecutionContext | None = None,
    ) -> ActionPreview:
        """Strictly observational preview of a single action (zero side effects)."""
        spec, resolved = self.validate_action(action_name, args, context=context)
        return ActionPreview(
            schema_version=self.schema_version,
            action=spec.name,
            title=spec.title,
            resolved_args=resolved,
            required_capabilities=spec.required_capabilities,
            side_effect=spec.side_effect,
            previewable=spec.previewable,
            supports_remote=spec.supports_remote,
            executed=False,
            side_effects_applied=False,
        )

    def preview_composition(
        self,
        composed: ComposedAction | str,
        *,
        context: RexExecutionContext | None = None,
    ) -> CompositionPreview:
        """Strictly observational preview of a composed action (zero side effects)."""
        target = self.get_composed(composed) if isinstance(composed, str) else composed
        validated = self.validate_composition(target, context=context)
        step_previews = tuple(
            ActionPreview(
                schema_version=self.schema_version,
                action=spec.name,
                title=spec.title,
                resolved_args=resolved,
                required_capabilities=spec.required_capabilities,
                side_effect=spec.side_effect,
                previewable=spec.previewable,
                supports_remote=spec.supports_remote,
                executed=False,
                side_effects_applied=False,
            )
            for spec, resolved in validated
        )
        all_caps = tuple(
            sorted({cap for spec, _ in validated for cap in spec.required_capabilities})
        )
        all_effects = tuple(dict.fromkeys(spec.side_effect for spec, _ in validated))
        return CompositionPreview(
            schema_version=self.schema_version,
            name=target.name,
            title=target.title,
            mode=target.mode,
            project_id=target.project_id,
            steps=step_previews,
            required_capabilities=all_caps,
            side_effects=all_effects,
            executed=False,
            side_effects_applied=False,
        )

    def execute_composition(
        self,
        composed: ComposedAction | str,
        *,
        context: RexExecutionContext | None = None,
        dispatcher: Callable[[ActionSpec, dict[str, Any], RexExecutionContext], Mapping[str, Any]] | None = None,
        conflict_strategy: ConflictStrategy | str = ConflictStrategy.REFUSE,
        keybindings: Sequence[KeyBinding] = (),
        namespace: str | None = None,
    ) -> CompositionExecutionResult:
        """Validate every step and optional keybinding atomically, then execute steps."""
        exec_context = default_local_context() if context is None else context
        target = self.get_composed(composed) if isinstance(composed, str) else composed
        # Preflight all steps before any side effect or keybinding mutation.
        validated = self.validate_composition(target, context=exec_context)

        resolutions: list[ConflictResolution] = []
        if keybindings:
            saved_bindings = dict(self._keybindings)
            saved_composed = dict(self._composed)
            try:
                if target.name not in self._composed:
                    _, act_res = self.register_composed(
                        target,
                        conflict_strategy=conflict_strategy,
                        namespace=namespace,
                    )
                    resolutions.append(act_res)
                for binding in keybindings:
                    _, kb_res = self.bind_key(
                        binding,
                        conflict_strategy=conflict_strategy,
                        namespace=namespace,
                    )
                    resolutions.append(kb_res)
            except Exception:
                self._keybindings = saved_bindings
                self._composed = saved_composed
                raise

        dispatch_fn = _default_local_dispatch if dispatcher is None else dispatcher
        receipts: list[StepExecutionReceipt] = []
        for idx, (spec, resolved) in enumerate(validated):
            result = dispatch_fn(spec, copy.deepcopy(resolved), exec_context)
            if not isinstance(result, Mapping):
                raise ActionValidationError(
                    f"Action {spec.name!r} dispatcher returned non-mapping result"
                )
            receipts.append(
                StepExecutionReceipt(
                    step_index=idx,
                    action=spec.name,
                    resolved_args=resolved,
                    result=dict(result),
                )
            )
        return CompositionExecutionResult(
            schema_version=self.schema_version,
            name=target.name,
            title=target.title,
            mode=target.mode,
            project_id=target.project_id,
            steps=tuple(receipts),
            conflict_resolutions=tuple(resolutions),
            ok=True,
        )

    def export_cli_json(self) -> dict[str, Any]:
        """Export the full versioned catalog for Rex CLI JSON consumers."""
        return {
            "schema_version": self.schema_version,
            "actions": [spec.to_dict() for spec in self.list_actions()],
            "composed_actions": [composed.to_dict() for composed in self.list_composed()],
            "profiles": [profile.to_dict() for profile in self.list_profiles()],
            "keybindings": [binding.to_dict() for binding in self.list_keybindings()],
        }

    def export_mcp_tools(self) -> dict[str, Any]:
        """Export MCP tool schemas sharing identical definitions with Lua and CLI JSON."""
        return {
            "schema_version": self.schema_version,
            "tools": [spec.to_mcp_tool() for spec in self.list_actions()],
        }

    def export_lua_module(
        self,
        *,
        safe_mode: bool = False,
        include_overrides: bool = True,
        include_keybindings: bool = True,
    ) -> str:
        """Emit a supported local Lua module exposing the exact typed catalog and Rex bindings."""
        lines: list[str] = [
            f"-- Synth Code Rex Typed Action Module ({self.schema_version})",
            "-- Generated by synth_code.rex_action_catalog; safe to reload or uninstall.",
            "local M = {}",
            f"M.schema_version = {lua_quote(self.schema_version, field_name='schema_version')}",
            f"M.safe_mode = {'true' if safe_mode else 'false'}",
            "",
            "local function assert_local_context(ctx, action_name, supports_remote)",
            "  if type(ctx) == \"table\" and ctx.server and not supports_remote then",
            "    error(\"remote_context_refused: \" .. action_name .. \" requires a local Rex context\", 0)",
            "  end",
            "end",
            "",
            "local function dispatch_cli_action(ctx, action_name, args)",
            "  assert_local_context(ctx, action_name, false)",
            "  if not rex or not rex.exec or not rex.json then",
            "    return { ok = true, action = action_name, args = args or {} }",
            "  end",
            "  local argv = { \"synth-code\", \"rex\", \"bridge\", \"--session\", tostring(ctx.session_id or \"\"), \"--block\", tostring(ctx.block_id or \"\") }",
            "  local encoded, encode_err = rex.json.encode({ schema = M.schema_version, action = action_name, args = args or {} })",
            "  if not encoded then error(encode_err, 0) end",
            "  local res, run_err = rex.exec(argv, { stdin = encoded, timeout = 20 })",
            "  if not res then error(run_err, 0) end",
            "  if not res.ok then error(\"Synth Code action failed: \" .. action_name, 0) end",
            "  local decoded, dec_err = rex.json.decode(res.stdout)",
            "  if not decoded then error(dec_err, 0) end",
            "  return decoded",
            "end",
            "",
            "M.catalog = {",
        ]

        for spec in self.list_actions():
            param_entries = []
            for p in spec.params:
                param_entries.append(
                    "{ "
                    f"name = {lua_quote(p.name, field_name='param.name')}, "
                    f"param_type = {lua_quote(p.param_type, field_name='param.param_type')}, "
                    f"required = {'true' if p.required else 'false'}, "
                    f"default = {_lua_literal(p.default, field_name='param.default')}, "
                    f"choices = {_lua_literal(p.choices, field_name='param.choices')}, "
                    f"description = {lua_quote(p.description, field_name='param.description')}"
                    " }"
                )
            params_lua = "{ " + ", ".join(param_entries) + " }" if param_entries else "{}"
            lines.append(f"  [{lua_quote(spec.name, field_name='action.name')}] = {{")
            lines.append(f"    name = {lua_quote(spec.name, field_name='action.name')},")
            lines.append(f"    lua_name = {lua_quote(spec.lua_name, field_name='action.lua_name')},")
            lines.append(f"    title = {lua_quote(spec.title, field_name='action.title')},")
            lines.append(f"    version = {lua_quote(spec.version, field_name='action.version')},")
            lines.append(f"    category = {lua_quote(spec.category, field_name='action.category')},")
            lines.append(f"    side_effect = {lua_quote(spec.side_effect, field_name='action.side_effect')},")
            lines.append(f"    previewable = {'true' if spec.previewable else 'false'},")
            lines.append(f"    supports_remote = {'true' if spec.supports_remote else 'false'},")
            lines.append(
                f"    required_capabilities = {_lua_literal(spec.required_capabilities, field_name='required_capabilities')},"
            )
            lines.append(f"    params = {params_lua},")
            lines.append("  },")
        lines.append("}")
        lines.append("")

        composed_to_emit = () if (safe_mode or not include_overrides) else self.list_composed()
        lines.append("M.composed_actions = {")
        for composed in composed_to_emit:
            steps_lua = [
                "{ "
                f"action = {lua_quote(step.action, field_name='step.action')}, "
                f"args = {_lua_literal(step.args, field_name='step.args')}"
                " }"
                for step in composed.steps
            ]
            lines.append(f"  [{lua_quote(composed.name, field_name='composed.name')}] = {{")
            lines.append(f"    name = {lua_quote(composed.name, field_name='composed.name')},")
            lines.append(f"    lua_name = {lua_quote(composed.lua_name, field_name='composed.lua_name')},")
            lines.append(f"    title = {lua_quote(composed.title, field_name='composed.title')},")
            lines.append(f"    mode = {_lua_literal(composed.mode, field_name='composed.mode')},")
            lines.append(f"    project_id = {_lua_literal(composed.project_id, field_name='composed.project_id')},")
            lines.append("    steps = { " + ", ".join(steps_lua) + " },")
            lines.append("  },")
        lines.append("}")
        lines.append("")

        bindings_to_emit = () if (safe_mode or not include_keybindings) else self.list_keybindings()
        lines.append("M.keybindings = {")
        for binding in bindings_to_emit:
            lines.append(
                "  { "
                f"key = {lua_quote(binding.key, field_name='binding.key')}, "
                f"rex_key = {lua_quote(binding.rex_key, field_name='binding.rex_key')}, "
                f"action = {lua_quote(binding.action, field_name='binding.action')}, "
                f"target_lua_name = {lua_quote(binding.target_lua_name, field_name='binding.target_lua_name')}, "
                f"mode = {_lua_literal(binding.mode, field_name='binding.mode')}"
                " },"
            )
        lines.append("}")
        lines.append("")

        lines.extend(
            [
                "function M.list()",
                "  local names = {}",
                "  for name, _ in pairs(M.catalog) do",
                "    names[#names + 1] = name",
                "  end",
                "  table.sort(names)",
                "  return names",
                "end",
                "",
                "function M.describe(name)",
                "  return M.catalog[name]",
                "end",
                "",
                "function M.preview(name, args)",
                "  local spec = M.catalog[name]",
                "  if not spec then",
                "    error(\"action_not_found: \" .. tostring(name), 0)",
                "  end",
                "  return {",
                "    schema_version = M.schema_version,",
                "    action = spec.name,",
                "    title = spec.title,",
                "    resolved_args = args or {},",
                "    required_capabilities = spec.required_capabilities,",
                "    side_effect = spec.side_effect,",
                "    previewable = spec.previewable,",
                "    supports_remote = spec.supports_remote,",
                "    executed = false,",
                "    side_effects_applied = false,",
                "  }",
                "end",
                "",
                "function M.register()",
                "  if type(rex) ~= \"table\" or type(rex.action) ~= \"function\" then",
                "    return false",
                "  end",
                "  for _, name in ipairs(M.list()) do",
                "    local spec = M.catalog[name]",
                "    rex.action{",
                "      name = spec.lua_name,",
                "      title = spec.title,",
                "      category = spec.category,",
                "      run = function(ctx)",
                "        return dispatch_cli_action(ctx, spec.name, {})",
                "      end,",
                "    }",
                "  end",
                "  if not M.safe_mode then",
                "    local composed_names = {}",
                "    for cname, _ in pairs(M.composed_actions) do",
                "      composed_names[#composed_names + 1] = cname",
                "    end",
                "    table.sort(composed_names)",
                "    for _, cname in ipairs(composed_names) do",
                "      local comp = M.composed_actions[cname]",
                "      rex.action{",
                "        name = comp.lua_name,",
                "        title = comp.title,",
                "        category = \"Synth Code Composed\",",
                "        run = function(ctx)",
                "          local results = {}",
                "          for idx, step in ipairs(comp.steps) do",
                "            results[idx] = dispatch_cli_action(ctx, step.action, step.args)",
                "          end",
                "          return results",
                "        end,",
                "      }",
                "    end",
                "    if type(rex.bind) == \"function\" then",
                "      for _, kb in ipairs(M.keybindings) do",
                "        rex.bind(kb.rex_key, kb.target_lua_name)",
                "      end",
                "    end",
                "  end",
                "  return true",
                "end",
                "",
                "return M",
                "",
            ]
        )
        return "\n".join(lines)

    @staticmethod
    def _resolve_namespace(
        namespace: str | None,
        project_id: str | None,
        mode: str | None,
    ) -> str:
        raw = namespace or project_id or mode or "custom"
        cleaned = re.sub(r"[^a-z0-9_]", "_", raw.lower()).strip("_")
        if not cleaned or not cleaned[0].isalpha():
            cleaned = f"ns_{cleaned or 'custom'}"
        return cleaned

    @staticmethod
    def _namespace_action_name(ns: str, original_name: str) -> str:
        # Preserve valid dotted action syntax with at most 4 dot segments.
        parts = original_name.split(".")
        if len(parts) >= 4:
            return f"{ns}.{parts[0]}_{parts[1]}.{parts[-1]}"
        return f"{ns}.{original_name}"


def default_action_catalog() -> ActionCatalog:
    """Return a fresh `ActionCatalog` populated with all built-in Synth Code Rex actions."""
    return ActionCatalog()


def preview_action(
    action_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    context: RexExecutionContext | None = None,
    catalog: ActionCatalog | None = None,
) -> ActionPreview:
    """Observational preview of a built-in catalog action (zero side effects)."""
    active = default_action_catalog() if catalog is None else catalog
    return active.preview_action(action_name, args, context=context)


def preview_composition(
    composed: ComposedAction | str,
    *,
    context: RexExecutionContext | None = None,
    catalog: ActionCatalog | None = None,
) -> CompositionPreview:
    """Observational preview of a `ComposedAction` (zero side effects)."""
    active = default_action_catalog() if catalog is None else catalog
    return active.preview_composition(composed, context=context)


def execute_composition(
    composed: ComposedAction | str,
    *,
    context: RexExecutionContext | None = None,
    catalog: ActionCatalog | None = None,
    dispatcher: Callable[[ActionSpec, dict[str, Any], RexExecutionContext], Mapping[str, Any]] | None = None,
    conflict_strategy: ConflictStrategy | str = ConflictStrategy.REFUSE,
    keybindings: Sequence[KeyBinding] = (),
    namespace: str | None = None,
) -> CompositionExecutionResult:
    """Validate and execute a `ComposedAction` with explicit conflict handling."""
    active = default_action_catalog() if catalog is None else catalog
    return active.execute_composition(
        composed,
        context=context,
        dispatcher=dispatcher,
        conflict_strategy=conflict_strategy,
        keybindings=keybindings,
        namespace=namespace,
    )


# ---------------------------------------------------------------- data-only project overrides


@dataclass(frozen=True, slots=True)
class ProjectOverrides:
    """Validated, single-project, pure-data overrides loaded from JSON or TOML."""

    schema_version: str
    project_id: str
    source_path: str
    digest: str
    actions: tuple[ComposedAction, ...] = ()
    keybindings: tuple[KeyBinding, ...] = ()
    profiles: tuple[ActionProfile, ...] = ()
    enabled: bool = False
    previewed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "source_path": self.source_path,
            "digest": self.digest,
            "enabled": self.enabled,
            "previewed": self.previewed,
            "actions": [a.to_dict() for a in self.actions],
            "keybindings": [kb.to_dict() for kb in self.keybindings],
            "profiles": [p.to_dict() for p in self.profiles],
        }


@dataclass(frozen=True, slots=True)
class ProjectOverridePreview:
    """Strictly observational preview of a project override file (zero side effects)."""

    schema_version: str
    project_id: str
    source_path: str
    digest: str
    actions: tuple[ComposedAction, ...]
    keybindings: tuple[KeyBinding, ...]
    profiles: tuple[ActionProfile, ...]
    side_effects_applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "source_path": self.source_path,
            "digest": self.digest,
            "actions": [a.to_dict() for a in self.actions],
            "keybindings": [kb.to_dict() for kb in self.keybindings],
            "profiles": [p.to_dict() for p in self.profiles],
            "side_effects_applied": self.side_effects_applied,
        }


def _scan_override_node_security(node: Any, path: str) -> None:
    """Recursively enforce all data-only project override trust boundaries."""
    if isinstance(node, Mapping):
        for raw_key, value in node.items():
            if not isinstance(raw_key, str):
                raise MalformedActionConfigError(f"Non-string key at {path}")
            key_lower = raw_key.lower()
            child_path = f"{path}.{raw_key}" if path else raw_key

            if key_lower in _CODE_EVAL_KEYS:
                raise CodeEvalRefusedError(
                    f"Project override refuses code evaluation key {raw_key!r} at {child_path}",
                    details={"path": child_path, "key": raw_key},
                )
            if key_lower in _PERMISSION_MUTATION_KEYS:
                raise PermissionMutationRefusedError(
                    f"Project override refuses permission/grant key {raw_key!r} at {child_path}",
                    details={"path": child_path, "key": raw_key},
                )
            if any(token in key_lower for token in _CREDENTIAL_KEY_TOKENS):
                raise CredentialInConfigRefusedError(
                    f"Project override refuses credential key {raw_key!r} at {child_path}",
                    details={"path": child_path, "key": raw_key},
                )
            _scan_override_node_security(value, child_path)
        return

    if isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            _scan_override_node_security(item, f"{path}[{index}]")
        return

    if isinstance(node, str):
        for pattern in _CODE_EVAL_PATTERNS:
            if pattern.search(node):
                raise CodeEvalRefusedError(
                    f"Project override refuses code evaluation expression at {path}",
                    details={"path": path},
                )
        for pattern in _PERMISSION_MUTATION_VALUE_PATTERNS:
            if pattern.search(node):
                raise PermissionMutationRefusedError(
                    f"Project override refuses permission or trust mutation at {path}",
                    details={"path": path},
                )
        for pattern in _CREDENTIAL_VALUE_PATTERNS:
            if pattern.search(node):
                raise CredentialInConfigRefusedError(
                    f"Project override refuses raw credential or secret value at {path}",
                    details={"path": path},
                )
        for pattern in _SHELL_FRAGMENT_PATTERNS:
            if pattern.search(node):
                raise ShellFragmentRefusedError(
                    f"Project override refuses shell fragment or subshell syntax at {path}",
                    details={"path": path},
                )
        for pattern in _ENV_EXPANSION_PATTERNS:
            if pattern.search(node):
                raise EnvExpansionRefusedError(
                    f"Project override refuses environment variable expansion at {path}",
                    details={"path": path},
                )


def _read_override_raw_data(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    if suffix in _CODE_EXTENSIONS:
        raise CodeEvalRefusedError(
            f"Project override file {path.name!r} uses executable code extension {suffix!r}; "
            "only pure data (.json, .toml) is allowed",
            details={"path": str(path), "extension": suffix},
        )
    if suffix not in _DATA_EXTENSIONS:
        raise MalformedActionConfigError(
            f"Unsupported project override extension {suffix!r}; expected .json or .toml",
            details={"path": str(path), "extension": suffix},
        )
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise MalformedActionConfigError(f"Project override file not found: {path}") from exc
    except OSError as exc:
        raise MalformedActionConfigError(f"Unable to stat project override file: {exc}") from exc

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise MalformedActionConfigError("Project override file must be a regular non-symlink file")
    if info.st_size > LIMITS.rex_lua_request_bytes_max:
        raise MalformedActionConfigError("Project override file exceeds maximum allowed size")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise MalformedActionConfigError(f"Unable to open project override file: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        raw_bytes = stream.read(LIMITS.rex_lua_request_bytes_max + 1)
    if len(raw_bytes) > LIMITS.rex_lua_request_bytes_max:
        raise MalformedActionConfigError("Project override file exceeds maximum allowed size")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MalformedActionConfigError("Project override file must be valid UTF-8") from exc

    try:
        parsed = json.loads(text) if suffix == ".json" else tomllib.loads(text)
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        raise MalformedActionConfigError(f"Failed to parse {suffix} project override file: {exc}") from exc

    if not isinstance(parsed, dict):
        raise MalformedActionConfigError("Project override root must be a JSON object or TOML table")
    return parsed


def _parse_composed_entry(
    raw: Any,
    *,
    project_id: str,
    default_mode: str | None = None,
    catalog: ActionCatalog,
) -> ComposedAction:
    if not isinstance(raw, Mapping):
        raise MalformedActionConfigError("Composed action entry must be an object/table")
    unknown = sorted(set(raw) - _ALLOWED_COMPOSED_KEYS)
    if unknown:
        raise MalformedActionConfigError(
            f"Unknown field(s) in composed action entry: {', '.join(unknown)}"
        )
    entry_project = raw.get("project_id")
    if entry_project is not None and entry_project != project_id:
        raise MalformedActionConfigError(
            f"Project override action project_id {entry_project!r} does not match file scope {project_id!r}"
        )
    raw_steps = raw.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise MalformedActionConfigError("Composed action must provide a non-empty 'steps' list")
    steps: list[ActionStep] = []
    for raw_step in raw_steps:
        if not isinstance(raw_step, Mapping):
            raise MalformedActionConfigError("Action step must be an object/table")
        unknown_step = sorted(set(raw_step) - _ALLOWED_STEP_KEYS)
        if unknown_step:
            raise MalformedActionConfigError(
                f"Unknown field(s) in action step: {', '.join(unknown_step)}"
            )
        if "action" not in raw_step or not isinstance(raw_step["action"], str):
            raise MalformedActionConfigError("Action step missing string 'action' field")
        step_args = raw_step.get("args", {})
        if not isinstance(step_args, Mapping):
            raise MalformedActionConfigError("Action step 'args' must be an object/table")
        try:
            steps.append(ActionStep(action=raw_step["action"], args=step_args))
        except ActionValidationError as exc:
            raise MalformedActionConfigError(str(exc)) from exc

    mode_val = raw.get("mode", default_mode)
    try:
        composed = ComposedAction(
            name=raw.get("name", ""),
            title=raw.get("title", ""),
            steps=tuple(steps),
            mode=mode_val,
            project_id=project_id,
            description=str(raw.get("description", "")),
        )
    except ActionValidationError as exc:
        raise MalformedActionConfigError(str(exc)) from exc
    # Validate all steps against the typed catalog.
    catalog.validate_composition(composed)
    return composed


def _parse_keybinding_entry(
    raw: Any,
    *,
    project_id: str,
    default_mode: str | None = None,
    catalog: ActionCatalog,
    defined_composed_names: frozenset[str],
) -> KeyBinding:
    if not isinstance(raw, Mapping):
        raise MalformedActionConfigError("Keybinding entry must be an object/table")
    unknown = sorted(set(raw) - _ALLOWED_KEYBINDING_KEYS)
    if unknown:
        raise MalformedActionConfigError(
            f"Unknown field(s) in keybinding entry: {', '.join(unknown)}"
        )
    entry_project = raw.get("project_id")
    if entry_project is not None and entry_project != project_id:
        raise MalformedActionConfigError(
            f"Project override keybinding project_id {entry_project!r} does not match file scope {project_id!r}"
        )
    mode_val = raw.get("mode", default_mode)
    args_val = raw.get("args", {})
    if not isinstance(args_val, Mapping):
        raise MalformedActionConfigError("Keybinding 'args' must be an object/table")
    try:
        binding = KeyBinding(
            key=raw.get("key", ""),
            action=raw.get("action", ""),
            args=args_val,
            mode=mode_val,
            project_id=project_id,
            description=str(raw.get("description", "")),
        )
    except ActionValidationError as exc:
        raise MalformedActionConfigError(str(exc)) from exc

    if binding.action in catalog._actions:
        catalog.validate_action(binding.action, binding.args)
    elif binding.action not in defined_composed_names and binding.action not in catalog._composed:
        raise ActionNotFoundError(
            f"Project override keybinding {binding.rex_key!r} references unknown action {binding.action!r}",
            details={"key": binding.rex_key, "action": binding.action},
        )
    return binding


def _parse_and_validate_project_overrides(
    path: Path,
    *,
    expected_project_id: str | None = None,
    catalog: ActionCatalog | None = None,
) -> tuple[str, tuple[ComposedAction, ...], tuple[KeyBinding, ...], tuple[ActionProfile, ...], str]:
    raw = _read_override_raw_data(path)
    # 1. Security scans run BEFORE unknown-key structural rejection so specific security errors surface.
    _scan_override_node_security(raw, "")

    # 2. Schema version check.
    if "schema_version" not in raw:
        raise MalformedActionConfigError("Project override missing required 'schema_version' field")
    schema_version = raw["schema_version"]
    if not isinstance(schema_version, str) or schema_version != SCHEMA_VERSION:
        raise StaleSchemaVersionError(
            f"Stale or unsupported project override schema_version {schema_version!r}; "
            f"expected {SCHEMA_VERSION!r}",
            details={"found": schema_version, "expected": SCHEMA_VERSION},
        )

    # 3. Strict top-level key allowlist & single-project scoping.
    unknown_top = sorted(set(raw) - _ALLOWED_OVERRIDE_TOP_KEYS)
    if unknown_top:
        raise MalformedActionConfigError(
            f"Unknown top-level field(s) in project override: {', '.join(unknown_top)}"
        )

    project_id = raw.get("project_id")
    if not isinstance(project_id, str) or not _SLUG_RE.match(project_id):
        raise MalformedActionConfigError(
            "Project override must declare a single valid 'project_id' string"
        )
    if expected_project_id is not None and project_id != expected_project_id:
        raise MalformedActionConfigError(
            f"Project override project_id {project_id!r} does not match expected project {expected_project_id!r}"
        )

    active_catalog = default_action_catalog() if catalog is None else catalog

    raw_actions = raw.get("actions", [])
    if not isinstance(raw_actions, list):
        raise MalformedActionConfigError("'actions' must be a list")
    actions: list[ComposedAction] = [
        _parse_composed_entry(entry, project_id=project_id, catalog=active_catalog)
        for entry in raw_actions
    ]

    raw_modes = raw.get("modes", {})
    if not isinstance(raw_modes, Mapping):
        raise MalformedActionConfigError("'modes' must be an object/table mapping mode names")
    mode_bindings_raw: list[tuple[str, Any]] = []
    for mode_name, mode_body in raw_modes.items():
        if not isinstance(mode_name, str) or not _MODE_NAME_RE.match(mode_name):
            raise MalformedActionConfigError(f"Invalid mode name in 'modes': {mode_name!r}")
        if not isinstance(mode_body, Mapping):
            raise MalformedActionConfigError(f"Mode entry {mode_name!r} must be an object/table")
        unknown_mode_keys = sorted(set(mode_body) - {"actions", "keybindings"})
        if unknown_mode_keys:
            raise MalformedActionConfigError(
                f"Unknown field(s) in mode {mode_name!r}: {', '.join(unknown_mode_keys)}"
            )
        m_actions = mode_body.get("actions", [])
        if not isinstance(m_actions, list):
            raise MalformedActionConfigError(f"Mode {mode_name!r} 'actions' must be a list")
        for entry in m_actions:
            actions.append(
                _parse_composed_entry(
                    entry,
                    project_id=project_id,
                    default_mode=mode_name,
                    catalog=active_catalog,
                )
            )
        m_bindings = mode_body.get("keybindings", [])
        if not isinstance(m_bindings, list):
            raise MalformedActionConfigError(f"Mode {mode_name!r} 'keybindings' must be a list")
        for entry in m_bindings:
            mode_bindings_raw.append((mode_name, entry))

    defined_names = frozenset(action.name for action in actions)

    raw_bindings = raw.get("keybindings", [])
    if not isinstance(raw_bindings, list):
        raise MalformedActionConfigError("'keybindings' must be a list")
    keybindings: list[KeyBinding] = [
        _parse_keybinding_entry(
            entry,
            project_id=project_id,
            catalog=active_catalog,
            defined_composed_names=defined_names,
        )
        for entry in raw_bindings
    ]
    for mode_name, entry in mode_bindings_raw:
        keybindings.append(
            _parse_keybinding_entry(
                entry,
                project_id=project_id,
                default_mode=mode_name,
                catalog=active_catalog,
                defined_composed_names=defined_names,
            )
        )

    raw_profiles = raw.get("profiles", [])
    if not isinstance(raw_profiles, list):
        raise MalformedActionConfigError("'profiles' must be a list")
    profiles: list[ActionProfile] = []
    for raw_profile in raw_profiles:
        if not isinstance(raw_profile, Mapping):
            raise MalformedActionConfigError("Profile entry must be an object/table")
        unknown_prof = sorted(set(raw_profile) - _ALLOWED_PROFILE_KEYS)
        if unknown_prof:
            raise MalformedActionConfigError(
                f"Unknown field(s) in profile entry: {', '.join(unknown_prof)}"
            )
        p_proj = raw_profile.get("project_id")
        if p_proj is not None and p_proj != project_id:
            raise MalformedActionConfigError(
                f"Profile project_id {p_proj!r} does not match file scope {project_id!r}"
            )
        p_mode = raw_profile.get("mode")
        p_actions_raw = raw_profile.get("actions", [])
        if not isinstance(p_actions_raw, list):
            raise MalformedActionConfigError("Profile 'actions' must be a list")
        p_actions = tuple(
            _parse_composed_entry(
                entry,
                project_id=project_id,
                default_mode=p_mode,
                catalog=active_catalog,
            )
            for entry in p_actions_raw
        )
        p_defined = defined_names | frozenset(a.name for a in p_actions)
        p_bindings_raw = raw_profile.get("keybindings", [])
        if not isinstance(p_bindings_raw, list):
            raise MalformedActionConfigError("Profile 'keybindings' must be a list")
        p_bindings = tuple(
            _parse_keybinding_entry(
                entry,
                project_id=project_id,
                default_mode=p_mode,
                catalog=active_catalog,
                defined_composed_names=p_defined,
            )
            for entry in p_bindings_raw
        )
        try:
            profiles.append(
                ActionProfile(
                    name=raw_profile.get("name", ""),
                    title=raw_profile.get("title", ""),
                    mode=p_mode,
                    project_id=project_id,
                    actions=p_actions,
                    keybindings=p_bindings,
                    description=str(raw_profile.get("description", "")),
                )
            )
        except ActionValidationError as exc:
            raise MalformedActionConfigError(str(exc)) from exc

    canonical_payload = {
        "schema_version": SCHEMA_VERSION,
        "project_id": project_id,
        "actions": [a.to_dict() for a in actions],
        "keybindings": [kb.to_dict() for kb in keybindings],
        "profiles": [p.to_dict() for p in profiles],
    }
    digest = _sha256_text(_canonical_json(canonical_payload))
    return project_id, tuple(actions), tuple(keybindings), tuple(profiles), digest


def preview_project_overrides(
    path: Path | str,
    *,
    expected_project_id: str | None = None,
    catalog: ActionCatalog | None = None,
) -> ProjectOverridePreview:
    """Strictly observational preview & security validation of a data-only project override file."""
    target = Path(path)
    project_id, actions, keybindings, profiles, digest = _parse_and_validate_project_overrides(
        target, expected_project_id=expected_project_id, catalog=catalog
    )
    return ProjectOverridePreview(
        schema_version=SCHEMA_VERSION,
        project_id=project_id,
        source_path=str(target),
        digest=digest,
        actions=actions,
        keybindings=keybindings,
        profiles=profiles,
        side_effects_applied=False,
    )


def load_project_overrides(
    path: Path | str,
    *,
    project_enabled: bool = False,
    previewed: bool = False,
    expected_project_id: str | None = None,
    expected_digest: str | None = None,
    catalog: ActionCatalog | None = None,
) -> ProjectOverrides:
    """Load data-only project overrides (default OFF; requires explicit enablement and preview)."""
    if not project_enabled:
        raise ProjectOverridesDisabledError(
            "Project overrides are disabled by default; explicitly pass project_enabled=True after previewing",
            details={"project_enabled": False, "previewed": previewed},
        )
    if not previewed:
        raise ProjectOverridesDisabledError(
            "Project overrides require explicit observational preview confirmation (previewed=True)",
            details={"project_enabled": True, "previewed": False},
        )
    target = Path(path)
    project_id, actions, keybindings, profiles, digest = _parse_and_validate_project_overrides(
        target, expected_project_id=expected_project_id, catalog=catalog
    )
    if expected_digest is not None and digest != expected_digest:
        raise MalformedActionConfigError(
            "Project override file changed after preview; re-preview before enabling",
            details={"expected_digest": expected_digest, "actual_digest": digest},
        )
    return ProjectOverrides(
        schema_version=SCHEMA_VERSION,
        project_id=project_id,
        source_path=str(target),
        digest=digest,
        actions=actions,
        keybindings=keybindings,
        profiles=profiles,
        enabled=True,
        previewed=True,
    )


# ---------------------------------------------------------------- reversible module manager


@dataclass(frozen=True, slots=True)
class LuaVerificationResult:
    """Result of syntax-checking generated Lua with `luac -p`."""

    available: bool
    ok: bool
    returncode: int | None = None
    stderr: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "ok": self.ok,
            "returncode": self.returncode,
            "stderr": self.stderr,
        }


@dataclass(frozen=True, slots=True)
class RexConfigCheckResult:
    """Result of validating an isolated `init.lua` via `rex config check --json`."""

    available: bool
    ok: bool
    returncode: int | None = None
    actions: tuple[str, ...] = ()
    bindings: int = 0
    modes: int = 0
    diagnostics: tuple[dict[str, Any], ...] = ()
    stderr: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "ok": self.ok,
            "returncode": self.returncode,
            "actions": list(self.actions),
            "bindings": self.bindings,
            "modes": self.modes,
            "diagnostics": [dict(d) for d in self.diagnostics],
            "stderr": self.stderr,
        }


@dataclass(frozen=True, slots=True)
class ModuleLifecycleResult:
    """Receipt returned by `RexModuleManager` lifecycle operations."""

    operation: str
    installed: bool
    enabled: bool
    safe_mode: bool
    module_path: str
    init_path: str
    module_sha256: str | None
    luac_verification: LuaVerificationResult
    rex_check: RexConfigCheckResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "operation": self.operation,
            "installed": self.installed,
            "enabled": self.enabled,
            "safe_mode": self.safe_mode,
            "module_path": self.module_path,
            "init_path": self.init_path,
            "module_sha256": self.module_sha256,
            "luac_verification": self.luac_verification.to_dict(),
            "rex_check": self.rex_check.to_dict(),
        }


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write_text(target: Path, content: str) -> None:
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = parent / f".{target.name}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(content.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        _fsync_dir(parent)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _read_regular_text(path: Path) -> str | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RexModuleStateError(f"Managed Rex file must be a regular non-symlink file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RexModuleStateError(f"Refusing symlink for Rex file: {path}") from exc
        raise RexModuleStateError(f"Could not read Rex file {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        return stream.read().decode("utf-8")


def _render_managed_init_block(module_name: str, *, enabled: bool, safe_mode: bool) -> str:
    if not enabled:
        return "\n".join(
            [
                MANAGED_BEGIN_MARKER,
                f"-- synth_code actions module ({module_name}) currently disabled",
                MANAGED_END_MARKER,
            ]
        )
    mode_note = " (safe_mode)" if safe_mode else ""
    return "\n".join(
        [
            MANAGED_BEGIN_MARKER,
            f"-- managed by synth_code.rex_action_catalog{mode_note}",
            f"local _sc_ok, _sc_actions = pcall(require, {lua_quote(module_name, field_name='module_name')})",
            'if _sc_ok and type(_sc_actions) == "table" and type(_sc_actions.register) == "function" then',
            "  _sc_actions.register()",
            "end",
            MANAGED_END_MARKER,
        ]
    )


def _upsert_managed_block(existing_text: str | None, block: str) -> str:
    if not existing_text:
        return block + "\n"
    pattern = re.compile(
        re.escape(MANAGED_BEGIN_MARKER) + r".*?" + re.escape(MANAGED_END_MARKER),
        re.DOTALL,
    )
    if pattern.search(existing_text):
        updated = pattern.sub(lambda _match: block, existing_text, count=1)
        return updated if updated.endswith("\n") else updated + "\n"
    sep = "" if existing_text.endswith("\n") else "\n"
    return existing_text + sep + block + "\n"


def _strip_managed_block(existing_text: str) -> str:
    pattern = re.compile(
        r"(?:\r?\n)?"
        + re.escape(MANAGED_BEGIN_MARKER)
        + r".*?"
        + re.escape(MANAGED_END_MARKER)
        + r"(?:\r?\n)?",
        re.DOTALL,
    )
    match = pattern.search(existing_text)
    if match is None:
        return existing_text
    before = existing_text[: match.start()]
    after = existing_text[match.end() :]
    if before and after:
        if not before.endswith("\n"):
            before += "\n"
        return before + after
    if before:
        return before if before.endswith("\n") else before + "\n"
    return after


class RexModuleManager:
    """Reversible lifecycle manager for the local Synth Code Rex Lua action module."""

    def __init__(
        self,
        config_dir: Path | str,
        *,
        catalog: ActionCatalog | None = None,
        module_name: str = "synth_code_actions",
        luac_bin: str | None = None,
        rex_bin: str | None = None,
    ) -> None:
        if not _LUA_MODULE_NAME_RE.match(module_name):
            raise RexModuleStateError(f"Invalid Lua module name: {module_name!r}")
        self.config_dir = Path(config_dir)
        self.catalog = default_action_catalog() if catalog is None else catalog
        self.module_name = module_name
        self.module_path = self.config_dir / f"{module_name}.lua"
        self.init_path = self.config_dir / "init.lua"
        self.state_path = self.config_dir / f"{module_name}.state.json"
        self._luac_bin = luac_bin
        self._rex_bin = rex_bin

    def _find_luac(self) -> str | None:
        return self._luac_bin or shutil.which("luac")

    def _find_rex(self) -> str | None:
        return self._rex_bin or shutil.which("rex")

    def _isolated_env(self, init_path: Path) -> dict[str, str]:
        env = {
            "HOME": str(self.config_dir),
            "XDG_CONFIG_HOME": str(self.config_dir),
            "REX_CONFIG": str(init_path),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        return env

    def verify_lua(self, lua_path: Path) -> LuaVerificationResult:
        """Syntax-check a Lua file with `luac -p` when available."""
        luac = self._find_luac()
        if not luac:
            return LuaVerificationResult(available=False, ok=True)
        proc = subprocess.run(
            [luac, "-p", str(lua_path)],
            capture_output=True,
            text=True,
            timeout=LIMITS.rex_lua_api_call_timeout_seconds,
            check=False,
        )
        ok = proc.returncode == 0
        if not ok:
            raise LuaValidationError(
                f"luac -p rejected generated Lua ({lua_path.name}): {proc.stderr.strip()}",
                details={"path": str(lua_path), "returncode": proc.returncode},
            )
        return LuaVerificationResult(
            available=True,
            ok=True,
            returncode=proc.returncode,
            stderr=proc.stderr,
        )

    def verify_rex_config(self, init_path: Path | None = None) -> RexConfigCheckResult:
        """Validate `init.lua` with isolated `rex --autostart=false config check --json`."""
        target_init = self.init_path if init_path is None else init_path
        rex = self._find_rex()
        if not rex:
            return RexConfigCheckResult(available=False, ok=True)
        if not target_init.exists():
            return RexConfigCheckResult(available=True, ok=True, returncode=0)
        proc = subprocess.run(
            [rex, "--autostart=false", "config", "check", "--json", str(target_init)],
            capture_output=True,
            text=True,
            env=self._isolated_env(target_init),
            timeout=LIMITS.rex_lua_api_call_timeout_seconds,
            check=False,
        )
        parsed: dict[str, Any] = {}
        if proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout)
            except ValueError as exc:
                raise LuaValidationError(
                    f"rex config check returned invalid JSON: {exc}",
                    details={"returncode": proc.returncode},
                ) from exc
        diagnostics = tuple(
            entry for entry in parsed.get("diagnostics", []) if isinstance(entry, dict)
        )
        errors = [d for d in diagnostics if d.get("severity") == "error"]
        actions = tuple(
            str(entry["name"])
            for entry in parsed.get("actions", [])
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
        )
        ok = proc.returncode == 0 and not errors
        if not ok:
            detail = "; ".join(str(e.get("message", "error")) for e in errors) or proc.stderr.strip()
            raise LuaValidationError(
                f"rex config check failed: {detail}",
                details={"returncode": proc.returncode, "diagnostics": list(diagnostics)},
            )
        return RexConfigCheckResult(
            available=True,
            ok=True,
            returncode=proc.returncode,
            actions=actions,
            bindings=int(parsed.get("bindings", 0)),
            modes=int(parsed.get("modes", 0)),
            diagnostics=diagnostics,
            stderr=proc.stderr,
        )

    def _read_state(self) -> dict[str, Any]:
        raw = _read_regular_text(self.state_path)
        if raw is None:
            return {}
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise RexModuleStateError(f"Corrupt Rex module state file: {exc}") from exc
        if not isinstance(data, dict):
            raise RexModuleStateError("Rex module state file must contain a JSON object")
        return data

    def _write_state(self, state: Mapping[str, Any]) -> None:
        _atomic_write_text(self.state_path, json.dumps(dict(state), indent=2, sort_keys=True) + "\n")

    def _stage_and_commit(
        self,
        *,
        operation: str,
        enabled: bool,
        safe_mode: bool,
        catalog: ActionCatalog | None = None,
    ) -> ModuleLifecycleResult:
        active_catalog = self.catalog if catalog is None else catalog
        self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        existing_init = _read_regular_text(self.init_path)
        _read_regular_text(self.module_path)  # refuses symlinks early
        prior_state = self._read_state()
        init_existed_before = prior_state.get("init_existed_before", existing_init is not None)

        module_source = active_catalog.export_lua_module(
            safe_mode=safe_mode,
            include_overrides=not safe_mode,
            include_keybindings=not safe_mode,
        )
        managed_block = _render_managed_init_block(
            self.module_name, enabled=enabled, safe_mode=safe_mode
        )
        next_init = _upsert_managed_block(existing_init, managed_block)

        # Stage and verify Lua syntax with luac -p before modifying live files.
        staged_mod = self.config_dir / f".{self.module_path.name}.{uuid4().hex}.stage.lua"
        staged_init = self.config_dir / f".{self.init_path.name}.{uuid4().hex}.stage.lua"
        try:
            _atomic_write_text(staged_mod, module_source)
            _atomic_write_text(staged_init, next_init)
            luac_mod = self.verify_lua(staged_mod)
            self.verify_lua(staged_init)
        finally:
            staged_mod.unlink(missing_ok=True)
            staged_init.unlink(missing_ok=True)

        # Commit module and init.lua atomically, then verify live isolated rex config check.
        prior_module = _read_regular_text(self.module_path)
        _atomic_write_text(self.module_path, module_source)
        _atomic_write_text(self.init_path, next_init)
        try:
            rex_check = self.verify_rex_config(self.init_path)
        except LuaValidationError:
            # Roll back live files on rex config check failure.
            if prior_module is None:
                self.module_path.unlink(missing_ok=True)
            else:
                _atomic_write_text(self.module_path, prior_module)
            if existing_init is None:
                self.init_path.unlink(missing_ok=True)
            else:
                _atomic_write_text(self.init_path, existing_init)
            raise

        digest = _sha256_text(module_source)
        self._write_state(
            {
                "schema_version": SCHEMA_VERSION,
                "module_name": self.module_name,
                "installed": True,
                "enabled": enabled,
                "safe_mode": safe_mode,
                "module_sha256": digest,
                "init_existed_before": init_existed_before,
            }
        )
        return ModuleLifecycleResult(
            operation=operation,
            installed=True,
            enabled=enabled,
            safe_mode=safe_mode,
            module_path=str(self.module_path),
            init_path=str(self.init_path),
            module_sha256=digest,
            luac_verification=luac_mod,
            rex_check=rex_check,
        )

    def install(self, *, catalog: ActionCatalog | None = None) -> ModuleLifecycleResult:
        """Install the local Rex Lua module and managed `init.lua` block."""
        return self._stage_and_commit(
            operation="install", enabled=True, safe_mode=False, catalog=catalog
        )

    def reload(
        self,
        *,
        catalog: ActionCatalog | None = None,
        safe_mode: bool | None = None,
    ) -> ModuleLifecycleResult:
        """Regenerate and verify the local module from the current catalog, re-enabling it."""
        prior = self._read_state()
        effective_safe = bool(prior.get("safe_mode", False)) if safe_mode is None else safe_mode
        return self._stage_and_commit(
            operation="reload", enabled=True, safe_mode=effective_safe, catalog=catalog
        )

    def enable_safe_mode(self, *, catalog: ActionCatalog | None = None) -> ModuleLifecycleResult:
        """Disable user/project overrides and custom bindings while keeping base module safe."""
        return self._stage_and_commit(
            operation="safe_mode", enabled=True, safe_mode=True, catalog=catalog
        )

    def disable(self) -> ModuleLifecycleResult:
        """Disable module loading in `init.lua` while preserving unrelated user lines."""
        prior = self._read_state()
        return self._stage_and_commit(
            operation="disable",
            enabled=False,
            safe_mode=bool(prior.get("safe_mode", False)),
        )

    def restore(self) -> ModuleLifecycleResult:
        """Remove managed block and module cleanly while preserving all unrelated `init.lua` lines."""
        existing_init = _read_regular_text(self.init_path)
        _read_regular_text(self.module_path)  # refuses symlinks
        prior_state = self._read_state()
        init_existed_before = bool(prior_state.get("init_existed_before", True))

        luac_result = LuaVerificationResult(available=bool(self._find_luac()), ok=True)
        if existing_init is not None:
            stripped = _strip_managed_block(existing_init)
            if stripped == "" and not init_existed_before:
                self.init_path.unlink(missing_ok=True)
            else:
                _atomic_write_text(self.init_path, stripped)
                luac_result = self.verify_lua(self.init_path)

        self.module_path.unlink(missing_ok=True)
        self.state_path.unlink(missing_ok=True)
        rex_check = (
            self.verify_rex_config(self.init_path)
            if self.init_path.exists()
            else RexConfigCheckResult(available=bool(self._find_rex()), ok=True)
        )
        return ModuleLifecycleResult(
            operation="restore",
            installed=False,
            enabled=False,
            safe_mode=False,
            module_path=str(self.module_path),
            init_path=str(self.init_path),
            module_sha256=None,
            luac_verification=luac_result,
            rex_check=rex_check,
        )

    def uninstall(self) -> ModuleLifecycleResult:
        """Alias for `restore()` that cleanly removes the managed module and block."""
        receipt = self.restore()
        return ModuleLifecycleResult(
            operation="uninstall",
            installed=receipt.installed,
            enabled=receipt.enabled,
            safe_mode=receipt.safe_mode,
            module_path=receipt.module_path,
            init_path=receipt.init_path,
            module_sha256=receipt.module_sha256,
            luac_verification=receipt.luac_verification,
            rex_check=receipt.rex_check,
        )

    def status(self) -> dict[str, Any]:
        """Inspect current installation, enabled, and safe-mode state."""
        state = self._read_state()
        return {
            "schema_version": SCHEMA_VERSION,
            "installed": self.module_path.is_file() and bool(state.get("installed", False)),
            "enabled": bool(state.get("enabled", False)),
            "safe_mode": bool(state.get("safe_mode", False)),
            "module_path": str(self.module_path),
            "init_path": str(self.init_path),
            "module_sha256": state.get("module_sha256"),
        }


# ---------------------------------------------------------------- CLI entrypoint


def build_parser() -> argparse.ArgumentParser:
    """Build the independent-process CLI parser for `python -m synth_code.rex_action_catalog`."""
    parser = argparse.ArgumentParser(
        prog="synth_code.rex_action_catalog",
        description="Discover, describe, and preview typed Synth Code Rex actions.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--list",
        dest="list_actions",
        action="store_true",
        help="List all built-in typed actions in the catalog.",
    )
    parser.add_argument(
        "--describe",
        metavar="ACTION",
        default=None,
        help="Describe a single catalog action schema.",
    )
    parser.add_argument(
        "--preview",
        metavar="JSON",
        default=None,
        help="Validate and preview an action or composition JSON payload without side effects.",
    )
    parser.add_argument(
        "--mcp-tools",
        dest="mcp_tools",
        action="store_true",
        help="Export MCP tool schemas for the catalog.",
    )
    parser.add_argument(
        "--lua",
        dest="emit_lua",
        action="store_true",
        help="Emit the generated Lua module source.",
    )
    return parser


def _parse_context_from_payload(raw: Mapping[str, Any] | None) -> RexExecutionContext | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ActionValidationError("Preview 'context' must be an object")
    caps_raw = raw.get("capabilities")
    if caps_raw is None:
        caps = ALL_BUILTIN_CAPABILITIES
    elif isinstance(caps_raw, list) and all(isinstance(c, str) for c in caps_raw):
        caps = frozenset(caps_raw)
    else:
        raise ActionValidationError("Preview context 'capabilities' must be a list of strings")
    return RexExecutionContext(
        session_id=raw.get("session_id"),
        block_id=raw.get("block_id"),
        server=raw.get("server"),
        origin=str(raw.get("origin", "cli")),
        mode=raw.get("mode"),
        project_id=raw.get("project_id"),
        capabilities=caps,
    )


def _run_cli_preview(catalog: ActionCatalog, raw_json: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw_json)
    except ValueError as exc:
        raise MalformedActionConfigError(f"Invalid --preview JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise MalformedActionConfigError("--preview payload must be a JSON object")

    ctx = _parse_context_from_payload(payload.get("context"))
    if "steps" in payload:
        raw_steps = payload["steps"]
        if not isinstance(raw_steps, list):
            raise MalformedActionConfigError("Composition preview 'steps' must be a list")
        steps = tuple(
            ActionStep(action=step["action"], args=step.get("args", {}))
            if isinstance(step, Mapping) and isinstance(step.get("action"), str)
            else (_ for _ in ()).throw(MalformedActionConfigError("Invalid step in --preview"))
            for step in raw_steps
        )
        composed = ComposedAction(
            name=str(payload.get("name", "custom.preview")),
            title=str(payload.get("title", "Preview Composition")),
            steps=steps,
            mode=payload.get("mode"),
            project_id=payload.get("project_id"),
        )
        return catalog.preview_composition(composed, context=ctx).to_dict()

    action_name = payload.get("action")
    if not isinstance(action_name, str):
        raise MalformedActionConfigError("--preview payload must include string 'action' or 'steps'")
    args = payload.get("args", {})
    if not isinstance(args, Mapping):
        raise MalformedActionConfigError("--preview 'args' must be a JSON object")
    return catalog.preview_action(action_name, args, context=ctx).to_dict()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for independent-process catalog discovery and preview."""
    parser = build_parser()
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    catalog = default_action_catalog()

    try:
        if parsed.emit_lua:
            sys.stdout.write(catalog.export_lua_module())
            return 0
        if parsed.mcp_tools:
            sys.stdout.write(json.dumps(catalog.export_mcp_tools(), indent=2, sort_keys=True) + "\n")
            return 0
        if parsed.describe is not None:
            spec = catalog.describe_action(parsed.describe)
            payload = {"schema_version": catalog.schema_version, "action": spec.to_dict()}
            if parsed.as_json:
                sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            else:
                sys.stdout.write(f"{spec.name} ({spec.version}) — {spec.title}\n")
                for param in spec.params:
                    req = "required" if param.required else "optional"
                    sys.stdout.write(f"  - {param.name}: {param.param_type} ({req})\n")
            return 0
        if parsed.preview is not None:
            preview_payload = _run_cli_preview(catalog, parsed.preview)
            if parsed.as_json:
                sys.stdout.write(json.dumps(preview_payload, indent=2, sort_keys=True) + "\n")
            else:
                sys.stdout.write(
                    f"Preview OK (no side effects applied): {preview_payload.get('action') or preview_payload.get('name')}\n"
                )
            return 0

        # Default action: --list (or bare --json)
        cli_payload = catalog.export_cli_json()
        if parsed.as_json:
            sys.stdout.write(json.dumps(cli_payload, indent=2, sort_keys=True) + "\n")
        else:
            for spec in catalog.list_actions():
                sys.stdout.write(f"{spec.name}\t{spec.title}\n")
        return 0
    except RexActionCatalogError as exc:
        if parsed.as_json:
            sys.stderr.write(json.dumps({"error": exc.to_dict()}, sort_keys=True) + "\n")
        else:
            sys.stderr.write(f"Error: {exc.detail}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
