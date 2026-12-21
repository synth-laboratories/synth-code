"""Sandboxed Lua orchestration runtime for dynamic Synth Code surfaces (`SUB-494`).

Provides a zero-external-dependency, hardened Lua 5.x subprocess sandbox modeled on
Rex Lua (`rex.action`, `rex.on`, `rex.match`) so packs and users can write one portable
Lua script to orchestrate dynamic popup panels across Mac Pill, Rex API 37, and TUI:

- **Typed `synth` Lua surface API:**
  - `synth.surface.register(spec)`
  - `synth.surface.show(id, opts)` / `hide(id)` / `toggle(id)` / `hide_all()`
  - `synth.surface.update(id, patch)` / `snapshot(id)` / `retire(id)`
  - `synth.surface.apply_scene(name, opts)` / `synth.scene(name, spec)`
  - `synth.on(event_pattern, opts, fn)` (local events like `target.changed`,
    `panel.crashed`, `lean.compiled` and SEP-3415 `mcp:<server>/<event>` patterns)
  - `synth.keybind(keys, action_or_fn, opts)`
  - `synth.match(rule_name, pred_spec)`
  - `synth.emit(event_name, payload)` / `synth.log(level, message)`
- **Defense-in-depth Lua sandbox (`LuaSurfaceOrchestrator`):**
  - Pre-validates syntax via `luac -p` when available.
  - Executes inside an isolated `lua -E` subprocess with a scrubbed environment (no API
    keys, no `OSC7577_TOKEN`, no `LUA_INIT`/`LUA_PATH`, minimal `PATH`) and empty
    `0o700` working directory.
  - Strips `io`, `os` (keeping only pure `os.clock` and `os.difftime`), `package`,
    `require`, `dofile`, `loadfile`, `load`, `debug`, `collectgarbage`, and
    `string.dump`; locks string and `synth` metatables; caps `string.rep` output; and
    loads user code in text-only (`"t"`) mode to block arbitrary bytecode.
  - Installs a `debug.sethook` instruction-count fuel limit (`max_instructions`, default
    `100_000`) BEFORE stripping `debug`, wrapped so user `pcall`/`xpcall` cannot catch
    fuel exhaustion (`LuaFuelExceededError`), backed by a subprocess wall-clock timeout
    (`LuaTimeoutError`).
- **Orchestration-only policy & trust guardrails:**
  - Enforces cooldown (`cooldown_ms`), coalescing (`coalesce_key`), `max_ops_per_event`,
    recursion depth (`max_depth`), and zero-mutation `dry_run=True` preview traces.
  - Refuses authority escalations (`LuaPolicyRefusal`): blocks any Lua op attempting to
    promote `trust_state` to `semantically_verified` or `human_approved`, grant spend
    or permissions, or execute shell commands.
  - Enforces default-off repo-local `.synth-code/panels.lua` overrides unless exact
    SHA-256 matches `approved_project_sha256`, and skips all user/project overrides when
    `safe_mode=True` (`load_orchestration_sources`).
  - Redacts secret-shaped strings and sensitive fields across all diagnostics, errors,
    and `dry_run` traces.
  - Bridges normalized SEP-3415 MCP events via `route_mcp_event` / `route_rex_event`.
"""

from __future__ import annotations

import copy
import errno
import fnmatch
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Literal
from uuid import uuid4

from .limits import LIMITS
from .redact import redact as _redact_core_secrets
from .rex_event_hooks import redact_mapping as _hook_redact_mapping
from .rex_event_hooks import redact_text as _hook_redact_text

__all__ = [
    "ALLOWED_ORCHESTRATION_TRUST_STATES",
    "ALLOWED_SURFACE_OPS",
    "DEFAULT_COALESCE_WINDOW_MS",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_INSTRUCTIONS",
    "DEFAULT_MAX_OPS_PER_EVENT",
    "DEFAULT_TIMEOUT_SECONDS",
    "FORBIDDEN_TRUST_STATES",
    "MAX_SCRIPT_BYTES",
    "SCHEMA_VERSION",
    "HookDeclaration",
    "HookEvalRecord",
    "KeybindDeclaration",
    "LoadedOrchestrationSources",
    "LuaDispatchTrace",
    "LuaFuelExceededError",
    "LuaOrchestrationPlan",
    "LuaPolicyRefusal",
    "LuaRuntimeError",
    "LuaSandboxError",
    "LuaScriptSource",
    "LuaSurfaceOrchestrator",
    "LuaSyntaxCheckResult",
    "LuaSyntaxError",
    "LuaTimeoutError",
    "MatchDeclaration",
    "SceneDeclaration",
    "SkippedScriptSource",
    "SurfaceEvent",
    "SurfaceLuaError",
    "SurfaceOp",
    "SurfaceOpKind",
    "compute_script_sha256",
    "load_orchestration_sources",
    "redact_surface_mapping",
    "redact_surface_text",
    "verify_lua_syntax",
]

SCHEMA_VERSION: Final[str] = "synth.surface-lua.v1"
DEFAULT_MAX_INSTRUCTIONS: Final[int] = LIMITS.surface_lua_instructions
DEFAULT_TIMEOUT_SECONDS: Final[float] = LIMITS.surface_lua_seconds
DEFAULT_MAX_OPS_PER_EVENT: Final[int] = LIMITS.surface_lua_operations
DEFAULT_MAX_DEPTH: Final[int] = LIMITS.surface_lua_depth
DEFAULT_COALESCE_WINDOW_MS: Final[int] = LIMITS.surface_lua_window_ms
MAX_SCRIPT_BYTES: Final[int] = LIMITS.surface_lua_script_bytes
_MAX_OUTPUT_BYTES: Final[int] = LIMITS.surface_lua_output_bytes
_MAX_STORED_TRACES: Final[int] = LIMITS.surface_lua_traces

ALLOWED_SURFACE_OPS: Final[frozenset[str]] = frozenset(
    {
        "register",
        "show",
        "hide",
        "toggle",
        "hide_all",
        "update",
        "snapshot",
        "retire",
        "apply_scene",
    }
)

ALLOWED_ORCHESTRATION_TRUST_STATES: Final[frozenset[str]] = frozenset(
    {
        "compiled_only",
        "provisional_understanding",
        "unverified",
        "stale",
    }
)

FORBIDDEN_TRUST_STATES: Final[frozenset[str]] = frozenset(
    {
        "semantically_verified",
        "human_approved",
        "verified",
        "approved",
        "published",
    }
)

_TRUST_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "trust_state",
        "truststate",
        "verification_state",
        "approval_state",
        "publication_approval",
        "human_approval",
    }
)

_FORBIDDEN_SPEND_KEYS: Final[frozenset[str]] = frozenset(
    {
        "grant_spend",
        "approve_spend",
        "spend_grant",
        "paid_spend",
        "budget_override",
        "spend_cap",
        "spend_limit",
        "allow_paid",
        "billing_override",
        "grant_budget",
        "set_budget",
    }
)

_FORBIDDEN_AUTHORITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "auto_approve",
        "approve_request",
        "grant_permission",
        "permission_grant",
        "capability_grants",
        "capabilities_override",
        "elevate_privilege",
        "bypass_approvals",
        "disable_sandbox",
        "sandbox_override",
        "resume_trust",
        "trust_override",
        "policy_override",
    }
)

_FORBIDDEN_SHELL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "shell",
        "shell_cmd",
        "shell_command",
        "exec",
        "exec_shell",
        "shell_exec",
        "run_command",
        "run_shell",
        "os_execute",
        "popen",
        "subprocess",
        "bash",
        "sh_command",
        "command_line",
    }
)

_FORBIDDEN_ACTION_VALUES: Final[frozenset[str]] = frozenset(
    {
        "grant_spend",
        "approve_spend",
        "set_budget",
        "auto_approve",
        "approve_request",
        "grant_permission",
        "elevate_privilege",
        "disable_sandbox",
        "exec_shell",
        "shell_exec",
        "run_shell",
        "run_command",
        "os.execute",
        "io.popen",
        "raw_rex_do",
    }
)

_SHELL_INJECTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bos\.execute\s*\(", re.IGNORECASE),
    re.compile(r"\bio\.popen\s*\(", re.IGNORECASE),
    re.compile(r"\b(?:ba|z|da|a)?sh\s+-c\b", re.IGNORECASE),
    re.compile(r"\bcmd(?:\.exe)?\s+/c\b", re.IGNORECASE),
    re.compile(r"\bpowershell(?:\.exe)?\b", re.IGNORECASE),
)

_KEY_SPEC_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9+_-]{1,64}$", re.IGNORECASE)
_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(r"\{([A-Za-z0-9_.-]+)\}")

_EXTRA_REDACTION_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("osc_token", re.compile(r"(?i)(OSC7577_TOKEN\s*[:=]\s*)['\"]?[^\s'\"]+['\"]?")),
    ("bearer_token", re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")),
    ("provider_key", re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{12,}\b")),
)


# ---------------------------------------------------------------- enums


class SurfaceOpKind(StrEnum):
    """Typed surface orchestration intents emitted by sandboxed Lua scripts."""

    REGISTER = "register"
    SHOW = "show"
    HIDE = "hide"
    TOGGLE = "toggle"
    HIDE_ALL = "hide_all"
    UPDATE = "update"
    SNAPSHOT = "snapshot"
    RETIRE = "retire"
    APPLY_SCENE = "apply_scene"


# ---------------------------------------------------------------- redaction


def redact_surface_text(text: str) -> tuple[str, tuple[str, ...]]:
    """Scrub secret-shaped strings from diagnostics, traces, and error text."""
    raw = str(text)
    step1, core_kinds = _redact_core_secrets(raw)
    step2, hook_kinds = _hook_redact_text(step1)
    kinds: list[str] = [str(k) for k in core_kinds]
    kinds.extend(str(k) for k in hook_kinds)
    current = step2
    for label, pattern in _EXTRA_REDACTION_PATTERNS:
        if pattern.search(current):
            kinds.append(label)
            if pattern.groups >= 1:
                current = pattern.sub(rf"\1[REDACTED:{label}]", current)
            else:
                current = pattern.sub(f"[REDACTED:{label}]", current)
    return current, tuple(dict.fromkeys(kinds))


def redact_surface_mapping(
    data: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
    """Omit sensitive keys and scrub secret-shaped values recursively."""
    safe_map, omitted, hook_kinds = _hook_redact_mapping(data)
    all_kinds: list[str] = list(hook_kinds)

    def _scrub(value: Any) -> Any:
        if isinstance(value, str):
            cleaned, kinds = redact_surface_text(value)
            all_kinds.extend(kinds)
            return cleaned
        if isinstance(value, Mapping):
            return {str(k): _scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_scrub(item) for item in value]
        if isinstance(value, tuple):
            return [_scrub(item) for item in value]
        return value

    scrubbed = _scrub(safe_map)
    assert isinstance(scrubbed, dict)
    return scrubbed, omitted, tuple(dict.fromkeys(all_kinds))


# ---------------------------------------------------------------- errors


class SurfaceLuaError(RuntimeError):
    """Base typed error for sandboxed Lua surface orchestration."""

    default_code: str = "surface_lua_error"
    default_stage: str = "lua_sandbox"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        stage: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        safe_detail, _ = redact_surface_text(detail)
        safe_details: dict[str, Any] = {}
        if details:
            safe_details, _, _ = redact_surface_mapping(details)
        super().__init__(safe_detail)
        self.code = code or self.default_code
        self.stage = stage or self.default_stage
        self.detail = safe_detail
        self.details = safe_details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "stage": self.stage,
            "detail": self.detail,
        }
        if self.details:
            payload["details"] = copy.deepcopy(self.details)
        return payload


class LuaSyntaxError(SurfaceLuaError):
    """Raised when a Lua script fails `luac -p` or Lua parser validation."""

    default_code = "lua_syntax_error"
    default_stage = "syntax"


class LuaSandboxError(SurfaceLuaError):
    """Raised when sandbox execution fails or a blocked escape is attempted."""

    default_code = "lua_sandbox_error"
    default_stage = "sandbox"


class LuaFuelExceededError(LuaSandboxError):
    """Raised when a Lua script exceeds its instruction fuel budget."""

    default_code = "lua_fuel_exceeded"
    default_stage = "fuel"

    def __init__(
        self,
        detail: str,
        *,
        max_instructions: int | None = None,
        instructions_used: int | None = None,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        if max_instructions is not None:
            merged["max_instructions"] = max_instructions
        if instructions_used is not None:
            merged["instructions_used"] = instructions_used
        super().__init__(detail, code=code or self.default_code, details=merged)
        self.max_instructions = max_instructions
        self.instructions_used = instructions_used


class LuaTimeoutError(LuaFuelExceededError):
    """Raised when the isolated Lua subprocess exceeds its wall-clock timeout."""

    default_code = "lua_timeout"


class LuaRuntimeError(SurfaceLuaError):
    """Raised when user Lua code raises a runtime error inside the sandbox."""

    default_code = "lua_runtime_error"
    default_stage = "runtime"


class LuaPolicyRefusal(SurfaceLuaError):
    """Raised when Lua orchestration violates orchestration-only policy guardrails."""

    default_code = "lua_policy_refused"
    default_stage = "policy"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        op: SurfaceOp | None = None,
        hook_id: str | None = None,
        trace: LuaDispatchTrace | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        if hook_id is not None:
            merged["hook_id"] = hook_id
        if op is not None:
            merged["op"] = op.to_redacted_dict()
        super().__init__(detail, code=code or self.default_code, details=merged)
        self.op = op
        self.hook_id = hook_id
        self.trace = trace


# ---------------------------------------------------------------- models


def compute_script_sha256(text: str | bytes) -> str:
    """Return the canonical lowercase SHA-256 hex digest of a Lua script."""
    raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    return hashlib.sha256(raw).hexdigest()


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in text)


def _require_non_empty_str(value: Any, field_name: str, *, allow_newlines: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SurfaceLuaError(f"{field_name} must be a non-empty string", code="invalid_argument")
    cleaned = value.strip()
    if not allow_newlines and _has_control_chars(cleaned):
        raise SurfaceLuaError(
            f"{field_name} contains disallowed control characters",
            code="invalid_argument",
        )
    return cleaned


def _coerce_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return copy.deepcopy(dict(value))
    # Empty Lua tables serialize as {} or [] depending on context; accept empty list as empty dict.
    if isinstance(value, list) and len(value) == 0:
        return {}
    return {}


def _coerce_str_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if isinstance(item, str) and item.strip())
    if isinstance(value, Mapping) and len(value) == 0:
        return ()
    return ()


@dataclass(frozen=True, slots=True)
class LuaSyntaxCheckResult:
    """Result of pre-validating Lua script syntax via `luac -p`."""

    available: bool
    ok: bool
    luac_path: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "ok": self.ok,
            "luac_path": self.luac_path,
            "error": redact_surface_text(self.error)[0] if self.error else None,
        }


@dataclass(frozen=True, slots=True)
class LuaScriptSource:
    """Named Lua orchestration script with provenance origin and exact SHA-256."""

    name: str
    source: str
    origin: Literal["pack", "user", "project", "inline"] = "inline"
    path: str | None = None
    sha256: str = ""

    def __post_init__(self) -> None:
        cleaned_name = _require_non_empty_str(self.name, "script name")
        object.__setattr__(self, "name", cleaned_name)
        if not isinstance(self.source, str):
            raise SurfaceLuaError("Lua script source must be a string", code="invalid_script")
        encoded = self.source.encode("utf-8")
        if len(encoded) > MAX_SCRIPT_BYTES:
            raise SurfaceLuaError(
                f"Lua script {cleaned_name!r} exceeds maximum size of {MAX_SCRIPT_BYTES} bytes",
                code="script_too_large",
            )
        if "\x00" in self.source or encoded.lstrip(b"\xef\xbb\xbf").startswith(b"\x1bLua"):
            raise LuaSandboxError(
                f"Lua script {cleaned_name!r} must be UTF-8 text (binary bytecode is forbidden)",
                code="bytecode_forbidden",
            )
        digest = hashlib.sha256(encoded).hexdigest()
        if self.sha256 and not hmac.compare_digest(self.sha256.lower(), digest):
            raise SurfaceLuaError(
                f"Lua script {cleaned_name!r} SHA-256 mismatch",
                code="sha256_mismatch",
            )
        object.__setattr__(self, "sha256", digest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "origin": self.origin,
            "path": self.path,
            "sha256": self.sha256,
            "bytes": len(self.source.encode("utf-8")),
        }


@dataclass(frozen=True, slots=True)
class SkippedScriptSource:
    """Audit record explaining why an override script was not loaded."""

    name: str
    origin: Literal["pack", "user", "project"]
    reason: str
    path: str | None = None
    actual_sha256: str | None = None
    expected_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "origin": self.origin,
            "reason": self.reason,
            "path": self.path,
            "actual_sha256": self.actual_sha256,
            "expected_sha256": self.expected_sha256,
        }


@dataclass(frozen=True, slots=True)
class LoadedOrchestrationSources:
    """Result of resolving pack, user, and optional repo-local Lua orchestration sources."""

    scripts: tuple[LuaScriptSource, ...]
    skipped: tuple[SkippedScriptSource, ...]
    safe_mode: bool
    project_approved: bool
    project_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "safe_mode": self.safe_mode,
            "project_approved": self.project_approved,
            "project_sha256": self.project_sha256,
            "scripts": [s.to_dict() for s in self.scripts],
            "skipped": [s.to_dict() for s in self.skipped],
        }

    def create_orchestrator(self, **kwargs: Any) -> LuaSurfaceOrchestrator:
        """Instantiate and load a `LuaSurfaceOrchestrator` from these resolved sources."""
        return LuaSurfaceOrchestrator.from_sources(self, **kwargs)


@dataclass(frozen=True, slots=True)
class SurfaceOp:
    """Typed surface intent emitted by sandboxed Lua orchestration."""

    op: SurfaceOpKind
    surface_id: str | None = None
    scene_name: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    source: str = "<script>"
    hook_id: str | None = None

    def __post_init__(self) -> None:
        kind = self.op if isinstance(self.op, SurfaceOpKind) else SurfaceOpKind(str(self.op))
        object.__setattr__(self, "op", kind)
        object.__setattr__(self, "payload", copy.deepcopy(dict(self.payload)))

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_payload, omitted, secret_kinds = redact_surface_mapping(self.payload)
        result: dict[str, Any] = {
            "op": self.op.value,
            "surface_id": self.surface_id,
            "scene_name": self.scene_name,
            "payload": safe_payload,
            "source": self.source,
            "hook_id": self.hook_id,
        }
        if omitted:
            result["omitted_fields"] = list(omitted)
        if secret_kinds:
            result["secret_redactions"] = list(secret_kinds)
        return result

    def to_dict(self, *, redact: bool = True) -> dict[str, Any]:
        if redact:
            return self.to_redacted_dict()
        return {
            "op": self.op.value,
            "surface_id": self.surface_id,
            "scene_name": self.scene_name,
            "payload": copy.deepcopy(dict(self.payload)),
            "source": self.source,
            "hook_id": self.hook_id,
        }


@dataclass(frozen=True, slots=True)
class SceneDeclaration:
    """Named multi-surface scene declared via `synth.scene(name, spec)`."""

    name: str
    visible: tuple[str, ...] = ()
    hidden: tuple[str, ...] = ()
    spec: Mapping[str, Any] = field(default_factory=dict)
    source: str = "<script>"

    def __post_init__(self) -> None:
        object.__setattr__(self, "spec", copy.deepcopy(dict(self.spec)))

    def to_dict(self) -> dict[str, Any]:
        safe_spec, _, _ = redact_surface_mapping(self.spec)
        return {
            "name": self.name,
            "visible": list(self.visible),
            "hidden": list(self.hidden),
            "spec": safe_spec,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class KeybindDeclaration:
    """Portable keybind declared via `synth.keybind(keys, action_or_fn)`."""

    keys: str
    kind: Literal["action", "spec", "callback"]
    action: str | None = None
    spec: Mapping[str, Any] = field(default_factory=dict)
    callback_index: int | None = None
    mode: str | None = None
    description: str = ""
    source: str = "<script>"

    def __post_init__(self) -> None:
        object.__setattr__(self, "spec", copy.deepcopy(dict(self.spec)))

    def to_dict(self) -> dict[str, Any]:
        safe_spec, _, _ = redact_surface_mapping(self.spec)
        return {
            "keys": self.keys,
            "kind": self.kind,
            "action": self.action,
            "spec": safe_spec,
            "callback_index": self.callback_index,
            "mode": self.mode,
            "description": redact_surface_text(self.description)[0],
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class MatchDeclaration:
    """Named predicate rule declared via `synth.match(rule_name, pred_spec)`."""

    name: str
    pred_spec: Mapping[str, Any] = field(default_factory=dict)
    has_callback: bool = False
    source: str = "<script>"

    def __post_init__(self) -> None:
        object.__setattr__(self, "pred_spec", copy.deepcopy(dict(self.pred_spec)))

    def to_dict(self) -> dict[str, Any]:
        safe_pred, _, _ = redact_surface_mapping(self.pred_spec)
        return {
            "name": self.name,
            "pred_spec": safe_pred,
            "has_callback": self.has_callback,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class HookDeclaration:
    """Event hook declared via `synth.on(event_pattern, opts, fn)`."""

    hook_id: str
    pattern: str
    index: int
    cooldown_ms: int = 0
    coalesce_key: str | None = None
    coalesce_window_ms: int | None = None
    max_ops: int | None = None
    match_rule: str | None = None
    priority: int = 0
    source: str = "<script>"

    def to_dict(self) -> dict[str, Any]:
        return {
            "hook_id": self.hook_id,
            "pattern": self.pattern,
            "index": self.index,
            "cooldown_ms": self.cooldown_ms,
            "coalesce_key": self.coalesce_key,
            "coalesce_window_ms": self.coalesce_window_ms,
            "max_ops": self.max_ops,
            "match_rule": self.match_rule,
            "priority": self.priority,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class SurfaceEvent:
    """Normalized local or SEP-3415 MCP event envelope dispatched to Lua hooks."""

    name: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: f"ev-{uuid4().hex[:12]}")
    timestamp_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    server: str | None = None
    event_name: str | None = None
    subscription_id: str | None = None
    cursor: str | None = None
    source: str = "local"
    depth: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _require_non_empty_str(self.name, "event.name"))
        object.__setattr__(self, "event_id", _require_non_empty_str(self.event_id, "event.event_id"))
        if isinstance(self.depth, bool) or not isinstance(self.depth, int) or self.depth < 0:
            raise SurfaceLuaError("event.depth must be a non-negative integer", code="invalid_event")
        if isinstance(self.timestamp_ms, bool) or not isinstance(self.timestamp_ms, int):
            raise SurfaceLuaError("event.timestamp_ms must be an integer", code="invalid_event")
        if not isinstance(self.payload, Mapping):
            raise SurfaceLuaError("event.payload must be a mapping", code="invalid_event")
        object.__setattr__(self, "payload", copy.deepcopy(dict(self.payload)))

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_payload, omitted, secret_kinds = redact_surface_mapping(self.payload)
        return {
            "name": redact_surface_text(self.name)[0],
            "event_id": redact_surface_text(self.event_id)[0],
            "timestamp_ms": self.timestamp_ms,
            "server": redact_surface_text(self.server)[0] if self.server else None,
            "event_name": redact_surface_text(self.event_name)[0] if self.event_name else None,
            "subscription_id": (
                redact_surface_text(self.subscription_id)[0] if self.subscription_id else None
            ),
            "cursor": redact_surface_text(self.cursor)[0] if self.cursor else None,
            "source": self.source,
            "depth": self.depth,
            "payload": safe_payload,
            "omitted_fields": list(omitted),
            "secret_redactions": list(secret_kinds),
        }


@dataclass(frozen=True, slots=True)
class HookEvalRecord:
    """Redacted per-hook decision record for a single event dispatch."""

    hook_id: str
    pattern: str
    outcome: Literal[
        "executed",
        "dry_run",
        "cooldown_skipped",
        "coalesced",
        "match_skipped",
        "refused",
        "failed",
    ]
    reason: str
    op_count: int = 0
    coalesce_key: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hook_id": self.hook_id,
            "pattern": self.pattern,
            "outcome": self.outcome,
            "reason": redact_surface_text(self.reason)[0],
            "op_count": self.op_count,
            "coalesce_key": (
                redact_surface_text(self.coalesce_key)[0] if self.coalesce_key else None
            ),
            "error": redact_surface_text(self.error)[0] if self.error else None,
        }


@dataclass(frozen=True, slots=True)
class LuaDispatchTrace:
    """Strictly redacted execution trace for script load, event dispatch, or dry-run."""

    trace_id: str
    schema_version: str
    event_name: str
    event_id: str
    dry_run: bool
    depth: int
    instructions_used: int
    event_summary: Mapping[str, Any] = field(default_factory=dict)
    evaluations: tuple[HookEvalRecord, ...] = ()
    ops: tuple[dict[str, Any], ...] = ()
    logs: tuple[dict[str, str], ...] = ()
    secret_redactions: tuple[str, ...] = ()
    omitted_fields: tuple[str, ...] = ()
    follow_up_traces: tuple[LuaDispatchTrace, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        safe_summary, summary_omitted, summary_secrets = redact_surface_mapping(self.event_summary)
        all_omitted = tuple(dict.fromkeys([*self.omitted_fields, *summary_omitted]))
        all_secrets = tuple(dict.fromkeys([*self.secret_redactions, *summary_secrets]))
        return {
            "trace_id": self.trace_id,
            "schema_version": self.schema_version,
            "event_name": redact_surface_text(self.event_name)[0],
            "event_id": redact_surface_text(self.event_id)[0],
            "dry_run": self.dry_run,
            "depth": self.depth,
            "instructions_used": self.instructions_used,
            "event_summary": safe_summary,
            "evaluations": [ev.to_dict() for ev in self.evaluations],
            "ops": [copy.deepcopy(op) for op in self.ops],
            "logs": [copy.deepcopy(entry) for entry in self.logs],
            "omitted_fields": list(all_omitted),
            "secret_redactions": list(all_secrets),
            "follow_up_traces": [child.to_dict() for child in self.follow_up_traces],
        }


@dataclass(frozen=True, slots=True)
class LuaOrchestrationPlan:
    """Structured output returned from script evaluation, event dispatch, or keybind trigger."""

    schema_version: str = SCHEMA_VERSION
    dry_run: bool = False
    ops: tuple[SurfaceOp, ...] = ()
    scenes: tuple[SceneDeclaration, ...] = ()
    keybinds: tuple[KeybindDeclaration, ...] = ()
    matches: tuple[MatchDeclaration, ...] = ()
    hooks: tuple[HookDeclaration, ...] = ()
    event: SurfaceEvent | None = None
    trace: LuaDispatchTrace | None = None
    refusals: tuple[dict[str, Any], ...] = ()
    instructions_used: int = 0

    def to_redacted_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dry_run": self.dry_run,
            "ops": [op.to_redacted_dict() for op in self.ops],
            "scenes": [scene.to_dict() for scene in self.scenes],
            "keybinds": [kb.to_dict() for kb in self.keybinds],
            "matches": [m.to_dict() for m in self.matches],
            "hooks": [h.to_dict() for h in self.hooks],
            "event": self.event.to_redacted_dict() if self.event else None,
            "trace": self.trace.to_dict() if self.trace else None,
            "refusals": [redact_surface_mapping(r)[0] for r in self.refusals],
            "instructions_used": self.instructions_used,
        }

    def to_dict(self, *, redact: bool = True) -> dict[str, Any]:
        if redact:
            return self.to_redacted_dict()
        return {
            "schema_version": self.schema_version,
            "dry_run": self.dry_run,
            "ops": [op.to_dict(redact=False) for op in self.ops],
            "scenes": [scene.to_dict() for scene in self.scenes],
            "keybinds": [kb.to_dict() for kb in self.keybinds],
            "matches": [m.to_dict() for m in self.matches],
            "hooks": [h.to_dict() for h in self.hooks],
            "event": self.event.to_redacted_dict() if self.event else None,
            "trace": self.trace.to_dict() if self.trace else None,
            "refusals": [redact_surface_mapping(r)[0] for r in self.refusals],
            "instructions_used": self.instructions_used,
        }


# ---------------------------------------------------------------- source loader (SUB-453 rule)


def _read_regular_script_file(path: Path, *, origin: Literal["pack", "user", "project"]) -> str | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise LuaSandboxError(
            f"{origin} Lua script path {path.name!r} must be a regular file (symlinks refused)",
            code="unsafe_script_path",
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LuaSandboxError(
                f"{origin} Lua script path {path.name!r} must not be a symlink",
                code="unsafe_script_path",
            ) from exc
        raise SurfaceLuaError(f"Failed to read {origin} Lua script {path.name!r}: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(MAX_SCRIPT_BYTES + 1)
    if len(raw) > MAX_SCRIPT_BYTES:
        raise SurfaceLuaError(
            f"{origin} Lua script {path.name!r} exceeds maximum size of {MAX_SCRIPT_BYTES} bytes",
            code="script_too_large",
        )
    if raw.lstrip(b"\xef\xbb\xbf").startswith(b"\x1bLua") or b"\x00" in raw:
        raise LuaSandboxError(
            f"{origin} Lua script {path.name!r} must be UTF-8 text (binary bytecode is forbidden)",
            code="bytecode_forbidden",
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LuaSyntaxError(f"{origin} Lua script {path.name!r} is not valid UTF-8: {exc}") from exc


def _resolve_script_entry(
    entry: LuaScriptSource | Path | tuple[str, str] | str,
    *,
    origin: Literal["pack", "user", "project"],
    default_name: str,
) -> tuple[LuaScriptSource | None, SkippedScriptSource | None]:
    if isinstance(entry, LuaScriptSource):
        return (
            LuaScriptSource(
                name=entry.name,
                source=entry.source,
                origin=origin,
                path=entry.path,
                sha256=entry.sha256,
            ),
            None,
        )
    if isinstance(entry, Path):
        text = _read_regular_script_file(entry, origin=origin)
        if text is None:
            return None, SkippedScriptSource(
                name=entry.name,
                origin=origin,
                reason="missing_file",
                path=str(entry),
            )
        return (
            LuaScriptSource(
                name=entry.name,
                source=text,
                origin=origin,
                path=str(entry),
            ),
            None,
        )
    if isinstance(entry, tuple) and len(entry) == 2:
        name, source = entry
        return LuaScriptSource(name=str(name), source=str(source), origin=origin), None
    if isinstance(entry, str):
        return LuaScriptSource(name=default_name, source=entry, origin=origin), None
    raise SurfaceLuaError(
        f"Unsupported {origin} Lua script input type: {type(entry).__name__}",
        code="invalid_script",
    )


def load_orchestration_sources(
    pack_scripts: Sequence[LuaScriptSource | Path | tuple[str, str] | str] = (),
    user_script: LuaScriptSource | Path | tuple[str, str] | str | None = None,
    project_script: LuaScriptSource | Path | tuple[str, str] | str | None = None,
    *,
    approved_project_sha256: str | None = None,
    safe_mode: bool = False,
) -> LoadedOrchestrationSources:
    """Resolve pack, user, and optional repo-local Lua scripts with SUB-453 trust boundaries.

    Rules enforced:
    - Pack scripts always load in declared order.
    - When `safe_mode=True`, ALL user and project override scripts are skipped even if
      `approved_project_sha256` matches.
    - When `safe_mode=False`, `user_script` loads normally, while `project_script`
      (e.g. `.synth-code/panels.lua`) is **default-off** and skipped unless its exact
      SHA-256 hex digest matches `approved_project_sha256`.
    """
    loaded: list[LuaScriptSource] = []
    skipped: list[SkippedScriptSource] = []

    for idx, entry in enumerate(pack_scripts, start=1):
        resolved, skip = _resolve_script_entry(
            entry, origin="pack", default_name=f"pack_{idx}.lua"
        )
        if resolved is not None:
            loaded.append(resolved)
        elif skip is not None:
            skipped.append(skip)

    if user_script is not None:
        if safe_mode:
            name = (
                user_script.name
                if isinstance(user_script, (LuaScriptSource, Path))
                else (user_script[0] if isinstance(user_script, tuple) else "user.lua")
            )
            path_str = (
                str(user_script)
                if isinstance(user_script, Path)
                else (user_script.path if isinstance(user_script, LuaScriptSource) else None)
            )
            skipped.append(
                SkippedScriptSource(
                    name=str(name),
                    origin="user",
                    reason="safe_mode",
                    path=path_str,
                )
            )
        else:
            resolved_user, skip_user = _resolve_script_entry(
                user_script, origin="user", default_name="user.lua"
            )
            if resolved_user is not None:
                loaded.append(resolved_user)
            elif skip_user is not None:
                skipped.append(skip_user)

    project_approved = False
    project_sha256: str | None = None
    if project_script is not None:
        resolved_proj, skip_proj = _resolve_script_entry(
            project_script, origin="project", default_name=".synth-code/panels.lua"
        )
        if skip_proj is not None:
            skipped.append(skip_proj)
        elif resolved_proj is not None:
            project_sha256 = resolved_proj.sha256
            expected = (
                approved_project_sha256.strip().lower()
                if isinstance(approved_project_sha256, str) and approved_project_sha256.strip()
                else None
            )
            if safe_mode:
                skipped.append(
                    SkippedScriptSource(
                        name=resolved_proj.name,
                        origin="project",
                        reason="safe_mode",
                        path=resolved_proj.path,
                        actual_sha256=resolved_proj.sha256,
                        expected_sha256=expected,
                    )
                )
            elif expected is None or not _SHA256_HEX_RE.match(expected):
                skipped.append(
                    SkippedScriptSource(
                        name=resolved_proj.name,
                        origin="project",
                        reason="project_override_unapproved",
                        path=resolved_proj.path,
                        actual_sha256=resolved_proj.sha256,
                        expected_sha256=expected,
                    )
                )
            elif not hmac.compare_digest(resolved_proj.sha256, expected):
                skipped.append(
                    SkippedScriptSource(
                        name=resolved_proj.name,
                        origin="project",
                        reason="project_sha256_mismatch",
                        path=resolved_proj.path,
                        actual_sha256=resolved_proj.sha256,
                        expected_sha256=expected,
                    )
                )
            else:
                project_approved = True
                loaded.append(resolved_proj)

    return LoadedOrchestrationSources(
        scripts=tuple(loaded),
        skipped=tuple(skipped),
        safe_mode=bool(safe_mode),
        project_approved=project_approved,
        project_sha256=project_sha256,
    )


# ---------------------------------------------------------------- subprocess env & luac


def _build_scrubbed_env() -> dict[str, str]:
    """Minimal isolated environment with zero secrets, zero API keys, and zero Lua init vars."""
    return {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "LANG": "C",
    }


def _find_binary(explicit: str | None, name: str) -> str | None:
    if explicit:
        return explicit
    found = shutil.which(name)
    if found:
        return found
    for candidate in (f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}", f"/usr/bin/{name}"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def verify_lua_syntax(
    script_text: str,
    *,
    source_name: str = "<script>",
    luac_bin: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> LuaSyntaxCheckResult:
    """Pre-validate Lua script syntax via `luac -p` when `luac` is installed."""
    if not isinstance(script_text, str):
        raise LuaSyntaxError("Lua script must be a string")
    encoded = script_text.encode("utf-8")
    if encoded.startswith(b"\x1bLua") or b"\x00" in encoded:
        raise LuaSandboxError(
            f"Lua script {source_name!r} must be UTF-8 text (binary bytecode is forbidden)",
            code="bytecode_forbidden",
        )
    resolved_luac = _find_binary(luac_bin, "luac")
    if not resolved_luac:
        return LuaSyntaxCheckResult(available=False, ok=True, luac_path=None, error=None)

    with tempfile.TemporaryDirectory(prefix="synth-lua-chk-") as tmp_dir:
        os.chmod(tmp_dir, 0o700)
        safe_fname = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(source_name).name or "script.lua")
        if not safe_fname.endswith(".lua"):
            safe_fname = f"{safe_fname}.lua"
        script_path = Path(tmp_dir) / safe_fname
        fd = os.open(script_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
        try:
            proc = subprocess.run(
                [resolved_luac, "-p", str(script_path)],
                capture_output=True,
                text=True,
                cwd=tmp_dir,
                env=_build_scrubbed_env(),
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LuaTimeoutError(
                f"luac -p timed out while checking {source_name!r}",
                details={"source": source_name},
            ) from exc
        except OSError as exc:
            raise LuaSandboxError(
                f"Failed to invoke luac -p for {source_name!r}: {exc}",
                details={"source": source_name},
            ) from exc

    if proc.returncode != 0:
        err_text, _ = redact_surface_text(proc.stderr.strip() or proc.stdout.strip() or "syntax error")
        raise LuaSyntaxError(
            f"luac -p rejected {source_name!r}: {err_text}",
            details={"source": source_name, "returncode": proc.returncode},
        )
    return LuaSyntaxCheckResult(available=True, ok=True, luac_path=resolved_luac, error=None)


# ---------------------------------------------------------------- policy enforcement


def _validate_policy_tree(
    value: Any,
    *,
    path: str,
    op: SurfaceOp | None,
    hook_id: str | None,
) -> None:
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            norm_key = key.strip().lower().replace("-", "_")
            child_path = f"{path}.{key}" if path else key

            if norm_key in _TRUST_STATE_KEYS:
                if isinstance(item, str):
                    norm_val = item.strip().lower()
                    if norm_val in FORBIDDEN_TRUST_STATES or norm_val not in ALLOWED_ORCHESTRATION_TRUST_STATES:
                        raise LuaPolicyRefusal(
                            f"Lua orchestration may not set {child_path!r} to {item!r}; "
                            f"allowed orchestration states: {sorted(ALLOWED_ORCHESTRATION_TRUST_STATES)}",
                            code="trust_escalation_refused",
                            op=op,
                            hook_id=hook_id,
                            details={"field": child_path, "attempted_value": item},
                        )
                elif item is not None:
                    raise LuaPolicyRefusal(
                        f"Lua orchestration field {child_path!r} must be a non-authoritative trust string",
                        code="trust_escalation_refused",
                        op=op,
                        hook_id=hook_id,
                        details={"field": child_path},
                    )

            if norm_key in _FORBIDDEN_SPEND_KEYS:
                raise LuaPolicyRefusal(
                    f"Lua orchestration cannot grant spend or mutate budgets ({child_path!r})",
                    code="spend_grant_refused",
                    op=op,
                    hook_id=hook_id,
                    details={"field": child_path},
                )

            if norm_key in _FORBIDDEN_AUTHORITY_KEYS:
                raise LuaPolicyRefusal(
                    f"Lua orchestration cannot escalate authority or permissions ({child_path!r})",
                    code="authority_escalation_refused",
                    op=op,
                    hook_id=hook_id,
                    details={"field": child_path},
                )

            if norm_key in _FORBIDDEN_SHELL_KEYS:
                raise LuaPolicyRefusal(
                    f"Lua orchestration cannot execute shell commands ({child_path!r})",
                    code="shell_exec_refused",
                    op=op,
                    hook_id=hook_id,
                    details={"field": child_path},
                )

            if norm_key in {"action", "op", "tool", "method", "kind"} and isinstance(item, str):
                norm_item = item.strip().lower()
                if norm_item in _FORBIDDEN_ACTION_VALUES or norm_item == "shell":
                    code = (
                        "spend_grant_refused"
                        if "spend" in norm_item or "budget" in norm_item
                        else (
                            "shell_exec_refused"
                            if any(tok in norm_item for tok in ("shell", "exec", "command", "popen"))
                            else "authority_escalation_refused"
                        )
                    )
                    raise LuaPolicyRefusal(
                        f"Lua orchestration refused forbidden action/kind {item!r} at {child_path!r}",
                        code=code,
                        op=op,
                        hook_id=hook_id,
                        details={"field": child_path, "attempted_value": item},
                    )

            _validate_policy_tree(item, path=child_path, op=op, hook_id=hook_id)
        return

    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _validate_policy_tree(item, path=f"{path}[{idx}]", op=op, hook_id=hook_id)
        return

    if isinstance(value, str):
        for pattern in _SHELL_INJECTION_PATTERNS:
            if pattern.search(value):
                raise LuaPolicyRefusal(
                    f"Lua orchestration refused shell execution pattern at {path!r}",
                    code="shell_exec_refused",
                    op=op,
                    hook_id=hook_id,
                    details={"field": path},
                )


def _validate_surface_op_policy(op: SurfaceOp) -> None:
    if op.op.value not in ALLOWED_SURFACE_OPS:
        raise LuaPolicyRefusal(
            f"Unsupported surface orchestration op {op.op.value!r}",
            code="invalid_op",
            op=op,
            hook_id=op.hook_id,
        )
    if op.op in {
        SurfaceOpKind.SHOW,
        SurfaceOpKind.HIDE,
        SurfaceOpKind.TOGGLE,
        SurfaceOpKind.UPDATE,
        SurfaceOpKind.SNAPSHOT,
        SurfaceOpKind.RETIRE,
    } and (not op.surface_id or not op.surface_id.strip()):
        raise LuaPolicyRefusal(
            f"Surface op {op.op.value!r} requires a non-empty surface_id",
            code="invalid_op",
            op=op,
            hook_id=op.hook_id,
        )
    if op.op is SurfaceOpKind.APPLY_SCENE and (not op.scene_name or not op.scene_name.strip()):
        raise LuaPolicyRefusal(
            "Surface op 'apply_scene' requires a non-empty scene_name",
            code="invalid_op",
            op=op,
            hook_id=op.hook_id,
        )
    _validate_policy_tree(op.payload, path=op.op.value, op=op, hook_id=op.hook_id)


def _validate_scene_policy(scene: SceneDeclaration) -> None:
    _validate_policy_tree(scene.spec, path=f"scene:{scene.name}", op=None, hook_id=None)


# ---------------------------------------------------------------- matcher & coalesce helpers


def _pattern_matches(pattern: str, event_name: str) -> bool:
    if pattern == "*" or pattern == event_name:
        return True
    return fnmatch.fnmatchcase(event_name, pattern)


def _lookup_dotted_path(mapping: Mapping[str, Any], dotted: str) -> Any:
    current: Any = mapping
    for part in dotted.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return None
    return current


def _resolve_coalesce_key(template: str | None, event: SurfaceEvent) -> str | None:
    if not template:
        return None
    context: dict[str, Any] = {
        "name": event.name,
        "event_id": event.event_id,
        "server": event.server or "",
        "event_name": event.event_name or "",
        "source": event.source,
        "payload": event.payload,
    }
    if "{" in template and "}" in template:
        def _sub(match: re.Match[str]) -> str:
            key = match.group(1)
            val = _lookup_dotted_path(context, key)
            if val is None and key in event.payload:
                val = event.payload[key]
            return "" if val is None else str(val)

        return _PLACEHOLDER_RE.sub(_sub, template)
    if template in event.payload and event.payload[template] is not None:
        return f"{template}={event.payload[template]}"
    dotted_val = _lookup_dotted_path(context, template)
    if dotted_val is not None and not isinstance(dotted_val, Mapping):
        return f"{template}={dotted_val}"
    return template


def _is_path_under(candidate: str, root: str) -> bool:
    if not candidate or not root:
        return False
    norm_cand = os.path.normpath(candidate)
    norm_root = os.path.normpath(root)
    if ".." in Path(candidate).parts or ".." in Path(root).parts:
        return False
    return norm_cand == norm_root or norm_cand.startswith(norm_root.rstrip("/") + "/")


def _evaluate_match_spec(
    match_decl: MatchDeclaration,
    event: SurfaceEvent,
    state: Mapping[str, Any],
) -> bool:
    spec = match_decl.pred_spec
    if not spec:
        return True

    ev_pat = spec.get("event") or spec.get("pattern")
    if isinstance(ev_pat, str) and not _pattern_matches(ev_pat, event.name):
        return False

    server_pat = spec.get("server")
    if isinstance(server_pat, str) and (not event.server or not _pattern_matches(server_pat, event.server)):
        return False

    under = spec.get("under") or spec.get("path_under")
    if isinstance(under, str):
        target_path = event.payload.get("path") or event.payload.get("target")
        if not isinstance(target_path, str) or not _is_path_under(target_path, under):
            return False

    req_kind = spec.get("surface_kind")
    if isinstance(req_kind, str):
        ev_kind = event.payload.get("kind") or event.payload.get("surface_kind")
        if ev_kind is None:
            sid = event.payload.get("surface_id") or event.payload.get("panel_id")
            surfaces = state.get("surfaces") if isinstance(state, Mapping) else None
            if isinstance(surfaces, Mapping) and isinstance(sid, str):
                surf_info = surfaces.get(sid)
                if isinstance(surf_info, Mapping):
                    ev_kind = surf_info.get("kind")
        if ev_kind != req_kind:
            return False

    req_tags = spec.get("tags")
    if isinstance(req_tags, (list, tuple)) and req_tags:
        ev_tags = event.payload.get("tags")
        if not isinstance(ev_tags, (list, tuple)):
            return False
        ev_tag_set = {str(t) for t in ev_tags}
        if not all(str(t) in ev_tag_set for t in req_tags):
            return False

    equals = spec.get("equals") or spec.get("field_equals")
    if isinstance(equals, Mapping):
        for field_key, expected_val in equals.items():
            actual = _lookup_dotted_path(event.payload, str(field_key))
            if actual != expected_val:
                return False

    return True


# ---------------------------------------------------------------- Lua sandbox harness


_LUA_SANDBOX_HARNESS: Final[str] = r"""
-- Synth Code hardened Lua 5.x surface orchestration sandbox harness.
-- Host captures required primitives as locals BEFORE stripping globals from _G.

local host_io_stdin = io.stdin
local host_io_stdout = io.stdout
local host_os_clock = os.clock
local host_os_difftime = os.difftime
local host_debug_sethook = debug.sethook
local host_debug_getmetatable = debug.getmetatable
local host_load = load
local host_pcall = pcall
local host_xpcall = xpcall
local host_error = error
local host_type = type
local host_pairs = pairs
local host_ipairs = ipairs
local host_next = next
local host_tostring = tostring
local host_tonumber = tonumber
local host_select = select
local host_assert = assert
local host_rawget = rawget
local host_rawset = rawset
local host_rawequal = rawequal
local host_rawlen = rawlen
local host_setmetatable = setmetatable
local host_getmetatable = getmetatable
local host_math = math
local host_string = string
local host_table = table
local host_utf8 = utf8
local host_table_pack = table.pack
local host_table_unpack = table.unpack or unpack

-- Strip every privileged library from the real global table immediately.
io = nil
os = nil
package = nil
require = nil
dofile = nil
loadfile = nil
load = nil
loadstring = nil
debug = nil
collectgarbage = nil

-- Minimal self-contained JSON decoder & encoder (pure Lua 5.x, zero external deps).
local json = {}

do
  local escape_char_map = {
    ["\\"] = "\\\\",
    ['"'] = '\\"',
    ["\b"] = "\\b",
    ["\f"] = "\\f",
    ["\n"] = "\\n",
    ["\r"] = "\\r",
    ["\t"] = "\\t",
  }
  local function escape_char(c)
    return escape_char_map[c] or host_string.format("\\u%04x", host_string.byte(c))
  end

  local function is_array(tbl)
    local max_i = 0
    local count = 0
    for k, _ in host_pairs(tbl) do
      if host_type(k) ~= "number" or k < 1 or host_math.floor(k) ~= k then
        return false, 0
      end
      if k > max_i then max_i = k end
      count = count + 1
    end
    if count == 0 then
      return false, 0
    end
    return max_i == count, max_i
  end

  local function encode_value(val, seen, depth)
    if depth > 24 then
      host_error("JSON nesting depth limit exceeded", 0)
    end
    local t = host_type(val)
    if val == nil then
      return "null"
    elseif t == "boolean" then
      return val and "true" or "false"
    elseif t == "number" then
      if val ~= val or val == host_math.huge or val == -host_math.huge then
        return "null"
      end
      if host_math.type and host_math.type(val) == "integer" then
        return host_string.format("%d", val)
      end
      return host_tostring(val)
    elseif t == "string" then
      if host_utf8 and host_utf8.len and host_utf8.len(val) == nil then
        return '"' .. host_string.gsub(val, '[%z\1-\31\127-\255\\"]', escape_char) .. '"'
      end
      return '"' .. host_string.gsub(val, '[%z\1-\31\\"]', escape_char) .. '"'
    elseif t == "table" then
      if seen[val] then
        host_error("circular table reference in Lua payload", 0)
      end
      seen[val] = true
      local arr, arr_len = is_array(val)
      local out = {}
      if arr then
        for i = 1, arr_len do
          out[i] = encode_value(host_rawget(val, i), seen, depth + 1)
        end
        seen[val] = nil
        return "[" .. host_table.concat(out, ",") .. "]"
      else
        local keys = {}
        for k, _ in host_pairs(val) do
          keys[#keys + 1] = host_tostring(k)
        end
        host_table.sort(keys)
        local key_map = {}
        for k, v in host_pairs(val) do
          key_map[host_tostring(k)] = v
        end
        for i = 1, #keys do
          local k = keys[i]
          local v = key_map[k]
          if host_type(v) ~= "function" and host_type(v) ~= "thread" and host_type(v) ~= "userdata" then
            out[#out + 1] = encode_value(k, seen, depth + 1) .. ":" .. encode_value(v, seen, depth + 1)
          end
        end
        seen[val] = nil
        return "{" .. host_table.concat(out, ",") .. "}"
      end
    else
      return "null"
    end
  end

  function json.encode(val)
    return encode_value(val, {}, 0)
  end

  local function skip_ws(str, idx)
    local _, next_i = host_string.find(str, "^[ \t\r\n]*", idx)
    return (next_i or idx - 1) + 1
  end

  local parse_value

  local function parse_string(str, idx)
    idx = idx + 1
    local parts = {}
    local len = #str
    while idx <= len do
      local ch = host_string.sub(str, idx, idx)
      if ch == '"' then
        return host_table.concat(parts), idx + 1
      elseif ch == "\\" then
        idx = idx + 1
        local esc = host_string.sub(str, idx, idx)
        if esc == '"' or esc == "\\" or esc == "/" then
          parts[#parts + 1] = esc
          idx = idx + 1
        elseif esc == "b" then parts[#parts + 1] = "\b"; idx = idx + 1
        elseif esc == "f" then parts[#parts + 1] = "\f"; idx = idx + 1
        elseif esc == "n" then parts[#parts + 1] = "\n"; idx = idx + 1
        elseif esc == "r" then parts[#parts + 1] = "\r"; idx = idx + 1
        elseif esc == "t" then parts[#parts + 1] = "\t"; idx = idx + 1
        elseif esc == "u" then
          local hex = host_string.sub(str, idx + 1, idx + 4)
          local code = host_tonumber(hex, 16)
          if not code then host_error("invalid unicode escape", 0) end
          idx = idx + 5
          if host_utf8 and host_utf8.char then
            if code >= 0xD800 and code <= 0xDBFF and host_string.sub(str, idx, idx + 1) == "\\u" then
              local low_hex = host_string.sub(str, idx + 2, idx + 5)
              local low = host_tonumber(low_hex, 16)
              if low and low >= 0xDC00 and low <= 0xDFFF then
                code = 0x10000 + ((code - 0xD800) * 0x400) + (low - 0xDC00)
                idx = idx + 6
              end
            end
            parts[#parts + 1] = host_utf8.char(code)
          else
            parts[#parts + 1] = code < 128 and host_string.char(code) or "?"
          end
        else
          host_error("invalid escape sequence in JSON", 0)
        end
      else
        parts[#parts + 1] = ch
        idx = idx + 1
      end
    end
    host_error("unterminated JSON string", 0)
  end

  local function parse_number(str, idx)
    local s, e = host_string.find(str, "^-?%d+%.?%d*[eE]?[+-]?%d*", idx)
    if not s then host_error("invalid JSON number", 0) end
    local num = host_tonumber(host_string.sub(str, s, e))
    if not num then host_error("invalid JSON number", 0) end
    return num, e + 1
  end

  local function parse_array(str, idx)
    idx = skip_ws(str, idx + 1)
    local arr = {}
    if host_string.sub(str, idx, idx) == "]" then
      return arr, idx + 1
    end
    local n = 0
    while true do
      local val
      val, idx = parse_value(str, idx)
      n = n + 1
      arr[n] = val
      idx = skip_ws(str, idx)
      local ch = host_string.sub(str, idx, idx)
      if ch == "]" then
        return arr, idx + 1
      elseif ch ~= "," then
        host_error("expected ',' or ']' in JSON array", 0)
      end
      idx = skip_ws(str, idx + 1)
    end
  end

  local function parse_object(str, idx)
    idx = skip_ws(str, idx + 1)
    local obj = {}
    if host_string.sub(str, idx, idx) == "}" then
      return obj, idx + 1
    end
    while true do
      if host_string.sub(str, idx, idx) ~= '"' then
        host_error("expected string key in JSON object", 0)
      end
      local key
      key, idx = parse_string(str, idx)
      idx = skip_ws(str, idx)
      if host_string.sub(str, idx, idx) ~= ":" then
        host_error("expected ':' after JSON object key", 0)
      end
      idx = skip_ws(str, idx + 1)
      local val
      val, idx = parse_value(str, idx)
      obj[key] = val
      idx = skip_ws(str, idx)
      local ch = host_string.sub(str, idx, idx)
      if ch == "}" then
        return obj, idx + 1
      elseif ch ~= "," then
        host_error("expected ',' or '}' in JSON object", 0)
      end
      idx = skip_ws(str, idx + 1)
    end
  end

  parse_value = function(str, idx)
    idx = skip_ws(str, idx)
    local ch = host_string.sub(str, idx, idx)
    if ch == '"' then
      return parse_string(str, idx)
    elseif ch == "{" then
      return parse_object(str, idx)
    elseif ch == "[" then
      return parse_array(str, idx)
    elseif host_string.sub(str, idx, idx + 3) == "true" then
      return true, idx + 4
    elseif host_string.sub(str, idx, idx + 4) == "false" then
      return false, idx + 5
    elseif host_string.sub(str, idx, idx + 3) == "null" then
      return nil, idx + 4
    else
      return parse_number(str, idx)
    end
  end

  function json.decode(str)
    local val, _ = parse_value(str, 1)
    return val
  end
end

local function write_response(resp)
  local encoded = json.encode(resp)
  if #encoded > 2097152 then
    encoded = json.encode({
      ok = false,
      error_kind = "sandbox",
      error = "Lua sandbox response exceeded output byte limit",
    })
  end
  host_io_stdout:write(encoded)
  host_io_stdout:flush()
end

local raw_input = host_io_stdin:read("*a")
local ok_req, req = host_pcall(json.decode, raw_input or "{}")
if not ok_req or host_type(req) ~= "table" then
  write_response({ ok = false, error_kind = "sandbox", error = "invalid harness request JSON" })
  return
end

-- Shallow copy pure stdlib tables & harden string metatable.
local function shallow_copy(src, skip_keys)
  local dst = {}
  if host_type(src) ~= "table" then return dst end
  for k, v in host_pairs(src) do
    if not (skip_keys and skip_keys[k]) then
      dst[k] = v
    end
  end
  return dst
end

local safe_string = shallow_copy(host_string, { dump = true })
local raw_string_rep = host_string.rep
safe_string.rep = function(s, n, sep)
  s = host_tostring(s)
  sep = sep and host_tostring(sep) or ""
  local num = host_tonumber(n)
  if host_type(num) ~= "number" or num ~= num or num == host_math.huge or num == -host_math.huge then
    host_error("string.rep count must be a finite number", 0)
  end
  num = host_math.floor(num)
  if num > 0 then
    if num > 1048576 then
      host_error("string.rep output exceeds sandbox limit (65536 bytes)", 0)
    end
    local total = (#s * num) + (#sep * host_math.max(0, num - 1))
    if total > 65536 then
      host_error("string.rep output exceeds sandbox limit (65536 bytes)", 0)
    end
  end
  return raw_string_rep(s, num, sep)
end

local function lock_readonly(tbl, label)
  return host_setmetatable({}, {
    __index = tbl,
    __newindex = function()
      host_error("cannot mutate read-only sandbox table: " .. label, 0)
    end,
    __metatable = "locked",
  })
end

local locked_string = lock_readonly(safe_string, "string")
local smt = host_debug_getmetatable("")
if host_type(smt) == "table" then
  smt.__index = locked_string
  smt.__metatable = "locked"
end

local safe_table = shallow_copy(host_table, nil)
local safe_math = shallow_copy(host_math, nil)
local safe_utf8 = host_utf8 and shallow_copy(host_utf8, nil) or nil
local safe_os = {
  clock = host_os_clock,
  difftime = host_os_difftime,
}

-- Deep clone helper for capturing Lua arguments into plain tables safely.
local function clone_plain(val, seen, depth)
  if depth > 16 then
    host_error("payload nesting depth exceeded", 0)
  end
  local t = host_type(val)
  if val == nil or t == "boolean" or t == "number" or t == "string" then
    return val
  end
  if t ~= "table" then
    return nil
  end
  if seen[val] then
    host_error("circular table reference in surface op payload", 0)
  end
  seen[val] = true
  local out = {}
  for k, v in host_pairs(val) do
    local kt = host_type(k)
    if kt == "string" or kt == "number" then
      local cloned = clone_plain(v, seen, depth + 1)
      if cloned ~= nil then
        out[k] = cloned
      end
    end
  end
  seen[val] = nil
  return out
end

-- Fuel accounting & protected pcall/xpcall so fuel exhaustion cannot be swallowed.
local FUEL_SENTINEL = "__SYNTH_LUA_FUEL_EXCEEDED__"
local fuel_limit = host_tonumber(req.max_instructions) or 100000
if fuel_limit < 100 then fuel_limit = 100 end
local hook_step = host_math.min(1000, host_math.max(10, host_math.floor(fuel_limit / 20)))
local instructions_used = 0
local fuel_exceeded = false

local function fuel_hook()
  instructions_used = instructions_used + hook_step
  if fuel_exceeded or instructions_used >= fuel_limit then
    fuel_exceeded = true
    host_error(FUEL_SENTINEL, 0)
  end
end

local function safe_pcall(fn, ...)
  local res = host_table_pack(host_pcall(fn, ...))
  if fuel_exceeded then
    host_error(FUEL_SENTINEL, 0)
  end
  return host_table_unpack(res, 1, res.n)
end

local function safe_xpcall(fn, msgh, ...)
  local wrapped = msgh
  if host_type(msgh) == "function" then
    wrapped = function(err)
      if fuel_exceeded or err == FUEL_SENTINEL then
        return FUEL_SENTINEL
      end
      return msgh(err)
    end
  end
  local res = host_table_pack(host_xpcall(fn, wrapped, ...))
  if fuel_exceeded then
    host_error(FUEL_SENTINEL, 0)
  end
  return host_table_unpack(res, 1, res.n)
end

-- State captured across script registration and event/keybind dispatch.
local mode = req.mode or "register"
local record_ops = (mode == "register")
local active_source = "<script>"
local active_hook_id = nil
local max_ops_cap = host_tonumber(req.max_ops_cap) or 256

local ops = {}
local scenes = {}
local keybinds = {}
local keybind_callbacks = {}
local matches = {}
local match_callbacks = {}
local hooks = {}
local hook_callbacks = {}
local emitted_events = {}
local logs = {}

local function push_op(op_name, surface_id, scene_name, payload)
  if not record_ops then
    return
  end
  if #ops >= max_ops_cap then
    host_error("__SYNTH_LUA_MAX_OPS_CAP__", 0)
  end
  ops[#ops + 1] = {
    op = op_name,
    surface_id = surface_id,
    scene_name = scene_name,
    payload = clone_plain(payload or {}, {}, 0) or {},
    source = active_source,
    hook_id = active_hook_id,
  }
end

local surface_api = {}

function surface_api.register(spec)
  if host_type(spec) ~= "table" then
    host_error("synth.surface.register expects a spec table", 0)
  end
  local sid = spec.id or spec.surface_id or spec.panel_id
  if host_type(sid) ~= "string" or sid == "" then
    host_error("synth.surface.register spec requires a non-empty string id", 0)
  end
  push_op("register", sid, nil, spec)
  return sid
end

function surface_api.show(id_or_opts, opts)
  local sid, payload
  if host_type(id_or_opts) == "table" then
    sid = id_or_opts.id or id_or_opts.surface_id or id_or_opts.panel_id
    payload = id_or_opts
  else
    sid = id_or_opts
    payload = opts or {}
  end
  if host_type(sid) ~= "string" or sid == "" then
    host_error("synth.surface.show requires a non-empty surface id", 0)
  end
  push_op("show", sid, nil, payload)
  return true
end

function surface_api.hide(id, opts)
  if host_type(id) ~= "string" or id == "" then
    host_error("synth.surface.hide requires a non-empty surface id", 0)
  end
  push_op("hide", id, nil, opts or {})
  return true
end

function surface_api.toggle(id, opts)
  if host_type(id) ~= "string" or id == "" then
    host_error("synth.surface.toggle requires a non-empty surface id", 0)
  end
  push_op("toggle", id, nil, opts or {})
  return true
end

function surface_api.hide_all(opts)
  push_op("hide_all", nil, nil, opts or {})
  return true
end

function surface_api.update(id, patch)
  if host_type(id) ~= "string" or id == "" then
    host_error("synth.surface.update requires a non-empty surface id", 0)
  end
  if patch ~= nil and host_type(patch) ~= "table" then
    host_error("synth.surface.update patch must be a table", 0)
  end
  push_op("update", id, nil, patch or {})
  return true
end

function surface_api.snapshot(id, opts)
  if host_type(id) ~= "string" or id == "" then
    host_error("synth.surface.snapshot requires a non-empty surface id", 0)
  end
  push_op("snapshot", id, nil, opts or {})
  return true
end

function surface_api.retire(id, opts)
  if host_type(id) ~= "string" or id == "" then
    host_error("synth.surface.retire requires a non-empty surface id", 0)
  end
  push_op("retire", id, nil, opts or {})
  return true
end

function surface_api.apply_scene(name, opts)
  if host_type(name) ~= "string" or name == "" then
    host_error("synth.surface.apply_scene requires a non-empty scene name", 0)
  end
  push_op("apply_scene", nil, name, opts or {})
  return true
end

-- synth.scene(name, spec) + synth.scene.apply(name, opts)
local scene_table = {}
function scene_table.apply(name, opts)
  return surface_api.apply_scene(name, opts)
end
local scene_api = host_setmetatable({}, {
  __index = scene_table,
  __call = function(_, name_or_spec, maybe_spec)
    local name, spec
    if host_type(name_or_spec) == "table" then
      name = name_or_spec.name or name_or_spec.id
      spec = name_or_spec
    else
      name = name_or_spec
      spec = maybe_spec or {}
    end
    if host_type(name) ~= "string" or name == "" then
      host_error("synth.scene requires a non-empty scene name", 0)
    end
    if host_type(spec) ~= "table" then
      host_error("synth.scene spec must be a table", 0)
    end
    local cloned = clone_plain(spec, {}, 0) or {}
    scenes[#scenes + 1] = {
      name = name,
      visible = cloned.visible or {},
      hidden = cloned.hidden or {},
      spec = cloned,
      source = active_source,
    }
    return name
  end,
  __newindex = function()
    host_error("cannot mutate read-only synth.scene", 0)
  end,
  __metatable = "locked",
})

-- synth.match(rule_name, pred_spec) + helper matchers modeled on rex.match.*
local match_helpers = {
  under = function(dir)
    if host_type(dir) ~= "string" or dir == "" then
      host_error("synth.match.under requires a non-empty directory string", 0)
    end
    return { kind = "under", dir = dir }
  end,
  glob = function(pattern)
    if host_type(pattern) ~= "string" or pattern == "" then
      host_error("synth.match.glob requires a non-empty pattern string", 0)
    end
    return { kind = "glob", pattern = pattern }
  end,
  exact = function(value)
    return { kind = "exact", value = value }
  end,
  any = function(values)
    if host_type(values) ~= "table" then
      host_error("synth.match.any requires a table of values", 0)
    end
    return { kind = "any", values = clone_plain(values, {}, 0) or {} }
  end,
}

local match_api = host_setmetatable({}, {
  __index = match_helpers,
  __call = function(_, rule_name, pred_spec)
    if host_type(rule_name) ~= "string" or rule_name == "" then
      host_error("synth.match requires a non-empty rule name", 0)
    end
    local has_cb = false
    local plain_spec = {}
    if host_type(pred_spec) == "function" then
      has_cb = true
      match_callbacks[rule_name] = pred_spec
    elseif host_type(pred_spec) == "table" then
      if host_type(pred_spec.predicate) == "function" then
        has_cb = true
        match_callbacks[rule_name] = pred_spec.predicate
      elseif host_type(pred_spec.where) == "function" then
        has_cb = true
        match_callbacks[rule_name] = pred_spec.where
      end
      plain_spec = clone_plain(pred_spec, {}, 0) or {}
    else
      host_error("synth.match expects a predicate spec table or function", 0)
    end
    matches[#matches + 1] = {
      name = rule_name,
      pred_spec = plain_spec,
      has_callback = has_cb,
      source = active_source,
    }
    return rule_name
  end,
  __newindex = function()
    host_error("cannot mutate read-only synth.match", 0)
  end,
  __metatable = "locked",
})

local function register_on(pattern_or_spec, opts_or_fn, maybe_fn)
  local pattern, opts, fn
  if host_type(pattern_or_spec) == "table" then
    pattern = pattern_or_spec.event or pattern_or_spec.pattern
    opts = pattern_or_spec
    fn = pattern_or_spec.run or pattern_or_spec.handler or pattern_or_spec.fn
  else
    pattern = pattern_or_spec
    if host_type(opts_or_fn) == "function" then
      opts = {}
      fn = opts_or_fn
    else
      opts = opts_or_fn or {}
      fn = maybe_fn
    end
  end
  if host_type(pattern) ~= "string" or pattern == "" then
    host_error("synth.on requires a non-empty event pattern string", 0)
  end
  if host_type(fn) ~= "function" then
    host_error("synth.on requires a handler function", 0)
  end
  if host_type(opts) ~= "table" then
    host_error("synth.on opts must be a table", 0)
  end
  local idx = #hooks + 1
  local hook_id = opts.id or opts.name or (active_source .. "#hook_" .. host_tostring(idx))
  hooks[idx] = {
    hook_id = host_tostring(hook_id),
    pattern = pattern,
    index = idx,
    cooldown_ms = host_tonumber(opts.cooldown_ms) or 0,
    coalesce_key = opts.coalesce_key and host_tostring(opts.coalesce_key) or nil,
    coalesce_window_ms = opts.coalesce_window_ms and host_tonumber(opts.coalesce_window_ms) or nil,
    max_ops = opts.max_ops and host_tonumber(opts.max_ops) or nil,
    match_rule = opts.match and host_tostring(opts.match) or nil,
    priority = host_tonumber(opts.priority) or 0,
    source = active_source,
  }
  hook_callbacks[idx] = fn
  return hook_id
end

local function register_keybind(keys, action_or_fn, opts)
  if host_type(keys) ~= "string" or keys == "" then
    host_error("synth.keybind requires a non-empty key sequence string", 0)
  end
  opts = (host_type(opts) == "table") and opts or {}
  local kind, action, spec, cb_index
  local t = host_type(action_or_fn)
  if t == "string" then
    kind = "action"
    action = action_or_fn
    spec = {}
  elseif t == "table" then
    kind = "spec"
    action = action_or_fn.action
    spec = clone_plain(action_or_fn, {}, 0) or {}
  elseif t == "function" then
    kind = "callback"
    cb_index = #keybind_callbacks + 1
    keybind_callbacks[cb_index] = action_or_fn
    spec = {}
  else
    host_error("synth.keybind expects an action string, spec table, or callback function", 0)
  end
  keybinds[#keybinds + 1] = {
    keys = keys,
    kind = kind,
    action = action,
    spec = spec,
    callback_index = cb_index,
    mode = opts.mode and host_tostring(opts.mode) or nil,
    description = opts.description and host_tostring(opts.description) or "",
    source = active_source,
  }
  return keys
end

local function emit_event(event_name, payload)
  if not record_ops then
    return false
  end
  if host_type(event_name) ~= "string" or event_name == "" then
    host_error("synth.emit requires a non-empty event name", 0)
  end
  emitted_events[#emitted_events + 1] = {
    name = event_name,
    payload = clone_plain(payload or {}, {}, 0) or {},
    source = active_source,
    hook_id = active_hook_id,
  }
  return true
end

local function log_message(level, msg)
  if msg == nil then
    msg = level
    level = "info"
  end
  if #logs < 128 then
    logs[#logs + 1] = {
      level = host_tostring(level),
      message = host_tostring(msg),
      source = active_source,
    }
  end
end

local synth_api = lock_readonly({
  surface = lock_readonly(surface_api, "synth.surface"),
  scene = scene_api,
  on = register_on,
  keybind = register_keybind,
  match = match_api,
  emit = emit_event,
  log = log_message,
}, "synth")

-- Strict user _ENV: zero privileged globals, isolated stdlib copies, locked metatables.
local user_env = {
  assert = host_assert,
  error = host_error,
  ipairs = host_ipairs,
  next = host_next,
  pairs = host_pairs,
  pcall = safe_pcall,
  xpcall = safe_xpcall,
  select = host_select,
  tonumber = host_tonumber,
  tostring = host_tostring,
  type = host_type,
  rawget = host_rawget,
  rawset = host_rawset,
  rawequal = host_rawequal,
  rawlen = host_rawlen,
  math = lock_readonly(safe_math, "math"),
  string = locked_string,
  table = lock_readonly(safe_table, "table"),
  os = lock_readonly(safe_os, "os"),
  synth = synth_api,
}
if safe_utf8 then
  user_env.utf8 = lock_readonly(safe_utf8, "utf8")
end
user_env._G = user_env
user_env._VERSION = _VERSION

-- Install fuel hook before running any user code.
host_debug_sethook(fuel_hook, "", hook_step)

local function run_all()
  local scripts = req.scripts or {}
  for i = 1, #scripts do
    local entry = scripts[i]
    active_source = entry.name or ("script_" .. host_tostring(i))
    active_hook_id = nil
    local chunk, compile_err = host_load(entry.source or "", "@" .. active_source, "t", user_env)
    if not chunk then
      host_error("__SYNTH_LUA_SYNTAX__:" .. host_tostring(compile_err), 0)
    end
    chunk()
  end

  if mode == "dispatch" then
    record_ops = true
    local selected = req.selected_hooks or {}
    local ev_obj = req.event or {}
    local ctx_obj = req.ctx or {}
    local hook_results = {}
    for i = 1, #selected do
      local idx = selected[i]
      local meta = hooks[idx]
      local cb = hook_callbacks[idx]
      if meta and cb then
        active_source = meta.source
        active_hook_id = meta.hook_id
        local matched = true
        if meta.match_rule and match_callbacks[meta.match_rule] then
          matched = not not match_callbacks[meta.match_rule](ev_obj, ctx_obj)
        end
        if matched then
          local before_ops = #ops
          cb(ev_obj, ctx_obj)
          hook_results[#hook_results + 1] = {
            hook_id = meta.hook_id,
            index = idx,
            matched = true,
            op_count = #ops - before_ops,
          }
        else
          hook_results[#hook_results + 1] = {
            hook_id = meta.hook_id,
            index = idx,
            matched = false,
            op_count = 0,
          }
        end
      end
    end
    return {
      ops = ops,
      emitted_events = emitted_events,
      logs = logs,
      hook_results = hook_results,
    }
  elseif mode == "keybind" then
    record_ops = true
    local cb_index = req.callback_index
    local cb = keybind_callbacks[cb_index]
    if host_type(cb) ~= "function" then
      host_error("keybind callback not found", 0)
    end
    active_source = req.keybind_source or "<keybind>"
    active_hook_id = "keybind:" .. host_tostring(req.keys or "")
    cb(req.ctx or {})
    return {
      ops = ops,
      emitted_events = emitted_events,
      logs = logs,
    }
  else
    return {
      ops = ops,
      scenes = scenes,
      keybinds = keybinds,
      matches = matches,
      hooks = hooks,
      emitted_events = emitted_events,
      logs = logs,
    }
  end
end

local ok_run, result = host_pcall(run_all)
host_debug_sethook()

if not ok_run then
  local err_str = host_tostring(result)
  if fuel_exceeded or err_str == FUEL_SENTINEL then
    write_response({
      ok = false,
      error_kind = "fuel_exceeded",
      error = "Lua script exceeded instruction fuel limit",
      instructions_used = instructions_used,
      logs = logs,
    })
  elseif host_string.sub(err_str, 1, 19) == "__SYNTH_LUA_SYNTAX__:" then
    write_response({
      ok = false,
      error_kind = "syntax",
      error = host_string.sub(err_str, 20),
      instructions_used = instructions_used,
      logs = logs,
    })
  elseif err_str == "__SYNTH_LUA_MAX_OPS_CAP__" then
    write_response({
      ok = false,
      error_kind = "max_ops_cap",
      error = "Lua script exceeded maximum surface ops cap",
      instructions_used = instructions_used,
      logs = logs,
    })
  else
    write_response({
      ok = false,
      error_kind = "runtime",
      error = err_str,
      instructions_used = instructions_used,
      logs = logs,
    })
  end
  return
end

result.ok = true
result.instructions_used = instructions_used
write_response(result)
"""


# ---------------------------------------------------------------- orchestrator


class LuaSurfaceOrchestrator:
    """Sandboxed Lua 5.x runtime for cross-host dynamic surface orchestration.

    Executes pack, user, and explicitly approved project Lua scripts inside an isolated
    `lua -E` subprocess with scrubbed env, stripped globals, instruction fuel limits,
    wall-clock timeout, orchestration-only authority refusal, cooldown/coalescing,
    recursion bounds, `dry_run` preview traces, and SEP-3415 MCP event bridging.
    """

    def __init__(
        self,
        scripts: Sequence[LuaScriptSource | Path | tuple[str, str] | str] = (),
        *,
        lua_bin: str | None = None,
        luac_bin: str | None = None,
        max_instructions: int = DEFAULT_MAX_INSTRUCTIONS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_ops_per_event: int = DEFAULT_MAX_OPS_PER_EVENT,
        max_depth: int = DEFAULT_MAX_DEPTH,
        default_coalesce_window_ms: int = DEFAULT_COALESCE_WINDOW_MS,
        validate_syntax: bool = True,
    ) -> None:
        if isinstance(max_instructions, bool) or not isinstance(max_instructions, int) or max_instructions < 100:
            raise SurfaceLuaError("max_instructions must be an integer >= 100", code="invalid_config")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds))
            or float(timeout_seconds) <= 0.0
        ):
            raise SurfaceLuaError("timeout_seconds must be a positive finite number", code="invalid_config")
        if isinstance(max_ops_per_event, bool) or not isinstance(max_ops_per_event, int) or max_ops_per_event < 1:
            raise SurfaceLuaError("max_ops_per_event must be a positive integer", code="invalid_config")
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
            raise SurfaceLuaError("max_depth must be a non-negative integer", code="invalid_config")
        if (
            isinstance(default_coalesce_window_ms, bool)
            or not isinstance(default_coalesce_window_ms, int)
            or default_coalesce_window_ms < 0
        ):
            raise SurfaceLuaError(
                "default_coalesce_window_ms must be a non-negative integer", code="invalid_config"
            )

        self._lua_bin = lua_bin
        self._luac_bin = luac_bin
        self.max_instructions = max_instructions
        self.timeout_seconds = float(timeout_seconds)
        self.max_ops_per_event = max_ops_per_event
        self.max_depth = max_depth
        self.default_coalesce_window_ms = default_coalesce_window_ms
        self.validate_syntax = bool(validate_syntax)

        self._scripts: list[LuaScriptSource] = []
        self._scenes: dict[str, SceneDeclaration] = {}
        self._keybinds: list[KeybindDeclaration] = []
        self._matches: dict[str, MatchDeclaration] = {}
        self._hooks: list[HookDeclaration] = []
        self._registration_ops: list[SurfaceOp] = []
        self._last_run_ms_by_hook: dict[str, int] = {}
        self._last_coalesce_ms: dict[tuple[str, str], int] = {}
        self._traces: list[LuaDispatchTrace] = []

        for idx, entry in enumerate(scripts, start=1):
            if isinstance(entry, LuaScriptSource):
                self.load_script(entry)
            elif isinstance(entry, Path):
                text = _read_regular_script_file(entry, origin="pack")
                if text is None:
                    raise SurfaceLuaError(f"Lua script file not found: {entry}", code="missing_file")
                self.load_script(LuaScriptSource(name=entry.name, source=text, origin="pack", path=str(entry)))
            elif isinstance(entry, tuple) and len(entry) == 2:
                self.load_script(entry[1], name=str(entry[0]))
            elif isinstance(entry, str):
                self.load_script(entry, name=f"script_{idx}.lua")
            else:
                raise SurfaceLuaError(f"Unsupported script entry type: {type(entry).__name__}")

    @classmethod
    def from_sources(
        cls,
        loaded: LoadedOrchestrationSources,
        **kwargs: Any,
    ) -> LuaSurfaceOrchestrator:
        """Build an orchestrator from a `LoadedOrchestrationSources` resolution bundle."""
        return cls(scripts=loaded.scripts, **kwargs)

    @property
    def scripts(self) -> tuple[LuaScriptSource, ...]:
        return tuple(self._scripts)

    @property
    def scenes(self) -> tuple[SceneDeclaration, ...]:
        return tuple(self._scenes.values())

    @property
    def keybinds(self) -> tuple[KeybindDeclaration, ...]:
        return tuple(self._keybinds)

    @property
    def matches(self) -> tuple[MatchDeclaration, ...]:
        return tuple(self._matches.values())

    @property
    def hooks(self) -> tuple[HookDeclaration, ...]:
        return tuple(self._hooks)

    @property
    def registration_ops(self) -> tuple[SurfaceOp, ...]:
        return tuple(self._registration_ops)

    def explain_traces(self) -> tuple[dict[str, Any], ...]:
        """Return strictly redacted dispatch traces recorded so far."""
        return tuple(trace.to_dict() for trace in self._traces)

    def _resolve_lua_bin(self) -> str:
        resolved = _find_binary(self._lua_bin, "lua")
        if not resolved:
            raise LuaSandboxError(
                "Lua 5.x interpreter (`lua`) not found on host",
                code="lua_interpreter_missing",
            )
        return resolved

    def _run_lua_sandbox(self, request_payload: Mapping[str, Any]) -> dict[str, Any]:
        lua_bin = self._resolve_lua_bin()
        try:
            encoded_req = json.dumps(
                request_payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False
            )
        except (TypeError, ValueError) as exc:
            raise LuaSandboxError(
                f"Lua sandbox request payload is not valid JSON: {exc}",
                code="lua_input_invalid",
            ) from exc
        encoded_req_bytes = encoded_req.encode("utf-8")
        if len(encoded_req_bytes) > _MAX_OUTPUT_BYTES:
            raise LuaSandboxError(
                "Lua sandbox request payload exceeds input byte limit",
                code="lua_input_limit_exceeded",
            )

        with tempfile.TemporaryDirectory(prefix="synth-lua-run-") as tmp_dir:
            os.chmod(tmp_dir, 0o700)
            harness_path = Path(tmp_dir) / "_harness.lua"
            fd = os.open(harness_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, _LUA_SANDBOX_HARNESS.encode("utf-8"))
            finally:
                os.close(fd)

            try:
                proc = subprocess.run(
                    [lua_bin, "-E", str(harness_path)],
                    input=encoded_req_bytes,
                    capture_output=True,
                    text=False,
                    cwd=tmp_dir,
                    env=_build_scrubbed_env(),
                    timeout=self.timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise LuaTimeoutError(
                    f"Lua sandbox subprocess exceeded {self.timeout_seconds:g}s wall-clock timeout",
                    max_instructions=self.max_instructions,
                    details={"timeout_seconds": self.timeout_seconds},
                ) from exc
            except OSError as exc:
                raise LuaSandboxError(
                    f"Failed to launch sandboxed lua subprocess: {exc}",
                    code="lua_launch_failed",
                ) from exc

        stdout_bytes = proc.stdout or b""
        stderr_bytes = proc.stderr or b""
        if len(stdout_bytes) > _MAX_OUTPUT_BYTES:
            raise LuaSandboxError(
                "Lua sandbox response exceeded output byte limit",
                code="lua_output_limit_exceeded",
            )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")

        if proc.returncode != 0 and not stdout_text.strip():
            stderr_clean, _ = redact_surface_text(stderr_text.strip() or f"exit code {proc.returncode}")
            raise LuaSandboxError(
                f"Sandboxed lua process terminated abnormally: {stderr_clean}",
                code="lua_process_failed",
                details={"returncode": proc.returncode},
            )

        try:
            response = json.loads(stdout_text)
        except json.JSONDecodeError as exc:
            stderr_clean, _ = redact_surface_text(stderr_text.strip())
            raise LuaSandboxError(
                f"Invalid JSON from Lua sandbox harness: {stderr_clean or exc}",
                code="lua_protocol_error",
            ) from exc

        if not isinstance(response, dict):
            raise LuaSandboxError("Malformed response from Lua sandbox harness", code="lua_protocol_error")

        if not response.get("ok"):
            err_kind = str(response.get("error_kind") or "runtime")
            raw_err = str(response.get("error") or "Lua execution failed")
            used = response.get("instructions_used")
            if err_kind == "fuel_exceeded":
                raise LuaFuelExceededError(
                    f"Lua script exceeded fuel limit ({self.max_instructions} instructions)",
                    max_instructions=self.max_instructions,
                    instructions_used=int(used) if isinstance(used, int) else None,
                )
            if err_kind == "syntax":
                raise LuaSyntaxError(raw_err)
            if err_kind == "max_ops_cap":
                raise LuaPolicyRefusal(
                    f"Lua hook exceeded max_ops_per_event ({self.max_ops_per_event})",
                    code="max_ops_exceeded",
                    details={"max_ops_per_event": self.max_ops_per_event},
                )
            if err_kind == "sandbox":
                raise LuaSandboxError(raw_err)
            raise LuaRuntimeError(raw_err)

        return response

    def _parse_ops(self, raw_ops: Any) -> list[SurfaceOp]:
        if not isinstance(raw_ops, list):
            return []
        parsed: list[SurfaceOp] = []
        for entry in raw_ops:
            if not isinstance(entry, Mapping):
                continue
            raw_kind = str(entry.get("op") or "").strip().lower()
            if raw_kind not in ALLOWED_SURFACE_OPS:
                raise LuaPolicyRefusal(
                    f"Lua attempted disallowed surface op {raw_kind!r}",
                    code="invalid_op",
                    details={"attempted_op": raw_kind},
                )
            op = SurfaceOp(
                op=SurfaceOpKind(raw_kind),
                surface_id=str(entry["surface_id"]) if entry.get("surface_id") is not None else None,
                scene_name=str(entry["scene_name"]) if entry.get("scene_name") is not None else None,
                payload=_coerce_mapping(entry.get("payload")),
                source=str(entry.get("source") or "<script>"),
                hook_id=str(entry["hook_id"]) if entry.get("hook_id") is not None else None,
            )
            _validate_surface_op_policy(op)
            parsed.append(op)
        return parsed

    def _redact_logs(self, raw_logs: Any) -> tuple[tuple[dict[str, str], ...], tuple[str, ...]]:
        if not isinstance(raw_logs, list):
            return (), ()
        cleaned_logs: list[dict[str, str]] = []
        secrets: list[str] = []
        for entry in raw_logs:
            if not isinstance(entry, Mapping):
                continue
            msg_clean, kinds = redact_surface_text(str(entry.get("message") or ""))
            secrets.extend(kinds)
            cleaned_logs.append(
                {
                    "level": str(entry.get("level") or "info"),
                    "message": msg_clean,
                    "source": str(entry.get("source") or "<script>"),
                }
            )
        return tuple(cleaned_logs), tuple(dict.fromkeys(secrets))

    def load_script(
        self,
        source: str | Path | LuaScriptSource,
        *,
        name: str | None = None,
        origin: Literal["pack", "user", "project", "inline"] = "inline",
        validate_syntax: bool | None = None,
    ) -> LuaOrchestrationPlan:
        """Syntax-check, sandbox-execute, and register declarations from one Lua script."""
        if isinstance(source, LuaScriptSource):
            script_src = source
        elif isinstance(source, Path):
            text = _read_regular_script_file(source, origin="pack" if origin == "inline" else origin)
            if text is None:
                raise SurfaceLuaError(f"Lua script file not found: {source}", code="missing_file")
            script_src = LuaScriptSource(
                name=name or source.name,
                source=text,
                origin=origin,
                path=str(source),
            )
        elif isinstance(source, str):
            script_src = LuaScriptSource(
                name=name or f"script_{len(self._scripts) + 1}.lua",
                source=source,
                origin=origin,
            )
        else:
            raise SurfaceLuaError(f"Unsupported Lua script type: {type(source).__name__}")

        should_validate = self.validate_syntax if validate_syntax is None else bool(validate_syntax)
        if should_validate:
            verify_lua_syntax(
                script_src.source,
                source_name=script_src.name,
                luac_bin=self._luac_bin,
                timeout_seconds=self.timeout_seconds,
            )

        candidate_scripts = [*self._scripts, script_src]
        response = self._run_lua_sandbox(
            {
                "mode": "register",
                "max_instructions": self.max_instructions,
                "max_ops_cap": max(self.max_ops_per_event * 4, LIMITS.surface_lua_buffer_floor),
                "scripts": [{"name": s.name, "source": s.source} for s in candidate_scripts],
            }
        )

        # Parse and policy-validate all collected declarations before committing state.
        ops = self._parse_ops(response.get("ops"))

        scenes: dict[str, SceneDeclaration] = {}
        for item in response.get("scenes") or []:
            if not isinstance(item, Mapping):
                continue
            scene_name = _require_non_empty_str(item.get("name"), "scene.name")
            scene_decl = SceneDeclaration(
                name=scene_name,
                visible=_coerce_str_tuple(item.get("visible")),
                hidden=_coerce_str_tuple(item.get("hidden")),
                spec=_coerce_mapping(item.get("spec")),
                source=str(item.get("source") or script_src.name),
            )
            _validate_scene_policy(scene_decl)
            scenes[scene_name] = scene_decl

        keybinds: list[KeybindDeclaration] = []
        for item in response.get("keybinds") or []:
            if not isinstance(item, Mapping):
                continue
            keys_raw = _require_non_empty_str(item.get("keys"), "keybind.keys").lower()
            if not _KEY_SPEC_RE.match(keys_raw):
                raise LuaPolicyRefusal(
                    f"Invalid keybind sequence {keys_raw!r}",
                    code="invalid_keybind",
                    details={"keys": keys_raw},
                )
            kb_kind = str(item.get("kind") or "action")
            if kb_kind not in {"action", "spec", "callback"}:
                raise LuaPolicyRefusal(f"Invalid keybind kind {kb_kind!r}", code="invalid_keybind")
            kb_spec = _coerce_mapping(item.get("spec"))
            _validate_policy_tree(kb_spec, path=f"keybind:{keys_raw}", op=None, hook_id=None)
            action_val = str(item["action"]) if item.get("action") is not None else None
            if action_val is not None:
                _validate_policy_tree({"action": action_val}, path=f"keybind:{keys_raw}", op=None, hook_id=None)
            keybinds.append(
                KeybindDeclaration(
                    keys=keys_raw,
                    kind=kb_kind,  # type: ignore[arg-type]
                    action=action_val,
                    spec=kb_spec,
                    callback_index=(
                        int(item["callback_index"])
                        if isinstance(item.get("callback_index"), int)
                        else None
                    ),
                    mode=str(item["mode"]) if item.get("mode") is not None else None,
                    description=str(item.get("description") or ""),
                    source=str(item.get("source") or script_src.name),
                )
            )

        matches: dict[str, MatchDeclaration] = {}
        for item in response.get("matches") or []:
            if not isinstance(item, Mapping):
                continue
            rule_name = _require_non_empty_str(item.get("name"), "match.name")
            pred_spec = _coerce_mapping(item.get("pred_spec"))
            _validate_policy_tree(pred_spec, path=f"match:{rule_name}", op=None, hook_id=None)
            matches[rule_name] = MatchDeclaration(
                name=rule_name,
                pred_spec=pred_spec,
                has_callback=bool(item.get("has_callback", False)),
                source=str(item.get("source") or script_src.name),
            )

        hooks: list[HookDeclaration] = []
        for item in response.get("hooks") or []:
            if not isinstance(item, Mapping):
                continue
            cooldown_ms = int(item.get("cooldown_ms") or 0)
            if cooldown_ms < 0:
                raise LuaPolicyRefusal("cooldown_ms must be non-negative", code="invalid_hook")
            coalesce_win = item.get("coalesce_window_ms")
            coalesce_window_ms = int(coalesce_win) if coalesce_win is not None else None
            if coalesce_window_ms is not None and coalesce_window_ms < 0:
                raise LuaPolicyRefusal("coalesce_window_ms must be non-negative", code="invalid_hook")
            raw_max_ops = item.get("max_ops")
            max_ops_val = int(raw_max_ops) if raw_max_ops is not None else None
            if max_ops_val is not None and max_ops_val < 1:
                raise LuaPolicyRefusal("hook max_ops must be positive", code="invalid_hook")
            hooks.append(
                HookDeclaration(
                    hook_id=_require_non_empty_str(item.get("hook_id"), "hook.hook_id"),
                    pattern=_require_non_empty_str(item.get("pattern"), "hook.pattern"),
                    index=int(item.get("index") or (len(hooks) + 1)),
                    cooldown_ms=cooldown_ms,
                    coalesce_key=(
                        str(item["coalesce_key"]) if item.get("coalesce_key") is not None else None
                    ),
                    coalesce_window_ms=coalesce_window_ms,
                    max_ops=max_ops_val,
                    match_rule=(
                        str(item["match_rule"]) if item.get("match_rule") is not None else None
                    ),
                    priority=int(item.get("priority") or 0),
                    source=str(item.get("source") or script_src.name),
                )
            )

        # Commit atomically only after full sandbox + policy validation succeeded.
        self._scripts = candidate_scripts
        self._scenes = scenes
        self._keybinds = keybinds
        self._matches = matches
        self._hooks = hooks
        self._registration_ops = ops

        cleaned_logs, log_secrets = self._redact_logs(response.get("logs"))
        used = int(response.get("instructions_used") or 0)
        trace = LuaDispatchTrace(
            trace_id=f"reg-{uuid4().hex[:12]}",
            schema_version=SCHEMA_VERSION,
            event_name="script.register",
            event_id=script_src.sha256[:16],
            dry_run=False,
            depth=0,
            instructions_used=used,
            event_summary={"script": script_src.name, "origin": script_src.origin, "sha256": script_src.sha256},
            ops=tuple(op.to_redacted_dict() for op in ops),
            logs=cleaned_logs,
            secret_redactions=log_secrets,
        )
        return LuaOrchestrationPlan(
            schema_version=SCHEMA_VERSION,
            dry_run=False,
            ops=tuple(ops),
            scenes=tuple(scenes.values()),
            keybinds=tuple(keybinds),
            matches=tuple(matches.values()),
            hooks=tuple(hooks),
            trace=trace,
            instructions_used=used,
        )

    def _normalize_event(
        self,
        event: str | SurfaceEvent | Mapping[str, Any],
        payload: Mapping[str, Any] | None,
        *,
        now_ms: int | None,
        depth: int,
    ) -> SurfaceEvent:
        effective_ts = now_ms if now_ms is not None else int(time.time() * 1000)
        if isinstance(event, SurfaceEvent):
            merged_payload = copy.deepcopy(dict(event.payload))
            if payload:
                merged_payload.update(copy.deepcopy(dict(payload)))
            return SurfaceEvent(
                name=event.name,
                payload=merged_payload,
                event_id=event.event_id,
                timestamp_ms=now_ms if now_ms is not None else event.timestamp_ms,
                server=event.server,
                event_name=event.event_name,
                subscription_id=event.subscription_id,
                cursor=event.cursor,
                source=event.source,
                depth=max(event.depth, depth),
            )
        if isinstance(event, str):
            server = None
            ev_name = None
            source = "local"
            if event.startswith("mcp:") and "/" in event[4:]:
                rest = event[4:]
                server, ev_name = rest.split("/", 1)
                source = "mcp"
            return SurfaceEvent(
                name=event,
                payload=copy.deepcopy(dict(payload or {})),
                timestamp_ms=effective_ts,
                server=server,
                event_name=ev_name,
                source=source,
                depth=depth,
            )
        if isinstance(event, Mapping):
            name = _require_non_empty_str(event.get("name") or event.get("event"), "event.name")
            raw_payload = event.get("payload")
            combined = copy.deepcopy(dict(raw_payload)) if isinstance(raw_payload, Mapping) else {}
            if payload:
                combined.update(copy.deepcopy(dict(payload)))
            return SurfaceEvent(
                name=name,
                payload=combined,
                event_id=str(event.get("event_id") or f"ev-{uuid4().hex[:12]}"),
                timestamp_ms=int(event.get("timestamp_ms") if event.get("timestamp_ms") is not None else effective_ts),
                server=str(event["server"]) if event.get("server") is not None else None,
                event_name=str(event["event_name"]) if event.get("event_name") is not None else None,
                subscription_id=(
                    str(event["subscription_id"]) if event.get("subscription_id") is not None else None
                ),
                cursor=str(event["cursor"]) if event.get("cursor") is not None else None,
                source=str(event.get("source") or "local"),
                depth=max(int(event.get("depth") or 0), depth),
            )
        raise SurfaceLuaError(f"Unsupported event type: {type(event).__name__}", code="invalid_event")

    def _record_trace(self, trace: LuaDispatchTrace) -> None:
        self._traces.append(trace)
        if len(self._traces) > _MAX_STORED_TRACES:
            del self._traces[: len(self._traces) - _MAX_STORED_TRACES]

    def dispatch_event(
        self,
        event: str | SurfaceEvent | Mapping[str, Any],
        payload: Mapping[str, Any] | None = None,
        *,
        dry_run: bool = False,
        state: Mapping[str, Any] | None = None,
        now_ms: int | None = None,
        depth: int = 0,
        raise_on_policy_error: bool = True,
    ) -> LuaOrchestrationPlan:
        """Evaluate matching Lua hooks for an event and return an ordered `LuaOrchestrationPlan`.

        When `dry_run=True`, performs zero state mutations (cooldown and coalesce windows
        are left untouched) and returns the full strictly redacted preview trace.
        """
        ev = self._normalize_event(event, payload, now_ms=now_ms, depth=depth)
        effective_now_ms = now_ms if now_ms is not None else ev.timestamp_ms
        safe_state: dict[str, Any] = copy.deepcopy(dict(state)) if isinstance(state, Mapping) else {}
        trace_id = f"tr-{uuid4().hex[:12]}"

        if ev.depth > self.max_depth:
            refusal_trace = LuaDispatchTrace(
                trace_id=trace_id,
                schema_version=SCHEMA_VERSION,
                event_name=ev.name,
                event_id=ev.event_id,
                dry_run=bool(dry_run),
                depth=ev.depth,
                instructions_used=0,
                event_summary=ev.to_redacted_dict(),
                evaluations=(
                    HookEvalRecord(
                        hook_id="*",
                        pattern=ev.name,
                        outcome="refused",
                        reason=f"Recursion depth {ev.depth} exceeds max_depth ({self.max_depth})",
                    ),
                ),
            )
            if raise_on_policy_error:
                raise LuaPolicyRefusal(
                    f"Event dispatch recursion depth {ev.depth} exceeds max_depth ({self.max_depth})",
                    code="max_depth_exceeded",
                    trace=refusal_trace,
                    details={"depth": ev.depth, "max_depth": self.max_depth, "event": ev.name},
                )
            return LuaOrchestrationPlan(
                schema_version=SCHEMA_VERSION,
                dry_run=bool(dry_run),
                ops=(),
                scenes=self.scenes,
                keybinds=self.keybinds,
                matches=self.matches,
                hooks=self.hooks,
                event=ev,
                trace=refusal_trace,
                refusals=(
                    {
                        "code": "max_depth_exceeded",
                        "depth": ev.depth,
                        "max_depth": self.max_depth,
                    },
                ),
            )

        # Select matching hooks in priority/declaration order and apply cooldown + coalesce guards.
        matching_hooks = [
            hook for hook in self._hooks if _pattern_matches(hook.pattern, ev.name)
        ]
        matching_hooks.sort(key=lambda h: (-h.priority, h.index))

        evaluations: list[HookEvalRecord] = []
        selected_hooks: list[tuple[HookDeclaration, str | None]] = []

        for hook in matching_hooks:
            if hook.match_rule and hook.match_rule in self._matches:
                match_decl = self._matches[hook.match_rule]
                if not _evaluate_match_spec(match_decl, ev, safe_state):
                    evaluations.append(
                        HookEvalRecord(
                            hook_id=hook.hook_id,
                            pattern=hook.pattern,
                            outcome="match_skipped",
                            reason=f"Match rule {hook.match_rule!r} did not match event",
                        )
                    )
                    continue

            if hook.cooldown_ms > 0:
                last_run = self._last_run_ms_by_hook.get(hook.hook_id)
                if last_run is not None and (effective_now_ms - last_run) < hook.cooldown_ms:
                    evaluations.append(
                        HookEvalRecord(
                            hook_id=hook.hook_id,
                            pattern=hook.pattern,
                            outcome="cooldown_skipped",
                            reason=(
                                f"Cooldown active ({effective_now_ms - last_run}ms < {hook.cooldown_ms}ms)"
                            ),
                        )
                    )
                    continue

            resolved_ckey = _resolve_coalesce_key(hook.coalesce_key, ev)
            if resolved_ckey is not None:
                c_window = (
                    hook.coalesce_window_ms
                    if hook.coalesce_window_ms is not None
                    else (hook.cooldown_ms if hook.cooldown_ms > 0 else self.default_coalesce_window_ms)
                )
                last_c_ts = self._last_coalesce_ms.get((hook.hook_id, resolved_ckey))
                if last_c_ts is not None and (effective_now_ms - last_c_ts) < c_window:
                    evaluations.append(
                        HookEvalRecord(
                            hook_id=hook.hook_id,
                            pattern=hook.pattern,
                            outcome="coalesced",
                            reason=(
                                f"Coalesced within {c_window}ms window for key {resolved_ckey!r}"
                            ),
                            coalesce_key=resolved_ckey,
                        )
                    )
                    continue

            selected_hooks.append((hook, resolved_ckey))

        all_ops: list[SurfaceOp] = []
        refusals: list[dict[str, Any]] = []
        cleaned_logs: tuple[dict[str, str], ...] = ()
        log_secrets: tuple[str, ...] = ()
        instructions_used = 0
        follow_up_traces: list[LuaDispatchTrace] = []

        if selected_hooks and self._scripts:
            # Scrub sensitive keys/secrets from event payload before crossing into Lua sandbox.
            safe_ev_payload, ev_omitted, ev_secrets = redact_surface_mapping(ev.payload)
            lua_event = {
                "name": ev.name,
                "event_id": ev.event_id,
                "timestamp_ms": ev.timestamp_ms,
                "server": ev.server,
                "event_name": ev.event_name,
                "subscription_id": ev.subscription_id,
                "cursor": ev.cursor,
                "source": ev.source,
                "depth": ev.depth,
                "payload": safe_ev_payload,
            }
            safe_ctx_state, _, _ = redact_surface_mapping(safe_state)
            lua_ctx = {
                "dry_run": bool(dry_run),
                "depth": ev.depth,
                "now_ms": effective_now_ms,
                "state": safe_ctx_state,
                "surfaces": safe_ctx_state.get("surfaces", {}),
                "active_scene": safe_ctx_state.get("active_scene"),
            }

            response = self._run_lua_sandbox(
                {
                    "mode": "dispatch",
                    "max_instructions": self.max_instructions,
                    "max_ops_cap": self.max_ops_per_event + 1,
                    "scripts": [{"name": s.name, "source": s.source} for s in self._scripts],
                    "selected_hooks": [hook.index for hook, _ in selected_hooks],
                    "event": lua_event,
                    "ctx": lua_ctx,
                }
            )
            instructions_used = int(response.get("instructions_used") or 0)
            cleaned_logs, log_secrets = self._redact_logs(response.get("logs"))
            raw_ops = response.get("ops") or []

            if len(raw_ops) > self.max_ops_per_event:
                err = LuaPolicyRefusal(
                    f"Event {ev.name!r} emitted {len(raw_ops)} ops, exceeding max_ops_per_event ({self.max_ops_per_event})",
                    code="max_ops_exceeded",
                    details={"emitted_ops": len(raw_ops), "max_ops_per_event": self.max_ops_per_event},
                )
                if raise_on_policy_error:
                    raise err
                refusals.append(err.to_dict())
                raw_ops = raw_ops[: self.max_ops_per_event]

            # Validate per-hook op cap and orchestration-only policy for every emitted op.
            hook_by_id = {hook.hook_id: hook for hook, _ in selected_hooks}
            ops_by_hook: dict[str, int] = {}
            for raw_op in raw_ops:
                try:
                    parsed_list = self._parse_ops([raw_op])
                except LuaPolicyRefusal as exc:
                    if raise_on_policy_error:
                        raise
                    refusals.append(exc.to_dict())
                    continue
                if not parsed_list:
                    continue
                op = parsed_list[0]
                if op.hook_id:
                    ops_by_hook[op.hook_id] = ops_by_hook.get(op.hook_id, 0) + 1
                    owner_hook = hook_by_id.get(op.hook_id)
                    if owner_hook and owner_hook.max_ops is not None and ops_by_hook[op.hook_id] > owner_hook.max_ops:
                        cap_err = LuaPolicyRefusal(
                            f"Hook {owner_hook.hook_id!r} exceeded its max_ops ({owner_hook.max_ops})",
                            code="max_ops_exceeded",
                            op=op,
                            hook_id=owner_hook.hook_id,
                        )
                        if raise_on_policy_error:
                            raise cap_err
                        refusals.append(cap_err.to_dict())
                        continue
                all_ops.append(op)

            lua_results = {
                int(r["index"]): r
                for r in (response.get("hook_results") or [])
                if isinstance(r, Mapping) and isinstance(r.get("index"), int)
            }
            for hook, resolved_ckey in selected_hooks:
                hres = lua_results.get(hook.index, {})
                if hres.get("matched") is False:
                    evaluations.append(
                        HookEvalRecord(
                            hook_id=hook.hook_id,
                            pattern=hook.pattern,
                            outcome="match_skipped",
                            reason=f"Lua match predicate {hook.match_rule!r} returned false",
                        )
                    )
                    continue
                op_count = int(hres.get("op_count") or ops_by_hook.get(hook.hook_id, 0))
                evaluations.append(
                    HookEvalRecord(
                        hook_id=hook.hook_id,
                        pattern=hook.pattern,
                        outcome="dry_run" if dry_run else "executed",
                        reason="Previewed hook without mutating state" if dry_run else "Executed hook",
                        op_count=op_count,
                        coalesce_key=resolved_ckey,
                    )
                )
                if not dry_run:
                    self._last_run_ms_by_hook[hook.hook_id] = effective_now_ms
                    if resolved_ckey is not None:
                        self._last_coalesce_ms[(hook.hook_id, resolved_ckey)] = effective_now_ms

            # Dispatch any follow-up events emitted via synth.emit(...) with incremented depth.
            emitted_follow_ups = response.get("emitted_events") or []
            for follow in emitted_follow_ups:
                if not isinstance(follow, Mapping):
                    continue
                follow_name = str(follow.get("name") or "").strip()
                if not follow_name:
                    continue
                follow_payload = _coerce_mapping(follow.get("payload"))
                child_plan = self.dispatch_event(
                    SurfaceEvent(
                        name=follow_name,
                        payload=follow_payload,
                        timestamp_ms=effective_now_ms,
                        source=f"lua:{follow.get('source') or 'hook'}",
                        depth=ev.depth + 1,
                    ),
                    dry_run=dry_run,
                    state=safe_state,
                    now_ms=effective_now_ms,
                    depth=ev.depth + 1,
                    raise_on_policy_error=raise_on_policy_error,
                )
                if len(all_ops) + len(child_plan.ops) > self.max_ops_per_event:
                    err = LuaPolicyRefusal(
                        f"Recursive dispatch exceeded max_ops_per_event ({self.max_ops_per_event})",
                        code="max_ops_exceeded",
                    )
                    if raise_on_policy_error:
                        raise err
                    refusals.append(err.to_dict())
                else:
                    all_ops.extend(child_plan.ops)
                instructions_used += child_plan.instructions_used
                refusals.extend(child_plan.refusals)
                if child_plan.trace is not None:
                    follow_up_traces.append(child_plan.trace)
        else:
            _, ev_omitted, ev_secrets = redact_surface_mapping(ev.payload)

        redacted_ops = tuple(op.to_redacted_dict() for op in all_ops)
        op_secrets: list[str] = []
        op_omitted: list[str] = []
        for rop in redacted_ops:
            op_secrets.extend(rop.get("secret_redactions") or ())
            op_omitted.extend(rop.get("omitted_fields") or ())

        trace = LuaDispatchTrace(
            trace_id=trace_id,
            schema_version=SCHEMA_VERSION,
            event_name=ev.name,
            event_id=ev.event_id,
            dry_run=bool(dry_run),
            depth=ev.depth,
            instructions_used=instructions_used,
            event_summary=ev.to_redacted_dict(),
            evaluations=tuple(evaluations),
            ops=redacted_ops,
            logs=cleaned_logs,
            secret_redactions=tuple(dict.fromkeys([*ev_secrets, *log_secrets, *op_secrets])),
            omitted_fields=tuple(dict.fromkeys([*ev_omitted, *op_omitted])),
            follow_up_traces=tuple(follow_up_traces),
        )
        if not dry_run:
            self._record_trace(trace)

        return LuaOrchestrationPlan(
            schema_version=SCHEMA_VERSION,
            dry_run=bool(dry_run),
            ops=tuple(all_ops),
            scenes=self.scenes,
            keybinds=self.keybinds,
            matches=self.matches,
            hooks=self.hooks,
            event=ev,
            trace=trace,
            refusals=tuple(refusals),
            instructions_used=instructions_used,
        )

    def dispatch_keybind(
        self,
        keys: str,
        *,
        mode: str | None = None,
        dry_run: bool = False,
        state: Mapping[str, Any] | None = None,
        now_ms: int | None = None,
    ) -> LuaOrchestrationPlan:
        """Resolve and execute a registered `synth.keybind(keys, ...)` inside the sandbox."""
        norm_keys = _require_non_empty_str(keys, "keys").lower()
        effective_now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        matched_kb: KeybindDeclaration | None = None
        for kb in reversed(self._keybinds):
            if kb.keys == norm_keys and (mode is None or kb.mode in {None, mode}):
                matched_kb = kb
                break
        if matched_kb is None:
            raise SurfaceLuaError(f"No keybind registered for {norm_keys!r}", code="keybind_not_found")

        ops: list[SurfaceOp] = []
        cleaned_logs: tuple[dict[str, str], ...] = ()
        log_secrets: tuple[str, ...] = ()
        instructions_used = 0

        if matched_kb.kind == "callback" and matched_kb.callback_index is not None:
            safe_state, _, _ = redact_surface_mapping(state or {})
            response = self._run_lua_sandbox(
                {
                    "mode": "keybind",
                    "max_instructions": self.max_instructions,
                    "max_ops_cap": self.max_ops_per_event + 1,
                    "scripts": [{"name": s.name, "source": s.source} for s in self._scripts],
                    "callback_index": matched_kb.callback_index,
                    "keybind_source": matched_kb.source,
                    "keys": norm_keys,
                    "ctx": {
                        "dry_run": bool(dry_run),
                        "keys": norm_keys,
                        "mode": mode,
                        "now_ms": effective_now_ms,
                        "state": safe_state,
                        "surfaces": safe_state.get("surfaces", {}),
                        "active_scene": safe_state.get("active_scene"),
                    },
                }
            )
            instructions_used = int(response.get("instructions_used") or 0)
            cleaned_logs, log_secrets = self._redact_logs(response.get("logs"))
            raw_ops = response.get("ops") or []
            if len(raw_ops) > self.max_ops_per_event:
                raise LuaPolicyRefusal(
                    f"Keybind {norm_keys!r} emitted {len(raw_ops)} ops, exceeding max_ops_per_event ({self.max_ops_per_event})",
                    code="max_ops_exceeded",
                )
            ops = self._parse_ops(raw_ops)
        elif matched_kb.kind == "spec":
            spec = dict(matched_kb.spec)
            if "scene" in spec:
                op = SurfaceOp(
                    op=SurfaceOpKind.APPLY_SCENE,
                    scene_name=str(spec["scene"]),
                    payload=spec,
                    source=matched_kb.source,
                    hook_id=f"keybind:{norm_keys}",
                )
            else:
                raw_op = str(spec.get("op") or "toggle").lower()
                op = SurfaceOp(
                    op=SurfaceOpKind(raw_op),
                    surface_id=str(spec.get("surface_id") or spec.get("id") or "") or None,
                    scene_name=str(spec.get("scene_name") or "") or None,
                    payload=spec,
                    source=matched_kb.source,
                    hook_id=f"keybind:{norm_keys}",
                )
            _validate_surface_op_policy(op)
            ops = [op]
        elif matched_kb.kind == "action" and matched_kb.action:
            action = matched_kb.action.strip()
            if action.startswith("scene:"):
                op = SurfaceOp(
                    op=SurfaceOpKind.APPLY_SCENE,
                    scene_name=action.split(":", 1)[1].strip(),
                    source=matched_kb.source,
                    hook_id=f"keybind:{norm_keys}",
                )
            elif action == "surface.hide_all":
                op = SurfaceOp(
                    op=SurfaceOpKind.HIDE_ALL,
                    source=matched_kb.source,
                    hook_id=f"keybind:{norm_keys}",
                )
            elif action.startswith("surface.") and ":" in action:
                op_part, target = action[len("surface.") :].split(":", 1)
                op = SurfaceOp(
                    op=SurfaceOpKind(op_part.strip().lower()),
                    surface_id=target.strip(),
                    source=matched_kb.source,
                    hook_id=f"keybind:{norm_keys}",
                )
            else:
                raise LuaPolicyRefusal(
                    f"Unsupported keybind action string {action!r}",
                    code="invalid_op",
                )
            _validate_surface_op_policy(op)
            ops = [op]

        ev = SurfaceEvent(
            name=f"keybind:{norm_keys}",
            payload={"keys": norm_keys, "mode": mode},
            timestamp_ms=effective_now_ms,
            source="keybind",
        )
        trace = LuaDispatchTrace(
            trace_id=f"kb-{uuid4().hex[:12]}",
            schema_version=SCHEMA_VERSION,
            event_name=ev.name,
            event_id=ev.event_id,
            dry_run=bool(dry_run),
            depth=0,
            instructions_used=instructions_used,
            event_summary=ev.to_redacted_dict(),
            ops=tuple(op.to_redacted_dict() for op in ops),
            logs=cleaned_logs,
            secret_redactions=log_secrets,
        )
        if not dry_run:
            self._record_trace(trace)

        return LuaOrchestrationPlan(
            schema_version=SCHEMA_VERSION,
            dry_run=bool(dry_run),
            ops=tuple(ops),
            scenes=self.scenes,
            keybinds=self.keybinds,
            matches=self.matches,
            hooks=self.hooks,
            event=ev,
            trace=trace,
            instructions_used=instructions_used,
        )

    def route_mcp_event(
        self,
        server: str,
        event_name: str,
        payload: Mapping[str, Any] | None = None,
        *,
        event_id: str | None = None,
        subscription_id: str | None = None,
        cursor: str | None = None,
        dry_run: bool = False,
        state: Mapping[str, Any] | None = None,
        now_ms: int | None = None,
        raise_on_policy_error: bool = True,
    ) -> LuaOrchestrationPlan:
        """Bridge a normalized SEP-3415 MCP event into `mcp:<server>/<event_name>` Lua hooks."""
        clean_server = _require_non_empty_str(server, "server")
        clean_event = _require_non_empty_str(event_name, "event_name")
        canonical_name = f"mcp:{clean_server}/{clean_event}"

        envelope = SurfaceEvent(
            name=canonical_name,
            payload=copy.deepcopy(dict(payload or {})),
            event_id=event_id or f"mcp-{uuid4().hex[:12]}",
            timestamp_ms=now_ms if now_ms is not None else int(time.time() * 1000),
            server=clean_server,
            event_name=clean_event,
            subscription_id=subscription_id,
            cursor=cursor,
            source="mcp",
            depth=0,
        )
        return self.dispatch_event(
            envelope,
            dry_run=dry_run,
            state=state,
            now_ms=now_ms,
            raise_on_policy_error=raise_on_policy_error,
        )

    def route_rex_event(
        self,
        rex_event: Any,
        *,
        dry_run: bool = False,
        state: Mapping[str, Any] | None = None,
        now_ms: int | None = None,
        raise_on_policy_error: bool = True,
    ) -> LuaOrchestrationPlan:
        """Bridge a `RexEvent` (from `mcp_events_rex`) or `McpEvent` directly into Lua hooks."""
        server = getattr(rex_event, "server", None)
        ev_name = getattr(rex_event, "event_name", None) or getattr(rex_event, "kind", None)
        if isinstance(ev_name, StrEnum):
            ev_name = ev_name.value
        if not server or not ev_name:
            raise SurfaceLuaError(
                "rex_event must expose non-empty `server` and `event_name` (or `kind`) attributes",
                code="invalid_event",
            )
        raw_payload = getattr(rex_event, "payload", None)
        payload_dict = copy.deepcopy(dict(raw_payload)) if isinstance(raw_payload, Mapping) else {}
        summary = getattr(rex_event, "summary", None)
        if isinstance(summary, str) and summary and "summary" not in payload_dict:
            payload_dict["summary"] = summary
        return self.route_mcp_event(
            str(server),
            str(ev_name),
            payload_dict,
            event_id=getattr(rex_event, "event_id", None),
            subscription_id=getattr(rex_event, "subscription_id", None),
            cursor=getattr(rex_event, "cursor", None),
            dry_run=dry_run,
            state=state,
            now_ms=now_ms,
            raise_on_policy_error=raise_on_policy_error,
        )
