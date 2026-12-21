"""Demonstrate-once Rex workflow recording, parameterization, diffing, and safe replay.

Allows a researcher to explicitly opt into a teaching session in Rex, record semantic
investigation actions paired with structured evidence references, distill them into an
editable parameterized workflow with explicit preconditions, review exact Markdown/structured
diffs before approval or replay, and safely replay the workflow through an injectable
semantic dispatcher without shell interpolation.
"""

from __future__ import annotations

import copy
import errno
import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

__all__ = [
    "ALLOWED_SEMANTIC_ACTIONS",
    "DEFAULT_PARAMETERIZE_KEYS",
    "FORBIDDEN_RAW_CAPTURE_NAMES",
    "SCHEMA_VERSION",
    "ActionDispatcher",
    "DemonstratedWorkflow",
    "EvidenceReference",
    "ParameterDiffEntry",
    "PreconditionCheckResult",
    "PreconditionDiffEntry",
    "ReplayContext",
    "SecretPolicy",
    "SemanticActionEvent",
    "SemanticActionKind",
    "StepDiffEntry",
    "StepReplayOutcome",
    "TeachingSession",
    "WorkflowApprovalError",
    "WorkflowDiff",
    "WorkflowParameter",
    "WorkflowParameterError",
    "WorkflowPreconditions",
    "WorkflowReplayReceipt",
    "WorkflowStep",
    "WorkflowTeachingError",
    "WorkflowTeachingPolicyError",
    "WorkflowValidationError",
    "approve_workflow",
    "coerce_evidence_ref",
    "detect_ambient_secrets",
    "diff_replay_bindings",
    "diff_workflows",
    "edit_workflow_step",
    "load_workflow",
    "propose_workflow_from_session",
    "render_workflow_diff_markdown",
    "replay_workflow",
    "save_workflow",
    "set_parameter_default",
    "set_workflow_preconditions",
    "strip_ambient_secrets",
]

SCHEMA_VERSION = "rex.workflow_teach.v1"

_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_EXACT_PLACEHOLDER_RE = re.compile(r"^\$\{([a-z][a-z0-9_]{0,63})\}$")
_INLINE_PLACEHOLDER_RE = re.compile(r"\$\{([a-z][a-z0-9_]{0,63})\}")
_REDACTED_MARKER_RE = re.compile(r"^\[REDACTED:[a-z0-9_]+\]$")

_VALID_PARAM_TYPES = frozenset({"str", "int", "float", "bool", "list", "dict"})


class SemanticActionKind(StrEnum):
    """Explicitly permitted semantic actions in a Rex teaching session."""

    PIN_BASELINE = "pin_baseline"
    FILTER_METRIC = "filter_metric"
    INSPECT_PAIRED_TRACE = "inspect_paired_trace"
    REQUEST_CITATION = "request_citation"
    WAIT_MATCHED_TRIALS = "wait_matched_trials"
    COMPARE_RUNS = "compare_runs"
    OPEN_SURFACE = "open_surface"
    CUSTOM_SEMANTIC = "custom_semantic"


ALLOWED_SEMANTIC_ACTIONS: frozenset[str] = frozenset(kind.value for kind in SemanticActionKind)

FORBIDDEN_RAW_CAPTURE_NAMES: frozenset[str] = frozenset(
    {
        "raw_keystrokes",
        "keystrokes",
        "keylog",
        "key_events",
        "raw_input",
        "raw_terminal_bytes",
        "terminal_keystrokes",
        "terminal_input",
        "stdin_capture",
        "stdin_dump",
        "clipboard_dump",
        "screen_scrape",
    }
)

DEFAULT_PARAMETERIZE_KEYS: frozenset[str] = frozenset(
    {
        "achievement",
        "baseline_run_id",
        "candidate_run_id",
        "citation_query",
        "cohort_id",
        "filter_value",
        "metric",
        "metric_name",
        "min_matched_trials",
        "pair_id",
        "run_id",
        "step_index",
        "surface_id",
        "target_run_id",
        "threshold",
        "trace_id",
    }
)

_SENSITIVE_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth_header",
        "auth_token",
        "authorization",
        "bearer_token",
        "client_secret",
        "passwd",
        "password",
        "private_key",
        "refresh_token",
        "secret",
        "secret_key",
        "token",
    }
)


class SecretPolicy(StrEnum):
    """How ambient secrets are handled during recording or validation."""

    REJECT = "reject"
    STRIP = "strip"


class WorkflowTeachingError(ValueError):
    """Base error for Rex workflow teaching and replay operations."""

    def __init__(self, message: str, *, code: str = "workflow_teaching_error") -> None:
        super().__init__(message)
        self.code = code


class WorkflowTeachingPolicyError(WorkflowTeachingError):
    """Raised when a privacy, opt-in, secret, or filesystem safety policy is violated."""

    def __init__(self, message: str, *, code: str = "policy_violation") -> None:
        super().__init__(message, code=code)


class WorkflowApprovalError(WorkflowTeachingError):
    """Raised when replay is attempted on an unapproved or modified workflow."""

    def __init__(self, message: str, *, code: str = "approval_required") -> None:
        super().__init__(message, code=code)


class WorkflowParameterError(WorkflowTeachingError):
    """Raised when parameter definitions or replay parameter bindings are invalid."""

    def __init__(self, message: str, *, code: str = "parameter_error") -> None:
        super().__init__(message, code=code)


class WorkflowValidationError(WorkflowTeachingError):
    """Raised when a workflow, step, or evidence reference is malformed."""

    def __init__(self, message: str, *, code: str = "validation_error") -> None:
        super().__init__(message, code=code)


@dataclass(frozen=True, slots=True)
class _SecretRule:
    kind: str
    pattern: re.Pattern[str]
    keep_group: int | None = None


_SECRET_RULES: tuple[_SecretRule, ...] = (
    _SecretRule(
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    _SecretRule(
        "bearer_token",
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{6,}"),
        keep_group=1,
    ),
    _SecretRule(
        "provider_key",
        re.compile(r"\b(?:sk|pk|rk)-(?:[A-Za-z0-9_-]{2,}-)?[A-Za-z0-9_-]{8,}"),
    ),
    _SecretRule(
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{8,}"),
    ),
    _SecretRule(
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    _SecretRule(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    _SecretRule(
        "credential_assignment",
        re.compile(
            r"(?i)(\b[A-Z0-9_]*(?:api[_-]?key|secret|token|password|passwd|auth[_-]?key)[A-Z0-9_]*\s*[:=]\s*)"
            r"(?![\[<])['\"]?[^\s'\",;]{4,}['\"]?"
        ),
        keep_group=1,
    ),
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_canonical(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _redact_string(text: str) -> tuple[str, tuple[str, ...]]:
    found: list[str] = []
    out = text
    for rule in _SECRET_RULES:

        def _replace(match: re.Match[str], rule: _SecretRule = rule) -> str:
            found.append(rule.kind)
            prefix = match.group(rule.keep_group) if rule.keep_group is not None else ""
            return f"{prefix}[REDACTED:{rule.kind}]"

        out = rule.pattern.sub(_replace, out)
    return out, tuple(dict.fromkeys(found))


def _is_placeholder_or_redacted(text: str) -> bool:
    stripped = text.strip()
    return bool(
        not stripped
        or _EXACT_PLACEHOLDER_RE.fullmatch(stripped)
        or _REDACTED_MARKER_RE.fullmatch(stripped)
    )


def strip_ambient_secrets(value: Any) -> tuple[Any, tuple[str, ...]]:
    """Recursively strip recognized ambient secrets from JSON-like values."""
    found: list[str] = []

    def _walk(item: Any, key_name: str | None = None) -> Any:
        if isinstance(item, str):
            redacted, kinds = _redact_string(item)
            if kinds:
                found.extend(kinds)
                return redacted
            if (
                key_name is not None
                and key_name.lower() in _SENSITIVE_PARAM_KEYS
                and not _is_placeholder_or_redacted(item)
            ):
                found.append("sensitive_key_value")
                return "[REDACTED:sensitive_key_value]"
            return item
        if isinstance(item, Mapping):
            result: dict[str, Any] = {}
            for raw_k, raw_v in item.items():
                k = str(raw_k)
                _, key_kinds = _redact_string(k)
                if key_kinds:
                    found.extend(key_kinds)
                result[k] = _walk(raw_v, key_name=k)
            return result
        if isinstance(item, list):
            return [_walk(entry) for entry in item]
        if isinstance(item, tuple):
            return [_walk(entry) for entry in item]
        return item

    sanitized = _walk(value)
    return sanitized, tuple(dict.fromkeys(found))


def detect_ambient_secrets(value: Any) -> tuple[str, ...]:
    """Return all recognized ambient secret categories found in ``value``."""
    _, kinds = strip_ambient_secrets(value)
    return kinds


def _enforce_secret_policy(value: Any, *, policy: SecretPolicy | str = SecretPolicy.REJECT) -> Any:
    resolved_policy = SecretPolicy(policy)
    sanitized, kinds = strip_ambient_secrets(value)
    if kinds and resolved_policy is SecretPolicy.REJECT:
        joined = ", ".join(kinds)
        raise WorkflowTeachingPolicyError(
            f"Ambient secret detected ({joined}); refusing to record or persist sensitive material.",
            code="ambient_secret_rejected",
        )
    return sanitized


def _scan_raw_capture_keys(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for raw_k, raw_v in value.items():
            k = str(raw_k).strip().lower()
            if k in FORBIDDEN_RAW_CAPTURE_NAMES:
                return str(raw_k)
            nested = _scan_raw_capture_keys(raw_v)
            if nested is not None:
                return nested
    elif isinstance(value, (list, tuple)):
        for entry in value:
            nested = _scan_raw_capture_keys(entry)
            if nested is not None:
                return nested
    return None


def _validate_action_name(action: SemanticActionKind | str) -> str:
    raw = action.value if isinstance(action, SemanticActionKind) else action
    if not isinstance(raw, str) or not raw.strip():
        raise WorkflowTeachingPolicyError(
            "Semantic action must be a non-empty string.",
            code="invalid_action",
        )
    normalized = raw.strip()
    if normalized.lower() in FORBIDDEN_RAW_CAPTURE_NAMES:
        raise WorkflowTeachingPolicyError(
            f"Raw capture action {normalized!r} is strictly prohibited; record semantic actions only.",
            code="raw_keystrokes_forbidden",
        )
    if normalized not in ALLOWED_SEMANTIC_ACTIONS:
        allowed = ", ".join(sorted(ALLOWED_SEMANTIC_ACTIONS))
        raise WorkflowTeachingPolicyError(
            f"Action {normalized!r} is not an allowed semantic action (allowed: {allowed}).",
            code="disallowed_action",
        )
    return normalized


def _validate_json_value(value: Any, *, path: str = "params") -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not k:
                raise WorkflowValidationError(
                    f"{path}: parameter dictionary keys must be non-empty strings.",
                    code="invalid_param_key",
                )
            out[k] = _validate_json_value(v, path=f"{path}.{k}")
        return out
    if isinstance(value, (list, tuple)):
        return [_validate_json_value(item, path=f"{path}[{i}]") for i, item in enumerate(value)]
    raise WorkflowValidationError(
        f"{path}: unsupported parameter value type {type(value).__name__}; expected JSON-safe value.",
        code="invalid_param_type",
    )


def _infer_param_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    raise WorkflowParameterError(
        f"Cannot infer parameter type for value of type {type(value).__name__}.",
        code="unsupported_param_type",
    )


def _check_value_matches_type(name: str, value: Any, param_type: str) -> None:
    if param_type not in _VALID_PARAM_TYPES:
        raise WorkflowParameterError(
            f"Parameter {name!r} has unsupported type {param_type!r}.",
            code="unsupported_param_type",
        )
    if param_type == "bool":
        ok = isinstance(value, bool)
    elif param_type == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif param_type == "float":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif param_type == "str":
        ok = isinstance(value, str)
    elif param_type == "list":
        ok = isinstance(value, list)
    else:
        ok = isinstance(value, dict)
    if not ok:
        raise WorkflowParameterError(
            f"Parameter {name!r} expects type {param_type!r}, got {type(value).__name__}.",
            code="param_type_mismatch",
        )


def _infer_evidence_kind(uri: str) -> str:
    lower = uri.lower()
    if lower.startswith("hc://"):
        return "citation"
    if lower.startswith("trace://"):
        return "paired_trace"
    if lower.startswith("trial://"):
        return "trial"
    if lower.startswith("metric://"):
        return "metric"
    if lower.startswith("rex://"):
        return "rex"
    return "evidence"


@dataclass(frozen=True, slots=True)
class EvidenceReference:
    """Structured evidence citation attached to a semantic action or workflow step."""

    uri: str
    kind: str = "evidence"
    label: str = ""
    revision: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.uri, str) or not self.uri.strip():
            raise WorkflowValidationError(
                "EvidenceReference.uri must be a non-empty string.",
                code="invalid_evidence_ref",
            )
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise WorkflowValidationError(
                "EvidenceReference.kind must be a non-empty string.",
                code="invalid_evidence_ref",
            )
        if not isinstance(self.label, str):
            raise WorkflowValidationError(
                "EvidenceReference.label must be a string.",
                code="invalid_evidence_ref",
            )
        if self.revision is not None and not isinstance(self.revision, str):
            raise WorkflowValidationError(
                "EvidenceReference.revision must be a string or None.",
                code="invalid_evidence_ref",
            )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "uri": self.uri,
            "kind": self.kind,
        }
        if self.label:
            payload["label"] = self.label
        if self.revision is not None:
            payload["revision"] = self.revision
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EvidenceReference:
        if not isinstance(raw, Mapping):
            raise WorkflowValidationError(
                "EvidenceReference payload must be a mapping.",
                code="invalid_evidence_ref",
            )
        uri = raw.get("uri") or raw.get("ref")
        if not isinstance(uri, str) or not uri.strip():
            raise WorkflowValidationError(
                "EvidenceReference requires a non-empty 'uri' string.",
                code="invalid_evidence_ref",
            )
        kind_raw = raw.get("kind")
        kind = kind_raw.strip() if isinstance(kind_raw, str) and kind_raw.strip() else _infer_evidence_kind(uri)
        label = raw.get("label", "")
        revision = raw.get("revision")
        return cls(uri=uri.strip(), kind=kind, label=label, revision=revision)


def coerce_evidence_ref(
    item: EvidenceReference | Mapping[str, Any] | str,
    *,
    secret_policy: SecretPolicy | str = SecretPolicy.REJECT,
) -> EvidenceReference:
    """Normalize a string, dict, or EvidenceReference into a validated EvidenceReference."""
    if isinstance(item, EvidenceReference):
        raw_dict = item.to_dict()
    elif isinstance(item, str):
        if not item.strip():
            raise WorkflowValidationError(
                "Evidence reference string must be non-empty.",
                code="invalid_evidence_ref",
            )
        raw_dict = {"uri": item.strip(), "kind": _infer_evidence_kind(item.strip())}
    elif isinstance(item, Mapping):
        raw_dict = dict(item)
    else:
        raise WorkflowValidationError(
            f"Unsupported evidence reference type: {type(item).__name__}.",
            code="invalid_evidence_ref",
        )
    forbidden = _scan_raw_capture_keys(raw_dict)
    if forbidden is not None:
        raise WorkflowTeachingPolicyError(
            f"Forbidden raw capture field {forbidden!r} in evidence reference.",
            code="raw_keystrokes_forbidden",
        )
    sanitized = _enforce_secret_policy(raw_dict, policy=secret_policy)
    return EvidenceReference.from_dict(sanitized)


@dataclass(frozen=True, slots=True)
class SemanticActionEvent:
    """Single explicitly recorded semantic action within a Rex teaching session."""

    event_id: str
    seq: int
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[EvidenceReference, ...] = ()
    recorded_at: str = ""
    label: str = ""
    surface: str | None = None

    def __post_init__(self) -> None:
        _validate_action_name(self.action)
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            raise WorkflowValidationError("event_id must be a non-empty string.", code="invalid_event")
        if type(self.seq) is not int or self.seq < 1:
            raise WorkflowValidationError("seq must be a positive integer.", code="invalid_event")
        _validate_json_value(self.params, path="event.params")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event_id": self.event_id,
            "seq": self.seq,
            "action": self.action,
            "params": copy.deepcopy(self.params),
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
            "recorded_at": self.recorded_at,
        }
        if self.label:
            payload["label"] = self.label
        if self.surface is not None:
            payload["surface"] = self.surface
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SemanticActionEvent:
        if not isinstance(raw, Mapping):
            raise WorkflowValidationError("SemanticActionEvent must be a mapping.", code="invalid_event")
        action = _validate_action_name(str(raw.get("action", "")))
        params = raw.get("params", {})
        if not isinstance(params, Mapping):
            raise WorkflowValidationError("event.params must be a mapping.", code="invalid_event")
        forbidden = _scan_raw_capture_keys(params)
        if forbidden is not None:
            raise WorkflowTeachingPolicyError(
                f"Forbidden raw capture field {forbidden!r} in semantic action event.",
                code="raw_keystrokes_forbidden",
            )
        clean_params = _enforce_secret_policy(
            _validate_json_value(dict(params), path="event.params"),
            policy=SecretPolicy.REJECT,
        )
        raw_refs = raw.get("evidence_refs", ())
        if not isinstance(raw_refs, Sequence) or isinstance(raw_refs, (str, bytes)):
            raise WorkflowValidationError("event.evidence_refs must be a sequence.", code="invalid_event")
        refs = tuple(coerce_evidence_ref(ref, secret_policy=SecretPolicy.REJECT) for ref in raw_refs)
        label = _enforce_secret_policy(str(raw.get("label", "")), policy=SecretPolicy.REJECT)
        surface_raw = raw.get("surface")
        surface = (
            _enforce_secret_policy(str(surface_raw), policy=SecretPolicy.REJECT)
            if surface_raw is not None
            else None
        )
        return cls(
            event_id=str(raw.get("event_id", "")),
            seq=raw.get("seq"),  # type: ignore[arg-type]
            action=action,
            params=clean_params,
            evidence_refs=refs,
            recorded_at=str(raw.get("recorded_at", "")),
            label=label,
            surface=surface,
        )


class TeachingSession:
    """Opt-in Rex semantic teaching session.

    Recording is disabled by default (``recording_active=False``) and refuses all
    action capture until ``start()`` is explicitly invoked. Raw keystrokes and ambient
    secrets are blocked at the recording boundary.
    """

    def __init__(
        self,
        session_id: str | None = None,
        *,
        name: str = "",
        actor: str = "researcher",
        secret_policy: SecretPolicy | str = SecretPolicy.REJECT,
    ) -> None:
        self.session_id: str = session_id.strip() if isinstance(session_id, str) and session_id.strip() else f"teach-{uuid4().hex[:12]}"
        self.name: str = _enforce_secret_policy(name, policy=SecretPolicy.REJECT)
        self.actor: str = _enforce_secret_policy(actor, policy=SecretPolicy.REJECT)
        self.secret_policy: SecretPolicy = SecretPolicy(secret_policy)
        self.recording_active: bool = False
        self.started_at: str | None = None
        self.stopped_at: str | None = None
        self._events: list[SemanticActionEvent] = []
        self._redactions_applied: list[str] = []

    @property
    def events(self) -> tuple[SemanticActionEvent, ...]:
        return tuple(self._events)

    @property
    def redactions_applied(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self._redactions_applied))

    def start(self, *, timestamp: str | None = None) -> TeachingSession:
        """Explicitly opt in to recording semantic Rex workflow actions."""
        if self.recording_active:
            return self
        self.recording_active = True
        if self.started_at is None:
            self.started_at = timestamp or _utc_now_iso()
        self.stopped_at = None
        return self

    def stop(self, *, timestamp: str | None = None) -> TeachingSession:
        """Stop recording semantic actions."""
        self.recording_active = False
        self.stopped_at = timestamp or _utc_now_iso()
        return self

    def record_action(
        self,
        action: SemanticActionKind | str,
        params: Mapping[str, Any] | None = None,
        *,
        evidence_refs: Sequence[EvidenceReference | Mapping[str, Any] | str] = (),
        label: str = "",
        surface: str | None = None,
        recorded_at: str | None = None,
        raw_keystrokes: Any = None,
    ) -> SemanticActionEvent:
        """Record a single explicit semantic action during an active teaching session."""
        if raw_keystrokes is not None:
            raise WorkflowTeachingPolicyError(
                "Raw keystroke dumps are strictly prohibited during Rex workflow teaching.",
                code="raw_keystrokes_forbidden",
            )
        if not self.recording_active:
            raise WorkflowTeachingPolicyError(
                "Teaching session recording is inactive; call session.start() to explicitly opt in.",
                code="recording_not_active",
            )

        normalized_action = _validate_action_name(action)
        raw_params = dict(params) if params is not None else {}
        forbidden_key = _scan_raw_capture_keys(raw_params)
        if forbidden_key is not None:
            raise WorkflowTeachingPolicyError(
                f"Raw capture field {forbidden_key!r} is strictly prohibited in semantic action params.",
                code="raw_keystrokes_forbidden",
            )
        validated_params = _validate_json_value(raw_params, path="params")

        sanitized_params, param_secrets = strip_ambient_secrets(validated_params)
        sanitized_label, label_secrets = strip_ambient_secrets(label)
        sanitized_surface: str | None
        if surface is not None:
            sanitized_surface, surface_secrets = strip_ambient_secrets(surface)
        else:
            sanitized_surface, surface_secrets = None, ()

        all_secrets = list(param_secrets) + list(label_secrets) + list(surface_secrets)
        clean_refs: list[EvidenceReference] = []
        for raw_ref in evidence_refs:
            ref_dict = (
                raw_ref.to_dict()
                if isinstance(raw_ref, EvidenceReference)
                else ({"uri": raw_ref} if isinstance(raw_ref, str) else dict(raw_ref))
                if isinstance(raw_ref, (str, Mapping))
                else raw_ref
            )
            if isinstance(ref_dict, Mapping):
                _, ref_secrets = strip_ambient_secrets(ref_dict)
                all_secrets.extend(ref_secrets)
            clean_refs.append(coerce_evidence_ref(raw_ref, secret_policy=self.secret_policy))

        if all_secrets:
            unique_secrets = tuple(dict.fromkeys(all_secrets))
            if self.secret_policy is SecretPolicy.REJECT:
                raise WorkflowTeachingPolicyError(
                    f"Ambient secret detected ({', '.join(unique_secrets)}); refusing to record.",
                    code="ambient_secret_rejected",
                )
            self._redactions_applied.extend(unique_secrets)

        seq = len(self._events) + 1
        event = SemanticActionEvent(
            event_id=f"{self.session_id}:ev-{seq:03d}",
            seq=seq,
            action=normalized_action,
            params=sanitized_params,
            evidence_refs=tuple(clean_refs),
            recorded_at=recorded_at or _utc_now_iso(),
            label=sanitized_label,
            surface=sanitized_surface,
        )
        self._events.append(event)
        return event

    def digest(self) -> str:
        """Return a deterministic SHA-256 hex digest of the recorded semantic actions."""
        canonical = {
            "session_id": self.session_id,
            "events": [
                {
                    "seq": ev.seq,
                    "action": ev.action,
                    "params": ev.params,
                    "evidence_refs": [ref.to_dict() for ref in ev.evidence_refs],
                    "label": ev.label,
                    "surface": ev.surface,
                }
                for ev in self._events
            ],
        }
        return _sha256_canonical(canonical)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "session_id": self.session_id,
            "name": self.name,
            "actor": self.actor,
            "secret_policy": self.secret_policy.value,
            "recording_active": self.recording_active,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "events": [ev.to_dict() for ev in self._events],
            "session_digest": self.digest(),
        }


@dataclass(frozen=True, slots=True)
class WorkflowParameter:
    """Typed parameter extracted from a demonstrated Rex workflow."""

    name: str
    param_type: str = "str"
    default: Any = None
    required: bool = True
    description: str = ""
    source_step_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _PARAM_NAME_RE.fullmatch(self.name):
            raise WorkflowParameterError(
                f"Invalid workflow parameter name {self.name!r}; must match [a-z][a-z0-9_]{{0,63}}.",
                code="invalid_param_name",
            )
        if self.param_type not in _VALID_PARAM_TYPES:
            raise WorkflowParameterError(
                f"Unsupported parameter type {self.param_type!r} for {self.name!r}.",
                code="unsupported_param_type",
            )
        if self.default is not None:
            _validate_json_value(self.default, path=f"parameter.{self.name}.default")
            _check_value_matches_type(self.name, self.default, self.param_type)

    def validate_value(self, value: Any) -> Any:
        if value is None:
            if self.required:
                raise WorkflowParameterError(
                    f"Required parameter {self.name!r} is missing.",
                    code="missing_required_param",
                )
            return None
        _validate_json_value(value, path=f"param.{self.name}")
        _check_value_matches_type(self.name, value, self.param_type)
        return copy.deepcopy(value)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "param_type": self.param_type,
            "default": copy.deepcopy(self.default),
            "required": self.required,
            "description": self.description,
            "source_step_ids": list(self.source_step_ids),
        }
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WorkflowParameter:
        if not isinstance(raw, Mapping):
            raise WorkflowParameterError("WorkflowParameter must be a mapping.", code="invalid_parameter")
        default = _enforce_secret_policy(raw.get("default"), policy=SecretPolicy.REJECT)
        description = _enforce_secret_policy(str(raw.get("description", "")), policy=SecretPolicy.REJECT)
        raw_steps = raw.get("source_step_ids", ())
        source_steps = tuple(str(s) for s in raw_steps) if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, str) else ()
        return cls(
            name=str(raw.get("name", "")),
            param_type=str(raw.get("param_type", "str")),
            default=default,
            required=bool(raw.get("required", True)),
            description=description,
            source_step_ids=source_steps,
        )


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    """Single editable semantic step inside a demonstrated workflow."""

    step_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[EvidenceReference, ...] = ()
    label: str = ""
    surface: str | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.step_id, str) or not self.step_id.strip():
            raise WorkflowValidationError("step_id must be a non-empty string.", code="invalid_step")
        _validate_action_name(self.action)
        _validate_json_value(self.params, path=f"step.{self.step_id}.params")
        forbidden = _scan_raw_capture_keys(self.params)
        if forbidden is not None:
            raise WorkflowTeachingPolicyError(
                f"Forbidden raw capture field {forbidden!r} in step {self.step_id!r}.",
                code="raw_keystrokes_forbidden",
            )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "step_id": self.step_id,
            "action": self.action,
            "params": copy.deepcopy(self.params),
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
            "enabled": self.enabled,
        }
        if self.label:
            payload["label"] = self.label
        if self.surface is not None:
            payload["surface"] = self.surface
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WorkflowStep:
        if not isinstance(raw, Mapping):
            raise WorkflowValidationError("WorkflowStep must be a mapping.", code="invalid_step")
        action = _validate_action_name(str(raw.get("action", "")))
        params_raw = raw.get("params", {})
        if not isinstance(params_raw, Mapping):
            raise WorkflowValidationError("step.params must be a mapping.", code="invalid_step")
        forbidden = _scan_raw_capture_keys(params_raw)
        if forbidden is not None:
            raise WorkflowTeachingPolicyError(
                f"Forbidden raw capture field {forbidden!r} in workflow step.",
                code="raw_keystrokes_forbidden",
            )
        clean_params = _enforce_secret_policy(
            _validate_json_value(dict(params_raw), path="step.params"),
            policy=SecretPolicy.REJECT,
        )
        raw_refs = raw.get("evidence_refs", ())
        if not isinstance(raw_refs, Sequence) or isinstance(raw_refs, (str, bytes)):
            raise WorkflowValidationError("step.evidence_refs must be a sequence.", code="invalid_step")
        refs = tuple(coerce_evidence_ref(ref, secret_policy=SecretPolicy.REJECT) for ref in raw_refs)
        label = _enforce_secret_policy(str(raw.get("label", "")), policy=SecretPolicy.REJECT)
        surface_raw = raw.get("surface")
        surface = (
            _enforce_secret_policy(str(surface_raw), policy=SecretPolicy.REJECT)
            if surface_raw is not None
            else None
        )
        return cls(
            step_id=str(raw.get("step_id", "")),
            action=action,
            params=clean_params,
            evidence_refs=refs,
            label=label,
            surface=surface,
            enabled=bool(raw.get("enabled", True)),
        )


@dataclass(frozen=True, slots=True)
class WorkflowPreconditions:
    """Explicit safety preconditions enforced before replaying comparison/analysis steps."""

    min_matched_trials: int | None = None
    require_completed_trials: bool = False
    require_baseline_pinned: bool = False
    required_evidence_refs: tuple[str, ...] = ()
    required_surfaces: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.min_matched_trials is not None and (
            type(self.min_matched_trials) is not int or self.min_matched_trials < 1
        ):
            raise WorkflowValidationError(
                "min_matched_trials must be an integer >= 1.",
                code="invalid_precondition",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_matched_trials": self.min_matched_trials,
            "require_completed_trials": self.require_completed_trials,
            "require_baseline_pinned": self.require_baseline_pinned,
            "required_evidence_refs": list(self.required_evidence_refs),
            "required_surfaces": list(self.required_surfaces),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | WorkflowPreconditions | None) -> WorkflowPreconditions:
        if raw is None:
            return cls()
        if isinstance(raw, WorkflowPreconditions):
            return raw
        if not isinstance(raw, Mapping):
            raise WorkflowValidationError(
                "preconditions must be a WorkflowPreconditions or mapping.",
                code="invalid_precondition",
            )
        min_trials = raw.get("min_matched_trials")
        req_refs = raw.get("required_evidence_refs", ())
        req_surfaces = raw.get("required_surfaces", ())
        return cls(
            min_matched_trials=min_trials,
            require_completed_trials=bool(raw.get("require_completed_trials", False)),
            require_baseline_pinned=bool(raw.get("require_baseline_pinned", False)),
            required_evidence_refs=tuple(str(r) for r in req_refs),
            required_surfaces=tuple(str(s) for s in req_surfaces),
        )


@dataclass(frozen=True, slots=True)
class DemonstratedWorkflow:
    """Editable, parameterized, approval-bound workflow distilled from a Rex teaching session."""

    workflow_id: str
    name: str
    version: int = 1
    parameters: tuple[WorkflowParameter, ...] = ()
    steps: tuple[WorkflowStep, ...] = ()
    preconditions: WorkflowPreconditions = field(default_factory=WorkflowPreconditions)
    source_session_digest: str = ""
    approved_by: str | None = None
    approval_digest: str | None = None
    approved_at: str | None = None
    description: str = ""
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.workflow_id, str) or not self.workflow_id.strip():
            raise WorkflowValidationError("workflow_id must be a non-empty string.", code="invalid_workflow")
        if not isinstance(self.name, str) or not self.name.strip():
            raise WorkflowValidationError("name must be a non-empty string.", code="invalid_workflow")
        if type(self.version) is not int or self.version < 1:
            raise WorkflowValidationError("version must be a positive integer.", code="invalid_workflow")
        seen_params: set[str] = set()
        for param in self.parameters:
            if param.name in seen_params:
                raise WorkflowParameterError(
                    f"Duplicate parameter name {param.name!r}.",
                    code="duplicate_parameter",
                )
            seen_params.add(param.name)
        seen_steps: set[str] = set()
        for step in self.steps:
            if step.step_id in seen_steps:
                raise WorkflowValidationError(
                    f"Duplicate step_id {step.step_id!r}.",
                    code="duplicate_step",
                )
            seen_steps.add(step.step_id)

    def content_digest(self) -> str:
        """Deterministic SHA-256 digest of the executable workflow definition."""
        canonical = {
            "schema_version": self.schema_version,
            "workflow_id": self.workflow_id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "parameters": [p.to_dict() for p in self.parameters],
            "steps": [s.to_dict() for s in self.steps],
            "preconditions": self.preconditions.to_dict(),
            "source_session_digest": self.source_session_digest,
        }
        return _sha256_canonical(canonical)

    def is_approved(self) -> bool:
        """Return True iff the workflow has a valid approval digest matching its current content."""
        if not self.approved_by or not self.approval_digest:
            return False
        return hmac.compare_digest(self.approval_digest, self.content_digest())

    def parameter_map(self) -> dict[str, WorkflowParameter]:
        return {param.name: param for param in self.parameters}

    def resolve_parameters(self, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Bind parameter defaults with caller overrides, enforcing types and secret safety."""
        param_index = self.parameter_map()
        override_dict = dict(overrides) if overrides is not None else {}

        forbidden = _scan_raw_capture_keys(override_dict)
        if forbidden is not None:
            raise WorkflowTeachingPolicyError(
                f"Forbidden raw capture field {forbidden!r} in replay parameters.",
                code="raw_keystrokes_forbidden",
            )
        _enforce_secret_policy(override_dict, policy=SecretPolicy.REJECT)

        unknown = sorted(set(override_dict) - set(param_index))
        if unknown:
            raise WorkflowParameterError(
                f"Unknown workflow parameter(s): {', '.join(unknown)}.",
                code="unknown_parameter",
            )

        bound: dict[str, Any] = {}
        for param in self.parameters:
            raw_value = override_dict.get(param.name, param.default)
            bound[param.name] = param.validate_value(raw_value)
        return bound

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workflow_id": self.workflow_id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "parameters": [p.to_dict() for p in self.parameters],
            "steps": [s.to_dict() for s in self.steps],
            "preconditions": self.preconditions.to_dict(),
            "source_session_digest": self.source_session_digest,
            "approved_by": self.approved_by,
            "approval_digest": self.approval_digest,
            "approved_at": self.approved_at,
            "content_digest": self.content_digest(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DemonstratedWorkflow:
        if not isinstance(raw, Mapping):
            raise WorkflowValidationError("DemonstratedWorkflow must be a mapping.", code="invalid_workflow")
        schema = str(raw.get("schema_version", SCHEMA_VERSION))
        if schema != SCHEMA_VERSION:
            raise WorkflowValidationError(
                f"Unsupported workflow schema_version {schema!r}; expected {SCHEMA_VERSION!r}.",
                code="unsupported_schema_version",
            )
        raw_params = raw.get("parameters", ())
        raw_steps = raw.get("steps", ())
        if not isinstance(raw_params, Sequence) or isinstance(raw_params, (str, bytes)):
            raise WorkflowValidationError("parameters must be a sequence.", code="invalid_workflow")
        if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
            raise WorkflowValidationError("steps must be a sequence.", code="invalid_workflow")

        name = _enforce_secret_policy(str(raw.get("name", "")), policy=SecretPolicy.REJECT)
        description = _enforce_secret_policy(str(raw.get("description", "")), policy=SecretPolicy.REJECT)
        approved_by_raw = raw.get("approved_by")
        approved_by = (
            _enforce_secret_policy(str(approved_by_raw), policy=SecretPolicy.REJECT)
            if approved_by_raw is not None
            else None
        )
        approval_digest = raw.get("approval_digest")
        if approval_digest is not None and not isinstance(approval_digest, str):
            raise WorkflowValidationError("approval_digest must be a string or None.", code="invalid_workflow")
        approved_at = raw.get("approved_at")
        if approved_at is not None and not isinstance(approved_at, str):
            raise WorkflowValidationError("approved_at must be a string or None.", code="invalid_workflow")

        return cls(
            workflow_id=str(raw.get("workflow_id", "")),
            name=name,
            version=raw.get("version", 1),  # type: ignore[arg-type]
            description=description,
            parameters=tuple(WorkflowParameter.from_dict(p) for p in raw_params),
            steps=tuple(WorkflowStep.from_dict(s) for s in raw_steps),
            preconditions=WorkflowPreconditions.from_dict(raw.get("preconditions")),
            source_session_digest=str(raw.get("source_session_digest", "")),
            approved_by=approved_by,
            approval_digest=approval_digest,
            approved_at=approved_at,
            schema_version=schema,
        )


def _substitute_params(value: Any, bound_params: Mapping[str, Any]) -> Any:
    """Bind ``${param}`` templates without shell or format-string interpolation."""
    if isinstance(value, str):
        exact = _EXACT_PLACEHOLDER_RE.fullmatch(value)
        if exact is not None:
            param_name = exact.group(1)
            if param_name not in bound_params:
                raise WorkflowParameterError(
                    f"Step references undeclared workflow parameter {param_name!r}.",
                    code="undeclared_parameter",
                )
            return copy.deepcopy(bound_params[param_name])

        def _replace_inline(match: re.Match[str]) -> str:
            param_name = match.group(1)
            if param_name not in bound_params:
                raise WorkflowParameterError(
                    f"Step references undeclared workflow parameter {param_name!r}.",
                    code="undeclared_parameter",
                )
            bound_val = bound_params[param_name]
            if isinstance(bound_val, (dict, list)):
                return _canonical_json(bound_val)
            return str(bound_val)

        return _INLINE_PLACEHOLDER_RE.sub(_replace_inline, value)

    if isinstance(value, Mapping):
        return {str(k): _substitute_params(v, bound_params) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_params(item, bound_params) for item in value]
    return copy.deepcopy(value)


def _resolve_unique_param_name(
    base_name: str,
    value: Any,
    existing_params: dict[str, WorkflowParameter],
) -> tuple[str, bool]:
    """Return ``(param_name, is_new)``, reusing an existing param when default values match."""
    clean_base = re.sub(r"[^a-z0-9_]", "_", base_name.lower()).strip("_") or "param"
    if not clean_base[0].isalpha():
        clean_base = f"p_{clean_base}"
    clean_base = clean_base[:60]

    candidate = clean_base
    suffix = 2
    while candidate in existing_params:
        current = existing_params[candidate]
        if current.default == value and current.param_type == _infer_param_type(value):
            return candidate, False
        candidate = f"{clean_base}_{suffix}"
        suffix += 1
    return candidate, True


def propose_workflow_from_session(
    session: TeachingSession,
    *,
    name: str | None = None,
    workflow_id: str | None = None,
    description: str = "",
    parameterize_keys: Collection[str] | None = None,
    preconditions: WorkflowPreconditions | Mapping[str, Any] | None = None,
) -> DemonstratedWorkflow:
    """Distill recorded semantic actions into an editable, parameterized workflow proposal."""
    if not isinstance(session, TeachingSession):
        raise WorkflowValidationError("session must be a TeachingSession.", code="invalid_session")
    if not session.events:
        raise WorkflowValidationError(
            "Cannot propose a workflow from a teaching session with zero semantic actions.",
            code="empty_session",
        )

    param_keys = (
        frozenset(parameterize_keys)
        if parameterize_keys is not None
        else DEFAULT_PARAMETERIZE_KEYS
    )
    resolved_name = _enforce_secret_policy(
        (name or session.name or f"Workflow {session.session_id}").strip(),
        policy=SecretPolicy.REJECT,
    )
    resolved_desc = _enforce_secret_policy(description, policy=SecretPolicy.REJECT)
    session_digest = session.digest()
    resolved_workflow_id = (
        workflow_id.strip()
        if isinstance(workflow_id, str) and workflow_id.strip()
        else f"wf-{session_digest[:12]}"
    )

    params_by_name: dict[str, WorkflowParameter] = {}
    param_step_ids: dict[str, list[str]] = {}
    steps: list[WorkflowStep] = []

    inferred_min_matched_trials: int | None = None
    saw_pin_baseline = False
    saw_compare_runs = False

    for index, event in enumerate(session.events, start=1):
        step_id = f"step-{index:02d}"
        step_params: dict[str, Any] = {}

        if event.action == SemanticActionKind.PIN_BASELINE.value:
            saw_pin_baseline = True
        if event.action == SemanticActionKind.COMPARE_RUNS.value:
            saw_compare_runs = True
        if event.action == SemanticActionKind.WAIT_MATCHED_TRIALS.value:
            for key in ("min_matched_trials", "min_trials", "count"):
                candidate_min = event.params.get(key)
                if type(candidate_min) is int and candidate_min >= 1:
                    inferred_min_matched_trials = (
                        candidate_min
                        if inferred_min_matched_trials is None
                        else max(inferred_min_matched_trials, candidate_min)
                    )

        for key, value in event.params.items():
            if key in param_keys and value is not None:
                param_name, is_new = _resolve_unique_param_name(key, value, params_by_name)
                if is_new:
                    params_by_name[param_name] = WorkflowParameter(
                        name=param_name,
                        param_type=_infer_param_type(value),
                        default=copy.deepcopy(value),
                        required=True,
                        description=f"Demonstrated value for {key} in {event.action}",
                        source_step_ids=(step_id,),
                    )
                    param_step_ids[param_name] = [step_id]
                else:
                    if step_id not in param_step_ids[param_name]:
                        param_step_ids[param_name].append(step_id)
                step_params[key] = f"${{{param_name}}}"
            else:
                step_params[key] = copy.deepcopy(value)

        steps.append(
            WorkflowStep(
                step_id=step_id,
                action=event.action,
                params=step_params,
                evidence_refs=event.evidence_refs,
                label=event.label,
                surface=event.surface,
                enabled=True,
            )
        )

    finalized_params = tuple(
        WorkflowParameter(
            name=param.name,
            param_type=param.param_type,
            default=param.default,
            required=param.required,
            description=param.description,
            source_step_ids=tuple(param_step_ids[param.name]),
        )
        for param in params_by_name.values()
    )

    if preconditions is not None:
        resolved_preconditions = WorkflowPreconditions.from_dict(preconditions)
    else:
        resolved_preconditions = WorkflowPreconditions(
            min_matched_trials=inferred_min_matched_trials,
            require_completed_trials=inferred_min_matched_trials is not None,
            require_baseline_pinned=saw_pin_baseline and saw_compare_runs,
        )

    return DemonstratedWorkflow(
        workflow_id=resolved_workflow_id,
        name=resolved_name,
        version=1,
        description=resolved_desc,
        parameters=finalized_params,
        steps=tuple(steps),
        preconditions=resolved_preconditions,
        source_session_digest=session_digest,
        approved_by=None,
        approval_digest=None,
        approved_at=None,
    )


def approve_workflow(
    workflow: DemonstratedWorkflow,
    *,
    approved_by: str,
    approved_at: str | None = None,
) -> DemonstratedWorkflow:
    """Bind an explicit user approval digest to the workflow's current content."""
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise WorkflowApprovalError("approved_by must be a non-empty string.", code="invalid_approver")
    clean_approver = _enforce_secret_policy(approved_by.strip(), policy=SecretPolicy.REJECT)
    _enforce_secret_policy(workflow.to_dict(), policy=SecretPolicy.REJECT)
    digest = workflow.content_digest()
    return DemonstratedWorkflow(
        workflow_id=workflow.workflow_id,
        name=workflow.name,
        version=workflow.version,
        description=workflow.description,
        parameters=workflow.parameters,
        steps=workflow.steps,
        preconditions=workflow.preconditions,
        source_session_digest=workflow.source_session_digest,
        approved_by=clean_approver,
        approval_digest=digest,
        approved_at=approved_at or _utc_now_iso(),
        schema_version=workflow.schema_version,
    )


def edit_workflow_step(
    workflow: DemonstratedWorkflow,
    step_id: str,
    *,
    params: Mapping[str, Any] | None = None,
    action: SemanticActionKind | str | None = None,
    label: str | None = None,
    surface: str | None = None,
    enabled: bool | None = None,
    evidence_refs: Sequence[EvidenceReference | Mapping[str, Any] | str] | None = None,
    replace_params: bool = False,
) -> DemonstratedWorkflow:
    """Edit a workflow step and invalidate any stale approval digest."""
    updated_steps: list[WorkflowStep] = []
    matched = False
    for step in workflow.steps:
        if step.step_id != step_id:
            updated_steps.append(step)
            continue
        matched = True
        new_action = _validate_action_name(action) if action is not None else step.action
        if params is not None:
            forbidden = _scan_raw_capture_keys(params)
            if forbidden is not None:
                raise WorkflowTeachingPolicyError(
                    f"Forbidden raw capture field {forbidden!r} in step edit.",
                    code="raw_keystrokes_forbidden",
                )
            validated = _validate_json_value(dict(params), path=f"step.{step_id}.params")
            clean_patch = _enforce_secret_policy(validated, policy=SecretPolicy.REJECT)
            if replace_params:
                new_params = clean_patch
            else:
                new_params = copy.deepcopy(step.params)
                new_params.update(clean_patch)
        else:
            new_params = copy.deepcopy(step.params)

        new_label = (
            _enforce_secret_policy(label, policy=SecretPolicy.REJECT)
            if label is not None
            else step.label
        )
        new_surface = (
            _enforce_secret_policy(surface, policy=SecretPolicy.REJECT)
            if surface is not None
            else step.surface
        )
        new_enabled = step.enabled if enabled is None else bool(enabled)
        new_refs = (
            tuple(coerce_evidence_ref(ref, secret_policy=SecretPolicy.REJECT) for ref in evidence_refs)
            if evidence_refs is not None
            else step.evidence_refs
        )
        updated_steps.append(
            WorkflowStep(
                step_id=step.step_id,
                action=new_action,
                params=new_params,
                evidence_refs=new_refs,
                label=new_label,
                surface=new_surface,
                enabled=new_enabled,
            )
        )

    if not matched:
        raise WorkflowValidationError(f"Step {step_id!r} not found in workflow.", code="step_not_found")

    return DemonstratedWorkflow(
        workflow_id=workflow.workflow_id,
        name=workflow.name,
        version=workflow.version + 1,
        description=workflow.description,
        parameters=workflow.parameters,
        steps=tuple(updated_steps),
        preconditions=workflow.preconditions,
        source_session_digest=workflow.source_session_digest,
        approved_by=None,
        approval_digest=None,
        approved_at=None,
        schema_version=workflow.schema_version,
    )


def set_parameter_default(
    workflow: DemonstratedWorkflow,
    param_name: str,
    default: Any,
    *,
    required: bool | None = None,
    description: str | None = None,
) -> DemonstratedWorkflow:
    """Update a parameter default/metadata and invalidate any stale approval digest."""
    forbidden = _scan_raw_capture_keys({param_name: default})
    if forbidden is not None:
        raise WorkflowTeachingPolicyError(
            f"Forbidden raw capture field {forbidden!r} in parameter default.",
            code="raw_keystrokes_forbidden",
        )
    clean_default = _enforce_secret_policy(default, policy=SecretPolicy.REJECT)
    clean_desc = (
        _enforce_secret_policy(description, policy=SecretPolicy.REJECT)
        if description is not None
        else None
    )

    updated_params: list[WorkflowParameter] = []
    matched = False
    for param in workflow.parameters:
        if param.name != param_name:
            updated_params.append(param)
            continue
        matched = True
        updated_params.append(
            WorkflowParameter(
                name=param.name,
                param_type=param.param_type,
                default=copy.deepcopy(clean_default),
                required=param.required if required is None else bool(required),
                description=param.description if clean_desc is None else clean_desc,
                source_step_ids=param.source_step_ids,
            )
        )

    if not matched:
        raise WorkflowParameterError(
            f"Parameter {param_name!r} not found in workflow.",
            code="unknown_parameter",
        )

    return DemonstratedWorkflow(
        workflow_id=workflow.workflow_id,
        name=workflow.name,
        version=workflow.version + 1,
        description=workflow.description,
        parameters=tuple(updated_params),
        steps=workflow.steps,
        preconditions=workflow.preconditions,
        source_session_digest=workflow.source_session_digest,
        approved_by=None,
        approval_digest=None,
        approved_at=None,
        schema_version=workflow.schema_version,
    )


def set_workflow_preconditions(
    workflow: DemonstratedWorkflow,
    preconditions: WorkflowPreconditions | Mapping[str, Any],
) -> DemonstratedWorkflow:
    """Update workflow preconditions and invalidate any stale approval digest."""
    clean_pre = WorkflowPreconditions.from_dict(preconditions)
    _enforce_secret_policy(clean_pre.to_dict(), policy=SecretPolicy.REJECT)
    return DemonstratedWorkflow(
        workflow_id=workflow.workflow_id,
        name=workflow.name,
        version=workflow.version + 1,
        description=workflow.description,
        parameters=workflow.parameters,
        steps=workflow.steps,
        preconditions=clean_pre,
        source_session_digest=workflow.source_session_digest,
        approved_by=None,
        approval_digest=None,
        approved_at=None,
        schema_version=workflow.schema_version,
    )


@dataclass(frozen=True, slots=True)
class ParameterDiffEntry:
    name: str
    change: str  # "added" | "removed" | "modified" | "bound" | "unchanged"
    before: Any = None
    after: Any = None
    param_type: str = "str"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "change": self.change,
            "before": copy.deepcopy(self.before),
            "after": copy.deepcopy(self.after),
            "param_type": self.param_type,
        }


@dataclass(frozen=True, slots=True)
class StepDiffEntry:
    step_id: str
    change: str  # "added" | "removed" | "modified" | "bound" | "unchanged"
    action_before: str | None = None
    action_after: str | None = None
    params_before: dict[str, Any] = field(default_factory=dict)
    params_after: dict[str, Any] = field(default_factory=dict)
    enabled_before: bool | None = None
    enabled_after: bool | None = None
    label_before: str | None = None
    label_after: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "change": self.change,
            "action_before": self.action_before,
            "action_after": self.action_after,
            "params_before": copy.deepcopy(self.params_before),
            "params_after": copy.deepcopy(self.params_after),
            "enabled_before": self.enabled_before,
            "enabled_after": self.enabled_after,
            "label_before": self.label_before,
            "label_after": self.label_after,
        }


@dataclass(frozen=True, slots=True)
class PreconditionDiffEntry:
    field: str
    before: Any
    after: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "before": copy.deepcopy(self.before),
            "after": copy.deepcopy(self.after),
        }


@dataclass(frozen=True, slots=True)
class WorkflowDiff:
    """Structured diff between two workflows or between template defaults and bound replay params."""

    mode: str  # "workflow_comparison" | "replay_binding"
    before_id: str
    after_id: str
    before_version: int
    after_version: int
    before_digest: str
    after_digest: str
    approval_invalidated: bool
    parameter_changes: tuple[ParameterDiffEntry, ...]
    step_changes: tuple[StepDiffEntry, ...]
    precondition_changes: tuple[PreconditionDiffEntry, ...]

    @property
    def has_changes(self) -> bool:
        return bool(
            any(p.change != "unchanged" for p in self.parameter_changes)
            or any(s.change != "unchanged" for s in self.step_changes)
            or self.precondition_changes
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "before_id": self.before_id,
            "after_id": self.after_id,
            "before_version": self.before_version,
            "after_version": self.after_version,
            "before_digest": self.before_digest,
            "after_digest": self.after_digest,
            "approval_invalidated": self.approval_invalidated,
            "has_changes": self.has_changes,
            "parameter_changes": [p.to_dict() for p in self.parameter_changes],
            "step_changes": [s.to_dict() for s in self.step_changes],
            "precondition_changes": [c.to_dict() for c in self.precondition_changes],
        }


def diff_replay_bindings(
    workflow: DemonstratedWorkflow,
    bound_params: Mapping[str, Any] | None = None,
) -> WorkflowDiff:
    """Compute a diff between template defaults and concrete bound replay parameters."""
    resolved = workflow.resolve_parameters(bound_params)
    param_entries: list[ParameterDiffEntry] = []
    for param in workflow.parameters:
        bound_val = resolved[param.name]
        change = "bound" if bound_val != param.default else "unchanged"
        param_entries.append(
            ParameterDiffEntry(
                name=param.name,
                change=change,
                before=copy.deepcopy(param.default),
                after=copy.deepcopy(bound_val),
                param_type=param.param_type,
            )
        )

    step_entries: list[StepDiffEntry] = []
    for step in workflow.steps:
        resolved_params = _substitute_params(step.params, resolved)
        change = "bound" if resolved_params != step.params else "unchanged"
        step_entries.append(
            StepDiffEntry(
                step_id=step.step_id,
                change=change,
                action_before=step.action,
                action_after=step.action,
                params_before=copy.deepcopy(step.params),
                params_after=resolved_params,
                enabled_before=step.enabled,
                enabled_after=step.enabled,
                label_before=step.label,
                label_after=step.label,
            )
        )

    bound_digest = _sha256_canonical(
        {
            "workflow_digest": workflow.content_digest(),
            "bound_parameters": resolved,
        }
    )
    return WorkflowDiff(
        mode="replay_binding",
        before_id=workflow.workflow_id,
        after_id=workflow.workflow_id,
        before_version=workflow.version,
        after_version=workflow.version,
        before_digest=workflow.content_digest(),
        after_digest=bound_digest,
        approval_invalidated=False,
        parameter_changes=tuple(param_entries),
        step_changes=tuple(step_entries),
        precondition_changes=(),
    )


def diff_workflows(
    before: DemonstratedWorkflow,
    after: DemonstratedWorkflow | None = None,
    *,
    bound_params: Mapping[str, Any] | None = None,
) -> WorkflowDiff:
    """Compute structured diff between proposed vs edited workflows or template vs bound replay params."""
    if after is None:
        return diff_replay_bindings(before, bound_params)
    if bound_params is not None:
        return diff_replay_bindings(after, bound_params)

    before_params = before.parameter_map()
    after_params = after.parameter_map()
    all_param_names = list(dict.fromkeys([*before_params.keys(), *after_params.keys()]))
    param_entries: list[ParameterDiffEntry] = []
    for name in all_param_names:
        bp = before_params.get(name)
        ap = after_params.get(name)
        if bp is None and ap is not None:
            param_entries.append(
                ParameterDiffEntry(name=name, change="added", before=None, after=ap.default, param_type=ap.param_type)
            )
        elif bp is not None and ap is None:
            param_entries.append(
                ParameterDiffEntry(name=name, change="removed", before=bp.default, after=None, param_type=bp.param_type)
            )
        elif bp is not None and ap is not None:
            changed = (
                bp.default != ap.default
                or bp.param_type != ap.param_type
                or bp.required != ap.required
                or bp.description != ap.description
            )
            param_entries.append(
                ParameterDiffEntry(
                    name=name,
                    change="modified" if changed else "unchanged",
                    before=copy.deepcopy(bp.default),
                    after=copy.deepcopy(ap.default),
                    param_type=ap.param_type,
                )
            )

    before_steps = {s.step_id: s for s in before.steps}
    after_steps = {s.step_id: s for s in after.steps}
    all_step_ids = list(dict.fromkeys([*before_steps.keys(), *after_steps.keys()]))
    step_entries: list[StepDiffEntry] = []
    for step_id in all_step_ids:
        bs = before_steps.get(step_id)
        as_ = after_steps.get(step_id)
        if bs is None and as_ is not None:
            step_entries.append(
                StepDiffEntry(
                    step_id=step_id,
                    change="added",
                    action_after=as_.action,
                    params_after=copy.deepcopy(as_.params),
                    enabled_after=as_.enabled,
                    label_after=as_.label,
                )
            )
        elif bs is not None and as_ is None:
            step_entries.append(
                StepDiffEntry(
                    step_id=step_id,
                    change="removed",
                    action_before=bs.action,
                    params_before=copy.deepcopy(bs.params),
                    enabled_before=bs.enabled,
                    label_before=bs.label,
                )
            )
        elif bs is not None and as_ is not None:
            changed = (
                bs.action != as_.action
                or bs.params != as_.params
                or bs.enabled != as_.enabled
                or bs.label != as_.label
                or bs.surface != as_.surface
                or bs.evidence_refs != as_.evidence_refs
            )
            step_entries.append(
                StepDiffEntry(
                    step_id=step_id,
                    change="modified" if changed else "unchanged",
                    action_before=bs.action,
                    action_after=as_.action,
                    params_before=copy.deepcopy(bs.params),
                    params_after=copy.deepcopy(as_.params),
                    enabled_before=bs.enabled,
                    enabled_after=as_.enabled,
                    label_before=bs.label,
                    label_after=as_.label,
                )
            )

    before_pre = before.preconditions.to_dict()
    after_pre = after.preconditions.to_dict()
    pre_entries = tuple(
        PreconditionDiffEntry(field=k, before=before_pre[k], after=after_pre[k])
        for k in before_pre
        if before_pre[k] != after_pre[k]
    )

    approval_invalidated = bool(before.is_approved() and not after.is_approved())
    return WorkflowDiff(
        mode="workflow_comparison",
        before_id=before.workflow_id,
        after_id=after.workflow_id,
        before_version=before.version,
        after_version=after.version,
        before_digest=before.content_digest(),
        after_digest=after.content_digest(),
        approval_invalidated=approval_invalidated,
        parameter_changes=tuple(param_entries),
        step_changes=tuple(step_entries),
        precondition_changes=pre_entries,
    )


def _fmt_md_value(value: Any) -> str:
    rendered = json.dumps(value, sort_keys=True, ensure_ascii=True).replace("|", "\\|")
    return f"`{rendered}`"


def render_workflow_diff_markdown(diff: WorkflowDiff) -> str:
    """Render a deterministic, human-readable Markdown diff for pre-approval or pre-replay review."""
    heading = (
        f"## Replay Binding Preview: `{diff.before_id}` (v{diff.before_version})"
        if diff.mode == "replay_binding"
        else f"## Workflow Diff: `{diff.before_id}` (v{diff.before_version} -> v{diff.after_version})"
    )
    lines: list[str] = [
        heading,
        "",
        f"- Before digest: `{diff.before_digest[:12]}`",
        f"- After digest: `{diff.after_digest[:12]}`",
    ]
    if diff.approval_invalidated:
        lines.append("- Approval status: **invalidated** (re-approval required before replay)")

    if not diff.has_changes:
        lines.extend(["", "No parameter, precondition, or step changes."])
        return "\n".join(lines)

    if diff.parameter_changes:
        col_before = "Default" if diff.mode == "replay_binding" else "Before"
        col_after = "Bound" if diff.mode == "replay_binding" else "After"
        lines.extend(
            [
                "",
                "### Parameters",
                "",
                f"| Parameter | Change | Type | {col_before} | {col_after} |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for entry in diff.parameter_changes:
            lines.append(
                f"| `{entry.name}` | {entry.change} | `{entry.param_type}` | "
                f"{_fmt_md_value(entry.before)} | {_fmt_md_value(entry.after)} |"
            )

    if diff.precondition_changes:
        lines.extend(
            [
                "",
                "### Preconditions",
                "",
                "| Precondition | Before | After |",
                "| --- | --- | --- |",
            ]
        )
        for entry in diff.precondition_changes:
            lines.append(
                f"| `{entry.field}` | {_fmt_md_value(entry.before)} | {_fmt_md_value(entry.after)} |"
            )

    changed_steps = [s for s in diff.step_changes if s.change != "unchanged"]
    if changed_steps:
        lines.extend(["", "### Steps", ""])
        for step in changed_steps:
            action_text = (
                f"`{step.action_before}` -> `{step.action_after}`"
                if step.action_before != step.action_after
                else f"`{step.action_after or step.action_before}`"
            )
            lines.append(f"- `{step.step_id}` ({step.change}) {action_text}")
            if step.enabled_before != step.enabled_after:
                lines.append(f"  - enabled: `{step.enabled_before}` -> `{step.enabled_after}`")
            if step.label_before != step.label_after:
                lines.append(f"  - label: {_fmt_md_value(step.label_before)} -> {_fmt_md_value(step.label_after)}")
            if step.params_before != step.params_after:
                lines.append(f"  - `-` params: {_fmt_md_value(step.params_before)}")
                lines.append(f"  - `+` params: {_fmt_md_value(step.params_after)}")

    return "\n".join(lines)


ActionDispatcher = Callable[
    [str, dict[str, Any], tuple[EvidenceReference, ...]],
    Mapping[str, Any] | None,
]


@dataclass(frozen=True, slots=True)
class ReplayContext:
    """Observed Rex run state passed to precondition checks during replay."""

    matched_trials: int = 0
    total_trials: int | None = None
    incomplete_trials: int = 0
    baseline_pinned: bool = False
    available_evidence_refs: tuple[str, ...] = ()
    available_surfaces: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def coerce(cls, raw: ReplayContext | Mapping[str, Any] | None) -> ReplayContext:
        if raw is None:
            return cls()
        if isinstance(raw, ReplayContext):
            return raw
        if not isinstance(raw, Mapping):
            raise WorkflowValidationError(
                "context must be a ReplayContext or mapping.",
                code="invalid_context",
            )
        matched = raw.get("matched_trials", 0)
        if type(matched) is not int or matched < 0:
            raise WorkflowValidationError(
                "context.matched_trials must be a non-negative integer.",
                code="invalid_context",
            )
        incomplete = raw.get("incomplete_trials", 0)
        if type(incomplete) is not int or incomplete < 0:
            raise WorkflowValidationError(
                "context.incomplete_trials must be a non-negative integer.",
                code="invalid_context",
            )
        total = raw.get("total_trials")
        if total is not None and (type(total) is not int or total < 0):
            raise WorkflowValidationError(
                "context.total_trials must be a non-negative integer or None.",
                code="invalid_context",
            )
        refs = tuple(str(r) for r in raw.get("available_evidence_refs", ()))
        surfaces = tuple(str(s) for s in raw.get("available_surfaces", ()))
        meta = dict(raw.get("metadata", {}))
        return cls(
            matched_trials=matched,
            total_trials=total,
            incomplete_trials=incomplete,
            baseline_pinned=bool(raw.get("baseline_pinned", False)),
            available_evidence_refs=refs,
            available_surfaces=surfaces,
            metadata=meta,
        )


@dataclass(frozen=True, slots=True)
class PreconditionCheckResult:
    name: str
    passed: bool
    expected: Any
    actual: Any
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "expected": copy.deepcopy(self.expected),
            "actual": copy.deepcopy(self.actual),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class StepReplayOutcome:
    step_id: str
    action: str
    status: str  # "executed" | "dry_run" | "skipped_disabled" | "blocked_precondition" | "failed"
    bound_params: dict[str, Any]
    evidence_refs: tuple[EvidenceReference, ...] = ()
    output: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "step_id": self.step_id,
            "action": self.action,
            "status": self.status,
            "bound_params": copy.deepcopy(self.bound_params),
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
            "output": copy.deepcopy(self.output),
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(frozen=True, slots=True)
class WorkflowReplayReceipt:
    """Deterministic audit receipt produced by ``replay_workflow``."""

    workflow_id: str
    workflow_version: int
    workflow_digest: str
    status: str  # "completed" | "dry_run" | "blocked_precondition" | "failed"
    dry_run: bool
    approved_by: str | None
    approval_digest: str | None
    bound_parameters: dict[str, Any]
    precondition_checks: tuple[PreconditionCheckResult, ...]
    blocked_reason: str | None
    step_outcomes: tuple[StepReplayOutcome, ...]
    evidence_refs: tuple[EvidenceReference, ...]
    binding_diff_markdown: str
    replay_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "workflow_id": self.workflow_id,
            "workflow_version": self.workflow_version,
            "workflow_digest": self.workflow_digest,
            "status": self.status,
            "dry_run": self.dry_run,
            "approved_by": self.approved_by,
            "approval_digest": self.approval_digest,
            "bound_parameters": copy.deepcopy(self.bound_parameters),
            "precondition_checks": [check.to_dict() for check in self.precondition_checks],
            "blocked_reason": self.blocked_reason,
            "step_outcomes": [outcome.to_dict() for outcome in self.step_outcomes],
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
            "binding_diff_markdown": self.binding_diff_markdown,
            "replay_digest": self.replay_digest,
        }


def _compute_replay_digest(
    *,
    workflow_digest: str,
    status: str,
    dry_run: bool,
    bound_parameters: Mapping[str, Any],
    precondition_checks: Sequence[PreconditionCheckResult],
    blocked_reason: str | None,
    step_outcomes: Sequence[StepReplayOutcome],
    evidence_refs: Sequence[EvidenceReference],
) -> str:
    return _sha256_canonical(
        {
            "workflow_digest": workflow_digest,
            "status": status,
            "dry_run": dry_run,
            "bound_parameters": bound_parameters,
            "precondition_checks": [c.to_dict() for c in precondition_checks],
            "blocked_reason": blocked_reason,
            "step_outcomes": [o.to_dict() for o in step_outcomes],
            "evidence_refs": [r.to_dict() for r in evidence_refs],
        }
    )


def _evaluate_preconditions(
    workflow: DemonstratedWorkflow,
    resolved_steps: Sequence[tuple[WorkflowStep, dict[str, Any]]],
    context: ReplayContext,
) -> tuple[PreconditionCheckResult, ...]:
    checks: list[PreconditionCheckResult] = []
    pre = workflow.preconditions

    effective_min_trials = pre.min_matched_trials
    for step, bound_step_params in resolved_steps:
        if not step.enabled:
            continue
        if step.action in (
            SemanticActionKind.WAIT_MATCHED_TRIALS.value,
            SemanticActionKind.COMPARE_RUNS.value,
        ):
            for key in ("min_matched_trials", "min_trials"):
                val = bound_step_params.get(key)
                if type(val) is int and val >= 1:
                    effective_min_trials = (
                        val if effective_min_trials is None else max(effective_min_trials, val)
                    )

    if effective_min_trials is not None:
        passed = context.matched_trials >= effective_min_trials
        reason = (
            f"matched_trials ({context.matched_trials}) >= min_matched_trials ({effective_min_trials})"
            if passed
            else f"matched_trials ({context.matched_trials}) < min_matched_trials ({effective_min_trials})"
        )
        checks.append(
            PreconditionCheckResult(
                name="min_matched_trials",
                passed=passed,
                expected=effective_min_trials,
                actual=context.matched_trials,
                reason=reason,
            )
        )

    if pre.require_completed_trials:
        passed = context.incomplete_trials == 0
        reason = (
            "all matched trials completed (incomplete_trials == 0)"
            if passed
            else f"refusing comparison while {context.incomplete_trials} trial(s) remain incomplete"
        )
        checks.append(
            PreconditionCheckResult(
                name="require_completed_trials",
                passed=passed,
                expected=0,
                actual=context.incomplete_trials,
                reason=reason,
            )
        )

    if pre.require_baseline_pinned:
        enabled_actions = [step.action for step, _ in resolved_steps if step.enabled]
        has_prior_pin = False
        if SemanticActionKind.COMPARE_RUNS.value in enabled_actions:
            compare_idx = enabled_actions.index(SemanticActionKind.COMPARE_RUNS.value)
            has_prior_pin = SemanticActionKind.PIN_BASELINE.value in enabled_actions[:compare_idx]
        else:
            has_prior_pin = SemanticActionKind.PIN_BASELINE.value in enabled_actions
        passed = context.baseline_pinned or has_prior_pin
        reason = (
            "baseline is pinned in context or by a preceding pin_baseline step"
            if passed
            else "baseline must be pinned before running comparison"
        )
        checks.append(
            PreconditionCheckResult(
                name="require_baseline_pinned",
                passed=passed,
                expected=True,
                actual=passed,
                reason=reason,
            )
        )

    if pre.required_evidence_refs:
        available = set(context.available_evidence_refs)
        missing = [ref for ref in pre.required_evidence_refs if ref not in available]
        passed = not missing
        reason = (
            "all required evidence references are available"
            if passed
            else f"missing required evidence reference(s): {', '.join(missing)}"
        )
        checks.append(
            PreconditionCheckResult(
                name="required_evidence_refs",
                passed=passed,
                expected=list(pre.required_evidence_refs),
                actual=sorted(available),
                reason=reason,
            )
        )

    if pre.required_surfaces:
        available_surfaces = set(context.available_surfaces)
        missing_surfaces = [s for s in pre.required_surfaces if s not in available_surfaces]
        passed = not missing_surfaces
        reason = (
            "all required Rex surfaces are available"
            if passed
            else f"missing required Rex surface(s): {', '.join(missing_surfaces)}"
        )
        checks.append(
            PreconditionCheckResult(
                name="required_surfaces",
                passed=passed,
                expected=list(pre.required_surfaces),
                actual=sorted(available_surfaces),
                reason=reason,
            )
        )

    return tuple(checks)


def _dedupe_evidence_refs(refs: Sequence[EvidenceReference]) -> tuple[EvidenceReference, ...]:
    seen: set[tuple[str, str, str, str | None]] = set()
    unique: list[EvidenceReference] = []
    for ref in refs:
        key = (ref.uri, ref.kind, ref.label, ref.revision)
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    return tuple(unique)


def replay_workflow(
    workflow: DemonstratedWorkflow,
    *,
    params: Mapping[str, Any] | None = None,
    context: ReplayContext | Mapping[str, Any] | None = None,
    dispatcher: ActionDispatcher | None = None,
    dry_run: bool = False,
) -> WorkflowReplayReceipt:
    """Safely replay a demonstrated workflow through an injectable semantic dispatcher.

    Enforces:
    - Approval binding (unless ``dry_run=True``): refuses unapproved or modified-after-approval workflows.
    - Explicit parameter binding and type validation (zero shell interpolation).
    - Explicit preconditions (returns ``status="blocked_precondition"`` without invoking unsafe steps).
    - Deterministic receipt digest and aggregated evidence references.
    """
    if not dry_run and not workflow.is_approved():
        if workflow.approval_digest is not None:
            raise WorkflowApprovalError(
                "Workflow was modified after approval; inspect diff and re-approve before replay.",
                code="stale_approval",
            )
        raise WorkflowApprovalError(
            "Workflow must be explicitly approved before non-dry-run replay.",
            code="unapproved_workflow",
        )

    if not dry_run and dispatcher is None:
        raise WorkflowTeachingPolicyError(
            "An explicit semantic action dispatcher is required for non-dry-run replay.",
            code="dispatcher_required",
        )

    _enforce_secret_policy(workflow.to_dict(), policy=SecretPolicy.REJECT)
    bound_parameters = workflow.resolve_parameters(params)
    replay_ctx = ReplayContext.coerce(context)
    binding_diff = diff_replay_bindings(workflow, bound_parameters)
    binding_markdown = render_workflow_diff_markdown(binding_diff)

    resolved_steps: list[tuple[WorkflowStep, dict[str, Any]]] = []
    for step in workflow.steps:
        bound_step_params = _substitute_params(step.params, bound_parameters)
        forbidden = _scan_raw_capture_keys(bound_step_params)
        if forbidden is not None:
            raise WorkflowTeachingPolicyError(
                f"Forbidden raw capture field {forbidden!r} in bound step {step.step_id!r}.",
                code="raw_keystrokes_forbidden",
            )
        _enforce_secret_policy(bound_step_params, policy=SecretPolicy.REJECT)
        resolved_steps.append((step, bound_step_params))

    precondition_checks = _evaluate_preconditions(workflow, resolved_steps, replay_ctx)
    failed_checks = [check for check in precondition_checks if not check.passed]
    workflow_digest = workflow.content_digest()

    if failed_checks:
        blocked_reason = "; ".join(check.reason for check in failed_checks)
        outcomes: list[StepReplayOutcome] = []
        collected_refs: list[EvidenceReference] = []
        for step, bound_step_params in resolved_steps:
            status = "blocked_precondition" if step.enabled else "skipped_disabled"
            outcomes.append(
                StepReplayOutcome(
                    step_id=step.step_id,
                    action=step.action,
                    status=status,
                    bound_params=bound_step_params,
                    evidence_refs=step.evidence_refs,
                    error=blocked_reason if step.enabled else None,
                )
            )
            collected_refs.extend(step.evidence_refs)
        unique_refs = _dedupe_evidence_refs(collected_refs)
        receipt_digest = _compute_replay_digest(
            workflow_digest=workflow_digest,
            status="blocked_precondition",
            dry_run=dry_run,
            bound_parameters=bound_parameters,
            precondition_checks=precondition_checks,
            blocked_reason=blocked_reason,
            step_outcomes=outcomes,
            evidence_refs=unique_refs,
        )
        return WorkflowReplayReceipt(
            workflow_id=workflow.workflow_id,
            workflow_version=workflow.version,
            workflow_digest=workflow_digest,
            status="blocked_precondition",
            dry_run=dry_run,
            approved_by=workflow.approved_by,
            approval_digest=workflow.approval_digest,
            bound_parameters=bound_parameters,
            precondition_checks=precondition_checks,
            blocked_reason=blocked_reason,
            step_outcomes=tuple(outcomes),
            evidence_refs=unique_refs,
            binding_diff_markdown=binding_markdown,
            replay_digest=receipt_digest,
        )

    outcomes = []
    collected_refs = []
    overall_status = "dry_run" if dry_run else "completed"

    for step, bound_step_params in resolved_steps:
        if not step.enabled:
            outcomes.append(
                StepReplayOutcome(
                    step_id=step.step_id,
                    action=step.action,
                    status="skipped_disabled",
                    bound_params=bound_step_params,
                    evidence_refs=step.evidence_refs,
                )
            )
            continue

        if dry_run:
            outcomes.append(
                StepReplayOutcome(
                    step_id=step.step_id,
                    action=step.action,
                    status="dry_run",
                    bound_params=bound_step_params,
                    evidence_refs=step.evidence_refs,
                )
            )
            collected_refs.extend(step.evidence_refs)
            continue

        assert dispatcher is not None
        try:
            raw_output = dispatcher(step.action, copy.deepcopy(bound_step_params), step.evidence_refs)
        except Exception as exc:  # noqa: BLE001 - injectable semantic dispatcher may raise arbitrary errors
            outcomes.append(
                StepReplayOutcome(
                    step_id=step.step_id,
                    action=step.action,
                    status="failed",
                    bound_params=bound_step_params,
                    evidence_refs=step.evidence_refs,
                    error=str(exc),
                )
            )
            collected_refs.extend(step.evidence_refs)
            overall_status = "failed"
            break

        output_dict = dict(raw_output) if raw_output is not None else {}
        _validate_json_value(output_dict, path=f"step.{step.step_id}.output")
        sanitized_output, _ = strip_ambient_secrets(output_dict)

        step_refs = list(step.evidence_refs)
        returned_refs = sanitized_output.get("evidence_refs")
        if isinstance(returned_refs, Sequence) and not isinstance(returned_refs, (str, bytes)):
            for ref in returned_refs:
                step_refs.append(coerce_evidence_ref(ref, secret_policy=SecretPolicy.STRIP))

        deduped_step_refs = _dedupe_evidence_refs(step_refs)
        collected_refs.extend(deduped_step_refs)
        outcomes.append(
            StepReplayOutcome(
                step_id=step.step_id,
                action=step.action,
                status="executed",
                bound_params=bound_step_params,
                evidence_refs=deduped_step_refs,
                output=sanitized_output,
            )
        )

    unique_refs = _dedupe_evidence_refs(collected_refs)
    receipt_digest = _compute_replay_digest(
        workflow_digest=workflow_digest,
        status=overall_status,
        dry_run=dry_run,
        bound_parameters=bound_parameters,
        precondition_checks=precondition_checks,
        blocked_reason=None,
        step_outcomes=outcomes,
        evidence_refs=unique_refs,
    )
    return WorkflowReplayReceipt(
        workflow_id=workflow.workflow_id,
        workflow_version=workflow.version,
        workflow_digest=workflow_digest,
        status=overall_status,
        dry_run=dry_run,
        approved_by=workflow.approved_by,
        approval_digest=workflow.approval_digest,
        bound_parameters=bound_parameters,
        precondition_checks=precondition_checks,
        blocked_reason=None,
        step_outcomes=tuple(outcomes),
        evidence_refs=unique_refs,
        binding_diff_markdown=binding_markdown,
        replay_digest=receipt_digest,
    )


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _refuse_symlink_target(target: Path) -> None:
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise WorkflowTeachingPolicyError(
            f"Refusing to access non-regular or symlink workflow path: {target}",
            code="symlink_refused",
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WorkflowTeachingPolicyError(
                f"Refusing symlink workflow path: {target}",
                code="symlink_refused",
            ) from exc
        raise
    else:
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WorkflowTeachingPolicyError(
                    f"Refusing non-regular workflow path: {target}",
                    code="symlink_refused",
                )
        finally:
            os.close(fd)


def save_workflow(workflow: DemonstratedWorkflow, path: Path | str) -> Path:
    """Persist a demonstrated workflow as 0o600 JSON with O_NOFOLLOW symlink refusal."""
    target = Path(path)
    payload = workflow.to_dict()
    forbidden = _scan_raw_capture_keys(payload)
    if forbidden is not None:
        raise WorkflowTeachingPolicyError(
            f"Refusing to persist workflow containing raw capture field {forbidden!r}.",
            code="raw_keystrokes_forbidden",
        )
    _enforce_secret_policy(payload, policy=SecretPolicy.REJECT)

    _refuse_symlink_target(target)
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"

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
            stream.write(serialized.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        _refuse_symlink_target(target)
        os.replace(tmp_path, target)
        _fsync_dir(parent)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
    return target


def load_workflow(path: Path | str) -> DemonstratedWorkflow:
    """Load and validate a persisted workflow JSON file with O_NOFOLLOW symlink refusal."""
    target = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WorkflowTeachingPolicyError(
                f"Refusing to load symlink workflow path: {target}",
                code="symlink_refused",
            ) from exc
        raise
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise WorkflowTeachingPolicyError(
                f"Refusing to load non-regular workflow path: {target}",
                code="symlink_refused",
            )
        raw_bytes = stream.read()
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkflowValidationError(
            f"Malformed workflow JSON in {target}: {exc}",
            code="invalid_json",
        ) from exc
    return DemonstratedWorkflow.from_dict(data)
