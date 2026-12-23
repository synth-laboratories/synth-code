"""Product resource dispute, approval cap, and scoped meter contracts (SYN-6502).

Models the 7-state dispute lifecycle across GEPA, upstream gepa-ai, AR-single,
and AR-swarm runs with immutable hash-chained events, superseding resolution
history, strict separation between non-authoritative recorded provider replies
and authoritative settled provider ledger receipts, project/workspace scope
isolation, and atomic ``O_NOFOLLOW`` durable persistence.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import MISSING, dataclass, fields, is_dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Self, Union, get_args, get_origin, get_type_hints
from urllib.parse import urlsplit

from .limits import LIMITS

__all__ = [
    "ALLOWED_DISPUTE_TRANSITIONS", "DISPUTE_SCHEMA", "AdvisorReviewRef", "AlertChannel",
    "ApprovalCapDecision", "ApprovalDisposition", "DisputeErrorCode", "DisputeEvent",
    "DisputeResolution", "DisputeState", "DisputeStore", "DisputeTargetKind",
    "ExternalRefKind", "ExternalTicketRef", "ProjectScope", "ProviderReplyRecord",
    "ProviderSettlementRecord", "ResourceDispute", "ResourceDisputeError", "ScopedMeter",
    "SettlementAuthority", "WorkloadKind", "filter_scoped_meters", "format_usd_micros",
    "require_compute_authority_not_from_advisor",
]

DISPUTE_SCHEMA = "synth.resource-dispute.v1"

_ID_MAX, _SHORT_MAX, _BODY_MAX = LIMITS.rex_refusal_code_chars_max, LIMITS.provider_id_bytes_max, LIMITS.user_message_bytes_max
_STORE_MAX_LINES, _STORE_MAX_BYTES = LIMITS.artifact_comparison_events_max, LIMITS.hillclimb_manifest_bytes_max
_micros_per_usd, _bps_max, _ascii_ctrl, _ascii_del, _c1_ctrl_end = 1_000_000, 10_000, 32, 127, 159

_ANSI = ("\x1b", "\x9b", "\x9d")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_GLYPH_WORKSPACE_PREFIX = "glyph/"
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z$")
_LINEAR_ID_RE = re.compile(r"^[A-Z]{2,10}-[1-9][0-9]{0,7}$")
_LINEAR_PATH_RE = re.compile(r"^/[a-z0-9][a-z0-9-]{0,62}/issue/([A-Z]{2,10}-[1-9][0-9]{0,7})$")
_TICKET_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,15}-[1-9][0-9]{0,9}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_PII_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "email"),
    (re.compile(r"\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b"), "ssn"),
    (re.compile(r"\b(?:Bearer\s+[A-Za-z0-9._-]{12,}|lin_api_[A-Za-z0-9_-]{12,})\b"), "secret_token"),
    (re.compile(r"(?:\+[1-9][0-9]{7,14}|\b[0-9]{3}[-.][0-9]{3}[-.][0-9]{4}\b)"), "phone"),
    (re.compile(r"\b(?:[0-9][ -]?){13,19}\b"), "card_digits"),
)
_ADVISOR_SOURCES = frozenset({"spec", "tanha", "pressure", "memory"})
_METER_UNITS = frozenset({"USD", "usd_micros", "quota_pct", "wall_seconds", "gpu_hours", "tokens", "steps"})
_METER_SOURCES = frozenset({"receipt", "settled_ledger", "estimate", "in_doubt", "unknown", "unavailable"})


class DisputeErrorCode(StrEnum):
    INVALID_FIELD = "invalid_field"
    UNKNOWN_FIELDS = "unknown_fields"
    INVALID_SCHEMA = "invalid_schema"
    INVALID_TRANSITION = "invalid_transition"
    IMMUTABLE_RECORD = "immutable_record"
    INVALID_EXTERNAL_REF = "invalid_external_ref"
    PII_FORBIDDEN = "pii_forbidden"
    SCOPE_MISMATCH = "scope_mismatch"
    UNSAFE_PATH = "unsafe_path"
    STORAGE_CORRUPT = "storage_corrupt"
    ADVISOR_CANNOT_AUTHORIZE = "advisor_cannot_authorize"
    TICKET_NO_AUTHORITY = "ticket_no_authority"
    SETTLEMENT_CONFLATION = "settlement_conflation"
    STALE_VERSION = "stale_version"
    DUPLICATE_EVENT = "duplicate_event"
    DISPUTE_NOT_FOUND = "dispute_not_found"
    INVALID_MEASUREMENT = "invalid_measurement"
    RAW_ANSI_FORBIDDEN = "raw_ansi_forbidden"


class ResourceDisputeError(ValueError):
    """Fail-closed typed error for resource dispute contracts and storage."""

    def __init__(self, code: DisputeErrorCode, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code.value}: {detail}")


class WorkloadKind(StrEnum):
    GEPA = "gepa"
    UPSTREAM_GEPA_AI = "upstream_gepa_ai"
    AR_SINGLE = "ar_single"
    AR_SWARM = "ar_swarm"


class DisputeTargetKind(StrEnum):
    ADMISSION = "admission"
    CHARGE_ATTRIBUTION = "charge_attribution"
    VERIFIER_VERDICT = "verifier_verdict"


class DisputeState(StrEnum):
    OPEN = "open"
    UNDER_REVIEW = "under_review"
    PROVIDER_REPLY_RECORDED = "provider_reply_recorded"
    RESOLVED_ADJUSTED = "resolved_adjusted"
    RESOLVED_UPHELD = "resolved_upheld"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"


class SettlementAuthority(StrEnum):
    NONE = "none"
    RECORDED_REPLY = "recorded_reply"
    AUTHORITATIVE_LEDGER = "authoritative_ledger"


class ExternalRefKind(StrEnum):
    LINEAR_ISSUE = "linear_issue"
    EXTERNAL_TICKET = "external_ticket"


class ApprovalDisposition(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    RECONSIDERATION_REQUESTED = "reconsideration_requested"
    STALE = "stale"
    EXPIRED = "expired"


class AlertChannel(StrEnum):
    """Operator alert destination (sltop only; third-party paging disallowed)."""
    SLTOP = "sltop"


ALLOWED_DISPUTE_TRANSITIONS: Mapping[DisputeState, frozenset[DisputeState]] = {
    DisputeState.OPEN: frozenset({DisputeState.UNDER_REVIEW, DisputeState.WITHDRAWN}),
    DisputeState.UNDER_REVIEW: frozenset({DisputeState.PROVIDER_REPLY_RECORDED, DisputeState.RESOLVED_ADJUSTED, DisputeState.RESOLVED_UPHELD, DisputeState.WITHDRAWN}),
    DisputeState.PROVIDER_REPLY_RECORDED: frozenset({DisputeState.RESOLVED_ADJUSTED, DisputeState.RESOLVED_UPHELD, DisputeState.WITHDRAWN}),
    DisputeState.RESOLVED_ADJUSTED: frozenset({DisputeState.SUPERSEDED}),
    DisputeState.RESOLVED_UPHELD: frozenset({DisputeState.SUPERSEDED}),
    DisputeState.SUPERSEDED: frozenset(),
    DisputeState.WITHDRAWN: frozenset(),
}
_TERMINAL = frozenset({DisputeState.SUPERSEDED, DisputeState.WITHDRAWN})
_RESOLVED = frozenset({DisputeState.RESOLVED_ADJUSTED, DisputeState.RESOLVED_UPHELD})


def _err(code: DisputeErrorCode, msg: str) -> ResourceDisputeError:
    return ResourceDisputeError(code, msg)


def _canon(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _encode(val: Any) -> Any:
    if isinstance(val, StrEnum):
        return val.value
    if is_dataclass(val) and not isinstance(val, type):
        return {f.name: _encode(getattr(val, f.name)) for f in fields(val)}
    return [_encode(i) for i in val] if isinstance(val, tuple) else val


def _decode(hint: Any, val: Any, label: str) -> Any:
    origin = get_origin(hint)
    if origin in (Union, types.UnionType):
        args = [a for a in get_args(hint) if a is not type(None)]
        if val is None and type(None) in get_args(hint):
            return None
        return _decode(args[0], val, label) if len(args) == 1 else val
    if origin is tuple:
        if not isinstance(val, list):
            raise _err(DisputeErrorCode.INVALID_FIELD, f"{label} must be a list")
        return tuple(_decode(get_args(hint)[0], item, label) for item in val)
    if isinstance(hint, type) and issubclass(hint, StrEnum):
        return _enum(hint, val, label)
    if isinstance(hint, type) and issubclass(hint, _StrictRecord):
        return hint.from_dict(val)
    return val


class _StrictRecord:
    """Mixin adding strict ``deny_unknown_fields`` serialization to frozen slotted dataclasses."""

    __slots__ = ()

    def to_dict(self) -> dict[str, Any]:
        return _encode(self)

    @classmethod
    def from_dict(cls, raw: Any) -> Self:
        if not isinstance(raw, Mapping):
            raise _err(DisputeErrorCode.INVALID_FIELD, f"{cls.__name__} must be a mapping")
        dc_fields = fields(cls)  # type: ignore[arg-type]
        extra = sorted(str(k) for k in raw if k not in {f.name for f in dc_fields})
        if extra:
            raise _err(DisputeErrorCode.UNKNOWN_FIELDS, f"{cls.__name__} unknown: {', '.join(extra)}")
        hints = get_type_hints(cls)
        kwargs: dict[str, Any] = {}
        for f in dc_fields:
            if f.name in raw:
                kwargs[f.name] = _decode(hints[f.name], raw[f.name], f"{cls.__name__}.{f.name}")
            elif f.default is not MISSING:
                kwargs[f.name] = f.default
            elif f.default_factory is not MISSING:
                kwargs[f.name] = f.default_factory()
            else:
                raise _err(DisputeErrorCode.INVALID_FIELD, f"{cls.__name__}.{f.name} required")
        return cls(**kwargs)


def _text(value: Any, label: str, *, max_len: int = _BODY_MAX) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise _err(DisputeErrorCode.INVALID_FIELD, f"{label} must be non-empty string <= {max_len} chars")
    if any(ch in value for ch in _ANSI):
        raise _err(DisputeErrorCode.RAW_ANSI_FORBIDDEN, f"raw ANSI forbidden in {label}")
    if any(ord(c) < _ascii_ctrl or _ascii_del <= ord(c) <= _c1_ctrl_end for c in value):
        raise _err(DisputeErrorCode.INVALID_FIELD, f"control character forbidden in {label}")
    for pat, kind in _PII_PATTERNS:
        if pat.search(value):
            raise _err(DisputeErrorCode.PII_FORBIDDEN, f"{label} must not contain raw {kind}")
    return value


def _re_match(pattern: re.Pattern[str], value: Any, label: str, desc: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise _err(DisputeErrorCode.INVALID_FIELD, f"{label} must be {desc}")
    return value


def _is_canonical_uuid(value: Any) -> bool:
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def _ident(value: Any, label: str) -> str:
    # Validated machine identifiers may contain numeric UUID groups that resemble card digits.
    if _is_canonical_uuid(value):
        return value
    return _re_match(_ID_RE, _text(value, label, max_len=_ID_MAX), label, "valid identifier")


def _short(value: Any, label: str) -> str:
    return _text(value, label, max_len=_SHORT_MAX)


def _sha(value: Any, label: str) -> str:
    return _re_match(_SHA_RE, value, label, "64 lowercase hex chars")


def _utc(value: Any, label: str) -> str:
    return _re_match(_UTC_RE, value, label, "ISO-8601 UTC ending in Z")


def _int_or_reason(val: Any, reason: Any, vlabel: str, rlabel: str) -> None:
    _text(reason, rlabel, max_len=_ID_MAX) if val is None else _int(val, vlabel)


def _int(value: Any, label: str, *, allow_neg: bool = False) -> int:
    if type(value) is not int or (not allow_neg and value < 0):
        raise _err(DisputeErrorCode.INVALID_MEASUREMENT, f"{label} must be valid exact int")
    return value


def _enum(enum_cls: type[StrEnum], value: Any, label: str) -> Any:
    if isinstance(value, enum_cls):
        return value
    try:
        if isinstance(value, str):
            return enum_cls(value)
    except ValueError as exc:
        raise _err(DisputeErrorCode.INVALID_FIELD, f"{label} unknown value {value!r}") from exc
    raise _err(DisputeErrorCode.INVALID_FIELD, f"{label} must be {enum_cls.__name__}")


def _each(obj: object, prefix: str, fn: Callable[[Any, str], Any], *names: str, optional: bool = False) -> None:
    for k in names:
        if (v := getattr(obj, k)) is not None or not optional:
            fn(v, f"{prefix}.{k}")


def _check_scope(value: Any, label: str) -> None:
    if not isinstance(value, ProjectScope):
        raise _err(DisputeErrorCode.INVALID_FIELD, f"{label} must be ProjectScope")


def format_usd_micros(value: int | None, unavailable_reason: str | None = None) -> str:
    """Format exact integer ``usd_micros`` without float drift; ``None`` stays ``Unavailable``."""
    if value is None:
        return f"Unavailable ({unavailable_reason})" if unavailable_reason else "Unavailable"
    dollars, rem = divmod(abs(_int(value, "usd_micros", allow_neg=True)), _micros_per_usd)
    frac = f"{rem:06d}".rstrip("0")
    return f"{'-' if value < 0 else ''}${dollars}.{frac or '00' if len(frac) != 1 else f'{frac}0'}"


def require_compute_authority_not_from_advisor(review: AdvisorReviewRef) -> None:
    """Explicit guard: Advisor review scores never grant compute authority."""
    raise _err(DisputeErrorCode.ADVISOR_CANNOT_AUTHORIZE, f"{review.review_id} cannot authorize compute")


@dataclass(frozen=True, slots=True)
class ProjectScope(_StrictRecord):
    workspace_id: str
    project_id: str

    def __post_init__(self) -> None:
        if not (
            isinstance(self.workspace_id, str)
            and self.workspace_id.startswith(_GLYPH_WORKSPACE_PREFIX)
            and _is_canonical_uuid(self.workspace_id.removeprefix(_GLYPH_WORKSPACE_PREFIX))
        ):
            _ident(self.workspace_id, "scope.workspace_id")
        _ident(self.project_id, "scope.project_id")

    def matches(self, other: ProjectScope) -> bool:
        return self.workspace_id == other.workspace_id and self.project_id == other.project_id


@dataclass(frozen=True, slots=True)
class ExternalTicketRef(_StrictRecord):
    """Scoped external ticket or Linear issue reference; grants zero resource authority."""

    kind: ExternalRefKind
    ref_id: str
    url: str | None = None
    workspace_slug: str | None = None
    grants_resource_authority: bool = False

    def __post_init__(self) -> None:
        _enum(ExternalRefKind, self.kind, "external_ref.kind")
        if self.grants_resource_authority is not False:
            raise _err(DisputeErrorCode.TICKET_NO_AUTHORITY, "ticket links grant zero resource authority")
        ref = _text(self.ref_id, "external_ref.ref_id", max_len=_ID_MAX)
        pat = _LINEAR_ID_RE if self.kind is ExternalRefKind.LINEAR_ISSUE else _TICKET_ID_RE
        if not pat.fullmatch(ref):
            raise _err(DisputeErrorCode.INVALID_EXTERNAL_REF, f"invalid {self.kind.value} ref {ref!r}")
        if self.workspace_slug is not None and not _SLUG_RE.fullmatch(_text(self.workspace_slug, "external_ref.workspace_slug", max_len=_ID_MAX)):
            raise _err(DisputeErrorCode.INVALID_EXTERNAL_REF, "invalid workspace_slug")
        if self.url is not None:
            p = urlsplit(_short(self.url, "external_ref.url"))
            if p.scheme != "https" or not p.netloc or p.username or p.password or p.query or p.fragment:
                raise _err(DisputeErrorCode.INVALID_EXTERNAL_REF, "url must be clean https without userinfo/query/fragment")
            if self.kind is ExternalRefKind.LINEAR_ISSUE:
                m = _LINEAR_PATH_RE.fullmatch(p.path)
                if p.hostname != "linear.app" or m is None or m.group(1) != ref:
                    raise _err(DisputeErrorCode.INVALID_EXTERNAL_REF, "Linear URL must match linear.app and ref_id")


@dataclass(frozen=True, slots=True)
class AdvisorReviewRef(_StrictRecord):
    """Advisory review citation; cannot authorize compute or overwrite objective checks."""
    review_id: str
    spec_ref: str
    score_basis_points: int | None
    summary: str
    context_sources: tuple[str, ...] = ("spec",)
    objective_checks_overwritten: bool = False
    authorizes_compute: bool = False
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        _ident(self.review_id, "advisor.review_id")
        _short(self.spec_ref, "advisor.spec_ref")
        _text(self.summary, "advisor.summary")
        if self.authorizes_compute is not False or self.objective_checks_overwritten is not False:
            raise _err(DisputeErrorCode.ADVISOR_CANNOT_AUTHORIZE, "Advisor cannot authorize compute or overwrite checks")
        _int_or_reason(self.score_basis_points, self.unavailable_reason, "advisor.score_basis_points", "advisor.unavailable_reason")
        if self.score_basis_points is not None and self.score_basis_points > _bps_max:
            raise _err(DisputeErrorCode.INVALID_MEASUREMENT, "score_basis_points exceeds 10000")
        if not isinstance(self.context_sources, tuple) or not self.context_sources or any(s not in _ADVISOR_SOURCES for s in self.context_sources):
            raise _err(DisputeErrorCode.INVALID_FIELD, "invalid advisor.context_sources")


@dataclass(frozen=True, slots=True)
class ApprovalCapDecision(_StrictRecord):
    """Pre-launch approval decision binding exposure cap and expiry to a reviewable plan."""
    decision_id: str
    plan_revision_sha256: str
    scope: ProjectScope
    target: str
    account: str
    route: str
    resource_shape: str
    material_side_effects: tuple[str, ...]
    max_exposure_usd_micros: int | None
    expires_at_utc: str
    approval_meaning: str
    refusal_meaning: str
    disposition: ApprovalDisposition
    unavailable_exposure_reason: str | None = None
    supersedes_decision_id: str | None = None

    def __post_init__(self) -> None:
        _ident(self.decision_id, "approval.decision_id")
        _sha(self.plan_revision_sha256, "approval.plan_revision_sha256")
        _check_scope(self.scope, "approval.scope")
        _each(self, "approval", _short, "target", "account", "route", "resource_shape", "approval_meaning", "refusal_meaning")
        if not isinstance(self.material_side_effects, tuple):
            raise _err(DisputeErrorCode.INVALID_FIELD, "approval.material_side_effects must be tuple")
        for eff in self.material_side_effects:
            _short(eff, "approval.material_side_effect")
        _int_or_reason(self.max_exposure_usd_micros, self.unavailable_exposure_reason, "approval.max_exposure_usd_micros", "approval.unavailable_exposure_reason")
        _utc(self.expires_at_utc, "approval.expires_at_utc")
        _enum(ApprovalDisposition, self.disposition, "approval.disposition")
        _each(self, "approval", _ident, "supersedes_decision_id", optional=True)
        if self.supersedes_decision_id == self.decision_id:
            raise _err(DisputeErrorCode.INVALID_FIELD, "decision cannot supersede itself")

    def bind_limit_change(self, *, new_decision_id: str, new_plan_revision_sha256: str, max_exposure_usd_micros: int | None, expires_at_utc: str, material_side_effects: tuple[str, ...] | None = None, unavailable_exposure_reason: str | None = None) -> ApprovalCapDecision:
        """Bind any limit increase or material change to a new pending reviewable plan."""
        if new_decision_id == self.decision_id or new_plan_revision_sha256 == self.plan_revision_sha256:
            raise _err(DisputeErrorCode.IMMUTABLE_RECORD, "limit change requires new decision_id and plan digest")
        return replace(self, decision_id=new_decision_id, plan_revision_sha256=new_plan_revision_sha256, max_exposure_usd_micros=max_exposure_usd_micros, expires_at_utc=expires_at_utc, material_side_effects=self.material_side_effects if material_side_effects is None else material_side_effects, unavailable_exposure_reason=unavailable_exposure_reason, disposition=ApprovalDisposition.PENDING, supersedes_decision_id=self.decision_id)


@dataclass(frozen=True, slots=True)
class ProviderReplyRecord(_StrictRecord):
    """Recorded provider response; explicitly non-authoritative (not a settled ledger)."""
    reply_id: str
    recorded_at_utc: str
    provider_name: str
    summary: str
    stated_adjustment_usd_micros: int | None
    evidence_sha256: str
    ticket_ref: ExternalTicketRef | None = None
    authority: SettlementAuthority = SettlementAuthority.RECORDED_REPLY

    def __post_init__(self) -> None:
        _each(self, "provider_reply", _ident, "reply_id", "provider_name")
        _utc(self.recorded_at_utc, "provider_reply.recorded_at_utc")
        _text(self.summary, "provider_reply.summary")
        _sha(self.evidence_sha256, "provider_reply.evidence_sha256")
        if self.stated_adjustment_usd_micros is not None:
            _int(self.stated_adjustment_usd_micros, "provider_reply.stated_adjustment_usd_micros", allow_neg=True)
        if self.authority is not SettlementAuthority.RECORDED_REPLY:
            raise _err(DisputeErrorCode.SETTLEMENT_CONFLATION, "reply record cannot claim settled ledger authority")
        if self.ticket_ref is not None and not isinstance(self.ticket_ref, ExternalTicketRef):
            raise _err(DisputeErrorCode.INVALID_FIELD, "provider_reply.ticket_ref invalid")

    @property
    def is_authoritative_settlement(self) -> bool:
        return False

@dataclass(frozen=True, slots=True)
class ProviderSettlementRecord(_StrictRecord):
    """Authoritative settled provider ledger receipt with pinned digest."""
    settlement_id: str
    settled_at_utc: str
    provider_name: str
    ledger_entry_id: str
    settled_usd_micros: int
    adjustment_usd_micros: int
    ledger_receipt_sha256: str
    authority: SettlementAuthority = SettlementAuthority.AUTHORITATIVE_LEDGER

    def __post_init__(self) -> None:
        _each(self, "settlement", _ident, "settlement_id", "provider_name", "ledger_entry_id")
        _utc(self.settled_at_utc, "settlement.settled_at_utc")
        _int(self.settled_usd_micros, "settlement.settled_usd_micros")
        _int(self.adjustment_usd_micros, "settlement.adjustment_usd_micros", allow_neg=True)
        _sha(self.ledger_receipt_sha256, "settlement.ledger_receipt_sha256")
        if self.authority is not SettlementAuthority.AUTHORITATIVE_LEDGER:
            raise _err(DisputeErrorCode.SETTLEMENT_CONFLATION, "settlement requires authoritative_ledger authority")

@dataclass(frozen=True, slots=True)
class ScopedMeter(_StrictRecord):
    """Project-scoped resource meter keeping missing measurements distinct from zero."""
    meter_id: str
    name: str
    scope: ProjectScope
    unit: str
    source: str
    usd_micros: int | None = None
    cap_usd_micros: int | None = None
    measured_value: int | float | None = None
    cap_value: int | float | None = None
    unavailable_reason: str | None = None
    reset_at_utc: str | None = None
    receipt_id: str | None = None

    def __post_init__(self) -> None:
        _ident(self.meter_id, "meter.meter_id")
        _text(self.name, "meter.name", max_len=_ID_MAX)
        _check_scope(self.scope, "meter.scope")
        if self.unit not in _METER_UNITS or self.source not in _METER_SOURCES:
            raise _err(DisputeErrorCode.INVALID_FIELD, f"unknown meter unit/source {self.unit!r}/{self.source!r}")
        _each(self, "meter", _int, "usd_micros", "cap_usd_micros", optional=True)
        for k in ("measured_value", "cap_value"):
            if (v := getattr(self, k)) is not None and (type(v) not in (int, float) or not math.isfinite(v) or v < 0):
                raise _err(DisputeErrorCode.INVALID_MEASUREMENT, f"meter.{k} invalid")
        _each(self, "meter", _utc, "reset_at_utc", optional=True)
        _each(self, "meter", _ident, "receipt_id", optional=True)
        if self.unavailable_reason is not None:
            _text(self.unavailable_reason, "meter.unavailable_reason", max_len=_ID_MAX)

def filter_scoped_meters(meters: Sequence[ScopedMeter], active_scope: ProjectScope) -> tuple[tuple[ScopedMeter, ...], tuple[str, ...]]:
    """Fail-closed project/workspace meter isolation: exclude foreign similarly named meters."""
    return tuple(m for m in meters if m.scope.matches(active_scope)), tuple(m.meter_id for m in meters if not m.scope.matches(active_scope))

@dataclass(frozen=True, slots=True)
class DisputeResolution(_StrictRecord):
    """Immutable owner resolution entry preserving original and superseding decisions."""
    resolution_id: str
    decided_at_utc: str
    owner_id: str
    target_state: DisputeState
    summary: str
    original_decision_id: str
    superseding_decision_id: str | None = None
    advisor_review_id: str | None = None
    adjusted_usd_micros: int | None = None
    objective_check_digest_sha256: str | None = None
    supersedes_resolution_id: str | None = None

    def __post_init__(self) -> None:
        _each(self, "resolution", _ident, "resolution_id", "owner_id", "original_decision_id")
        _utc(self.decided_at_utc, "resolution.decided_at_utc")
        if self.target_state not in (_RESOLVED | {DisputeState.SUPERSEDED}):
            raise _err(DisputeErrorCode.INVALID_FIELD, f"invalid resolution state {self.target_state!r}")
        _text(self.summary, "resolution.summary")
        _each(self, "resolution", _ident, "superseding_decision_id", "advisor_review_id", "supersedes_resolution_id", optional=True)
        if self.superseding_decision_id == self.original_decision_id:
            raise _err(DisputeErrorCode.INVALID_FIELD, "superseding_decision_id equals original")
        if self.target_state is DisputeState.SUPERSEDED and self.superseding_decision_id is None:
            raise _err(DisputeErrorCode.INVALID_FIELD, "superseded resolution requires superseding_decision_id")
        if self.adjusted_usd_micros is not None:
            _int(self.adjusted_usd_micros, "resolution.adjusted_usd_micros", allow_neg=True)
        _each(self, "resolution", _sha, "objective_check_digest_sha256", optional=True)

@dataclass(frozen=True, slots=True)
class DisputeEvent(_StrictRecord):
    """Hash-chained immutable dispute lifecycle event."""
    event_id: str
    dispute_id: str
    seq: int
    occurred_at_utc: str
    actor_id: str
    from_state: DisputeState | None
    to_state: DisputeState
    note: str
    advisor_review: AdvisorReviewRef | None = None
    provider_reply: ProviderReplyRecord | None = None
    provider_settlement: ProviderSettlementRecord | None = None
    resolution: DisputeResolution | None = None
    external_ref: ExternalTicketRef | None = None
    prev_event_sha256: str | None = None
    event_sha256: str = ""

    def __post_init__(self) -> None:
        _each(self, "event", _ident, "event_id", "dispute_id", "actor_id")
        if _int(self.seq, "event.seq") < 1:
            raise _err(DisputeErrorCode.INVALID_FIELD, "event.seq must be >= 1")
        _utc(self.occurred_at_utc, "event.occurred_at_utc")
        if self.from_state is not None:
            _enum(DisputeState, self.from_state, "event.from_state")
        _enum(DisputeState, self.to_state, "event.to_state")
        _text(self.note, "event.note")
        if self.seq == 1 and self.prev_event_sha256 is not None:
            raise _err(DisputeErrorCode.INVALID_FIELD, "initial event requires prev_event_sha256=None")
        if self.seq > 1:
            _sha(self.prev_event_sha256, "event.prev_event_sha256")
        expected = self.compute_digest()
        if not self.event_sha256:
            object.__setattr__(self, "event_sha256", expected)
        elif self.event_sha256 != expected:
            raise _err(DisputeErrorCode.STORAGE_CORRUPT, f"event {self.event_id} digest mismatch")

    def compute_digest(self) -> str:
        return hashlib.sha256(_canon({f.name: _encode(getattr(self, f.name)) for f in fields(self) if f.name != "event_sha256"}).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ResourceDispute(_StrictRecord):
    """Immutable 7-state product dispute record with superseding resolution history."""

    schema: str
    dispute_id: str
    scope: ProjectScope
    run_id: str
    job_id: str
    workload: WorkloadKind
    target_kind: DisputeTargetKind
    original_decision_id: str
    affected_revision_sha256: str
    reason: str
    evidence_refs: tuple[str, ...]
    state: DisputeState
    disputed_usd_micros: int | None
    unavailable_amount_reason: str | None
    created_at_utc: str
    updated_at_utc: str
    events: tuple[DisputeEvent, ...]
    advisor_reviews: tuple[AdvisorReviewRef, ...] = ()
    external_refs: tuple[ExternalTicketRef, ...] = ()
    provider_replies: tuple[ProviderReplyRecord, ...] = ()
    provider_settlement: ProviderSettlementRecord | None = None
    resolution_chain: tuple[DisputeResolution, ...] = ()
    candidate_id: str | None = None
    evaluator_feedback_ref: str | None = None
    worker_id: str | None = None
    experiment_id: str | None = None
    alert_channel: AlertChannel = AlertChannel.SLTOP

    def __post_init__(self) -> None:
        if self.schema != DISPUTE_SCHEMA:
            raise _err(DisputeErrorCode.INVALID_SCHEMA, f"expected {DISPUTE_SCHEMA}")
        _each(self, "dispute", _ident, "dispute_id", "run_id", "job_id", "original_decision_id")
        _check_scope(self.scope, "dispute.scope")
        for cls_e, attr in ((WorkloadKind, "workload"), (DisputeTargetKind, "target_kind"), (DisputeState, "state"), (AlertChannel, "alert_channel")):
            _enum(cls_e, getattr(self, attr), f"dispute.{attr}")
        _sha(self.affected_revision_sha256, "dispute.affected_revision_sha256")
        _text(self.reason, "dispute.reason")
        if not isinstance(self.evidence_refs, tuple) or not self.evidence_refs:
            raise _err(DisputeErrorCode.INVALID_FIELD, "dispute.evidence_refs must be non-empty")
        for ref in self.evidence_refs:
            _short(ref, "dispute.evidence_ref")
        _int_or_reason(self.disputed_usd_micros, self.unavailable_amount_reason, "dispute.disputed_usd_micros", "dispute.unavailable_amount_reason")
        _each(self, "dispute", _utc, "created_at_utc", "updated_at_utc")
        _each(self, "dispute", _short, "candidate_id", "evaluator_feedback_ref", "worker_id", "experiment_id", optional=True)
        self.verify_chain()

    def verify_chain(self) -> None:
        if not self.events:
            raise _err(DisputeErrorCode.STORAGE_CORRUPT, "dispute has no events")
        prev_sha, seen, current = None, set(), None
        for idx, ev in enumerate(self.events, start=1):
            if ev.dispute_id != self.dispute_id or ev.seq != idx:
                raise _err(DisputeErrorCode.STORAGE_CORRUPT, "event dispute_id or seq mismatch")
            if ev.event_id in seen:
                raise _err(DisputeErrorCode.DUPLICATE_EVENT, f"duplicate event_id {ev.event_id}")
            seen.add(ev.event_id)
            if ev.prev_event_sha256 != prev_sha or ev.event_sha256 != ev.compute_digest():
                raise _err(DisputeErrorCode.STORAGE_CORRUPT, f"tampered chain at {ev.event_id}")
            if idx == 1 and (ev.from_state is not None or ev.to_state is not DisputeState.OPEN):
                raise _err(DisputeErrorCode.INVALID_TRANSITION, "first event must open dispute")
            if idx > 1 and (ev.from_state is not current or (ev.to_state is not current and ev.to_state not in ALLOWED_DISPUTE_TRANSITIONS[current])):  # type: ignore[index]
                raise _err(DisputeErrorCode.INVALID_TRANSITION, f"illegal {current} -> {ev.to_state}")
            current, prev_sha = ev.to_state, ev.event_sha256
        if current is not self.state:
            raise _err(DisputeErrorCode.STORAGE_CORRUPT, "dispute state mismatches tail event")

    @property
    def settlement_authority(self) -> SettlementAuthority:
        return SettlementAuthority.AUTHORITATIVE_LEDGER if self.provider_settlement is not None else (SettlementAuthority.RECORDED_REPLY if self.provider_replies else SettlementAuthority.NONE)

    @property
    def is_settled_authoritatively(self) -> bool:
        return self.provider_settlement is not None

    @property
    def effective_settled_usd_micros(self) -> int | None:
        return None if self.provider_settlement is None else self.provider_settlement.settled_usd_micros

    @property
    def head_sha256(self) -> str:
        return self.events[-1].event_sha256

    @classmethod
    def open(cls, *, dispute_id: str, event_id: str, scope: ProjectScope, run_id: str, job_id: str, workload: WorkloadKind, target_kind: DisputeTargetKind, original_decision_id: str, affected_revision_sha256: str, reason: str, evidence_refs: Sequence[str], actor_id: str, occurred_at_utc: str, disputed_usd_micros: int | None = None, unavailable_amount_reason: str | None = None, external_ref: ExternalTicketRef | None = None, candidate_id: str | None = None, evaluator_feedback_ref: str | None = None, worker_id: str | None = None, experiment_id: str | None = None) -> ResourceDispute:
        ev = DisputeEvent(event_id, dispute_id, 1, occurred_at_utc, actor_id, None, DisputeState.OPEN, reason, external_ref=external_ref)
        return cls(DISPUTE_SCHEMA, dispute_id, scope, run_id, job_id, workload, target_kind, original_decision_id, affected_revision_sha256, reason, tuple(evidence_refs), DisputeState.OPEN, disputed_usd_micros, unavailable_amount_reason, occurred_at_utc, occurred_at_utc, (ev,), external_refs=() if external_ref is None else (external_ref,), candidate_id=candidate_id, evaluator_feedback_ref=evaluator_feedback_ref, worker_id=worker_id, experiment_id=experiment_id)

    def _step(self, to_state: DisputeState, *, event_id: str, actor_id: str, occurred_at_utc: str, note: str, require_change: bool = False, advisor_review: AdvisorReviewRef | None = None, provider_reply: ProviderReplyRecord | None = None, provider_settlement: ProviderSettlementRecord | None = None, resolution: DisputeResolution | None = None, external_ref: ExternalTicketRef | None = None) -> ResourceDispute:
        if (require_change or to_state is not self.state) and to_state not in ALLOWED_DISPUTE_TRANSITIONS[self.state]:
            raise _err(DisputeErrorCode.INVALID_TRANSITION, f"illegal {self.state.value} -> {to_state.value}")
        ev = DisputeEvent(event_id, self.dispute_id, len(self.events) + 1, occurred_at_utc, actor_id, self.state, to_state, note, advisor_review, provider_reply, provider_settlement, resolution, external_ref, self.head_sha256)
        return replace(self, state=to_state, updated_at_utc=occurred_at_utc, events=(*self.events, ev), advisor_reviews=self.advisor_reviews if advisor_review is None else (*self.advisor_reviews, advisor_review), external_refs=self.external_refs if external_ref is None else (*self.external_refs, external_ref), provider_replies=self.provider_replies if provider_reply is None else (*self.provider_replies, provider_reply), provider_settlement=self.provider_settlement if provider_settlement is None else provider_settlement, resolution_chain=self.resolution_chain if resolution is None else (*self.resolution_chain, resolution))

    def begin_review(self, *, event_id: str, actor_id: str, occurred_at_utc: str, note: str, advisor_review: AdvisorReviewRef | None = None) -> ResourceDispute:
        return self._step(DisputeState.UNDER_REVIEW, event_id=event_id, actor_id=actor_id, occurred_at_utc=occurred_at_utc, note=note, require_change=True, advisor_review=advisor_review)
    def attach_advisor_review(self, *, event_id: str, actor_id: str, occurred_at_utc: str, advisor_review: AdvisorReviewRef, note: str = "advisor review attached") -> ResourceDispute:
        if self.state in _TERMINAL:
            raise _err(DisputeErrorCode.IMMUTABLE_RECORD, "terminal dispute is immutable")
        return self._step(self.state, event_id=event_id, actor_id=actor_id, occurred_at_utc=occurred_at_utc, note=note, advisor_review=advisor_review)
    def attach_external_ref(self, *, event_id: str, actor_id: str, occurred_at_utc: str, external_ref: ExternalTicketRef, note: str = "external ticket linked (no authority)") -> ResourceDispute:
        if self.state in _TERMINAL:
            raise _err(DisputeErrorCode.IMMUTABLE_RECORD, "terminal dispute is immutable")
        return self._step(self.state, event_id=event_id, actor_id=actor_id, occurred_at_utc=occurred_at_utc, note=note, external_ref=external_ref)
    def record_provider_reply(self, *, event_id: str, actor_id: str, occurred_at_utc: str, reply: ProviderReplyRecord, note: str = "provider reply recorded (unsettled)") -> ResourceDispute:
        return self._step(DisputeState.PROVIDER_REPLY_RECORDED, event_id=event_id, actor_id=actor_id, occurred_at_utc=occurred_at_utc, note=note, require_change=True, provider_reply=reply)
    def resolve(self, *, event_id: str, resolution: DisputeResolution, occurred_at_utc: str, provider_settlement: ProviderSettlementRecord | None = None) -> ResourceDispute:
        if resolution.target_state not in _RESOLVED:
            raise _err(DisputeErrorCode.INVALID_TRANSITION, "resolve requires resolved_adjusted or resolved_upheld")
        if resolution.original_decision_id != self.original_decision_id:
            raise _err(DisputeErrorCode.INVALID_FIELD, "resolution must preserve original_decision_id")
        return self._step(resolution.target_state, event_id=event_id, actor_id=resolution.owner_id, occurred_at_utc=occurred_at_utc, note=resolution.summary, require_change=True, resolution=resolution, provider_settlement=provider_settlement)
    def record_authoritative_settlement(self, *, event_id: str, actor_id: str, occurred_at_utc: str, settlement: ProviderSettlementRecord, note: str = "authoritative provider settlement recorded") -> ResourceDispute:
        if self.provider_settlement is not None:
            raise _err(DisputeErrorCode.IMMUTABLE_RECORD, "authoritative settlement already recorded")
        return self._step(self.state, event_id=event_id, actor_id=actor_id, occurred_at_utc=occurred_at_utc, note=note, provider_settlement=settlement)
    def supersede(self, *, event_id: str, resolution: DisputeResolution, occurred_at_utc: str) -> ResourceDispute:
        if resolution.target_state is not DisputeState.SUPERSEDED:
            raise _err(DisputeErrorCode.INVALID_TRANSITION, "supersede requires target_state=superseded")
        if resolution.original_decision_id != self.original_decision_id:
            raise _err(DisputeErrorCode.INVALID_FIELD, "superseding resolution must preserve original_decision_id")
        if self.resolution_chain and resolution.supersedes_resolution_id not in (None, self.resolution_chain[-1].resolution_id):
            raise _err(DisputeErrorCode.INVALID_FIELD, "supersedes_resolution_id must cite prior resolution_id")
        return self._step(DisputeState.SUPERSEDED, event_id=event_id, actor_id=resolution.owner_id, occurred_at_utc=occurred_at_utc, note=resolution.summary, require_change=True, resolution=resolution)
    def withdraw(self, *, event_id: str, actor_id: str, occurred_at_utc: str, reason: str) -> ResourceDispute:
        return self._step(DisputeState.WITHDRAWN, event_id=event_id, actor_id=actor_id, occurred_at_utc=occurred_at_utc, note=reason, require_change=True)


def _read_nofollow(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise _err(DisputeErrorCode.UNSAFE_PATH, f"cannot safely open {path.name}: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _err(DisputeErrorCode.UNSAFE_PATH, "dispute store must be a regular file")
        raw = os.read(fd, _STORE_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _STORE_MAX_BYTES:
        raise _err(DisputeErrorCode.STORAGE_CORRUPT, "dispute store exceeds size limit")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _err(DisputeErrorCode.STORAGE_CORRUPT, f"invalid UTF-8: {exc}") from exc

def _atomic_write(path: Path, content: str) -> None:
    if path.is_symlink():
        raise _err(DisputeErrorCode.UNSAFE_PATH, "refusing to overwrite symlink store")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dispute-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

def _check_prefix(prior: ResourceDispute, nxt: ResourceDispute) -> None:
    if not prior.scope.matches(nxt.scope):
        raise _err(DisputeErrorCode.SCOPE_MISMATCH, f"dispute {nxt.dispute_id} changed scope")
    if len(nxt.events) < len(prior.events):
        raise _err(DisputeErrorCode.STORAGE_CORRUPT, f"dispute {nxt.dispute_id} regressed")
    for p_ev, n_ev in zip(prior.events, nxt.events, strict=False):
        if p_ev.event_sha256 != n_ev.event_sha256:
            raise _err(DisputeErrorCode.IMMUTABLE_RECORD, f"historical event {p_ev.event_id} modified")


class DisputeStore:
    """Atomic, scope-isolated, durable NDJSON store surviving reconnect."""
    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def _load_all(self) -> dict[str, ResourceDispute]:
        text = _read_nofollow(self._path)
        lines = [ln for ln in text.splitlines() if ln.strip()] if text else []
        if len(lines) > _STORE_MAX_LINES:
            raise _err(DisputeErrorCode.STORAGE_CORRUPT, "dispute store exceeds record limit")
        records: dict[str, ResourceDispute] = {}
        for idx, line in enumerate(lines, start=1):
            try:
                dispute = ResourceDispute.from_dict(json.loads(line))
            except json.JSONDecodeError as exc:
                raise _err(DisputeErrorCode.STORAGE_CORRUPT, f"malformed JSON at line {idx}") from exc
            if (prior := records.get(dispute.dispute_id)) is not None:
                _check_prefix(prior, dispute)
            records[dispute.dispute_id] = dispute
        return records

    def save(self, dispute: ResourceDispute, *, expected_head_sha256: str | None = None) -> str:
        """Atomically persist a new or monotonically advanced dispute revision."""
        prior = self._load_all().get(dispute.dispute_id)
        if prior is None and expected_head_sha256 is not None:
            raise _err(DisputeErrorCode.DISPUTE_NOT_FOUND, f"{dispute.dispute_id} absent")
        if prior is not None:
            _check_prefix(prior, dispute)
            if expected_head_sha256 is not None and prior.head_sha256 != expected_head_sha256:
                raise _err(DisputeErrorCode.STALE_VERSION, "expected_head_sha256 mismatch")
            if prior.head_sha256 == dispute.head_sha256:
                return dispute.head_sha256
            if len(dispute.events) == len(prior.events):
                raise _err(DisputeErrorCode.STALE_VERSION, "event count did not advance")
        updated = _read_nofollow(self._path) + _canon(dispute.to_dict()) + "\n"
        if len(updated.encode("utf-8")) > _STORE_MAX_BYTES or updated.count("\n") > _STORE_MAX_LINES:
            raise _err(DisputeErrorCode.STORAGE_CORRUPT, "dispute store write exceeds its budget")
        _atomic_write(self._path, updated)
        return dispute.head_sha256

    def list_disputes(self, *, scope: ProjectScope) -> tuple[ResourceDispute, ...]:
        """Read-only load of disputes strictly inside ``scope`` (zero charges/mutations)."""
        return tuple(sorted((d for d in self._load_all().values() if d.scope.matches(scope)), key=lambda d: (d.created_at_utc, d.dispute_id)))

    def get(self, dispute_id: str, *, scope: ProjectScope) -> ResourceDispute:
        """Read-only lookup strictly inside ``scope``; foreign records fail closed."""
        _ident(dispute_id, "dispute_id")
        if (found := self._load_all().get(dispute_id)) is None or not found.scope.matches(scope):
            raise _err(DisputeErrorCode.DISPUTE_NOT_FOUND, f"{dispute_id} not in project scope")
        return found
