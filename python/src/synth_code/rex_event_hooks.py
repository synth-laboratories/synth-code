"""Bounded local session event hooks, idempotent replay, and redacted diagnostics for Rex.

This module provides a self-contained, local-first event hook engine for reacting to
versioned local lifecycle events with strict safety boundaries:

1. **Versioned Filtered Local Lifecycle Events** (``SCHEMA_VERSION = "synth.rex-local-event.v1"``):
   - ``LocalEventKind`` covers ``SESSION_CHANGED``, ``MANAGER_REPLY``, ``JOB_STATUS``,
     ``QUESTION_PENDING``, ``VISUAL_SELECTION``, ``RECONNECTED``, and ``PERMISSION_CHANGED``.
   - ``LocalSessionEvent`` defaults to strict redaction when exported for diagnostics,
     automatically omitting local ``selection``, ``evidence``, ``clipboard``, ``transcript``,
     and ``provider_data`` fields as well as scrubbing secret-shaped strings.

2. **Bounded Hook Policy & Typed Actions** (``HookSpec``, ``HookAction``, ``RexEventHookEngine``):
   - Project, run, event-kind, and active scope/generation checks reject stale scope
     events BEFORE hook execution with ``stale_scope``.
   - Enforces per-hook rate limits (``max_runs_per_window`` / ``window_seconds``), max total
     work limits (``max_total_runs``), coalescing (``coalesce_key`` / ``coalesce_window_seconds``),
     and recursion guards (``max_recursion_depth``, rejecting loops with
     ``recursion_limit_exceeded``).
   - Strictly refuses forbidden consequential effects (``auto_approve``, ``hidden_model_call``,
     ``background_recording``, ``grant_escalation``) with ``HookPolicyRefusalError`` and
     inspectable refusal records — never bypassed, even with a user gesture token.
   - Consequential actions (``requires_user_gesture=True``) return ``pending_preview_gesture``
     unless an explicit verified user gesture token is provided.

3. **Durable ``0o600`` Atomic Cursor & Idempotent Replay**:
   - Tracks per-hook ``committed_seq`` and ``processed_event_ids`` atomically on disk with
     ``0o600`` permissions so duplicate deliveries, reconnects, and crashes/restarts replay
     with zero duplicate hook executions.

4. **Controls, Failure Isolation, Synthetic Replay & Diagnostics**:
   - Supports ``pause_hook``, ``resume_hook``, ``revoke_hook``, ``revoke_profile``,
     ``disable_all``, ``enable_all``, and ``uninstall`` (leaving the base client working
     cleanly with zero hooks loaded).
   - Isolates hook exceptions into redacted diagnostic records so a failing hook never
     prevents healthy hooks from running.
   - ``dry_run(events)`` performs side-effect-free synthetic replay, and ``explain_run(trace_id)``
     explains why every hook ran, coalesced, skipped, or was refused without leaking
     sensitive local payloads.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from .limits import LIMITS
from .redact import redact as _redact_core_secrets

__all__ = [
    "CONSEQUENTIAL_ACTION_KINDS",
    "DEFAULT_MAX_RECURSION_DEPTH",
    "DEFAULT_MAX_RUNS_PER_WINDOW",
    "DEFAULT_MAX_TOTAL_RUNS",
    "DEFAULT_WINDOW_SECONDS",
    "DIAGNOSTIC_SCHEMA_VERSION",
    "FORBIDDEN_EFFECTS",
    "MAX_PROCESSED_EVENT_IDS",
    "MAX_STORED_TRACES",
    "SAFE_ACTION_KINDS",
    "SCHEMA_VERSION",
    "STATE_SCHEMA_VERSION",
    "DispatchTrace",
    "DryRunReport",
    "HookAction",
    "HookActionKind",
    "HookContext",
    "HookCursorSnapshot",
    "HookDecisionRecord",
    "HookNotFoundError",
    "HookOutcome",
    "HookPolicyRefusalError",
    "HookRevokedError",
    "HookSpec",
    "HookStateStore",
    "HookStorageError",
    "HookTraceNotFoundError",
    "HookValidationError",
    "LocalEventKind",
    "LocalSessionEvent",
    "RexEventHookEngine",
    "RexEventHookError",
    "RunExplanation",
    "redact_event_for_diagnostics",
    "redact_mapping",
    "redact_text",
]

SCHEMA_VERSION = "synth.rex-local-event.v1"
STATE_SCHEMA_VERSION = "synth.rex-event-hook-state.v1"
DIAGNOSTIC_SCHEMA_VERSION = "synth.rex-event-hook-diagnostic.v1"

DEFAULT_MAX_RUNS_PER_WINDOW = LIMITS.rex_hook_window_runs
DEFAULT_WINDOW_SECONDS = LIMITS.rex_hook_window_seconds
DEFAULT_MAX_TOTAL_RUNS = LIMITS.rex_hook_total_runs
DEFAULT_MAX_RECURSION_DEPTH = LIMITS.rex_hook_depth
MAX_PROCESSED_EVENT_IDS = LIMITS.rex_hook_processed_ids
MAX_STORED_TRACES = LIMITS.rex_hook_traces
_MAX_STATE_FILE_BYTES = LIMITS.rex_hook_state_bytes

FORBIDDEN_EFFECTS: frozenset[str] = frozenset(
    {
        "auto_approve",
        "hidden_model_call",
        "background_recording",
        "grant_escalation",
    }
)

CONSEQUENTIAL_ACTION_KINDS: frozenset[str] = frozenset(
    {
        "propose_job_action",
        "propose_config_change",
        "propose_command",
    }
)

SAFE_ACTION_KINDS: frozenset[str] = frozenset(
    {
        "update_progress",
        "notify_user",
        "prompt_human_decision",
        "open_panel",
        "focus_panel",
        "pin_artifact",
        "snapshot_view",
        "log_note",
        "emit_local_event",
    }
)

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")

_SENSITIVE_KEY_EXACT: frozenset[str] = frozenset(
    {
        "selection",
        "evidence",
        "clipboard",
        "transcript",
        "provider_data",
        "provider_token",
        "provider_secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "session_token",
        "user_gesture_token",
        "auth_token",
        "bearer",
        "authorization",
        "cookie",
        "cookies",
        "password",
        "passwd",
        "secret",
        "private_key",
        "credential",
        "credentials",
    }
)

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "selection",
    "evidence",
    "clipboard",
    "transcript",
    "provider_data",
    "provider_token",
    "provider_secret",
    "api_key",
    "apikey",
    "private_key",
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "credential",
    "bearer",
)

_EXTRA_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("provider_token", re.compile(r"\b(?:sk|pk|rk)_(?:live|test|proj)_[A-Za-z0-9_-]{12,}\b")),
    ("provider_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b")),
    ("provider_token", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("provider_token", re.compile(r"\b(?:tok|pat|prov)_[A-Za-z0-9_-]{16,}\b")),
)


# ---------------------------------------------------------------- enums


class LocalEventKind(StrEnum):
    """Supported versioned local lifecycle events emitted for Rex hooks."""

    SESSION_CHANGED = "session_changed"
    MANAGER_REPLY = "manager_reply"
    JOB_STATUS = "job_status"
    QUESTION_PENDING = "question_pending"
    VISUAL_SELECTION = "visual_selection"
    RECONNECTED = "reconnected"
    PERMISSION_CHANGED = "permission_changed"


class HookActionKind(StrEnum):
    """Typed actions a local session event hook may propose."""

    UPDATE_PROGRESS = "update_progress"
    NOTIFY_USER = "notify_user"
    PROMPT_HUMAN_DECISION = "prompt_human_decision"
    OPEN_PANEL = "open_panel"
    FOCUS_PANEL = "focus_panel"
    PIN_ARTIFACT = "pin_artifact"
    SNAPSHOT_VIEW = "snapshot_view"
    LOG_NOTE = "log_note"
    EMIT_LOCAL_EVENT = "emit_local_event"
    PROPOSE_JOB_ACTION = "propose_job_action"
    PROPOSE_CONFIG_CHANGE = "propose_config_change"
    PROPOSE_COMMAND = "propose_command"


class HookOutcome(StrEnum):
    """Inspectable outcome of evaluating one hook against one event."""

    EXECUTED = "executed"
    DRY_RUN_WOULD_EXECUTE = "dry_run_would_execute"
    COALESCED = "coalesced"
    SKIPPED = "skipped"
    REFUSED = "refused"
    PENDING_PREVIEW_GESTURE = "pending_preview_gesture"
    FAILED = "failed"


# ---------------------------------------------------------------- errors


class RexEventHookError(ValueError):
    """Base error for local Rex event hook operations."""


class HookValidationError(RexEventHookError):
    """Raised when an event, hook spec, or action fails schema validation."""


class HookPolicyRefusalError(RexEventHookError):
    """Raised when a hook violates the strict local safety policy."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        hook_id: str,
        effect: str | None = None,
        record: HookDecisionRecord | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.hook_id = hook_id
        self.effect = effect
        self.record = record


class HookRevokedError(HookPolicyRefusalError):
    """Raised when attempting to register or resume a revoked hook or profile."""


class HookNotFoundError(RexEventHookError):
    """Raised when an operation references an unknown hook_id."""


class HookStorageError(RexEventHookError):
    """Raised when durable 0o600 hook state storage fails validation or I/O."""


class HookTraceNotFoundError(KeyError):
    """Raised when explain_run cannot find the requested trace_id."""


# ---------------------------------------------------------------- validation & redaction


def _require_id(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HookValidationError(f"{field_name} must be a non-empty string")
    cleaned = value.strip()
    if not _ID_RE.match(cleaned):
        raise HookValidationError(
            f"{field_name} must match {_ID_RE.pattern!r}, got {cleaned!r}"
        )
    return cleaned


def _require_non_negative_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HookValidationError(f"{field_name} must be a non-negative integer")
    return value


def _require_positive_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise HookValidationError(f"{field_name} must be a positive integer")
    return value


def _require_finite_number(value: float, field_name: str, *, allow_zero: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HookValidationError(f"{field_name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise HookValidationError(f"{field_name} must be finite")
    if allow_zero:
        if result < 0.0:
            raise HookValidationError(f"{field_name} must be non-negative")
    elif result <= 0.0:
        raise HookValidationError(f"{field_name} must be positive")
    return result


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_KEY_EXACT:
        return True
    return any(sub in normalized for sub in _SENSITIVE_KEY_SUBSTRINGS)


def redact_text(text: str) -> tuple[str, tuple[str, ...]]:
    """Scrub secret-shaped substrings from text and return (redacted_text, secret_kinds)."""
    redacted, core_kinds = _redact_core_secrets(text)
    found: list[str] = [str(kind) for kind in core_kinds]
    for kind_label, pattern in _EXTRA_SECRET_RULES:
        if pattern.search(redacted):
            found.append(kind_label)
            redacted = pattern.sub(f"[REDACTED:{kind_label}]", redacted)
    return redacted, tuple(dict.fromkeys(found))


def _sanitize_value(
    value: Any,
    *,
    path_prefix: str,
    omitted_fields: list[str],
    secret_kinds: list[str],
) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        cleaned, kinds = redact_text(value)
        secret_kinds.extend(kinds)
        return cleaned
    if isinstance(value, Mapping):
        safe: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            field_path = f"{path_prefix}.{key}" if path_prefix else key
            if _is_sensitive_key(key):
                omitted_fields.append(field_path)
                continue
            safe[key] = _sanitize_value(
                item,
                path_prefix=field_path,
                omitted_fields=omitted_fields,
                secret_kinds=secret_kinds,
            )
        return safe
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        return [
            _sanitize_value(
                item,
                path_prefix=f"{path_prefix}[{idx}]" if path_prefix else f"[{idx}]",
                omitted_fields=omitted_fields,
                secret_kinds=secret_kinds,
            )
            for idx, item in enumerate(items)
        ]
    cleaned, kinds = redact_text(str(value))
    secret_kinds.extend(kinds)
    return cleaned


def redact_mapping(
    data: Mapping[str, Any], *, prefix: str = ""
) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
    """Recursively omit sensitive fields and scrub secret-shaped strings from a mapping."""
    omitted: list[str] = []
    secret_kinds: list[str] = []
    safe = _sanitize_value(
        data,
        path_prefix=prefix,
        omitted_fields=omitted,
        secret_kinds=secret_kinds,
    )
    assert isinstance(safe, dict)
    return safe, tuple(dict.fromkeys(omitted)), tuple(dict.fromkeys(secret_kinds))


# ---------------------------------------------------------------- data models


@dataclass(frozen=True, slots=True)
class LocalSessionEvent:
    """Versioned local lifecycle event delivered to bounded Rex hooks."""

    event_id: str
    seq: int
    kind: LocalEventKind
    project_id: str
    run_id: str
    generation: int
    emitted_ts: float
    summary: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_id", _require_id(self.event_id, "event_id"))
        object.__setattr__(self, "seq", _require_non_negative_int(self.seq, "seq"))
        kind = (
            self.kind
            if isinstance(self.kind, LocalEventKind)
            else LocalEventKind(str(self.kind))
        )
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "project_id", _require_id(self.project_id, "project_id"))
        object.__setattr__(self, "run_id", _require_id(self.run_id, "run_id"))
        object.__setattr__(
            self, "generation", _require_non_negative_int(self.generation, "generation")
        )
        object.__setattr__(
            self, "emitted_ts", _require_finite_number(self.emitted_ts, "emitted_ts")
        )
        if not isinstance(self.summary, str):
            raise HookValidationError("summary must be a string")
        if not isinstance(self.payload, Mapping):
            raise HookValidationError("payload must be a mapping")
        object.__setattr__(self, "payload", copy.deepcopy(dict(self.payload)))
        if self.schema_version != SCHEMA_VERSION:
            raise HookValidationError(
                f"Unsupported event schema_version {self.schema_version!r}; expected {SCHEMA_VERSION!r}"
            )

    def to_redacted_dict(self) -> dict[str, Any]:
        """Export a strictly redacted representation safe for diagnostics and logs."""
        return redact_event_for_diagnostics(self)

    def to_dict(self, *, redact: bool = True) -> dict[str, Any]:
        """Serialize the event; defaults to redacted export for safety."""
        if redact:
            return self.to_redacted_dict()
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "seq": self.seq,
            "kind": self.kind.value,
            "project_id": self.project_id,
            "run_id": self.run_id,
            "generation": self.generation,
            "emitted_ts": self.emitted_ts,
            "summary": self.summary,
            "payload": copy.deepcopy(dict(self.payload)),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LocalSessionEvent:
        if not isinstance(raw, Mapping):
            raise HookValidationError("Event data must be a mapping")
        schema_version = raw.get("schema_version", SCHEMA_VERSION)
        if schema_version != SCHEMA_VERSION:
            raise HookValidationError(
                f"Unsupported event schema_version {schema_version!r}; expected {SCHEMA_VERSION!r}"
            )
        try:
            kind = LocalEventKind(str(raw["kind"]))
        except (KeyError, ValueError) as exc:
            raise HookValidationError(f"Invalid event kind: {exc}") from exc
        for required in ("event_id", "seq", "project_id", "run_id", "generation", "emitted_ts"):
            if required not in raw:
                raise HookValidationError(f"Missing required event field {required!r}")
        return cls(
            event_id=raw["event_id"],
            seq=raw["seq"],
            kind=kind,
            project_id=raw["project_id"],
            run_id=raw["run_id"],
            generation=raw["generation"],
            emitted_ts=raw["emitted_ts"],
            summary=raw.get("summary", ""),
            payload=raw.get("payload", {}),
            schema_version=schema_version,
        )


def redact_event_for_diagnostics(event: LocalSessionEvent) -> dict[str, Any]:
    """Produce a strictly redacted diagnostic snapshot of a LocalSessionEvent."""
    safe_summary, summary_secrets = redact_text(event.summary)
    safe_payload, omitted_fields, payload_secrets = redact_mapping(event.payload)
    all_secrets = tuple(dict.fromkeys([*summary_secrets, *payload_secrets]))
    return {
        "schema_version": event.schema_version,
        "event_id": event.event_id,
        "seq": event.seq,
        "kind": event.kind.value,
        "project_id": event.project_id,
        "run_id": event.run_id,
        "generation": event.generation,
        "emitted_ts": event.emitted_ts,
        "summary": safe_summary,
        "payload": safe_payload,
        "omitted_fields": list(omitted_fields),
        "secret_redactions": list(all_secrets),
    }


@dataclass(frozen=True, slots=True)
class HookAction:
    """Typed action proposed by a local session event hook."""

    action_kind: str | HookActionKind
    target: str = ""
    summary: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)
    requires_user_gesture: bool = False
    follow_up_event: LocalSessionEvent | None = None

    def __post_init__(self) -> None:
        raw_kind = (
            self.action_kind.value
            if isinstance(self.action_kind, HookActionKind)
            else str(self.action_kind)
        )
        normalized = raw_kind.strip().lower()
        if not normalized:
            raise HookValidationError("action_kind must be a non-empty string")
        object.__setattr__(self, "action_kind", normalized)
        if not isinstance(self.target, str):
            raise HookValidationError("target must be a string")
        if not isinstance(self.summary, str):
            raise HookValidationError("summary must be a string")
        if not isinstance(self.params, Mapping):
            raise HookValidationError("params must be a mapping")
        object.__setattr__(self, "params", copy.deepcopy(dict(self.params)))
        if not isinstance(self.requires_user_gesture, bool):
            raise HookValidationError("requires_user_gesture must be a bool")
        if self.follow_up_event is not None and not isinstance(
            self.follow_up_event, LocalSessionEvent
        ):
            raise HookValidationError("follow_up_event must be a LocalSessionEvent or None")

    @property
    def normalized_kind(self) -> str:
        return str(self.action_kind).strip().lower()

    @property
    def effective_requires_user_gesture(self) -> bool:
        return self.requires_user_gesture or self.normalized_kind in CONSEQUENTIAL_ACTION_KINDS

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_target, target_secrets = redact_text(self.target)
        safe_summary, summary_secrets = redact_text(self.summary)
        safe_params, omitted_fields, param_secrets = redact_mapping(self.params)
        all_secrets = tuple(dict.fromkeys([*target_secrets, *summary_secrets, *param_secrets]))
        data: dict[str, Any] = {
            "action_kind": self.normalized_kind,
            "target": safe_target,
            "summary": safe_summary,
            "params": safe_params,
            "requires_user_gesture": self.effective_requires_user_gesture,
            "omitted_fields": list(omitted_fields),
            "secret_redactions": list(all_secrets),
        }
        if self.follow_up_event is not None:
            data["follow_up_event_id"] = self.follow_up_event.event_id
            data["follow_up_event_kind"] = self.follow_up_event.kind.value
        return data


@dataclass(frozen=True, slots=True)
class HookContext:
    """Read-only execution context passed into a hook handler."""

    hook_id: str
    profile_id: str
    trace_id: str
    dry_run: bool
    recursion_depth: int
    committed_seq: int
    total_runs: int


HookHandler = Callable[
    [LocalSessionEvent, HookContext],
    HookAction | Sequence[HookAction] | None,
]
ActionExecutor = Callable[["HookSpec", LocalSessionEvent, HookAction], Any]
GestureVerifier = Callable[[str, "HookSpec", LocalSessionEvent, HookAction], bool]


@dataclass(frozen=True, slots=True)
class HookSpec:
    """Bounded policy specification for a local Rex session event hook."""

    hook_id: str
    event_kinds: Iterable[LocalEventKind | str]
    project_ids: Iterable[str] = ()
    run_ids: Iterable[str] = ()
    required_generation: int | None = None
    profile_id: str = "default"
    name: str = ""
    declared_actions: Iterable[str | HookActionKind] = ()
    max_runs_per_window: int = DEFAULT_MAX_RUNS_PER_WINDOW
    window_seconds: float = DEFAULT_WINDOW_SECONDS
    max_total_runs: int = DEFAULT_MAX_TOTAL_RUNS
    coalesce_key: str | Callable[[LocalSessionEvent], str | None] | None = None
    coalesce_window_seconds: float = 0.0
    max_recursion_depth: int = 1
    enabled: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "hook_id", _require_id(self.hook_id, "hook_id"))
        object.__setattr__(self, "profile_id", _require_id(self.profile_id, "profile_id"))
        if not isinstance(self.name, str):
            raise HookValidationError("name must be a string")

        normalized_kinds: list[LocalEventKind] = []
        for raw_kind in self.event_kinds:
            kind = (
                raw_kind
                if isinstance(raw_kind, LocalEventKind)
                else LocalEventKind(str(raw_kind))
            )
            normalized_kinds.append(kind)
        if not normalized_kinds:
            raise HookValidationError("event_kinds must contain at least one LocalEventKind")
        object.__setattr__(self, "event_kinds", frozenset(normalized_kinds))

        object.__setattr__(
            self,
            "project_ids",
            frozenset(_require_id(pid, "project_id") for pid in self.project_ids),
        )
        object.__setattr__(
            self,
            "run_ids",
            frozenset(_require_id(rid, "run_id") for rid in self.run_ids),
        )
        if self.required_generation is not None:
            object.__setattr__(
                self,
                "required_generation",
                _require_non_negative_int(self.required_generation, "required_generation"),
            )

        normalized_declared = frozenset(
            (a.value if isinstance(a, HookActionKind) else str(a)).strip().lower()
            for a in self.declared_actions
            if str(a).strip()
        )
        object.__setattr__(self, "declared_actions", normalized_declared)

        object.__setattr__(
            self,
            "max_runs_per_window",
            _require_positive_int(self.max_runs_per_window, "max_runs_per_window"),
        )
        object.__setattr__(
            self,
            "window_seconds",
            _require_finite_number(
                self.window_seconds, "window_seconds", allow_zero=False
            ),
        )
        object.__setattr__(
            self,
            "max_total_runs",
            _require_positive_int(self.max_total_runs, "max_total_runs"),
        )
        if self.coalesce_key is not None and not (
            isinstance(self.coalesce_key, str) or callable(self.coalesce_key)
        ):
            raise HookValidationError("coalesce_key must be a string, callable, or None")
        object.__setattr__(
            self,
            "coalesce_window_seconds",
            _require_finite_number(
                self.coalesce_window_seconds, "coalesce_window_seconds", allow_zero=True
            ),
        )
        object.__setattr__(
            self,
            "max_recursion_depth",
            _require_non_negative_int(self.max_recursion_depth, "max_recursion_depth"),
        )
        if not isinstance(self.enabled, bool):
            raise HookValidationError("enabled must be a bool")


@dataclass(frozen=True, slots=True)
class HookDecisionRecord:
    """Redacted diagnostic record explaining how a hook reacted to an event."""

    hook_id: str
    profile_id: str
    outcome: HookOutcome
    reason_code: str
    explanation: str
    recursion_depth: int = 0
    coalesce_key: str | None = None
    policy_violation: str | None = None
    user_gesture_required: bool = False
    user_gesture_verified: bool = False
    actions: tuple[dict[str, Any], ...] = ()
    preview_actions: tuple[dict[str, Any], ...] = ()
    error_type: str | None = None
    error_message: str | None = None
    cursor_before: int = -1
    cursor_after: int = -1

    def to_dict(self) -> dict[str, Any]:
        return {
            "hook_id": self.hook_id,
            "profile_id": self.profile_id,
            "outcome": self.outcome.value,
            "reason_code": self.reason_code,
            "explanation": self.explanation,
            "recursion_depth": self.recursion_depth,
            "coalesce_key": self.coalesce_key,
            "policy_violation": self.policy_violation,
            "user_gesture_required": self.user_gesture_required,
            "user_gesture_verified": self.user_gesture_verified,
            "actions": [copy.deepcopy(a) for a in self.actions],
            "preview_actions": [copy.deepcopy(a) for a in self.preview_actions],
            "error_type": self.error_type,
            "error_message": self.error_message,
            "cursor_before": self.cursor_before,
            "cursor_after": self.cursor_after,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> HookDecisionRecord:
        return cls(
            hook_id=str(raw["hook_id"]),
            profile_id=str(raw.get("profile_id", "default")),
            outcome=HookOutcome(str(raw["outcome"])),
            reason_code=str(raw["reason_code"]),
            explanation=str(raw["explanation"]),
            recursion_depth=int(raw.get("recursion_depth", 0)),
            coalesce_key=raw.get("coalesce_key"),
            policy_violation=raw.get("policy_violation"),
            user_gesture_required=bool(raw.get("user_gesture_required", False)),
            user_gesture_verified=bool(raw.get("user_gesture_verified", False)),
            actions=tuple(copy.deepcopy(a) for a in raw.get("actions", ())),
            preview_actions=tuple(copy.deepcopy(a) for a in raw.get("preview_actions", ())),
            error_type=raw.get("error_type"),
            error_message=raw.get("error_message"),
            cursor_before=int(raw.get("cursor_before", -1)),
            cursor_after=int(raw.get("cursor_after", -1)),
        )


@dataclass(frozen=True, slots=True)
class DispatchTrace:
    """Redacted trace of dispatching a single event across registered hooks."""

    trace_id: str
    schema_version: str
    dry_run: bool
    recursion_depth: int
    event: dict[str, Any]
    decisions: tuple[HookDecisionRecord, ...]
    follow_up_traces: tuple[DispatchTrace, ...] = ()
    dispatched_ts: float = 0.0

    @property
    def executed_hooks(self) -> tuple[str, ...]:
        return tuple(
            d.hook_id
            for d in self.decisions
            if d.outcome in {HookOutcome.EXECUTED, HookOutcome.DRY_RUN_WOULD_EXECUTE}
        )

    @property
    def refused_hooks(self) -> tuple[str, ...]:
        return tuple(d.hook_id for d in self.decisions if d.outcome is HookOutcome.REFUSED)

    @property
    def skipped_hooks(self) -> tuple[str, ...]:
        return tuple(d.hook_id for d in self.decisions if d.outcome is HookOutcome.SKIPPED)

    @property
    def coalesced_hooks(self) -> tuple[str, ...]:
        return tuple(d.hook_id for d in self.decisions if d.outcome is HookOutcome.COALESCED)

    @property
    def failed_hooks(self) -> tuple[str, ...]:
        return tuple(d.hook_id for d in self.decisions if d.outcome is HookOutcome.FAILED)

    @property
    def pending_gesture_hooks(self) -> tuple[str, ...]:
        return tuple(
            d.hook_id
            for d in self.decisions
            if d.outcome is HookOutcome.PENDING_PREVIEW_GESTURE
        )

    def decision_for(self, hook_id: str) -> HookDecisionRecord | None:
        for decision in self.decisions:
            if decision.hook_id == hook_id:
                return decision
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "schema_version": self.schema_version,
            "dry_run": self.dry_run,
            "recursion_depth": self.recursion_depth,
            "event": copy.deepcopy(self.event),
            "decisions": [d.to_dict() for d in self.decisions],
            "follow_up_traces": [t.to_dict() for t in self.follow_up_traces],
            "dispatched_ts": self.dispatched_ts,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DispatchTrace:
        return cls(
            trace_id=str(raw["trace_id"]),
            schema_version=str(raw.get("schema_version", DIAGNOSTIC_SCHEMA_VERSION)),
            dry_run=bool(raw.get("dry_run", False)),
            recursion_depth=int(raw.get("recursion_depth", 0)),
            event=copy.deepcopy(dict(raw["event"])),
            decisions=tuple(HookDecisionRecord.from_dict(d) for d in raw.get("decisions", ())),
            follow_up_traces=tuple(
                cls.from_dict(ft) for ft in raw.get("follow_up_traces", ())
            ),
            dispatched_ts=float(raw.get("dispatched_ts", 0.0)),
        )


@dataclass(frozen=True, slots=True)
class RunExplanation:
    """Human- and machine-readable redacted explanation of a hook dispatch run."""

    trace_id: str
    schema_version: str
    dry_run: bool
    event: dict[str, Any]
    decisions: tuple[HookDecisionRecord, ...]
    follow_up_explanations: tuple[RunExplanation, ...]
    counts: dict[str, int]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "schema_version": self.schema_version,
            "dry_run": self.dry_run,
            "event": copy.deepcopy(self.event),
            "decisions": [d.to_dict() for d in self.decisions],
            "follow_up_explanations": [f.to_dict() for f in self.follow_up_explanations],
            "counts": dict(self.counts),
            "summary": self.summary,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)


@dataclass(frozen=True, slots=True)
class DryRunReport:
    """Aggregate report returned by synthetic replay (`dry_run`)."""

    traces: tuple[DispatchTrace, ...]
    explanations: tuple[RunExplanation, ...]
    total_events: int
    counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_events": self.total_events,
            "counts": dict(self.counts),
            "traces": [t.to_dict() for t in self.traces],
            "explanations": [e.to_dict() for e in self.explanations],
        }


@dataclass(frozen=True, slots=True)
class HookCursorSnapshot:
    """Read-only snapshot of a hook's durable cursor and lifecycle state."""

    hook_id: str
    profile_id: str
    committed_seq: int
    committed_seq_by_project: dict[str, int]
    processed_event_ids: tuple[str, ...]
    total_runs: int
    paused: bool
    revoked: bool
    revoked_reason: str | None


# ---------------------------------------------------------------- durable 0o600 store


@dataclass
class _HookRuntimeState:
    hook_id: str
    profile_id: str = "default"
    committed_seq: int = -1
    committed_seq_by_project: dict[str, int] = field(default_factory=dict)
    processed_event_ids: list[str] = field(default_factory=list)
    total_runs: int = 0
    window_run_timestamps: list[float] = field(default_factory=list)
    last_coalesce_ts: dict[str, float] = field(default_factory=dict)
    paused: bool = False
    revoked: bool = False
    revoked_reason: str | None = None

    def mark_processed(self, event_id: str, project_id: str, seq: int) -> None:
        self.committed_seq = max(self.committed_seq, seq)
        prev_project_seq = self.committed_seq_by_project.get(project_id, -1)
        if seq > prev_project_seq:
            self.committed_seq_by_project[project_id] = seq
        if event_id not in self.processed_event_ids:
            self.processed_event_ids.append(event_id)
            if len(self.processed_event_ids) > MAX_PROCESSED_EVENT_IDS:
                overflow = len(self.processed_event_ids) - MAX_PROCESSED_EVENT_IDS
                del self.processed_event_ids[:overflow]

    def has_processed(self, event_id: str, project_id: str, seq: int) -> tuple[bool, str]:
        if event_id in self.processed_event_ids:
            return True, f"Event {event_id!r} was already processed by hook {self.hook_id!r}."
        project_cursor = self.committed_seq_by_project.get(project_id, -1)
        if seq <= project_cursor:
            return (
                True,
                (
                    f"Event seq {seq} is at or behind committed cursor {project_cursor} "
                    f"for project {project_id!r}."
                ),
            )
        return False, ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "hook_id": self.hook_id,
            "profile_id": self.profile_id,
            "committed_seq": self.committed_seq,
            "committed_seq_by_project": dict(self.committed_seq_by_project),
            "processed_event_ids": list(self.processed_event_ids),
            "total_runs": self.total_runs,
            "window_run_timestamps": list(self.window_run_timestamps),
            "last_coalesce_ts": dict(self.last_coalesce_ts),
            "paused": self.paused,
            "revoked": self.revoked,
            "revoked_reason": self.revoked_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _HookRuntimeState:
        return cls(
            hook_id=str(raw["hook_id"]),
            profile_id=str(raw.get("profile_id", "default")),
            committed_seq=int(raw.get("committed_seq", -1)),
            committed_seq_by_project={
                str(k): int(v) for k, v in dict(raw.get("committed_seq_by_project", {})).items()
            },
            processed_event_ids=[str(eid) for eid in raw.get("processed_event_ids", [])],
            total_runs=int(raw.get("total_runs", 0)),
            window_run_timestamps=[float(ts) for ts in raw.get("window_run_timestamps", [])],
            last_coalesce_ts={
                str(k): float(v) for k, v in dict(raw.get("last_coalesce_ts", {})).items()
            },
            paused=bool(raw.get("paused", False)),
            revoked=bool(raw.get("revoked", False)),
            revoked_reason=raw.get("revoked_reason"),
        )


@dataclass
class _EnginePersistentState:
    schema_version: str = STATE_SCHEMA_VERSION
    disabled: bool = False
    uninstalled: bool = False
    active_project_id: str | None = None
    active_generations: dict[str, int] = field(default_factory=dict)
    revoked_profiles: list[str] = field(default_factory=list)
    hooks: dict[str, _HookRuntimeState] = field(default_factory=dict)
    traces: list[dict[str, Any]] = field(default_factory=list)
    policy_refusals: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "disabled": self.disabled,
            "uninstalled": self.uninstalled,
            "active_project_id": self.active_project_id,
            "active_generations": dict(self.active_generations),
            "revoked_profiles": list(self.revoked_profiles),
            "hooks": {hid: hs.to_dict() for hid, hs in sorted(self.hooks.items())},
            "traces": list(self.traces[-MAX_STORED_TRACES:]),
            "policy_refusals": list(self.policy_refusals[-MAX_STORED_TRACES:]),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _EnginePersistentState:
        version = raw.get("schema_version")
        if version != STATE_SCHEMA_VERSION:
            raise HookStorageError(
                f"Unsupported state schema_version {version!r}; expected {STATE_SCHEMA_VERSION!r}"
            )
        hooks_raw = raw.get("hooks", {})
        if not isinstance(hooks_raw, Mapping):
            raise HookStorageError("Corrupt state store: 'hooks' must be a mapping")
        return cls(
            schema_version=STATE_SCHEMA_VERSION,
            disabled=bool(raw.get("disabled", False)),
            uninstalled=bool(raw.get("uninstalled", False)),
            active_project_id=raw.get("active_project_id"),
            active_generations={
                str(k): int(v) for k, v in dict(raw.get("active_generations", {})).items()
            },
            revoked_profiles=[str(p) for p in raw.get("revoked_profiles", [])],
            hooks={
                str(hid): _HookRuntimeState.from_dict(hs)
                for hid, hs in hooks_raw.items()
            },
            traces=[dict(t) for t in raw.get("traces", [])[-MAX_STORED_TRACES:]],
            policy_refusals=[
                dict(r) for r in raw.get("policy_refusals", [])[-MAX_STORED_TRACES:]
            ],
        )


class HookStateStore:
    """Atomic 0o600 JSON persistence for durable hook cursors and lifecycle state."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self) -> _EnginePersistentState:
        if not self.path.exists():
            return _EnginePersistentState()
        if self.path.is_symlink():
            raise HookStorageError(f"Refusing to read symlink state store: {self.path}")
        try:
            stat_result = self.path.lstat()
            if stat_result.st_size > _MAX_STATE_FILE_BYTES:
                raise HookStorageError(
                    f"State store exceeds maximum size ({_MAX_STATE_FILE_BYTES} bytes)"
                )
            raw_text = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except HookStorageError:
            raise
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise HookStorageError(f"Failed to load hook state store: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise HookStorageError("Hook state store root must be a JSON object")
        return _EnginePersistentState.from_dict(parsed)

    def save(self, state: _EnginePersistentState) -> None:
        if self.path.is_symlink():
            raise HookStorageError(f"Refusing to overwrite symlink state store: {self.path}")
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
        tmp_path = parent / f".{self.path.name}.{os.getpid()}.{uuid4().hex}.tmp"
        fd: int | None = None
        try:
            fd = os.open(
                tmp_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                written += os.write(fd, view[written:])
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except OSError as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise HookStorageError(f"Failed to atomically persist hook state: {exc}") from exc


# ---------------------------------------------------------------- helpers


def _resolve_coalesce_key(spec: HookSpec, event: LocalSessionEvent) -> str | None:
    if spec.coalesce_key is None:
        return None
    raw: str | None
    if callable(spec.coalesce_key):
        val = spec.coalesce_key(event)
        raw = None if val is None else str(val)
    else:
        key_expr = spec.coalesce_key.strip()
        if not key_expr:
            return None
        if "{" in key_expr and "}" in key_expr:
            try:
                raw = key_expr.format(
                    event_id=event.event_id,
                    seq=event.seq,
                    kind=event.kind.value,
                    project_id=event.project_id,
                    run_id=event.run_id,
                    generation=event.generation,
                )
            except (KeyError, ValueError, IndexError):
                raw = key_expr
        elif key_expr.startswith("payload."):
            subkey = key_expr.removeprefix("payload.")
            if _is_sensitive_key(subkey):
                return f"redacted:{subkey}"
            val = event.payload.get(subkey)
            raw = None if val is None else str(val)
        elif key_expr == "kind":
            raw = event.kind.value
        elif key_expr == "project_id":
            raw = event.project_id
        elif key_expr == "run_id":
            raw = event.run_id
        elif key_expr == "generation":
            raw = str(event.generation)
        else:
            raw = key_expr
    if raw is None or not raw.strip():
        return None
    safe_key, _ = redact_text(raw.strip())
    return safe_key


def _build_explanation(trace: DispatchTrace) -> RunExplanation:
    counts: dict[str, int] = {outcome.value: 0 for outcome in HookOutcome}
    for decision in trace.decisions:
        counts[decision.outcome.value] = counts.get(decision.outcome.value, 0) + 1
    follow_ups = tuple(_build_explanation(ft) for ft in trace.follow_up_traces)
    non_zero = [f"{k}={v}" for k, v in counts.items() if v > 0]
    mode = "dry_run" if trace.dry_run else "live"
    ev_kind = trace.event.get("kind", "unknown")
    ev_id = trace.event.get("event_id", "unknown")
    summary = (
        f"[{mode}] event={ev_id} ({ev_kind}): "
        + (", ".join(non_zero) if non_zero else "no_hooks_loaded")
    )
    return RunExplanation(
        trace_id=trace.trace_id,
        schema_version=trace.schema_version,
        dry_run=trace.dry_run,
        event=copy.deepcopy(trace.event),
        decisions=trace.decisions,
        follow_up_explanations=follow_ups,
        counts=counts,
        summary=summary,
    )


def _normalize_actions(
    result: HookAction | Sequence[HookAction] | None,
) -> tuple[HookAction, ...]:
    if result is None:
        return ()
    if isinstance(result, HookAction):
        return (result,)
    if isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
        actions: list[HookAction] = []
        for item in result:
            if not isinstance(item, HookAction):
                raise HookValidationError(
                    f"Hook handler must return HookAction instances, got {type(item).__name__}"
                )
            actions.append(item)
        return tuple(actions)
    raise HookValidationError(
        f"Hook handler must return HookAction, sequence of HookAction, or None; got {type(result).__name__}"
    )


# ---------------------------------------------------------------- engine


class RexEventHookEngine:
    """Bounded local session event hook engine with durable replay and redacted diagnostics."""

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        action_executor: ActionExecutor | None = None,
        gesture_verifier: GestureVerifier | None = None,
        clock: Callable[[], float] | None = None,
        max_recursion_depth: int = DEFAULT_MAX_RECURSION_DEPTH,
        active_project_id: str | None = None,
        active_generation: int | None = None,
    ) -> None:
        self._max_recursion_depth = _require_non_negative_int(
            max_recursion_depth, "max_recursion_depth"
        )
        self._store = HookStateStore(state_path) if state_path is not None else None
        self._action_executor = action_executor
        self._gesture_verifier = gesture_verifier
        self._clock = clock
        self._lock = threading.RLock()
        self._depth_local = threading.local()

        self._state = self._store.load() if self._store is not None else _EnginePersistentState()
        self._hooks: dict[str, tuple[HookSpec, HookHandler]] = {}
        self._trace_index: dict[str, DispatchTrace] = {}
        for raw_trace in self._state.traces:
            trace = DispatchTrace.from_dict(raw_trace)
            self._index_trace_tree(trace)

        scope_changed = False
        if active_project_id is not None:
            pid = _require_id(active_project_id, "active_project_id")
            if self._state.active_project_id != pid:
                self._state.active_project_id = pid
                scope_changed = True
            if active_generation is not None:
                gen = _require_non_negative_int(active_generation, "active_generation")
                if self._state.active_generations.get(pid) != gen:
                    self._state.active_generations[pid] = gen
                    scope_changed = True
        elif active_generation is not None:
            raise HookValidationError(
                "active_generation requires active_project_id to be specified"
            )
        if scope_changed:
            self._persist()

    # -- properties

    @property
    def state_path(self) -> Path | None:
        return self._store.path if self._store is not None else None

    @property
    def is_disabled(self) -> bool:
        with self._lock:
            return self._state.disabled

    @property
    def is_uninstalled(self) -> bool:
        with self._lock:
            return self._state.uninstalled

    @property
    def registered_hook_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._hooks.keys())

    # -- scope management

    def set_active_scope(
        self, *, project_id: str | None = None, generation: int | None = None
    ) -> None:
        """Bind the active project and/or generation scope; stale events are refused."""
        with self._lock:
            if project_id is not None:
                pid = _require_id(project_id, "project_id")
                self._state.active_project_id = pid
                if generation is not None:
                    self._state.active_generations[pid] = _require_non_negative_int(
                        generation, "generation"
                    )
            elif generation is not None:
                if self._state.active_project_id is None:
                    raise HookValidationError(
                        "Cannot set active generation without an active project_id"
                    )
                self._state.active_generations[self._state.active_project_id] = (
                    _require_non_negative_int(generation, "generation")
                )
            self._persist()

    def clear_active_scope(self) -> None:
        with self._lock:
            self._state.active_project_id = None
            self._state.active_generations.clear()
            self._persist()

    # -- registration & policy

    def register_hook(self, spec: HookSpec, handler: HookHandler) -> HookSpec:
        """Register a bounded hook after validating its safety policy and revocation state."""
        if not isinstance(spec, HookSpec):
            raise HookValidationError("spec must be a HookSpec instance")
        if not callable(handler):
            raise HookValidationError("handler must be callable")

        with self._lock:
            if self._state.uninstalled:
                record = HookDecisionRecord(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                    outcome=HookOutcome.REFUSED,
                    reason_code="engine_uninstalled",
                    explanation="Hook engine is uninstalled; hook registration refused.",
                    policy_violation="engine_uninstalled",
                )
                self._record_policy_refusal(record)
                raise HookPolicyRefusalError(
                    "Hook engine is uninstalled",
                    code="engine_uninstalled",
                    hook_id=spec.hook_id,
                    record=record,
                )

            for declared in sorted(spec.declared_actions):
                if declared in FORBIDDEN_EFFECTS:
                    record = HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.REFUSED,
                        reason_code="forbidden_effect",
                        explanation=(
                            f"Hook {spec.hook_id!r} declared strictly forbidden effect "
                            f"{declared!r}; registration refused."
                        ),
                        policy_violation=declared,
                    )
                    self._record_policy_refusal(record)
                    raise HookPolicyRefusalError(
                        f"Hook {spec.hook_id!r} declared forbidden effect {declared!r}",
                        code=f"forbidden_effect:{declared}",
                        hook_id=spec.hook_id,
                        effect=declared,
                        record=record,
                    )

            if spec.profile_id in self._state.revoked_profiles:
                record = HookDecisionRecord(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                    outcome=HookOutcome.REFUSED,
                    reason_code="profile_revoked",
                    explanation=(
                        f"Profile {spec.profile_id!r} is revoked; hook {spec.hook_id!r} "
                        "cannot be registered."
                    ),
                    policy_violation="profile_revoked",
                )
                self._record_policy_refusal(record)
                raise HookRevokedError(
                    f"Profile {spec.profile_id!r} is revoked",
                    code="profile_revoked",
                    hook_id=spec.hook_id,
                    record=record,
                )

            existing = self._state.hooks.get(spec.hook_id)
            if existing is not None and existing.revoked:
                record = HookDecisionRecord(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                    outcome=HookOutcome.REFUSED,
                    reason_code="hook_revoked",
                    explanation=(
                        f"Hook {spec.hook_id!r} was previously revoked and cannot be re-registered."
                    ),
                    policy_violation="hook_revoked",
                )
                self._record_policy_refusal(record)
                raise HookRevokedError(
                    f"Hook {spec.hook_id!r} is revoked",
                    code="hook_revoked",
                    hook_id=spec.hook_id,
                    record=record,
                )

            if existing is None:
                self._state.hooks[spec.hook_id] = _HookRuntimeState(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                )
            else:
                existing.profile_id = spec.profile_id

            self._hooks[spec.hook_id] = (spec, handler)
            self._persist()
            return spec

    def unregister_hook(self, hook_id: str) -> None:
        with self._lock:
            self._hooks.pop(hook_id, None)

    def validate_action_policy(
        self,
        hook_id: str,
        action: HookAction,
        *,
        user_gesture_token: str | None = None,
        spec: HookSpec | None = None,
        event: LocalSessionEvent | None = None,
    ) -> tuple[bool, str]:
        """Validate one action against the strict safety policy.

        Strictly raises ``HookPolicyRefusalError`` for any forbidden effect (never bypassed
        even if a user gesture token is provided). Returns ``(allowed, reason_code)`` for
        non-forbidden actions: consequential actions without a verified explicit user gesture
        return ``(False, "pending_preview_gesture")``.
        """
        effect = action.normalized_kind
        if effect in FORBIDDEN_EFFECTS:
            profile_id = spec.profile_id if spec is not None else "default"
            record = HookDecisionRecord(
                hook_id=hook_id,
                profile_id=profile_id,
                outcome=HookOutcome.REFUSED,
                reason_code="forbidden_effect",
                explanation=(
                    f"Effect {effect!r} is strictly forbidden for local hooks and cannot be bypassed."
                ),
                policy_violation=effect,
                actions=(action.to_redacted_dict(),),
            )
            with self._lock:
                self._record_policy_refusal(record)
            raise HookPolicyRefusalError(
                f"Forbidden hook effect refused: {effect!r}",
                code=f"forbidden_effect:{effect}",
                hook_id=hook_id,
                effect=effect,
                record=record,
            )

        if action.effective_requires_user_gesture:
            if self._verify_user_gesture(user_gesture_token, spec, event, action):
                return True, "user_gesture_verified"
            return False, "pending_preview_gesture"

        return True, "allowed"

    # -- lifecycle controls

    def pause_hook(self, hook_id: str) -> None:
        with self._lock:
            hook_state = self._require_hook_state(hook_id)
            if hook_state.revoked:
                raise HookRevokedError(
                    f"Hook {hook_id!r} is revoked",
                    code="hook_revoked",
                    hook_id=hook_id,
                )
            hook_state.paused = True
            self._persist()

    def resume_hook(self, hook_id: str) -> None:
        with self._lock:
            hook_state = self._require_hook_state(hook_id)
            if hook_state.revoked:
                raise HookRevokedError(
                    f"Hook {hook_id!r} is revoked and cannot be resumed",
                    code="hook_revoked",
                    hook_id=hook_id,
                )
            if hook_state.profile_id in self._state.revoked_profiles:
                raise HookRevokedError(
                    f"Profile {hook_state.profile_id!r} is revoked",
                    code="profile_revoked",
                    hook_id=hook_id,
                )
            hook_state.paused = False
            self._persist()

    def revoke_hook(self, hook_id: str, *, reason: str = "revoked_by_user") -> None:
        with self._lock:
            hook_state = self._require_hook_state(hook_id)
            safe_reason, _ = redact_text(reason)
            hook_state.revoked = True
            hook_state.paused = False
            hook_state.revoked_reason = safe_reason
            self._hooks.pop(hook_id, None)
            self._persist()

    def revoke_profile(
        self, profile_id: str, *, reason: str = "profile_revoked"
    ) -> tuple[str, ...]:
        pid = _require_id(profile_id, "profile_id")
        safe_reason, _ = redact_text(reason)
        with self._lock:
            if pid not in self._state.revoked_profiles:
                self._state.revoked_profiles.append(pid)
            revoked_ids: list[str] = []
            for hid, hook_state in self._state.hooks.items():
                if hook_state.profile_id == pid:
                    hook_state.revoked = True
                    hook_state.paused = False
                    hook_state.revoked_reason = safe_reason
                    self._hooks.pop(hid, None)
                    revoked_ids.append(hid)
            self._persist()
            return tuple(sorted(revoked_ids))

    def disable_all(self) -> None:
        with self._lock:
            self._state.disabled = True
            self._persist()

    def enable_all(self) -> None:
        with self._lock:
            if self._state.uninstalled:
                raise HookPolicyRefusalError(
                    "Hook engine is uninstalled",
                    code="engine_uninstalled",
                    hook_id="*",
                )
            self._state.disabled = False
            self._persist()

    def uninstall(self) -> None:
        """Disable and clear all hooks so the base client continues with zero hooks loaded."""
        with self._lock:
            self._hooks.clear()
            self._state.disabled = True
            self._state.uninstalled = True
            self._persist()

    # -- inspection & diagnostics

    def get_cursor(self, hook_id: str) -> HookCursorSnapshot:
        with self._lock:
            hs = self._require_hook_state(hook_id)
            return HookCursorSnapshot(
                hook_id=hs.hook_id,
                profile_id=hs.profile_id,
                committed_seq=hs.committed_seq,
                committed_seq_by_project=dict(hs.committed_seq_by_project),
                processed_event_ids=tuple(hs.processed_event_ids),
                total_runs=hs.total_runs,
                paused=hs.paused,
                revoked=hs.revoked,
                revoked_reason=hs.revoked_reason,
            )

    def list_traces(self, *, include_dry_run: bool = True) -> tuple[str, ...]:
        with self._lock:
            if include_dry_run:
                return tuple(self._trace_index.keys())
            return tuple(
                tid for tid, trace in self._trace_index.items() if not trace.dry_run
            )

    def explain_run(self, trace_id: str) -> RunExplanation:
        """Return a redacted explanation of why every hook ran, coalesced, skipped, or refused."""
        with self._lock:
            trace = self._trace_index.get(trace_id)
            if trace is None:
                raise HookTraceNotFoundError(f"Unknown trace_id: {trace_id!r}")
            return _build_explanation(trace)

    def policy_refusals(self) -> tuple[HookDecisionRecord, ...]:
        with self._lock:
            return tuple(
                HookDecisionRecord.from_dict(r) for r in self._state.policy_refusals
            )

    # -- dispatch & synthetic replay

    def dispatch(
        self,
        event: LocalSessionEvent,
        *,
        user_gesture_token: str | None = None,
        raise_on_policy_refusal: bool = False,
    ) -> DispatchTrace:
        """Dispatch a live local session event across all registered hooks with full isolation."""
        if not isinstance(event, LocalSessionEvent):
            raise HookValidationError("event must be a LocalSessionEvent")
        with self._lock:
            current_depth = getattr(self._depth_local, "depth", 0)
            trace, refusal_error = self._dispatch_into_state(
                event,
                state=self._state,
                dry_run=False,
                depth=current_depth,
                user_gesture_token=user_gesture_token,
                raise_on_policy_refusal=raise_on_policy_refusal,
            )
            self._index_trace_tree(trace)
            if current_depth == 0:
                self._append_live_trace(trace)
                self._persist()
            if refusal_error is not None:
                raise refusal_error
            return trace

    def dispatch_many(
        self,
        events: Sequence[LocalSessionEvent],
        *,
        user_gesture_token: str | None = None,
    ) -> tuple[DispatchTrace, ...]:
        return tuple(
            self.dispatch(ev, user_gesture_token=user_gesture_token) for ev in events
        )

    def dry_run(
        self,
        events: Sequence[LocalSessionEvent],
        *,
        user_gesture_token: str | None = None,
    ) -> DryRunReport:
        """Synthetically replay events against an isolated state snapshot without side effects."""
        for ev in events:
            if not isinstance(ev, LocalSessionEvent):
                raise HookValidationError("dry_run events must be LocalSessionEvent instances")
        with self._lock:
            sim_state = copy.deepcopy(self._state)
            traces: list[DispatchTrace] = []
            explanations: list[RunExplanation] = []
            aggregate_counts: dict[str, int] = {outcome.value: 0 for outcome in HookOutcome}
            for ev in events:
                trace, _ = self._dispatch_into_state(
                    ev,
                    state=sim_state,
                    dry_run=True,
                    depth=0,
                    user_gesture_token=user_gesture_token,
                    raise_on_policy_refusal=False,
                )
                self._index_trace_tree(trace)
                traces.append(trace)
                explanation = _build_explanation(trace)
                explanations.append(explanation)
                for key, value in explanation.counts.items():
                    aggregate_counts[key] = aggregate_counts.get(key, 0) + value
            return DryRunReport(
                traces=tuple(traces),
                explanations=tuple(explanations),
                total_events=len(events),
                counts=aggregate_counts,
            )

    # -- internal helpers

    def _require_hook_state(self, hook_id: str) -> _HookRuntimeState:
        hs = self._state.hooks.get(hook_id)
        if hs is None:
            raise HookNotFoundError(f"Unknown hook_id: {hook_id!r}")
        return hs

    def _now_ts(self, event: LocalSessionEvent) -> float:
        if self._clock is not None:
            return float(self._clock())
        return event.emitted_ts

    def _verify_user_gesture(
        self,
        token: str | None,
        spec: HookSpec | None,
        event: LocalSessionEvent | None,
        action: HookAction,
    ) -> bool:
        if not isinstance(token, str) or not token.strip():
            return False
        if self._gesture_verifier is not None and spec is not None and event is not None:
            return bool(self._gesture_verifier(token, spec, event, action))
        return True

    def _index_trace_tree(self, trace: DispatchTrace) -> None:
        self._trace_index[trace.trace_id] = trace
        for ft in trace.follow_up_traces:
            self._index_trace_tree(ft)

    def _append_live_trace(self, trace: DispatchTrace) -> None:
        self._state.traces.append(trace.to_dict())
        if len(self._state.traces) > MAX_STORED_TRACES:
            del self._state.traces[: len(self._state.traces) - MAX_STORED_TRACES]

    def _record_policy_refusal(self, record: HookDecisionRecord) -> None:
        self._state.policy_refusals.append(record.to_dict())
        if len(self._state.policy_refusals) > MAX_STORED_TRACES:
            del self._state.policy_refusals[
                : len(self._state.policy_refusals) - MAX_STORED_TRACES
            ]
        self._persist()

    def _persist(self) -> None:
        if self._store is not None:
            self._store.save(self._state)

    def _check_scope(
        self,
        spec: HookSpec,
        event: LocalSessionEvent,
        state: _EnginePersistentState,
    ) -> str | None:
        if state.active_project_id is not None and event.project_id != state.active_project_id:
            return (
                f"Event project {event.project_id!r} does not match active scope "
                f"{state.active_project_id!r}."
            )
        expected_gen = state.active_generations.get(event.project_id)
        if expected_gen is not None and event.generation != expected_gen:
            return (
                f"Event generation {event.generation} is stale for project {event.project_id!r} "
                f"(active generation is {expected_gen})."
            )
        if spec.required_generation is not None and event.generation != spec.required_generation:
            return (
                f"Event generation {event.generation} does not match hook {spec.hook_id!r} "
                f"required generation {spec.required_generation}."
            )
        return None

    def _dispatch_into_state(
        self,
        event: LocalSessionEvent,
        *,
        state: _EnginePersistentState,
        dry_run: bool,
        depth: int,
        user_gesture_token: str | None,
        raise_on_policy_refusal: bool,
    ) -> tuple[DispatchTrace, HookPolicyRefusalError | None]:
        trace_id = f"{'dry' if dry_run else 'run'}-{uuid4().hex[:16]}"
        redacted_event = event.to_redacted_dict()
        dispatched_ts = float(self._clock()) if self._clock is not None else time.time()

        if state.uninstalled:
            return (
                DispatchTrace(
                    trace_id=trace_id,
                    schema_version=DIAGNOSTIC_SCHEMA_VERSION,
                    dry_run=dry_run,
                    recursion_depth=depth,
                    event=redacted_event,
                    decisions=(),
                    dispatched_ts=dispatched_ts,
                ),
                None,
            )

        if state.disabled:
            disabled_decisions = tuple(
                HookDecisionRecord(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                    outcome=HookOutcome.SKIPPED,
                    reason_code="engine_disabled",
                    explanation="Hook engine is disabled; no hooks executed.",
                    recursion_depth=depth,
                    cursor_before=state.hooks.get(
                        spec.hook_id, _HookRuntimeState(spec.hook_id, spec.profile_id)
                    ).committed_seq,
                    cursor_after=state.hooks.get(
                        spec.hook_id, _HookRuntimeState(spec.hook_id, spec.profile_id)
                    ).committed_seq,
                )
                for spec, _ in self._hooks.values()
            )
            return (
                DispatchTrace(
                    trace_id=trace_id,
                    schema_version=DIAGNOSTIC_SCHEMA_VERSION,
                    dry_run=dry_run,
                    recursion_depth=depth,
                    event=redacted_event,
                    decisions=disabled_decisions,
                    dispatched_ts=dispatched_ts,
                ),
                None,
            )

        decisions: list[HookDecisionRecord] = []
        follow_up_events: list[LocalSessionEvent] = []
        first_policy_error: HookPolicyRefusalError | None = None
        now_ts = self._now_ts(event)

        for spec, handler in list(self._hooks.values()):
            hook_state = state.hooks.setdefault(
                spec.hook_id,
                _HookRuntimeState(hook_id=spec.hook_id, profile_id=spec.profile_id),
            )
            cursor_before = hook_state.committed_seq

            # 1. Revoked profile or hook
            if spec.profile_id in state.revoked_profiles:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.REFUSED,
                        reason_code="profile_revoked",
                        explanation=f"Profile {spec.profile_id!r} is revoked; hook refused.",
                        recursion_depth=depth,
                        policy_violation="profile_revoked",
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            if hook_state.revoked:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.REFUSED,
                        reason_code="hook_revoked",
                        explanation=f"Hook {spec.hook_id!r} is revoked; execution refused.",
                        recursion_depth=depth,
                        policy_violation="hook_revoked",
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            # 2. Paused or disabled hook
            if hook_state.paused or not spec.enabled:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.SKIPPED,
                        reason_code="hook_paused",
                        explanation=f"Hook {spec.hook_id!r} is paused; skipped.",
                        recursion_depth=depth,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            # 3. Project / run / event kind filters
            if spec.project_ids and event.project_id not in spec.project_ids:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.SKIPPED,
                        reason_code="project_filter_mismatch",
                        explanation=(
                            f"Event project {event.project_id!r} is outside hook "
                            f"{spec.hook_id!r} project filter."
                        ),
                        recursion_depth=depth,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            if spec.run_ids and event.run_id not in spec.run_ids:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.SKIPPED,
                        reason_code="run_filter_mismatch",
                        explanation=(
                            f"Event run {event.run_id!r} is outside hook "
                            f"{spec.hook_id!r} run filter."
                        ),
                        recursion_depth=depth,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            if event.kind not in spec.event_kinds:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.SKIPPED,
                        reason_code="event_kind_mismatch",
                        explanation=(
                            f"Event kind {event.kind.value!r} does not match hook "
                            f"{spec.hook_id!r} subscribed kinds."
                        ),
                        recursion_depth=depth,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            # 4. Scope / generation validation BEFORE execution
            scope_issue = self._check_scope(spec, event, state)
            if scope_issue is not None:
                refusal_record = HookDecisionRecord(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                    outcome=HookOutcome.REFUSED,
                    reason_code="stale_scope",
                    explanation=scope_issue,
                    recursion_depth=depth,
                    policy_violation="stale_scope",
                    cursor_before=cursor_before,
                    cursor_after=hook_state.committed_seq,
                )
                decisions.append(refusal_record)
                if not dry_run:
                    self._state.policy_refusals.append(refusal_record.to_dict())
                continue

            # 5. Recursion guard BEFORE execution
            allowed_depth = min(self._max_recursion_depth, spec.max_recursion_depth)
            if depth > allowed_depth:
                rec_record = HookDecisionRecord(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                    outcome=HookOutcome.REFUSED,
                    reason_code="recursion_limit_exceeded",
                    explanation=(
                        f"Recursion depth {depth} exceeds hook {spec.hook_id!r} "
                        f"bound ({allowed_depth}); loop rejected."
                    ),
                    recursion_depth=depth,
                    policy_violation="recursion_limit_exceeded",
                    cursor_before=cursor_before,
                    cursor_after=hook_state.committed_seq,
                )
                decisions.append(rec_record)
                if not dry_run:
                    self._state.policy_refusals.append(rec_record.to_dict())
                continue

            # 6. Durable cursor & idempotent replay deduplication
            already_seen, seen_reason = hook_state.has_processed(
                event.event_id, event.project_id, event.seq
            )
            if already_seen:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.SKIPPED,
                        reason_code="already_processed",
                        explanation=seen_reason,
                        recursion_depth=depth,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            # 7. Coalescing
            coalesce_key = _resolve_coalesce_key(spec, event)
            if coalesce_key is not None and spec.coalesce_window_seconds > 0.0:
                last_ts = hook_state.last_coalesce_ts.get(coalesce_key)
                if (
                    last_ts is not None
                    and now_ts >= last_ts
                    and (now_ts - last_ts) < spec.coalesce_window_seconds
                ):
                    hook_state.mark_processed(event.event_id, event.project_id, event.seq)
                    decisions.append(
                        HookDecisionRecord(
                            hook_id=spec.hook_id,
                            profile_id=spec.profile_id,
                            outcome=HookOutcome.COALESCED,
                            reason_code="coalesced",
                            explanation=(
                                f"Coalesced under key {coalesce_key!r} within "
                                f"{spec.coalesce_window_seconds}s window."
                            ),
                            recursion_depth=depth,
                            coalesce_key=coalesce_key,
                            cursor_before=cursor_before,
                            cursor_after=hook_state.committed_seq,
                        )
                    )
                    continue

            # 8. Max total work limit
            if hook_state.total_runs >= spec.max_total_runs:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.REFUSED,
                        reason_code="work_limit_exceeded",
                        explanation=(
                            f"Hook {spec.hook_id!r} reached max_total_runs "
                            f"({spec.max_total_runs})."
                        ),
                        recursion_depth=depth,
                        policy_violation="work_limit_exceeded",
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            # 9. Per-hook sliding-window rate limit
            active_window_ts = [
                ts
                for ts in hook_state.window_run_timestamps
                if (now_ts - ts) < spec.window_seconds and ts <= now_ts
            ]
            if len(active_window_ts) >= spec.max_runs_per_window:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.REFUSED,
                        reason_code="rate_limit_exceeded",
                        explanation=(
                            f"Hook {spec.hook_id!r} exceeded rate limit "
                            f"({spec.max_runs_per_window} runs / {spec.window_seconds}s)."
                        ),
                        recursion_depth=depth,
                        policy_violation="rate_limit_exceeded",
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue

            # 10. Invoke hook handler with failure isolation
            ctx = HookContext(
                hook_id=spec.hook_id,
                profile_id=spec.profile_id,
                trace_id=trace_id,
                dry_run=dry_run,
                recursion_depth=depth,
                committed_seq=hook_state.committed_seq,
                total_runs=hook_state.total_runs,
            )
            prev_depth = getattr(self._depth_local, "depth", 0)
            self._depth_local.depth = depth + 1
            try:
                raw_result = handler(event, ctx)
                actions = _normalize_actions(raw_result)
            except Exception as exc:  # noqa: BLE001 - intentional hook failure isolation
                safe_msg, _ = redact_text(str(exc))
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.FAILED,
                        reason_code="hook_exception",
                        explanation=(
                            f"Hook {spec.hook_id!r} raised {type(exc).__name__}; "
                            "isolated so remaining hooks continue."
                        ),
                        recursion_depth=depth,
                        error_type=type(exc).__name__,
                        error_message=safe_msg,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
                continue
            finally:
                self._depth_local.depth = prev_depth

            redacted_actions = tuple(a.to_redacted_dict() for a in actions)

            # 11. Strict safety policy enforcement on every proposed action
            forbidden_hit: str | None = None
            for action in actions:
                if action.normalized_kind in FORBIDDEN_EFFECTS:
                    forbidden_hit = action.normalized_kind
                    break

            if forbidden_hit is not None:
                refusal_record = HookDecisionRecord(
                    hook_id=spec.hook_id,
                    profile_id=spec.profile_id,
                    outcome=HookOutcome.REFUSED,
                    reason_code="forbidden_effect",
                    explanation=(
                        f"Hook {spec.hook_id!r} attempted strictly forbidden effect "
                        f"{forbidden_hit!r}; refused and not executed."
                    ),
                    recursion_depth=depth,
                    policy_violation=forbidden_hit,
                    actions=redacted_actions,
                    cursor_before=cursor_before,
                    cursor_after=hook_state.committed_seq,
                )
                decisions.append(refusal_record)
                if not dry_run:
                    self._state.policy_refusals.append(refusal_record.to_dict())
                if raise_on_policy_refusal and first_policy_error is None:
                    first_policy_error = HookPolicyRefusalError(
                        f"Hook {spec.hook_id!r} attempted forbidden effect {forbidden_hit!r}",
                        code=f"forbidden_effect:{forbidden_hit}",
                        hook_id=spec.hook_id,
                        effect=forbidden_hit,
                        record=refusal_record,
                    )
                continue

            consequential_actions = [a for a in actions if a.effective_requires_user_gesture]
            gesture_required = bool(consequential_actions)
            gesture_verified = False
            if gesture_required:
                gesture_verified = all(
                    self._verify_user_gesture(user_gesture_token, spec, event, action)
                    for action in consequential_actions
                )
                if not gesture_verified:
                    decisions.append(
                        HookDecisionRecord(
                            hook_id=spec.hook_id,
                            profile_id=spec.profile_id,
                            outcome=HookOutcome.PENDING_PREVIEW_GESTURE,
                            reason_code="pending_preview_gesture",
                            explanation=(
                                f"Hook {spec.hook_id!r} proposed consequential action(s) "
                                "requiring an explicit user gesture; returned preview only."
                            ),
                            recursion_depth=depth,
                            user_gesture_required=True,
                            user_gesture_verified=False,
                            preview_actions=redacted_actions,
                            cursor_before=cursor_before,
                            cursor_after=hook_state.committed_seq,
                        )
                    )
                    continue

            # 12. Execute approved actions (or simulate in dry_run) and commit durable cursor
            if not dry_run and self._action_executor is not None:
                exec_failed: Exception | None = None
                for action in actions:
                    try:
                        self._action_executor(spec, event, action)
                    except Exception as exc:  # noqa: BLE001 - intentional executor failure isolation
                        exec_failed = exc
                        break
                if exec_failed is not None:
                    safe_msg, _ = redact_text(str(exec_failed))
                    decisions.append(
                        HookDecisionRecord(
                            hook_id=spec.hook_id,
                            profile_id=spec.profile_id,
                            outcome=HookOutcome.FAILED,
                            reason_code="action_executor_exception",
                            explanation=(
                                f"Action executor raised {type(exec_failed).__name__} "
                                f"for hook {spec.hook_id!r}; isolated."
                            ),
                            recursion_depth=depth,
                            error_type=type(exec_failed).__name__,
                            error_message=safe_msg,
                            cursor_before=cursor_before,
                            cursor_after=hook_state.committed_seq,
                        )
                    )
                    continue

            hook_state.total_runs += 1
            hook_state.window_run_timestamps = [*active_window_ts, now_ts]
            if coalesce_key is not None:
                hook_state.last_coalesce_ts[coalesce_key] = now_ts
            hook_state.mark_processed(event.event_id, event.project_id, event.seq)

            for action in actions:
                if action.follow_up_event is not None:
                    follow_up_events.append(action.follow_up_event)

            if dry_run:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.DRY_RUN_WOULD_EXECUTE,
                        reason_code="dry_run_matched",
                        explanation=(
                            f"Dry run matched hook {spec.hook_id!r}; would execute "
                            f"{len(actions)} action(s) without side effects."
                        ),
                        recursion_depth=depth,
                        coalesce_key=coalesce_key,
                        user_gesture_required=gesture_required,
                        user_gesture_verified=gesture_verified,
                        actions=redacted_actions,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )
            else:
                decisions.append(
                    HookDecisionRecord(
                        hook_id=spec.hook_id,
                        profile_id=spec.profile_id,
                        outcome=HookOutcome.EXECUTED,
                        reason_code="executed",
                        explanation=(
                            f"Hook {spec.hook_id!r} matched event {event.kind.value!r} "
                            f"and executed {len(actions)} action(s)."
                        ),
                        recursion_depth=depth,
                        coalesce_key=coalesce_key,
                        user_gesture_required=gesture_required,
                        user_gesture_verified=gesture_verified,
                        actions=redacted_actions,
                        cursor_before=cursor_before,
                        cursor_after=hook_state.committed_seq,
                    )
                )

        follow_up_traces: list[DispatchTrace] = []
        for follow_ev in follow_up_events:
            ft, f_err = self._dispatch_into_state(
                follow_ev,
                state=state,
                dry_run=dry_run,
                depth=depth + 1,
                user_gesture_token=None,
                raise_on_policy_refusal=raise_on_policy_refusal,
            )
            follow_up_traces.append(ft)
            if first_policy_error is None and f_err is not None:
                first_policy_error = f_err

        trace = DispatchTrace(
            trace_id=trace_id,
            schema_version=DIAGNOSTIC_SCHEMA_VERSION,
            dry_run=dry_run,
            recursion_depth=depth,
            event=redacted_event,
            decisions=tuple(decisions),
            follow_up_traces=tuple(follow_up_traces),
            dispatched_ts=dispatched_ts,
        )
        return trace, first_policy_error
