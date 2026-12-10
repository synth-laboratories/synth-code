"""Custodied ``ViewIntent`` policy and tier router for hosted Glyph panes (SYN-6551).

Matches ``synth_glyph.studio._ir_types`` (``glyph`` ``origin/dev@a52f6742``,
``synth.glyph-view-intent.v1``, ``SPEC-studio.md`` §9) 1:1 while remaining
import-safe when the bundled wheel is still ``synth-glyph==0.0.2``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, NoReturn

from synth_glyph.privacy import PrivacyError, require_shareable

__all__ = [
    "DEFAULT_TRANCHE_CAP_USD_MICROS", "HANDOFF_PACKET_BYTES_MAX", "HANDOFF_PACKET_SCHEMA",
    "HOSTED_INTENT_HOTKEYS", "INTENT_ACTION_ROUTES", "INTENT_ACTION_TIERS",
    "INTENT_APPROVAL_TIERS", "VIEW_INTENT_APPROVAL_SCHEMA", "VIEW_INTENT_RECEIVED_KIND",
    "VIEW_INTENT_RESOLVED_KIND", "VIEW_INTENT_SCHEMA",
    "ApprovalGrant", "ControlForkSpec", "CustodyContext", "CustodyPolicy",
    "CustodyReceipt", "CustodyStatus", "IntentAction", "IntentApprovalTier",
    "IntentExecutors", "IntentRefusalCode", "IntentTarget", "IntentTier",
    "PolicyRoute", "ViewIntent", "ViewIntentEnvelope", "ViewIntentRefused",
    "ViewIntentRouter", "ViewIntentTarget", "build_handoff_packet",
    "canonical_json_bytes", "compute_approval_digest", "compute_intent_idempotency_key",
    "load_view_intent_json", "validate_relative_path", "validate_sha256_hex",
    "verify_intent_idempotency",
]

# Explicit immutable resource bounds mirroring ``synth_glyph.limits`` (SPEC §12).
_b = MappingProxyType({
    "handoff_max": 4_096, "payload_max": 16_384, "tranche_micros": 50_000_000,
    "slug_max": 128, "path_max": 512, "text_max": 4_096, "idem_max": 4_096,
    "drive_len": 2, "ascii_min": 32, "ascii_del": 127,
    "bidi_lre": 0x202A, "bidi_rlo": 0x202E, "bidi_lri": 0x2066, "bidi_pdi": 0x2069,
})

VIEW_INTENT_SCHEMA = "synth.glyph-view-intent.v1"
VIEW_INTENT_RECEIVED_KIND = "glyph.view_intent.received"
VIEW_INTENT_RESOLVED_KIND = "glyph.view_intent.resolved"
VIEW_INTENT_APPROVAL_SCHEMA = "synth.glyph-view-intent-approval.v1"
HANDOFF_PACKET_SCHEMA = "synth.glyph-handoff-packet.v1"
HANDOFF_PACKET_BYTES_MAX: int = _b["handoff_max"]
DEFAULT_TRANCHE_CAP_USD_MICROS: int = _b["tranche_micros"]

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA_PREFIX_RE = re.compile(r"^[0-9a-f]{8,64}$")
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_RESTORE_NONE = "none"

_TARGET_KEYS = frozenset({
    "run_id", "attempt_id", "state_id", "step_index",
    "checkpoint_sha256", "frame_relative_path", "manifest_sha256",
})
_INTENT_KEYS = frozenset({
    "schema", "action", "intent_id", "idempotency_key", "emitted_at_ns",
    "target", "payload", "source_revision", "workspace_id", "tier",
})
_INTENT_OPT_KEYS = frozenset({"target", "payload", "source_revision", "workspace_id", "tier"})
_CONTROL_FORK_KEYS = frozenset({
    "baseline_policy_sha256", "control_policy_sha256", "variant_policy_sha256",
    "same_seed", "paired",
})

class IntentApprovalTier(StrEnum):
    """Exact 1:1 mirror of ``synth_glyph.studio._ir_types.IntentApprovalTier``."""

    READ = "read"
    MUTATE = "mutate"
    PAID_SPEND = "paid_spend"

IntentTier = IntentApprovalTier

class PolicyRoute(StrEnum):
    """Host custody routes governing side-effect admission."""

    READ_ONLY = "read_only"
    ANNOTATE = "annotate"
    PROMOTE = "promote"
    BRANCH = "branch"
    FORK_FROM_STATE = "fork_from_state"

class IntentAction(StrEnum):
    """Exact 1:1 mirror of ``synth_glyph.studio._ir_types.IntentAction``."""

    ASK_AGENT = "ask_agent"
    PIN_ANNOTATION = "pin_annotation"
    EXPORT_BRIEF = "export_brief"
    EXPORT_SVG = "export_svg"
    INSPECT_MILESTONE = "inspect_milestone"
    LOG_NOTE = "log_note"
    RECORD_PRESSURE = "record_pressure"
    RETRY_REQUEST = "retry_request"
    PAUSE_WAVE = "pause_wave"
    RESUME_WAVE = "resume_wave"
    FORK_FROM_STATE = "fork_from_state"
    FORK_TRIAL = "fork_trial"

class CustodyStatus(StrEnum):
    """Explicit custody outcome: admission is distinct from executed dispatch."""

    ADMITTED = "admitted"
    DISPATCHED = "dispatched"

class IntentRefusalCode(StrEnum):
    """Stable fail-closed refusal codes for ``ViewIntent`` admission and routing."""

    INVALID_SCHEMA = "unsupported_view_intent_schema"
    INVALID_JSON = "invalid_json"
    DUPLICATE_JSON_KEY = "duplicate_json_key"
    UNKNOWN_FIELDS = "unknown_fields"
    MISSING_FIELDS = "missing_fields"
    INVALID_FIELD = "invalid_field"
    UNKNOWN_ACTION = "invalid_intent_action"
    UNKNOWN_TIER = "unknown_tier"
    TIER_MISMATCH = "tier_mismatch"
    ROUTE_DISALLOWED = "policy_route_disallowed"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    HANDOFF_TOO_LARGE = "handoff_packet_exceeds_budget"
    PRIVACY_REJECTED = "privacy_rejected"
    FOREIGN_WORKSPACE = "foreign_workspace"
    STALE_REVISION = "stale_revision"
    IDEMPOTENCY_MISMATCH = "intent_idempotency_key_mismatch"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    IDEMPOTENCY_CAPACITY = "idempotency_table_full"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_DIGEST_MISMATCH = "approval_digest_mismatch"
    APPROVAL_TIER_MISMATCH = "approval_tier_mismatch"
    APPROVAL_EXPIRED = "approval_expired"
    APPROVAL_BUDGET_EXCEEDED = "approval_budget_exceeded"
    RESTORE_SEMANTICS_NONE = "restore_semantics_none"
    CHECKPOINT_REQUIRED = "checkpoint_sha256_required"
    CONTROL_FORK_REQUIRED = "paired_control_fork_required"
    CONTROL_FORK_POLICY_MISMATCH = "control_fork_policy_mismatch"
    MISSING_COST_ESTIMATE = "missing_cost_estimate"
    MISSING_BUDGET_CAP = "missing_budget_cap"
    SPEND_CAP_EXCEEDED = "spend_cap_exceeded"
    SEALED_RUN_DIR_WRITE = "sealed_run_dir_write_forbidden"
    PATH_UNSAFE = "unsafe_output_path"
    PRESSURE_SESSION_REQUIRED = "pressure_session_required"
    PRESSURE_RECEIPT_REQUIRED = "pressure_receipt_pointer_required"
    EXECUTOR_UNAVAILABLE = "executor_unavailable"
    EXECUTOR_RECEIPT_INVALID = "executor_receipt_invalid"

_ACTION_META: Mapping[IntentAction, tuple[IntentApprovalTier, PolicyRoute, tuple[str, ...]]] = {
    IntentAction.ASK_AGENT: (IntentApprovalTier.READ, PolicyRoute.READ_ONLY, ("context_attachment_id",)),
    IntentAction.EXPORT_SVG: (IntentApprovalTier.READ, PolicyRoute.READ_ONLY, ("output_sha256",)),
    IntentAction.INSPECT_MILESTONE: (IntentApprovalTier.READ, PolicyRoute.READ_ONLY, ("milestone_ref",)),
    IntentAction.LOG_NOTE: (IntentApprovalTier.READ, PolicyRoute.ANNOTATE, ("note_id",)),
    IntentAction.PIN_ANNOTATION: (IntentApprovalTier.READ, PolicyRoute.ANNOTATE, ("annotation_id",)),
    IntentAction.EXPORT_BRIEF: (IntentApprovalTier.READ, PolicyRoute.PROMOTE, ("brief_sha256",)),
    IntentAction.PAUSE_WAVE: (IntentApprovalTier.MUTATE, PolicyRoute.BRANCH, ("effect_id",)),
    IntentAction.RECORD_PRESSURE: (IntentApprovalTier.MUTATE, PolicyRoute.BRANCH, ("pressure_record_id",)),
    IntentAction.RESUME_WAVE: (IntentApprovalTier.MUTATE, PolicyRoute.BRANCH, ("effect_id",)),
    IntentAction.RETRY_REQUEST: (IntentApprovalTier.MUTATE, PolicyRoute.BRANCH, ("effect_id",)),
    IntentAction.FORK_FROM_STATE: (IntentApprovalTier.PAID_SPEND, PolicyRoute.FORK_FROM_STATE, ("control_request_id", "variant_request_id")),
    IntentAction.FORK_TRIAL: (IntentApprovalTier.PAID_SPEND, PolicyRoute.FORK_FROM_STATE, ("control_request_id", "variant_request_id")),
}
INTENT_APPROVAL_TIERS: Mapping[IntentAction, IntentApprovalTier] = {a: m[0] for a, m in _ACTION_META.items()}
INTENT_ACTION_TIERS: Mapping[str, IntentApprovalTier] = {a.value: m[0] for a, m in _ACTION_META.items()}
INTENT_ACTION_ROUTES: Mapping[str, PolicyRoute] = {a.value: m[1] for a, m in _ACTION_META.items()}
_REQUIRED_RECEIPT_KEYS: Mapping[IntentAction, tuple[str, ...]] = {a: m[2] for a, m in _ACTION_META.items()}
HOSTED_INTENT_HOTKEYS: Mapping[str, str] = {
    "a": IntentAction.ASK_AGENT.value, "p": IntentAction.RECORD_PRESSURE.value,
    "b": IntentAction.EXPORT_BRIEF.value, "f": IntentAction.FORK_FROM_STATE.value,
}

class ViewIntentRefused(ValueError):
    """Typed fail-closed refusal raised on invalid or unauthorized ``ViewIntent``."""

    def __init__(self, code: IntentRefusalCode, detail: str = "", *, intent_id: str | None = None) -> None:
        self.code, self.detail, self.intent_id = code, detail, intent_id
        super().__init__(f"{code.value}:{detail}" if detail else code.value)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error": self.code.value, "code": self.code.value}
        if self.detail:
            out["detail"] = self.detail
        if self.intent_id is not None:
            out["intent_id"] = self.intent_id
        return out

def _fail(code: IntentRefusalCode, detail: str = "", intent_id: str | None = None) -> NoReturn:
    raise ViewIntentRefused(code, detail, intent_id=intent_id)

def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping deterministically with sorted keys and strict finite numbers."""
    try:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise ViewIntentRefused(IntentRefusalCode.INVALID_FIELD, f"non_json:{exc}") from exc

def _has_unsafe_chars(text: str) -> bool:
    return any(ch in ("\x00", "\x1b", "\x9b") or _b["bidi_lre"] <= ord(ch) <= _b["bidi_rlo"] or _b["bidi_lri"] <= ord(ch) <= _b["bidi_pdi"] for ch in text)

def _req_str(value: Any, name: str, *, allow_empty: bool = False, max_len: int | None = None) -> str:
    cap = _b["text_max"] if max_len is None else max_len
    if not isinstance(value, str) or (not allow_empty and not value.strip()) or len(value) > cap or _has_unsafe_chars(value):
        _fail(IntentRefusalCode.INVALID_FIELD, name)
    return value

def _req_slug(value: Any, name: str) -> str:
    text = _req_str(value, name, max_len=_b["slug_max"])
    if not _SLUG_RE.fullmatch(text):
        _fail(IntentRefusalCode.INVALID_FIELD, f"{name}:invalid_slug")
    return text

def _req_nonneg_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        _fail(IntentRefusalCode.INVALID_FIELD, name)
    return value

def validate_sha256_hex(value: Any, name: str = "sha256") -> str:
    """Validate a strict lowercase 64-character hex SHA-256 digest."""
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        _fail(IntentRefusalCode.INVALID_FIELD, f"{name}:invalid_sha256")
    return value

def validate_relative_path(relative_path: Any, name: str = "relative_path") -> str:
    """Reject absolute, traversal, home-prefixed, Windows, control, or NUL relative paths."""
    if not isinstance(relative_path, str) or not relative_path or len(relative_path) > _b["path_max"]:
        _fail(IntentRefusalCode.PATH_UNSAFE, f"{name}:empty_or_too_long")
    if relative_path.startswith(("/", "\\", "~")) or "\\" in relative_path or _has_unsafe_chars(relative_path) or any(ord(c) < _b["ascii_min"] or ord(c) == _b["ascii_del"] for c in relative_path):
        _fail(IntentRefusalCode.PATH_UNSAFE, f"{name}:unsafe_characters")
    if len(relative_path) >= _b["drive_len"] and relative_path[0].isalpha() and relative_path[1] == ":":
        _fail(IntentRefusalCode.PATH_UNSAFE, f"{name}:drive_prefix")
    parts = relative_path.split("/")
    if any(seg in ("", ".", "..") for seg in parts) or parts[0].lower() in ("users", "home", "root"):
        _fail(IntentRefusalCode.PATH_UNSAFE, f"{name}:invalid_segment")
    return relative_path

def _check_exact_keys(
    raw: Any, expected: frozenset[str], name: str, *, optional: frozenset[str] = frozenset()
) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        _fail(IntentRefusalCode.INVALID_FIELD, f"{name}:expected_object")
    keys = set(raw.keys())
    if unk := keys - expected:
        _fail(IntentRefusalCode.UNKNOWN_FIELDS, f"{name}:{','.join(sorted(unk))}")
    if miss := (expected - optional) - keys:
        _fail(IntentRefusalCode.MISSING_FIELDS, f"{name}:{','.join(sorted(miss))}")
    return raw

def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            _fail(IntentRefusalCode.DUPLICATE_JSON_KEY, key)
        out[key] = val
    return out

def _parse_action(action: Any) -> IntentAction:
    if isinstance(action, IntentAction):
        return action
    if not isinstance(action, str):
        _fail(IntentRefusalCode.UNKNOWN_ACTION, repr(action))
    try:
        return IntentAction(action)
    except ValueError as exc:
        raise ViewIntentRefused(IntentRefusalCode.UNKNOWN_ACTION, action) from exc

@dataclass(frozen=True, slots=True)
class IntentTarget:
    """Causal immutable receipt pointers mirroring ``synth_glyph.studio.ir.IntentTarget``."""

    run_id: str = ""
    attempt_id: str = ""
    state_id: str = ""
    step_index: int | None = None
    checkpoint_sha256: str = ""
    frame_relative_path: str = ""
    manifest_sha256: str = ""

    def __post_init__(self) -> None:
        for nm in ("run_id", "attempt_id", "state_id"):
            val = _req_str(getattr(self, nm), f"intent.target.{nm}", allow_empty=True, max_len=_b["slug_max"])
            if val and not _SLUG_RE.fullmatch(val):
                _fail(IntentRefusalCode.INVALID_FIELD, f"intent.target.{nm}")
        if self.step_index is not None:
            _req_nonneg_int(self.step_index, "intent.target.step_index")
        for nm in ("checkpoint_sha256", "manifest_sha256"):
            val = _req_str(getattr(self, nm), f"intent.target.{nm}", allow_empty=True, max_len=_b["slug_max"])
            if val and not _SHA_PREFIX_RE.fullmatch(val):
                _fail(IntentRefusalCode.INVALID_FIELD, f"intent.target.{nm}:invalid_sha256")
        if not isinstance(self.frame_relative_path, str):
            _fail(IntentRefusalCode.INVALID_FIELD, "intent.target.frame_relative_path")
        if self.frame_relative_path:
            validate_relative_path(self.frame_relative_path, "intent.target.frame_relative_path")

    def to_dict(self) -> dict[str, Any]:
        return dict(sorted(asdict(self).items()))

    def digest(self) -> str:
        """Byte-identical SHA-256 to ``synth_glyph.studio.ir.IntentTarget.digest``."""
        return hashlib.sha256(canonical_json_bytes(self.to_dict())).hexdigest()

    @classmethod
    def from_dict(cls, raw: Any) -> IntentTarget:
        data = _check_exact_keys(raw, _TARGET_KEYS, "target", optional=_TARGET_KEYS)
        return cls(
            run_id=data.get("run_id", ""), attempt_id=data.get("attempt_id", ""),
            state_id=data.get("state_id", ""), step_index=data.get("step_index"),
            checkpoint_sha256=data.get("checkpoint_sha256", ""),
            frame_relative_path=data.get("frame_relative_path", ""),
            manifest_sha256=data.get("manifest_sha256", ""),
        )

ViewIntentTarget = IntentTarget

def compute_intent_idempotency_key(session_id: str, action: IntentAction | str, target: IntentTarget) -> str:
    """Deterministic ``sha256(session_id:action:target_digest)`` matching ``glyph@a52f6742``."""
    _req_str(session_id, "intent.session_id", max_len=_b["slug_max"])
    parsed = _parse_action(action)
    return hashlib.sha256(f"{session_id}:{parsed.value}:{target.digest()}".encode()).hexdigest()

@dataclass(frozen=True, slots=True)
class ControlForkSpec:
    """Paired same-policy control fork declaration required for ``paid_spend`` forks."""

    baseline_policy_sha256: str
    control_policy_sha256: str
    variant_policy_sha256: str
    same_seed: int
    paired: bool = True

    def __post_init__(self) -> None:
        validate_sha256_hex(self.baseline_policy_sha256, "control_fork.baseline_policy_sha256")
        validate_sha256_hex(self.control_policy_sha256, "control_fork.control_policy_sha256")
        validate_sha256_hex(self.variant_policy_sha256, "control_fork.variant_policy_sha256")
        if type(self.same_seed) is not int:
            _fail(IntentRefusalCode.INVALID_FIELD, "control_fork.same_seed")
        if self.paired is not True:
            _fail(IntentRefusalCode.CONTROL_FORK_REQUIRED, "paired_flag_must_be_true")
        if not hmac.compare_digest(self.control_policy_sha256, self.baseline_policy_sha256):
            _fail(IntentRefusalCode.CONTROL_FORK_POLICY_MISMATCH, "control_policy_must_match_baseline")

    @classmethod
    def from_dict(cls, raw: Any) -> ControlForkSpec:
        d = _check_exact_keys(raw, _CONTROL_FORK_KEYS, "control_fork")
        return cls(d["baseline_policy_sha256"], d["control_policy_sha256"], d["variant_policy_sha256"], d["same_seed"], d["paired"])

@dataclass(frozen=True, slots=True)
class ViewIntent:
    """Strict read-only wire intent mirroring ``synth_glyph.studio.ir.ViewIntent``."""

    action: IntentAction
    intent_id: str
    idempotency_key: str
    emitted_at_ns: int
    target: IntentTarget = field(default_factory=IntentTarget)
    payload: Mapping[str, Any] = field(default_factory=dict)
    source_revision: int = 0
    schema: str = VIEW_INTENT_SCHEMA
    workspace_id: str | None = None

    def __post_init__(self) -> None:
        if self.schema != VIEW_INTENT_SCHEMA:
            _fail(IntentRefusalCode.INVALID_SCHEMA, repr(self.schema))
        if not isinstance(self.action, IntentAction):
            _fail(IntentRefusalCode.UNKNOWN_ACTION, repr(self.action))
        _req_slug(self.intent_id, "intent.intent_id")
        validate_sha256_hex(self.idempotency_key, "intent.idempotency_key")
        _req_nonneg_int(self.emitted_at_ns, "intent.emitted_at_ns")
        if not isinstance(self.target, IntentTarget):
            _fail(IntentRefusalCode.INVALID_FIELD, "intent.target")
        if not isinstance(self.payload, Mapping):
            _fail(IntentRefusalCode.INVALID_FIELD, "intent.payload")
        _req_nonneg_int(self.source_revision, "intent.source_revision")
        if self.workspace_id is not None:
            _req_slug(self.workspace_id, "intent.workspace_id")
        payload_raw = canonical_json_bytes(self.payload)
        if len(payload_raw) > _b["payload_max"]:
            _fail(IntentRefusalCode.PAYLOAD_TOO_LARGE, f"{len(payload_raw)}>{_b['payload_max']}", self.intent_id)

    @property
    def approval_tier(self) -> IntentApprovalTier:
        return INTENT_APPROVAL_TIERS[self.action]

    @property
    def tier(self) -> IntentApprovalTier:
        return self.approval_tier

    @property
    def is_read_only(self) -> bool:
        return self.approval_tier is IntentApprovalTier.READ

    @property
    def route(self) -> PolicyRoute:
        return INTENT_ACTION_ROUTES[self.action.value]

    def to_dict(self, *, include_host_fields: bool = True) -> dict[str, Any]:
        out = {
            "schema": self.schema, "action": self.action.value, "intent_id": self.intent_id,
            "idempotency_key": self.idempotency_key, "emitted_at_ns": self.emitted_at_ns,
            "target": self.target.to_dict(), "payload": dict(self.payload), "source_revision": self.source_revision,
        }
        if include_host_fields and self.workspace_id is not None:
            out["workspace_id"] = self.workspace_id
        return out

    def digest(self) -> str:
        return hashlib.sha256(canonical_json_bytes(self.to_dict(include_host_fields=False))).hexdigest()

    @classmethod
    def create(
        cls, *, session_id: str, action: IntentAction | str, target: IntentTarget | None = None,
        payload: Mapping[str, Any] | None = None, source_revision: int = 0,
        intent_id: str | None = None, emitted_at_ns: int | None = None, workspace_id: str | None = None,
    ) -> ViewIntent:
        parsed, tgt = _parse_action(action), IntentTarget() if target is None else target
        return cls(
            parsed, str(uuid.uuid4()) if intent_id is None else intent_id,
            compute_intent_idempotency_key(session_id, parsed, tgt),
            time.time_ns() if emitted_at_ns is None else emitted_at_ns,
            tgt, dict(payload) if payload is not None else {}, source_revision, VIEW_INTENT_SCHEMA, workspace_id,
        )

    @classmethod
    def from_dict(cls, raw: Any) -> ViewIntent:
        data = _check_exact_keys(raw, _INTENT_KEYS, "view_intent", optional=_INTENT_OPT_KEYS)
        action = _parse_action(data["action"])
        if (raw_tier := data.get("tier")) is not None:
            try:
                declared = IntentApprovalTier(raw_tier) if isinstance(raw_tier, str) else _fail(IntentRefusalCode.UNKNOWN_TIER, repr(raw_tier))
            except ValueError as exc:
                raise ViewIntentRefused(IntentRefusalCode.UNKNOWN_TIER, raw_tier) from exc
            if declared is not INTENT_APPROVAL_TIERS[action]:
                _fail(IntentRefusalCode.TIER_MISMATCH, f"action={action.value}:declared={declared.value}")
        raw_tgt = data.get("target")
        return cls(
            action, data["intent_id"], data["idempotency_key"], data["emitted_at_ns"],
            IntentTarget() if raw_tgt is None else IntentTarget.from_dict(raw_tgt),
            data.get("payload", {}), data.get("source_revision", 0), data["schema"], data.get("workspace_id"),
        )

    @classmethod
    def from_studio_intent(
        cls, studio_intent: Any, *, workspace_id: str, session_id: str | None = None,
        target: IntentTarget | None = None, intent_id: str | None = None, emitted_at_ns: int | None = None,
    ) -> ViewIntent:
        """Adapt a ``synth_glyph.studio.ir.ViewIntent`` (0.0.3 or 0.0.2) or ``last_intent`` dict."""
        if hasattr(studio_intent, "action") and hasattr(studio_intent, "idempotency_key"):
            tgt = IntentTarget.from_dict(studio_intent.target.to_dict()) if target is None else target
            act = getattr(studio_intent.action, "value", studio_intent.action)
            return cls.from_dict({
                "schema": studio_intent.schema, "action": act, "intent_id": studio_intent.intent_id,
                "idempotency_key": studio_intent.idempotency_key, "emitted_at_ns": studio_intent.emitted_at_ns,
                "target": tgt.to_dict(), "payload": dict(studio_intent.payload),
                "source_revision": studio_intent.source_revision, "workspace_id": workspace_id,
            })
        if session_id is None:
            _fail(IntentRefusalCode.MISSING_FIELDS, "session_id")
        is_map = isinstance(studio_intent, Mapping)
        raw_act = (studio_intent.get("action") or studio_intent.get("kind")) if is_map else getattr(studio_intent, "kind", None)
        payload = studio_intent.get("payload", {}) if is_map else getattr(studio_intent, "payload", {})
        srev = studio_intent.get("source_revision", 0) if is_map else getattr(studio_intent, "source_revision", 0)
        dtier = studio_intent.get("tier") if is_map else None
        tgt = IntentTarget() if target is None else target
        body: dict[str, Any] = {
            "schema": VIEW_INTENT_SCHEMA, "action": raw_act,
            "intent_id": str(uuid.uuid4()) if intent_id is None else intent_id,
            "idempotency_key": compute_intent_idempotency_key(session_id, _parse_action(raw_act), tgt),
            "emitted_at_ns": time.time_ns() if emitted_at_ns is None else emitted_at_ns,
            "target": tgt.to_dict(), "payload": dict(payload) if isinstance(payload, Mapping) else payload,
            "source_revision": srev, "workspace_id": workspace_id,
        }
        if dtier is not None:
            body["tier"] = dtier
        return cls.from_dict(body)

ViewIntentEnvelope = ViewIntent

def verify_intent_idempotency(intent: ViewIntent, session_id: str) -> None:
    """Verify ``intent.idempotency_key`` matches ``sha256(session_id:action:target)``."""
    expected = compute_intent_idempotency_key(session_id, intent.action, intent.target)
    if not hmac.compare_digest(intent.idempotency_key, expected):
        _fail(IntentRefusalCode.IDEMPOTENCY_MISMATCH, intent.intent_id, intent.intent_id)

def load_view_intent_json(raw: bytes | str) -> ViewIntent:
    """Strictly parse a UTF-8 JSON ``ViewIntent`` rejecting duplicate or unknown keys."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    except UnicodeDecodeError as exc:
        raise ViewIntentRefused(IntentRefusalCode.INVALID_JSON, "invalid_utf8") from exc
    if not isinstance(text, str):
        _fail(IntentRefusalCode.INVALID_JSON, "expected_text_or_bytes")
    try:
        parsed = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ViewIntentRefused(IntentRefusalCode.INVALID_JSON, str(exc)) from exc
    return ViewIntent.from_dict(parsed)

def compute_approval_digest(intent: ViewIntent, *, workspace_id: str, session_id: str) -> str:
    """Compute owner approval SHA-256 binding intent, workspace, and session."""
    _req_slug(workspace_id, "workspace_id")
    _req_slug(session_id, "session_id")
    return hashlib.sha256(canonical_json_bytes({
        "schema": VIEW_INTENT_APPROVAL_SCHEMA, "workspace_id": workspace_id,
        "session_id": session_id, "intent_id": intent.intent_id,
        "idempotency_key": intent.idempotency_key, "action": intent.action.value,
        "tier": intent.approval_tier.value, "intent_digest": intent.digest(),
    })).hexdigest()

@dataclass(frozen=True, slots=True)
class ApprovalGrant:
    """Explicit owner approval binding one ``mutate`` or ``paid_spend`` intent."""

    approval_digest: str
    approver_identity: str
    approved_tier: IntentApprovalTier
    expires_at_ns: int
    approved_max_cost_usd_micros: int | None = None

    def __post_init__(self) -> None:
        validate_sha256_hex(self.approval_digest, "approval.approval_digest")
        _req_str(self.approver_identity, "approval.approver_identity", max_len=_b["slug_max"])
        if not isinstance(self.approved_tier, IntentApprovalTier):
            _fail(IntentRefusalCode.UNKNOWN_TIER, repr(self.approved_tier))
        _req_nonneg_int(self.expires_at_ns, "approval.expires_at_ns")
        if self.approved_max_cost_usd_micros is not None:
            _req_nonneg_int(self.approved_max_cost_usd_micros, "approval.approved_max_cost_usd_micros")

@dataclass(frozen=True, slots=True)
class CustodyPolicy:
    """Host authorization policy controlling allowed routes and spend ceilings."""

    allowed_routes: frozenset[PolicyRoute] = frozenset(PolicyRoute)
    max_tranche_usd_micros: int = DEFAULT_TRANCHE_CAP_USD_MICROS
    require_exact_revision: bool = True
    verify_idempotency_key: bool = True

    def __post_init__(self) -> None:
        for route in self.allowed_routes:
            if not isinstance(route, PolicyRoute):
                _fail(IntentRefusalCode.ROUTE_DISALLOWED, repr(route))
        _req_nonneg_int(self.max_tranche_usd_micros, "policy.max_tranche_usd_micros")

@dataclass(frozen=True, slots=True)
class CustodyContext:
    """Authoritative runtime context evaluated on every ``ViewIntent`` admission."""

    workspace_id: str
    session_id: str
    current_revision: int
    sealed_run_dirs: tuple[Path, ...] = ()
    remaining_budget_usd_micros: int | None = None
    pressure_session_id: str | None = None
    restore_semantics: str | None = None

    def __post_init__(self) -> None:
        _req_slug(self.workspace_id, "context.workspace_id")
        _req_slug(self.session_id, "context.session_id")
        _req_nonneg_int(self.current_revision, "context.current_revision")
        if self.remaining_budget_usd_micros is not None:
            _req_nonneg_int(self.remaining_budget_usd_micros, "context.remaining_budget_usd_micros")
        if self.pressure_session_id is not None:
            _req_slug(self.pressure_session_id, "context.pressure_session_id")
        if self.restore_semantics is not None:
            _req_slug(self.restore_semantics, "context.restore_semantics")

@dataclass(frozen=True, slots=True)
class CustodyReceipt:
    """Durable custody receipt emitted by admission or executor dispatch."""

    status: CustodyStatus
    intent_id: str
    idempotency_key: str
    intent_digest: str
    action: IntentAction
    tier: IntentApprovalTier
    route: PolicyRoute
    workspace_id: str
    source_revision: int
    recorded_at_ns: int
    receipt_fields: Mapping[str, Any] = field(default_factory=dict)
    approval_digest: str | None = None
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["receipt"] = dict(d.pop("receipt_fields"))
        return {"ok": True, **d, "status": self.status.value, "action": self.action.value, "tier": self.tier.value, "route": self.route.value}

ExecutorFn = Callable[[ViewIntent, CustodyContext], Mapping[str, Any]]

@dataclass(frozen=True, slots=True)
class IntentExecutors:
    handlers: Mapping[IntentAction, ExecutorFn] = field(default_factory=dict)

def build_handoff_packet(intent: ViewIntent, *, max_bytes: int = HANDOFF_PACKET_BYTES_MAX) -> bytes:
    """Build and privacy-gate a ``<= 4 KiB`` Handoff Packet for ``ask_agent``."""
    if type(max_bytes) is not int or max_bytes < 1 or max_bytes > HANDOFF_PACKET_BYTES_MAX:
        _fail(IntentRefusalCode.INVALID_FIELD, "max_bytes")
    raw = canonical_json_bytes({
        "schema": HANDOFF_PACKET_SCHEMA, "intent_id": intent.intent_id,
        "action": intent.action.value, "source_revision": intent.source_revision,
        "target": {k: v for k, v in intent.target.to_dict().items() if v not in ("", None)},
        "payload": dict(intent.payload),
    })
    if len(raw) > max_bytes:
        _fail(IntentRefusalCode.HANDOFF_TOO_LARGE, f"{len(raw)}>{max_bytes}", intent.intent_id)
    try:
        return require_shareable(raw, format="json")
    except PrivacyError as exc:
        raise ViewIntentRefused(IntentRefusalCode.PRIVACY_REJECTED, str(exc.reason), intent_id=intent.intent_id) from exc

def _assert_outside_sealed_dirs(raw_dest: Any, sealed_run_dirs: Sequence[Path], *, intent_id: str) -> None:
    if not isinstance(raw_dest, str) or not raw_dest.strip() or _has_unsafe_chars(raw_dest):
        _fail(IntentRefusalCode.PATH_UNSAFE, "output_path", intent_id)
    dest = Path(raw_dest)
    if ".." in dest.parts:
        _fail(IntentRefusalCode.PATH_UNSAFE, "output_path:traversal", intent_id)
    try:
        st_l = os.lstat(dest)
    except FileNotFoundError:
        st_l = None
    except OSError as exc:
        raise ViewIntentRefused(IntentRefusalCode.PATH_UNSAFE, f"output_path:{exc.errno}", intent_id=intent_id) from exc
    if st_l is not None and stat.S_ISLNK(st_l.st_mode):
        _fail(IntentRefusalCode.PATH_UNSAFE, "output_path:symlink", intent_id)
    resolved_dest = Path(os.path.realpath(dest.parent)) / dest.name
    for sealed in sealed_run_dirs:
        rs = Path(os.path.realpath(sealed))
        if resolved_dest == rs or resolved_dest.is_relative_to(rs):
            _fail(IntentRefusalCode.SEALED_RUN_DIR_WRITE, "destination_inside_sealed_run_dir", intent_id)

def _verify_approval(
    intent: ViewIntent, context: CustodyContext, approval: ApprovalGrant | None,
    *, now_ns: int, estimated_cost_usd_micros: int | None = None,
) -> str:
    iid = intent.intent_id
    if approval is None:
        _fail(IntentRefusalCode.APPROVAL_REQUIRED, f"tier={intent.approval_tier.value}", iid)
    if approval.approved_tier is not intent.approval_tier:
        _fail(IntentRefusalCode.APPROVAL_TIER_MISMATCH, f"expected={intent.approval_tier.value}", iid)
    if now_ns >= approval.expires_at_ns:
        _fail(IntentRefusalCode.APPROVAL_EXPIRED, "approval_grant_expired", iid)
    expected = compute_approval_digest(intent, workspace_id=context.workspace_id, session_id=context.session_id)
    if not hmac.compare_digest(approval.approval_digest, expected):
        _fail(IntentRefusalCode.APPROVAL_DIGEST_MISMATCH, "digest_mismatch", iid)
    if estimated_cost_usd_micros is not None:
        if approval.approved_max_cost_usd_micros is None:
            _fail(IntentRefusalCode.MISSING_BUDGET_CAP, "approval_max_cost_missing", iid)
        if estimated_cost_usd_micros > approval.approved_max_cost_usd_micros:
            _fail(IntentRefusalCode.APPROVAL_BUDGET_EXCEEDED, f"{estimated_cost_usd_micros}>{approval.approved_max_cost_usd_micros}", iid)
    return approval.approval_digest

def _validate_paid_fork(
    intent: ViewIntent, context: CustodyContext, policy: CustodyPolicy,
    approval: ApprovalGrant | None, *, now_ns: int,
) -> tuple[str, dict[str, Any]]:
    iid = intent.intent_id
    raw_rs = context.restore_semantics if context.restore_semantics is not None else intent.payload.get("restore_semantics")
    if not isinstance(raw_rs, str) or not raw_rs.strip() or raw_rs.strip().lower() == _RESTORE_NONE:
        _fail(IntentRefusalCode.RESTORE_SEMANTICS_NONE, "restore_semantics_must_not_be_none", iid)
    if not _HEX64_RE.fullmatch(intent.target.checkpoint_sha256):
        _fail(IntentRefusalCode.CHECKPOINT_REQUIRED, "target.checkpoint_sha256_must_be_full_sha256", iid)
    est = intent.payload.get("estimated_cost_usd_micros")
    if est is None:
        _fail(IntentRefusalCode.MISSING_COST_ESTIMATE, "payload.estimated_cost_usd_micros", iid)
    if type(est) is not int or est < 0:
        _fail(IntentRefusalCode.INVALID_FIELD, "payload.estimated_cost_usd_micros", iid)
    if context.remaining_budget_usd_micros is None:
        _fail(IntentRefusalCode.MISSING_BUDGET_CAP, "context.remaining_budget_usd_micros", iid)
    cap = min(context.remaining_budget_usd_micros, policy.max_tranche_usd_micros)
    if est > cap:
        _fail(IntentRefusalCode.SPEND_CAP_EXCEEDED, f"{est}>{cap}", iid)
    raw_cf = intent.payload.get("control_fork")
    if raw_cf is None:
        _fail(IntentRefusalCode.CONTROL_FORK_REQUIRED, "missing_payload.control_fork", iid)
    cf = ControlForkSpec.from_dict(raw_cf)
    digest = _verify_approval(intent, context, approval, now_ns=now_ns, estimated_cost_usd_micros=est)
    return digest, {
        "estimated_cost_usd_micros": est, "restore_semantics": raw_rs,
        "checkpoint_sha256": intent.target.checkpoint_sha256,
        "control_policy_sha256": cf.control_policy_sha256,
        "variant_policy_sha256": cf.variant_policy_sha256, "same_seed": cf.same_seed,
    }

class ViewIntentRouter:
    """Fail-closed policy gate, idempotency fence, and executor router."""

    def __init__(self, policy: CustodyPolicy | None = None, executors: IntentExecutors | None = None) -> None:
        self.policy = CustodyPolicy() if policy is None else policy
        self.executors = IntentExecutors() if executors is None else executors
        self._seen: dict[str, tuple[str, CustodyReceipt]] = {}

    def _validate_admission(
        self, intent: ViewIntent, context: CustodyContext, approval: ApprovalGrant | None,
        *, source_workspace_id: str | None, now_ns: int,
    ) -> tuple[str | None, dict[str, Any]]:
        iid = intent.intent_id
        eff_ws = intent.workspace_id if source_workspace_id is None else source_workspace_id
        if eff_ws is None or not hmac.compare_digest(eff_ws, context.workspace_id):
            _fail(IntentRefusalCode.FOREIGN_WORKSPACE, "workspace_mismatch", iid)
        if intent.workspace_id is not None and not hmac.compare_digest(intent.workspace_id, context.workspace_id):
            _fail(IntentRefusalCode.FOREIGN_WORKSPACE, "workspace_mismatch", iid)
        if self.policy.verify_idempotency_key:
            verify_intent_idempotency(intent, context.session_id)
        stale = (
            intent.source_revision != context.current_revision
            if self.policy.require_exact_revision
            else intent.source_revision < context.current_revision
        )
        if stale:
            _fail(IntentRefusalCode.STALE_REVISION, f"intent={intent.source_revision}:current={context.current_revision}", iid)
        if intent.route not in self.policy.allowed_routes:
            _fail(IntentRefusalCode.ROUTE_DISALLOWED, intent.route.value, iid)
        meta: dict[str, Any] = {}
        if intent.action is IntentAction.ASK_AGENT:
            pkt = build_handoff_packet(intent)
            return None, {"handoff_bytes": len(pkt), "handoff_sha256": hashlib.sha256(pkt).hexdigest()}
        if intent.action in (IntentAction.PIN_ANNOTATION, IntentAction.EXPORT_BRIEF, IntentAction.EXPORT_SVG):
            if "output_path" in intent.payload:
                _assert_outside_sealed_dirs(intent.payload["output_path"], context.sealed_run_dirs, intent_id=iid)
            return None, meta
        if intent.approval_tier is IntentApprovalTier.MUTATE:
            if intent.action is IntentAction.RECORD_PRESSURE:
                if not context.pressure_session_id:
                    _fail(IntentRefusalCode.PRESSURE_SESSION_REQUIRED, "context.pressure_session_id", iid)
                if not intent.target.frame_relative_path and not intent.target.checkpoint_sha256:
                    _fail(IntentRefusalCode.PRESSURE_RECEIPT_REQUIRED, "frame_or_checkpoint_required", iid)
                meta["pressure_session_id"] = context.pressure_session_id
            return _verify_approval(intent, context, approval, now_ns=now_ns), meta
        if intent.approval_tier is IntentApprovalTier.PAID_SPEND:
            return _validate_paid_fork(intent, context, self.policy, approval, now_ns=now_ns)
        return None, meta

    def admit(
        self, intent: ViewIntent, context: CustodyContext, *, approval: ApprovalGrant | None = None,
        source_workspace_id: str | None = None, now_ns: int | None = None,
    ) -> CustodyReceipt:
        """Validate policy & custody preconditions without executing side effects."""
        ts = time.time_ns() if now_ns is None else _req_nonneg_int(now_ns, "now_ns")
        ap_digest, meta = self._validate_admission(intent, context, approval, source_workspace_id=source_workspace_id, now_ns=ts)
        return CustodyReceipt(
            CustodyStatus.ADMITTED, intent.intent_id, intent.idempotency_key, intent.digest(),
            intent.action, intent.approval_tier, intent.route, context.workspace_id,
            intent.source_revision, ts, meta, ap_digest,
        )

    def route(
        self, intent: ViewIntent, context: CustodyContext, *, approval: ApprovalGrant | None = None,
        source_workspace_id: str | None = None, now_ns: int | None = None,
    ) -> CustodyReceipt:
        """Validate, fence idempotency, invoke bound executor, and verify its receipt."""
        ts = time.time_ns() if now_ns is None else _req_nonneg_int(now_ns, "now_ns")
        digest = intent.digest()
        if (existing := self._seen.get(intent.idempotency_key)) is not None:
            prior_digest, prior = existing
            if not hmac.compare_digest(prior_digest, digest):
                _fail(IntentRefusalCode.IDEMPOTENCY_CONFLICT, intent.idempotency_key, intent.intent_id)
            return replace(prior, replayed=True)
        if len(self._seen) >= _b["idem_max"]:
            _fail(IntentRefusalCode.IDEMPOTENCY_CAPACITY, str(_b["idem_max"]), intent.intent_id)
        ap_digest, meta = self._validate_admission(intent, context, approval, source_workspace_id=source_workspace_id, now_ns=ts)
        handler = self.executors.handlers.get(intent.action)
        if handler is None:
            _fail(IntentRefusalCode.EXECUTOR_UNAVAILABLE, intent.action.value, intent.intent_id)
        result = handler(intent, context)
        if not isinstance(result, Mapping):
            _fail(IntentRefusalCode.EXECUTOR_RECEIPT_INVALID, "expected_mapping", intent.intent_id)
        for req_key in _REQUIRED_RECEIPT_KEYS[intent.action]:
            val = result.get(req_key)
            if not isinstance(val, str) or not val.strip():
                _fail(IntentRefusalCode.EXECUTOR_RECEIPT_INVALID, f"missing_{req_key}", intent.intent_id)
        receipt = CustodyReceipt(
            CustodyStatus.DISPATCHED, intent.intent_id, intent.idempotency_key, digest,
            intent.action, intent.approval_tier, intent.route, context.workspace_id,
            intent.source_revision, ts, {**meta, **dict(result)}, ap_digest,
        )
        self._seen[intent.idempotency_key] = (digest, receipt)
        return receipt
