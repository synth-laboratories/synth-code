"""Parallel competing-explanations investigation and reconciliation engine (SUB-310).

Enables a researcher to evaluate multiple competing hypotheses concurrently across
independent evidence sources (local measurements, independent verifiers, optional
Synth Index citations, trace inspections, and human observations) and reconcile the
findings into a transparent, auditable verdict.

Pure Python standard library implementation — zero third-party or network dependencies.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

__all__ = [
    "ALLOWED_SYNTH_INDEX_SCHEMES",
    "DEFAULT_TIE_MARGIN",
    "CompetingExplanationError",
    "CompetingHypothesis",
    "ConflictRecord",
    "ConflictSeverity",
    "EvidenceItem",
    "EvidenceSourceKind",
    "InvestigationFinding",
    "InvestigationStatus",
    "ParallelExplanationRunner",
    "PreservedDissent",
    "RankedHypothesis",
    "ReconciliationOutcome",
    "ReconciliationVerdict",
    "SynthIndexCitationValidation",
    "compute_evidence_digest",
    "evidence_from_synth_index_citation",
    "is_valid_sha256",
    "reconcile_findings",
    "render_reconciliation_markdown",
    "sha256_digest",
    "validate_synth_index_citation",
]

DEFAULT_TIE_MARGIN: float = 0.25
ALLOWED_SYNTH_INDEX_SCHEMES: frozenset[str] = frozenset({"https", "file", "synth-index"})

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")
_REVISION_RE = re.compile(r"^[A-Za-z0-9._:/~-]{1,256}\Z")
_ANCHOR_RE = re.compile(r"^[A-Za-z0-9._:/~-]{1,256}\Z")
_SYNTH_INDEX_AUTHORITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_MATERIAL_CROSS_SOURCE_MIN_WEIGHT = 0.5
_MATERIAL_CROSS_SOURCE_MIN_RATIO = 0.35


class CompetingExplanationError(ValueError):
    """Raised when inputs, citations, or verdict invariants fail strict validation."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def sha256_digest(content: bytes | str) -> str:
    """Return the canonical lowercase 64-character hexadecimal SHA-256 digest."""
    raw = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(raw).hexdigest()


def is_valid_sha256(value: str) -> bool:
    """Return True iff ``value`` is a canonical lowercase 64-hex SHA-256 digest."""
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CompetingExplanationError(
            "empty_field",
            f"Field {field_name!r} must be a non-empty string",
        )
    return value.strip()


def _normalize_str_tuple(
    values: Sequence[str] | tuple[str, ...],
    field_name: str,
    *,
    deduplicate: bool = True,
) -> tuple[str, ...]:
    if isinstance(values, str):
        raise CompetingExplanationError(
            "invalid_sequence",
            f"Field {field_name!r} must be a sequence of strings, not a bare string",
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        cleaned = _require_non_empty(item, f"{field_name}[]")
        if deduplicate:
            if cleaned in seen:
                continue
            seen.add(cleaned)
        normalized.append(cleaned)
    return tuple(normalized)


def _require_finite_float(value: float, field_name: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise CompetingExplanationError(
            "invalid_number",
            f"Field {field_name!r} must be a finite number",
        )
    numeric = float(value)
    if not math.isfinite(numeric):
        raise CompetingExplanationError(
            "invalid_number",
            f"Field {field_name!r} must be finite, got {value!r}",
        )
    if minimum is not None and numeric < minimum:
        raise CompetingExplanationError(
            "invalid_number",
            f"Field {field_name!r} must be >= {minimum}, got {numeric}",
        )
    return numeric


class EvidenceSourceKind(StrEnum):
    """Independent provenance categories for evidence items."""

    LOCAL_MEASUREMENT = "local_measurement"
    INDEPENDENT_VERIFIER = "independent_verifier"
    SYNTH_INDEX_CITATION = "synth_index_citation"
    TRACE_INSPECTION = "trace_inspection"
    HUMAN_OBSERVATION = "human_observation"


class InvestigationStatus(StrEnum):
    """Outcome reported by an individual hypothesis investigation."""

    SUPPORTED = "supported"
    WEAKENED = "weakened"
    FALSIFIED = "falsified"
    INCONCLUSIVE = "inconclusive"


class ConflictSeverity(StrEnum):
    """Materiality level of an inter-source or inter-finding conflict."""

    MINOR = "minor"
    MATERIAL = "material"
    BLOCKING = "blocking"


class ReconciliationOutcome(StrEnum):
    """Final arbitration verdict for a set of competing hypotheses."""

    RESOLVED = "resolved"
    INCONCLUSIVE_TIE = "inconclusive_tie"
    BLOCKED_CONFLICT = "blocked_conflict"
    ALL_FALSIFIED = "all_falsified"


@dataclass(frozen=True, slots=True)
class SynthIndexCitationValidation:
    """Offline validation result for a pinned Synth Index citation reference."""

    ok: bool
    code: str = "ok"
    detail: str = ""
    revision_id: str | None = None
    content_sha256: str | None = None
    section_anchor: str | None = None


def validate_synth_index_citation(
    source_ref: str,
    content_sha256: str,
    *,
    revision_id: str | None = None,
) -> SynthIndexCitationValidation:
    """Validate Synth Index citation URI, revision pinning, and SHA-256 format offline.

    Requires zero network access and zero optional plugin imports. Accepts pinned
    URIs using ``synth-index://``, ``https://``, or ``file://`` carrying a revision
    pin (``?revision=<rev>`` or ``@<rev>`` for ``synth-index://``) and a canonical
    64-hex lowercase SHA-256 digest.
    """
    if not isinstance(source_ref, str) or not source_ref.strip():
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_source_ref",
            detail="Synth Index citation source_ref must be a non-empty URI",
        )
    if _CONTROL_OR_SPACE_RE.search(source_ref):
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_source_ref",
            detail="Synth Index citation source_ref must not contain whitespace or control characters",
        )
    if not is_valid_sha256(content_sha256):
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_sha256",
            detail="Synth Index citation content_sha256 must be a 64-character lowercase hex SHA-256 digest",
            content_sha256=content_sha256 if isinstance(content_sha256, str) else None,
        )

    try:
        parts = urlsplit(source_ref)
    except ValueError as exc:
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_source_ref",
            detail=f"Malformed Synth Index source_ref URI: {exc}",
        )

    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SYNTH_INDEX_SCHEMES:
        return SynthIndexCitationValidation(
            ok=False,
            code="scheme_not_allowed",
            detail=(
                f"Synth Index citation URI scheme {scheme or '<empty>'!r} is not allowed; "
                "expected synth-index, https, or file"
            ),
        )
    if parts.username is not None or parts.password is not None:
        return SynthIndexCitationValidation(
            ok=False,
            code="unsafe_source_ref",
            detail="Embedded credentials in Synth Index citation URIs are not allowed",
        )

    decoded_path = unquote(parts.path)
    if "\x00" in decoded_path:
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_source_ref",
            detail="Synth Index citation URI must not contain NUL bytes",
        )
    path_segments = [seg for seg in decoded_path.split("/") if seg]
    if any(seg in (".", "..") for seg in path_segments):
        return SynthIndexCitationValidation(
            ok=False,
            code="unsafe_source_ref",
            detail="Synth Index citation URI must not contain path traversal segments",
        )

    if scheme == "https" and not parts.hostname:
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_source_ref",
            detail="HTTPS Synth Index citation URI must include a hostname",
        )
    if scheme == "file":
        if parts.netloc and parts.netloc.lower() != "localhost":
            return SynthIndexCitationValidation(
                ok=False,
                code="unsafe_source_ref",
                detail=f"Remote file:// authority {parts.netloc!r} is not allowed",
            )
        if not decoded_path.startswith("/"):
            return SynthIndexCitationValidation(
                ok=False,
                code="invalid_source_ref",
                detail="file:// Synth Index citation URI must specify an absolute path",
            )
    if scheme == "synth-index":
        if not parts.netloc or not _SYNTH_INDEX_AUTHORITY_RE.fullmatch(parts.netloc):
            return SynthIndexCitationValidation(
                ok=False,
                code="invalid_source_ref",
                detail=f"synth-index:// URI must specify a valid corpus authority, got {parts.netloc!r}",
            )
        if not decoded_path.startswith("/") or decoded_path == "/":
            return SynthIndexCitationValidation(
                ok=False,
                code="invalid_source_ref",
                detail="synth-index:// URI must include a non-empty document path",
            )

    query_params = dict(parse_qsl(parts.query, keep_blank_values=False))
    uri_revision = query_params.get("revision")
    uri_sha256 = query_params.get("sha256")

    if uri_revision is None and scheme == "synth-index" and "@" in decoded_path:
        _, _, candidate_rev = decoded_path.rpartition("@")
        if candidate_rev:
            uri_revision = candidate_rev

    effective_revision = uri_revision if uri_revision is not None else revision_id
    if not effective_revision or not _REVISION_RE.fullmatch(effective_revision):
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_revision",
            detail=(
                "Synth Index citation must carry a valid revision pin "
                "(e.g. ?revision=<rev> with characters in [A-Za-z0-9._:/~-])"
            ),
            content_sha256=content_sha256,
        )
    if revision_id is not None and uri_revision is not None and revision_id != uri_revision:
        return SynthIndexCitationValidation(
            ok=False,
            code="revision_mismatch",
            detail=f"Citation URI revision {uri_revision!r} does not match expected revision {revision_id!r}",
            revision_id=uri_revision,
            content_sha256=content_sha256,
        )

    if uri_sha256 is not None:
        if not is_valid_sha256(uri_sha256):
            return SynthIndexCitationValidation(
                ok=False,
                code="invalid_uri_sha256",
                detail="Synth Index citation URI sha256 parameter must be a 64-character lowercase hex digest",
                revision_id=effective_revision,
                content_sha256=content_sha256,
            )
        if uri_sha256 != content_sha256:
            return SynthIndexCitationValidation(
                ok=False,
                code="sha256_mismatch",
                detail=(
                    f"Synth Index citation URI sha256 {uri_sha256!r} does not match "
                    f"EvidenceItem content_sha256 {content_sha256!r}"
                ),
                revision_id=effective_revision,
                content_sha256=content_sha256,
            )

    anchor = unquote(parts.fragment) if parts.fragment else None
    if anchor is not None and not _ANCHOR_RE.fullmatch(anchor):
        return SynthIndexCitationValidation(
            ok=False,
            code="invalid_anchor",
            detail=f"Synth Index citation section anchor contains disallowed characters: {anchor!r}",
            revision_id=effective_revision,
            content_sha256=content_sha256,
        )

    return SynthIndexCitationValidation(
        ok=True,
        code="ok",
        detail="valid",
        revision_id=effective_revision,
        content_sha256=content_sha256,
        section_anchor=anchor,
    )


def _build_pinned_synth_index_uri(
    base_uri: str,
    *,
    revision_id: str,
    content_sha256: str,
    section_anchor: str | None = None,
) -> str:
    parts = urlsplit(base_uri)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower() if scheme in {"https", "file"} else parts.netloc
    existing = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=False)
        if key not in {"revision", "sha256"}
    ]
    existing.append(("revision", revision_id.strip()))
    existing.append(("sha256", content_sha256))
    existing.sort()
    query = urlencode(existing)
    clean_anchor = (
        section_anchor.strip().removeprefix("#")
        if section_anchor is not None and section_anchor.strip()
        else (unquote(parts.fragment) if parts.fragment else None)
    )
    fragment = quote(clean_anchor, safe="._:/~-") if clean_anchor else ""
    return urlunsplit((scheme, netloc, parts.path, query, fragment))


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """Single immutable piece of provenance-bound evidence."""

    evidence_id: str
    source_kind: EvidenceSourceKind
    source_ref: str
    content_sha256: str
    summary: str
    supports_hypothesis_ids: tuple[str, ...] = ()
    contradicts_hypothesis_ids: tuple[str, ...] = ()
    weight: float = 1.0
    verified: bool = True
    observed_at: str = field(default_factory=_utc_now_iso)

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence_id", _require_non_empty(self.evidence_id, "evidence_id"))
        kind = (
            self.source_kind
            if isinstance(self.source_kind, EvidenceSourceKind)
            else EvidenceSourceKind(str(self.source_kind))
        )
        object.__setattr__(self, "source_kind", kind)
        object.__setattr__(self, "source_ref", _require_non_empty(self.source_ref, "source_ref"))
        if not is_valid_sha256(self.content_sha256):
            raise CompetingExplanationError(
                "invalid_sha256",
                f"EvidenceItem {self.evidence_id!r} content_sha256 must be a 64-character lowercase hex SHA-256 digest",
            )
        object.__setattr__(self, "summary", _require_non_empty(self.summary, "summary"))
        supports = _normalize_str_tuple(self.supports_hypothesis_ids, "supports_hypothesis_ids")
        contradicts = _normalize_str_tuple(self.contradicts_hypothesis_ids, "contradicts_hypothesis_ids")
        overlap = sorted(set(supports) & set(contradicts))
        if overlap:
            raise CompetingExplanationError(
                "self_contradictory_evidence",
                f"EvidenceItem {self.evidence_id!r} cannot both support and contradict {overlap}",
            )
        object.__setattr__(self, "supports_hypothesis_ids", supports)
        object.__setattr__(self, "contradicts_hypothesis_ids", contradicts)
        object.__setattr__(self, "weight", _require_finite_float(self.weight, "weight", minimum=0.0))
        if not isinstance(self.verified, bool):
            raise CompetingExplanationError(
                "invalid_verified",
                f"EvidenceItem {self.evidence_id!r} verified must be a bool",
            )
        object.__setattr__(self, "observed_at", _require_non_empty(self.observed_at, "observed_at"))

        if kind is EvidenceSourceKind.SYNTH_INDEX_CITATION:
            validation = validate_synth_index_citation(self.source_ref, self.content_sha256)
            if not validation.ok:
                raise CompetingExplanationError(validation.code, validation.detail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source_kind": self.source_kind.value,
            "source_ref": self.source_ref,
            "content_sha256": self.content_sha256,
            "summary": self.summary,
            "supports_hypothesis_ids": list(self.supports_hypothesis_ids),
            "contradicts_hypothesis_ids": list(self.contradicts_hypothesis_ids),
            "weight": self.weight,
            "verified": self.verified,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True, slots=True)
class CompetingHypothesis:
    """A concrete competing explanation with testable predictions and falsification criteria."""

    hypothesis_id: str
    title: str
    claim: str
    predictions: tuple[str, ...] = ()
    falsification_criteria: tuple[str, ...] = ()
    assigned_worker: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "hypothesis_id", _require_non_empty(self.hypothesis_id, "hypothesis_id"))
        object.__setattr__(self, "title", _require_non_empty(self.title, "title"))
        object.__setattr__(self, "claim", _require_non_empty(self.claim, "claim"))
        object.__setattr__(self, "predictions", _normalize_str_tuple(self.predictions, "predictions"))
        object.__setattr__(
            self,
            "falsification_criteria",
            _normalize_str_tuple(self.falsification_criteria, "falsification_criteria"),
        )
        if self.assigned_worker is not None:
            object.__setattr__(
                self,
                "assigned_worker",
                _require_non_empty(self.assigned_worker, "assigned_worker"),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "title": self.title,
            "claim": self.claim,
            "predictions": list(self.predictions),
            "falsification_criteria": list(self.falsification_criteria),
            "assigned_worker": self.assigned_worker,
        }


@dataclass(frozen=True, slots=True)
class InvestigationFinding:
    """Output produced by investigating a single competing hypothesis."""

    hypothesis_id: str
    status: InvestigationStatus
    evidence_items: tuple[EvidenceItem, ...] = ()
    dissenting_notes: tuple[str, ...] = ()
    duration_ms: float = 0.0
    worker_id: str = ""
    error: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "hypothesis_id", _require_non_empty(self.hypothesis_id, "hypothesis_id"))
        status = (
            self.status
            if isinstance(self.status, InvestigationStatus)
            else InvestigationStatus(str(self.status))
        )
        object.__setattr__(self, "status", status)
        items = tuple(self.evidence_items)
        for item in items:
            if not isinstance(item, EvidenceItem):
                raise CompetingExplanationError(
                    "invalid_evidence_item",
                    f"Expected EvidenceItem in finding {self.hypothesis_id!r}, got {type(item).__name__}",
                )
        object.__setattr__(self, "evidence_items", items)
        object.__setattr__(
            self,
            "dissenting_notes",
            _normalize_str_tuple(self.dissenting_notes, "dissenting_notes", deduplicate=False),
        )
        object.__setattr__(
            self,
            "duration_ms",
            _require_finite_float(self.duration_ms, "duration_ms", minimum=0.0),
        )
        if not isinstance(self.worker_id, str):
            raise CompetingExplanationError("invalid_worker_id", "worker_id must be a string")
        object.__setattr__(self, "worker_id", self.worker_id.strip())
        if self.error is not None:
            object.__setattr__(self, "error", _require_non_empty(self.error, "error"))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "hypothesis_id": self.hypothesis_id,
            "status": self.status.value,
            "evidence_items": [item.to_dict() for item in self.evidence_items],
            "dissenting_notes": list(self.dissenting_notes),
            "duration_ms": self.duration_ms,
            "worker_id": self.worker_id,
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(frozen=True, slots=True)
class ConflictRecord:
    """Explicit or automatically detected disagreement between evidence sources or findings."""

    conflict_id: str
    hypothesis_ids: tuple[str, ...]
    conflicting_evidence_ids: tuple[str, ...]
    description: str
    severity: ConflictSeverity
    resolved: bool = False
    resolution_note: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "conflict_id", _require_non_empty(self.conflict_id, "conflict_id"))
        object.__setattr__(
            self,
            "hypothesis_ids",
            _normalize_str_tuple(self.hypothesis_ids, "hypothesis_ids"),
        )
        object.__setattr__(
            self,
            "conflicting_evidence_ids",
            _normalize_str_tuple(self.conflicting_evidence_ids, "conflicting_evidence_ids"),
        )
        object.__setattr__(self, "description", _require_non_empty(self.description, "description"))
        severity = (
            self.severity
            if isinstance(self.severity, ConflictSeverity)
            else ConflictSeverity(str(self.severity))
        )
        object.__setattr__(self, "severity", severity)
        if not isinstance(self.resolved, bool):
            raise CompetingExplanationError("invalid_resolved", "ConflictRecord.resolved must be a bool")
        if self.resolution_note is not None:
            cleaned = self.resolution_note.strip()
            object.__setattr__(self, "resolution_note", cleaned or None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflict_id": self.conflict_id,
            "hypothesis_ids": list(self.hypothesis_ids),
            "conflicting_evidence_ids": list(self.conflicting_evidence_ids),
            "description": self.description,
            "severity": self.severity.value,
            "resolved": self.resolved,
            "resolution_note": self.resolution_note,
        }


@dataclass(frozen=True, slots=True)
class RankedHypothesis:
    """Transparent scoring breakdown for one hypothesis in a reconciliation verdict."""

    hypothesis_id: str
    title: str
    status: InvestigationStatus
    net_score: float
    support_weight: float
    contradiction_weight: float
    verified_evidence_count: int
    unverified_evidence_count: int
    independent_source_kinds: tuple[EvidenceSourceKind, ...]
    dissent_count: int
    worker_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "title": self.title,
            "status": self.status.value,
            "net_score": self.net_score,
            "support_weight": self.support_weight,
            "contradiction_weight": self.contradiction_weight,
            "verified_evidence_count": self.verified_evidence_count,
            "unverified_evidence_count": self.unverified_evidence_count,
            "independent_source_kinds": [kind.value for kind in self.independent_source_kinds],
            "dissent_count": self.dissent_count,
            "worker_error": self.worker_error,
        }


@dataclass(frozen=True, slots=True)
class PreservedDissent:
    """Auditable record of contradicting evidence, dissenting notes, or worker issues."""

    hypothesis_id: str
    kind: str  # "contradicting_evidence" | "dissenting_note" | "unverified_evidence" | "worker_failure"
    summary: str
    evidence_id: str | None = None
    source_kind: EvidenceSourceKind | None = None
    source_ref: str | None = None
    weight: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "kind": self.kind,
            "summary": self.summary,
            "evidence_id": self.evidence_id,
            "source_kind": self.source_kind.value if self.source_kind is not None else None,
            "source_ref": self.source_ref,
            "weight": self.weight,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationVerdict:
    """Auditable reconciliation output across competing hypotheses."""

    investigation_id: str
    question: str
    leading_hypothesis_id: str | None
    outcome: ReconciliationOutcome
    ranked_hypotheses: tuple[RankedHypothesis, ...]
    preserved_dissent: tuple[PreservedDissent, ...]
    unresolved_conflicts: tuple[ConflictRecord, ...]
    recommended_discriminating_test: str | None
    evidence_digest: str
    created_at: str = field(default_factory=_utc_now_iso)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "investigation_id",
            _require_non_empty(self.investigation_id, "investigation_id"),
        )
        object.__setattr__(self, "question", _require_non_empty(self.question, "question"))
        outcome = (
            self.outcome
            if isinstance(self.outcome, ReconciliationOutcome)
            else ReconciliationOutcome(str(self.outcome))
        )
        object.__setattr__(self, "outcome", outcome)
        if not is_valid_sha256(self.evidence_digest):
            raise CompetingExplanationError(
                "invalid_digest",
                "ReconciliationVerdict.evidence_digest must be a 64-character lowercase hex SHA-256 digest",
            )
        object.__setattr__(self, "created_at", _require_non_empty(self.created_at, "created_at"))
        object.__setattr__(self, "ranked_hypotheses", tuple(self.ranked_hypotheses))
        object.__setattr__(self, "preserved_dissent", tuple(self.preserved_dissent))
        object.__setattr__(self, "unresolved_conflicts", tuple(self.unresolved_conflicts))

        if outcome is ReconciliationOutcome.RESOLVED:
            if self.leading_hypothesis_id is None:
                raise CompetingExplanationError(
                    "invalid_verdict",
                    "A resolved verdict must declare a leading_hypothesis_id",
                )
            blocking = [
                conflict
                for conflict in self.unresolved_conflicts
                if not conflict.resolved
                and conflict.severity in {ConflictSeverity.MATERIAL, ConflictSeverity.BLOCKING}
            ]
            if blocking:
                raise CompetingExplanationError(
                    "unresolved_blocking_conflict",
                    "Cannot construct a resolved verdict while material or blocking conflicts remain unresolved",
                )
        elif self.leading_hypothesis_id is not None:
            raise CompetingExplanationError(
                "invalid_verdict",
                f"Verdict with outcome {outcome.value!r} must have leading_hypothesis_id=None",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "investigation_id": self.investigation_id,
            "question": self.question,
            "leading_hypothesis_id": self.leading_hypothesis_id,
            "outcome": self.outcome.value,
            "ranked_hypotheses": [item.to_dict() for item in self.ranked_hypotheses],
            "preserved_dissent": [item.to_dict() for item in self.preserved_dissent],
            "unresolved_conflicts": [item.to_dict() for item in self.unresolved_conflicts],
            "recommended_discriminating_test": self.recommended_discriminating_test,
            "evidence_digest": self.evidence_digest,
            "created_at": self.created_at,
        }


def evidence_from_synth_index_citation(
    citation: EvidenceItem | Mapping[str, Any] | Any,
    *,
    evidence_id: str | None = None,
    summary: str | None = None,
    supports_hypothesis_ids: Sequence[str] = (),
    contradicts_hypothesis_ids: Sequence[str] = (),
    weight: float = 1.0,
    verified: bool | None = None,
    observed_at: str | None = None,
) -> EvidenceItem:
    """Convert and validate an optional Synth Index citation into an ``EvidenceItem``.

    Supports:
    - An existing ``EvidenceItem`` (must have ``source_kind == SYNTH_INDEX_CITATION``).
    - A mapping containing ``uri``/``source_ref``, ``revision_id``/``revision``, and
      ``content_sha256``/``sha256``.
    - A duck-typed ``IndexCitation`` or ``IndexSourceRef`` object from
      ``synth_code_plugins.synth_index`` without importing the optional plugin.
    """
    if isinstance(citation, EvidenceItem):
        if citation.source_kind is not EvidenceSourceKind.SYNTH_INDEX_CITATION:
            raise CompetingExplanationError(
                "wrong_source_kind",
                f"Expected synth_index_citation EvidenceItem, got {citation.source_kind.value!r}",
            )
        validation = validate_synth_index_citation(citation.source_ref, citation.content_sha256)
        if not validation.ok:
            raise CompetingExplanationError(validation.code, validation.detail)
        return citation

    if isinstance(citation, Mapping):
        raw_uri = citation.get("clickable_uri") or citation.get("source_ref") or citation.get("uri")
        revision_id = citation.get("revision_id") or citation.get("revision")
        content_sha256 = citation.get("content_sha256") or citation.get("sha256")
        section_anchor = citation.get("section_anchor")
        inferred_id = citation.get("evidence_id") or citation.get("source_id")
        inferred_summary = (
            citation.get("summary")
            or citation.get("excerpt")
            or citation.get("label")
            or citation.get("title")
        )
        access_state = citation.get("access_state")
        inferred_verified = citation.get("verified", True)
        inferred_supports = citation.get("supports_hypothesis_ids", ())
        inferred_contradicts = citation.get("contradicts_hypothesis_ids", ())
        inferred_weight = citation.get("weight", weight)
        inferred_observed = citation.get("observed_at")
    else:
        # Duck-typed IndexCitation (has .source_ref) or IndexSourceRef.
        inner_ref = getattr(citation, "source_ref", None)
        if inner_ref is not None and not isinstance(inner_ref, str):
            raw_uri = getattr(citation, "clickable_uri", None) or getattr(inner_ref, "uri", None)
            revision_id = getattr(inner_ref, "revision_id", None)
            content_sha256 = getattr(inner_ref, "content_sha256", None)
            section_anchor = getattr(inner_ref, "section_anchor", None)
            inferred_id = getattr(inner_ref, "source_id", None)
            inferred_summary = (
                getattr(inner_ref, "excerpt", None)
                or getattr(citation, "label", None)
                or getattr(inner_ref, "title", None)
            )
            access_state = getattr(inner_ref, "access_state", None)
            inferred_verified = getattr(citation, "verified", True)
        else:
            raw_uri = getattr(citation, "uri", None) or getattr(citation, "source_ref", None)
            revision_id = getattr(citation, "revision_id", None)
            content_sha256 = getattr(citation, "content_sha256", None)
            section_anchor = getattr(citation, "section_anchor", None)
            inferred_id = getattr(citation, "source_id", None)
            inferred_summary = getattr(citation, "excerpt", None) or getattr(citation, "title", None)
            access_state = getattr(citation, "access_state", None)
            inferred_verified = getattr(citation, "verified", True)
        inferred_supports = ()
        inferred_contradicts = ()
        inferred_weight = weight
        inferred_observed = None

    if not isinstance(raw_uri, str) or not raw_uri.strip():
        raise CompetingExplanationError(
            "invalid_source_ref",
            "Synth Index citation must provide a non-empty uri or source_ref",
        )
    if not isinstance(content_sha256, str) or not is_valid_sha256(content_sha256):
        raise CompetingExplanationError(
            "invalid_sha256",
            "Synth Index citation must provide a valid 64-character lowercase hex content_sha256",
        )

    parsed_query = dict(parse_qsl(urlsplit(raw_uri).query, keep_blank_values=False))
    resolved_revision = (
        str(revision_id).strip()
        if revision_id is not None and str(revision_id).strip()
        else parsed_query.get("revision")
    )

    if resolved_revision and "revision" not in parsed_query:
        pinned_uri = _build_pinned_synth_index_uri(
            raw_uri,
            revision_id=resolved_revision,
            content_sha256=content_sha256,
            section_anchor=str(section_anchor) if section_anchor is not None else None,
        )
    else:
        pinned_uri = raw_uri

    validation = validate_synth_index_citation(
        pinned_uri,
        content_sha256,
        revision_id=resolved_revision,
    )
    if not validation.ok:
        raise CompetingExplanationError(validation.code, validation.detail)

    effective_verified = bool(inferred_verified) if verified is None else verified
    if access_state is not None and str(access_state) != "accessible":
        effective_verified = False

    final_id = evidence_id or (
        f"synth-index:{inferred_id}@{validation.revision_id}"
        if inferred_id
        else f"synth-index:{content_sha256[:12]}@{validation.revision_id}"
    )
    final_summary = summary or (
        str(inferred_summary)
        if inferred_summary
        else f"Synth Index citation ({validation.revision_id}, sha256:{content_sha256[:12]})"
    )
    final_supports = tuple(supports_hypothesis_ids) if supports_hypothesis_ids else tuple(inferred_supports)
    final_contradicts = (
        tuple(contradicts_hypothesis_ids) if contradicts_hypothesis_ids else tuple(inferred_contradicts)
    )

    return EvidenceItem(
        evidence_id=final_id,
        source_kind=EvidenceSourceKind.SYNTH_INDEX_CITATION,
        source_ref=pinned_uri,
        content_sha256=content_sha256,
        summary=final_summary,
        supports_hypothesis_ids=final_supports,
        contradicts_hypothesis_ids=final_contradicts,
        weight=inferred_weight,
        verified=effective_verified,
        observed_at=observed_at or (str(inferred_observed) if inferred_observed else _utc_now_iso()),
    )


InvestigatorResult = InvestigationFinding | Sequence[EvidenceItem]
InvestigatorCallable = Callable[[CompetingHypothesis], InvestigatorResult]


def _derive_status_from_evidence(hypothesis_id: str, items: Sequence[EvidenceItem]) -> InvestigationStatus:
    verified_support = sum(
        item.weight for item in items if item.verified and hypothesis_id in item.supports_hypothesis_ids
    )
    verified_contradict = sum(
        item.weight for item in items if item.verified and hypothesis_id in item.contradicts_hypothesis_ids
    )
    if verified_support == 0.0 and verified_contradict == 0.0:
        return InvestigationStatus.INCONCLUSIVE
    if verified_contradict > 0.0 and verified_support == 0.0:
        return InvestigationStatus.FALSIFIED
    if verified_contradict >= verified_support:
        return InvestigationStatus.WEAKENED
    return InvestigationStatus.SUPPORTED


class ParallelExplanationRunner:
    """Runs independent investigators for competing hypotheses in parallel.

    Guarantees:
    - Concurrent execution via ``concurrent.futures.ThreadPoolExecutor``.
    - Deterministic output ordering sorted by ``hypothesis_id`` regardless of thread
      completion timing.
    - Isolated exception containment: a failing worker never drops sibling findings
      and records an explicit failure finding so reconciliation cannot silently favor
      surviving hypotheses.
    - Offline validation and attachment of optional Synth Index citations.
    """

    def __init__(
        self,
        *,
        max_workers: int | None = None,
        default_timeout_seconds: float | None = None,
    ) -> None:
        if max_workers is not None and (
            isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1
        ):
            raise CompetingExplanationError("invalid_max_workers", "max_workers must be a positive integer")
        if default_timeout_seconds is not None:
            timeout = _require_finite_float(default_timeout_seconds, "default_timeout_seconds")
            if timeout <= 0.0:
                raise CompetingExplanationError(
                    "invalid_timeout",
                    "default_timeout_seconds must be > 0",
                )
        self._max_workers = max_workers
        self._default_timeout_seconds = default_timeout_seconds

    @staticmethod
    def attach_synth_index_citation(
        finding: InvestigationFinding,
        citation: EvidenceItem | Mapping[str, Any] | Any,
        *,
        evidence_id: str | None = None,
        summary: str | None = None,
        supports: bool = True,
        supports_hypothesis_ids: Sequence[str] = (),
        contradicts_hypothesis_ids: Sequence[str] = (),
        weight: float = 1.0,
        verified: bool | None = None,
        observed_at: str | None = None,
    ) -> InvestigationFinding:
        """Validate and attach a Synth Index citation ``EvidenceItem`` to a finding."""
        if not supports_hypothesis_ids and not contradicts_hypothesis_ids:
            if supports:
                supports_hypothesis_ids = (finding.hypothesis_id,)
            else:
                contradicts_hypothesis_ids = (finding.hypothesis_id,)
        item = evidence_from_synth_index_citation(
            citation,
            evidence_id=evidence_id,
            summary=summary,
            supports_hypothesis_ids=supports_hypothesis_ids,
            contradicts_hypothesis_ids=contradicts_hypothesis_ids,
            weight=weight,
            verified=verified,
            observed_at=observed_at,
        )
        merged_by_id: dict[str, EvidenceItem] = {ev.evidence_id: ev for ev in finding.evidence_items}
        if item.evidence_id in merged_by_id and merged_by_id[item.evidence_id] != item:
            raise CompetingExplanationError(
                "duplicate_evidence_id",
                f"Conflicting EvidenceItem with duplicate id {item.evidence_id!r}",
            )
        merged_by_id[item.evidence_id] = item
        ordered_items = tuple(merged_by_id[eid] for eid in sorted(merged_by_id))
        return InvestigationFinding(
            hypothesis_id=finding.hypothesis_id,
            status=finding.status,
            evidence_items=ordered_items,
            dissenting_notes=finding.dissenting_notes,
            duration_ms=finding.duration_ms,
            worker_id=finding.worker_id,
            error=finding.error,
        )

    def run(
        self,
        hypotheses: Sequence[CompetingHypothesis],
        investigators: Mapping[str, InvestigatorCallable] | InvestigatorCallable,
        *,
        synth_index_citations: Mapping[str, Sequence[EvidenceItem | Mapping[str, Any] | Any]] | None = None,
        shared_evidence: Sequence[EvidenceItem] = (),
        timeout_seconds: float | None = None,
    ) -> tuple[InvestigationFinding, ...]:
        """Run independent investigators concurrently and return findings sorted by ``hypothesis_id``."""
        if not hypotheses:
            raise CompetingExplanationError(
                "empty_hypotheses",
                "At least one CompetingHypothesis is required",
            )

        hypothesis_by_id: dict[str, CompetingHypothesis] = {}
        for hypothesis in hypotheses:
            if hypothesis.hypothesis_id in hypothesis_by_id:
                raise CompetingExplanationError(
                    "duplicate_hypothesis_id",
                    f"Duplicate hypothesis_id {hypothesis.hypothesis_id!r}",
                )
            hypothesis_by_id[hypothesis.hypothesis_id] = hypothesis

        resolved_investigators: dict[str, InvestigatorCallable] = {}
        if callable(investigators):
            for hypothesis_id in hypothesis_by_id:
                resolved_investigators[hypothesis_id] = investigators
        elif isinstance(investigators, Mapping):
            unknown = sorted(set(investigators) - set(hypothesis_by_id))
            if unknown:
                raise CompetingExplanationError(
                    "unknown_investigator_hypothesis",
                    f"Investigators provided for unknown hypothesis_ids: {unknown}",
                )
            missing = sorted(set(hypothesis_by_id) - set(investigators))
            if missing:
                raise CompetingExplanationError(
                    "missing_investigator",
                    f"No investigator callable provided for hypothesis_ids: {missing}",
                )
            for hypothesis_id, fn in investigators.items():
                if not callable(fn):
                    raise CompetingExplanationError(
                        "invalid_investigator",
                        f"Investigator for {hypothesis_id!r} must be callable",
                    )
                resolved_investigators[hypothesis_id] = fn
        else:
            raise CompetingExplanationError(
                "invalid_investigators",
                "investigators must be a callable or mapping of hypothesis_id -> callable",
            )

        # Validate any pre-attached Synth Index citations up front (offline).
        validated_citations: dict[str, tuple[EvidenceItem, ...]] = {}
        if synth_index_citations is not None:
            unknown_cit_ids = sorted(set(synth_index_citations) - set(hypothesis_by_id))
            if unknown_cit_ids:
                raise CompetingExplanationError(
                    "unknown_citation_hypothesis",
                    f"Synth Index citations provided for unknown hypothesis_ids: {unknown_cit_ids}",
                )
            for hypothesis_id, raw_list in synth_index_citations.items():
                converted: list[EvidenceItem] = []
                for idx, raw_citation in enumerate(raw_list):
                    if isinstance(raw_citation, EvidenceItem):
                        item = evidence_from_synth_index_citation(raw_citation)
                    else:
                        has_targets = isinstance(raw_citation, Mapping) and (
                            bool(raw_citation.get("supports_hypothesis_ids"))
                            or bool(raw_citation.get("contradicts_hypothesis_ids"))
                        )
                        item = evidence_from_synth_index_citation(
                            raw_citation,
                            evidence_id=None if has_targets else f"synth-index:{hypothesis_id}:{idx}",
                            supports_hypothesis_ids=() if has_targets else (hypothesis_id,),
                        )
                    converted.append(item)
                validated_citations[hypothesis_id] = tuple(converted)

        for item in shared_evidence:
            if not isinstance(item, EvidenceItem):
                raise CompetingExplanationError(
                    "invalid_evidence_item",
                    f"shared_evidence must contain EvidenceItem instances, got {type(item).__name__}",
                )

        effective_timeout = timeout_seconds if timeout_seconds is not None else self._default_timeout_seconds
        if effective_timeout is not None:
            effective_timeout = _require_finite_float(effective_timeout, "timeout_seconds")
            if effective_timeout <= 0.0:
                raise CompetingExplanationError("invalid_timeout", "timeout_seconds must be > 0")

        worker_count = self._max_workers or len(hypothesis_by_id)

        def _execute_one(hypothesis: CompetingHypothesis) -> InvestigationFinding:
            worker_id = hypothesis.assigned_worker or f"worker:{hypothesis.hypothesis_id}"
            started = time.perf_counter()
            try:
                raw_result = resolved_investigators[hypothesis.hypothesis_id](hypothesis)
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)

                if isinstance(raw_result, InvestigationFinding):
                    if raw_result.hypothesis_id != hypothesis.hypothesis_id:
                        raise CompetingExplanationError(
                            "hypothesis_id_mismatch",
                            (
                                f"Investigator for {hypothesis.hypothesis_id!r} returned finding "
                                f"for {raw_result.hypothesis_id!r}"
                            ),
                        )
                    finding = InvestigationFinding(
                        hypothesis_id=raw_result.hypothesis_id,
                        status=raw_result.status,
                        evidence_items=raw_result.evidence_items,
                        dissenting_notes=raw_result.dissenting_notes,
                        duration_ms=raw_result.duration_ms if raw_result.duration_ms > 0.0 else elapsed_ms,
                        worker_id=raw_result.worker_id or worker_id,
                        error=raw_result.error,
                    )
                else:
                    evidence_tuple = tuple(raw_result)
                    for item in evidence_tuple:
                        if not isinstance(item, EvidenceItem):
                            raise CompetingExplanationError(
                                "invalid_evidence_item",
                                (
                                    f"Investigator for {hypothesis.hypothesis_id!r} returned "
                                    f"non-EvidenceItem {type(item).__name__}"
                                ),
                            )
                    finding = InvestigationFinding(
                        hypothesis_id=hypothesis.hypothesis_id,
                        status=_derive_status_from_evidence(hypothesis.hypothesis_id, evidence_tuple),
                        evidence_items=evidence_tuple,
                        dissenting_notes=(),
                        duration_ms=elapsed_ms,
                        worker_id=worker_id,
                    )
            except Exception as exc:  # noqa: BLE001 — isolated worker exception containment
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
                error_detail = f"{type(exc).__name__}: {exc}"
                finding = InvestigationFinding(
                    hypothesis_id=hypothesis.hypothesis_id,
                    status=InvestigationStatus.INCONCLUSIVE,
                    evidence_items=(),
                    dissenting_notes=(f"Investigator worker failed ({error_detail})",),
                    duration_ms=elapsed_ms,
                    worker_id=worker_id,
                    error=error_detail,
                )

            # Merge any pre-attached Synth Index citations and relevant shared evidence deterministically.
            merged: dict[str, EvidenceItem] = {item.evidence_id: item for item in finding.evidence_items}
            extra_items = list(validated_citations.get(hypothesis.hypothesis_id, ()))
            for shared in shared_evidence:
                if (
                    hypothesis.hypothesis_id in shared.supports_hypothesis_ids
                    or hypothesis.hypothesis_id in shared.contradicts_hypothesis_ids
                ):
                    extra_items.append(shared)
            for extra in extra_items:
                if extra.evidence_id in merged and merged[extra.evidence_id] != extra:
                    raise CompetingExplanationError(
                        "duplicate_evidence_id",
                        f"Conflicting EvidenceItem with duplicate id {extra.evidence_id!r}",
                    )
                merged[extra.evidence_id] = extra

            ordered_evidence = tuple(merged[eid] for eid in sorted(merged))
            return InvestigationFinding(
                hypothesis_id=finding.hypothesis_id,
                status=finding.status,
                evidence_items=ordered_evidence,
                dissenting_notes=finding.dissenting_notes,
                duration_ms=finding.duration_ms,
                worker_id=finding.worker_id,
                error=finding.error,
            )

        findings_by_id: dict[str, InvestigationFinding] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as executor:
            future_to_hypothesis = {
                executor.submit(_execute_one, hypothesis): hypothesis
                for hypothesis in hypotheses
            }
            for future, hypothesis in future_to_hypothesis.items():
                worker_id = hypothesis.assigned_worker or f"worker:{hypothesis.hypothesis_id}"
                try:
                    findings_by_id[hypothesis.hypothesis_id] = future.result(timeout=effective_timeout)
                except Exception as exc:  # noqa: BLE001 — timeout or executor containment
                    error_detail = f"{type(exc).__name__}: {exc or 'worker timed out'}"
                    findings_by_id[hypothesis.hypothesis_id] = InvestigationFinding(
                        hypothesis_id=hypothesis.hypothesis_id,
                        status=InvestigationStatus.INCONCLUSIVE,
                        evidence_items=validated_citations.get(hypothesis.hypothesis_id, ()),
                        dissenting_notes=(f"Investigator worker failed ({error_detail})",),
                        duration_ms=round((effective_timeout or 0.0) * 1000.0, 3),
                        worker_id=worker_id,
                        error=error_detail,
                    )

        return tuple(findings_by_id[hid] for hid in sorted(findings_by_id))

    def investigate_and_reconcile(
        self,
        investigation_id: str,
        question: str,
        hypotheses: Sequence[CompetingHypothesis],
        investigators: Mapping[str, InvestigatorCallable] | InvestigatorCallable,
        *,
        synth_index_citations: Mapping[str, Sequence[EvidenceItem | Mapping[str, Any] | Any]] | None = None,
        shared_evidence: Sequence[EvidenceItem] = (),
        conflicts: Sequence[ConflictRecord] = (),
        tie_margin: float = DEFAULT_TIE_MARGIN,
        min_winning_score: float = 0.0,
        allow_partial_workers: bool = False,
        timeout_seconds: float | None = None,
        created_at: str | None = None,
    ) -> ReconciliationVerdict:
        """Run all competing investigators in parallel and reconcile into a verdict."""
        findings = self.run(
            hypotheses,
            investigators,
            synth_index_citations=synth_index_citations,
            shared_evidence=shared_evidence,
            timeout_seconds=timeout_seconds,
        )
        return reconcile_findings(
            investigation_id,
            question,
            hypotheses,
            findings,
            conflicts=conflicts,
            tie_margin=tie_margin,
            min_winning_score=min_winning_score,
            allow_partial_workers=allow_partial_workers,
            created_at=created_at,
        )


def _collect_unified_evidence(findings: Sequence[InvestigationFinding]) -> dict[str, EvidenceItem]:
    evidence_by_id: dict[str, EvidenceItem] = {}
    for finding in findings:
        for item in finding.evidence_items:
            existing = evidence_by_id.get(item.evidence_id)
            if existing is not None and existing != item:
                raise CompetingExplanationError(
                    "duplicate_evidence_id",
                    f"Conflicting EvidenceItem records share evidence_id {item.evidence_id!r}",
                )
            evidence_by_id[item.evidence_id] = item
    return evidence_by_id


def compute_evidence_digest(
    hypotheses: Sequence[CompetingHypothesis],
    findings: Sequence[InvestigationFinding],
    conflicts: Sequence[ConflictRecord] = (),
) -> str:
    """Compute a deterministic SHA-256 digest over canonical evidence, findings, and conflicts.

    Independent of list ordering, thread completion order, and volatile ``duration_ms`` timings.
    """
    evidence_by_id = _collect_unified_evidence(findings)
    canonical_payload = {
        "hypotheses": [
            {
                "hypothesis_id": h.hypothesis_id,
                "title": h.title,
                "claim": h.claim,
                "predictions": list(h.predictions),
                "falsification_criteria": list(h.falsification_criteria),
            }
            for h in sorted(hypotheses, key=lambda item: item.hypothesis_id)
        ],
        "findings": [
            {
                "hypothesis_id": f.hypothesis_id,
                "status": f.status.value,
                "evidence_ids": sorted({ev.evidence_id for ev in f.evidence_items}),
                "dissenting_notes": list(f.dissenting_notes),
                "worker_id": f.worker_id,
                "error": f.error,
            }
            for f in sorted(findings, key=lambda item: item.hypothesis_id)
        ],
        "evidence": [
            evidence_by_id[eid].to_dict()
            for eid in sorted(evidence_by_id)
        ],
        "conflicts": [
            {
                "conflict_id": c.conflict_id,
                "hypothesis_ids": sorted(c.hypothesis_ids),
                "conflicting_evidence_ids": sorted(c.conflicting_evidence_ids),
                "description": c.description,
                "severity": c.severity.value,
                "resolved": c.resolved,
                "resolution_note": c.resolution_note,
            }
            for c in sorted(conflicts, key=lambda item: item.conflict_id)
        ],
    }
    serialized = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _is_conflict_resolved_by_explicit(
    hypothesis_id: str,
    evidence_ids: set[str],
    explicit_conflicts: Sequence[ConflictRecord],
) -> bool:
    for record in explicit_conflicts:
        if not record.resolved:
            continue
        if hypothesis_id in record.hypothesis_ids and evidence_ids <= set(record.conflicting_evidence_ids):
            return True
    return False


def _detect_automatic_conflicts(
    hypotheses_by_id: Mapping[str, CompetingHypothesis],
    findings_by_id: Mapping[str, InvestigationFinding],
    evidence_by_id: Mapping[str, EvidenceItem],
    explicit_conflicts: Sequence[ConflictRecord],
    *,
    allow_partial_workers: bool,
) -> list[ConflictRecord]:
    detected: list[ConflictRecord] = []
    ordered_evidence = [evidence_by_id[eid] for eid in sorted(evidence_by_id)]

    for hypothesis_id in sorted(hypotheses_by_id):
        finding = findings_by_id.get(hypothesis_id)
        if not allow_partial_workers:
            if finding is None:
                detected.append(
                    ConflictRecord(
                        conflict_id=f"auto:missing-finding:{hypothesis_id}",
                        hypothesis_ids=(hypothesis_id,),
                        conflicting_evidence_ids=(),
                        description=(
                            f"Hypothesis {hypothesis_id!r} has no investigation finding; "
                            "refusing to resolve with incomplete coverage"
                        ),
                        severity=ConflictSeverity.BLOCKING,
                        resolved=False,
                    )
                )
            elif finding.error is not None:
                detected.append(
                    ConflictRecord(
                        conflict_id=f"auto:worker-failure:{hypothesis_id}",
                        hypothesis_ids=(hypothesis_id,),
                        conflicting_evidence_ids=(),
                        description=(
                            f"Investigator worker for {hypothesis_id!r} failed ({finding.error}); "
                            "refusing to silently favor sibling hypotheses"
                        ),
                        severity=ConflictSeverity.BLOCKING,
                        resolved=False,
                    )
                )

        verified_supporting = [
            ev
            for ev in ordered_evidence
            if ev.verified and hypothesis_id in ev.supports_hypothesis_ids
        ]
        verified_contradicting = [
            ev
            for ev in ordered_evidence
            if ev.verified and hypothesis_id in ev.contradicts_hypothesis_ids
        ]
        if not verified_supporting or not verified_contradicting:
            continue

        sup_by_kind: dict[EvidenceSourceKind, list[EvidenceItem]] = {}
        for ev in verified_supporting:
            sup_by_kind.setdefault(ev.source_kind, []).append(ev)

        con_by_kind: dict[EvidenceSourceKind, list[EvidenceItem]] = {}
        for ev in verified_contradicting:
            con_by_kind.setdefault(ev.source_kind, []).append(ev)

        total_sup_weight = sum(ev.weight for ev in verified_supporting)
        for sup_kind in sorted(sup_by_kind, key=lambda k: k.value):
            for con_kind in sorted(con_by_kind, key=lambda k: k.value):
                if sup_kind is con_kind:
                    continue
                sup_items = sup_by_kind[sup_kind]
                con_items = con_by_kind[con_kind]
                pair_ids = {ev.evidence_id for ev in (*sup_items, *con_items)}
                if _is_conflict_resolved_by_explicit(hypothesis_id, pair_ids, explicit_conflicts):
                    continue

                involves_verifier = (
                    sup_kind is EvidenceSourceKind.INDEPENDENT_VERIFIER
                    or con_kind is EvidenceSourceKind.INDEPENDENT_VERIFIER
                )
                sup_weight = sum(ev.weight for ev in sup_items)
                con_weight = sum(ev.weight for ev in con_items)
                min_side = min(sup_weight, con_weight)
                ratio = (con_weight / total_sup_weight) if total_sup_weight > 0.0 else 1.0

                if involves_verifier:
                    severity = ConflictSeverity.BLOCKING
                elif (
                    min_side >= _MATERIAL_CROSS_SOURCE_MIN_WEIGHT
                    and ratio >= _MATERIAL_CROSS_SOURCE_MIN_RATIO
                ):
                    severity = ConflictSeverity.MATERIAL
                else:
                    # Low-weight cross-source dissent stays in preserved_dissent without blocking.
                    continue

                detected.append(
                    ConflictRecord(
                        conflict_id=f"auto:cross-source:{hypothesis_id}:{sup_kind.value}-vs-{con_kind.value}",
                        hypothesis_ids=(hypothesis_id,),
                        conflicting_evidence_ids=tuple(sorted(pair_ids)),
                        description=(
                            f"Unresolved conflict on {hypothesis_id!r}: verified {sup_kind.value} "
                            f"support (weight={sup_weight:.2f}) disagrees with verified {con_kind.value} "
                            f"contradiction (weight={con_weight:.2f})"
                        ),
                        severity=severity,
                        resolved=False,
                    )
                )

    return detected


def _build_discriminating_test_for_pair(
    first: CompetingHypothesis,
    second: CompetingHypothesis,
) -> str:
    first_preds = [p for p in first.predictions if p not in set(second.predictions)]
    second_preds = [p for p in second.predictions if p not in set(first.predictions)]
    first_fals = [f for f in first.falsification_criteria if f not in set(second.falsification_criteria)]
    second_fals = [f for f in second.falsification_criteria if f not in set(first.falsification_criteria)]

    clauses: list[str] = [
        (
            f"Run a discriminating test between {first.hypothesis_id} ({first.title}) "
            f"and {second.hypothesis_id} ({second.title}):"
        )
    ]
    if first_preds or second_preds:
        pred_parts: list[str] = []
        if first_preds:
            pred_parts.append(f"{first.hypothesis_id} predicts {first_preds[0]!r}")
        if second_preds:
            pred_parts.append(f"{second.hypothesis_id} predicts {second_preds[0]!r}")
        clauses.append("compare differing predictions — " + " whereas ".join(pred_parts) + ".")
    if first_fals or second_fals:
        fals_parts: list[str] = []
        if first_fals:
            fals_parts.append(f"falsify {first.hypothesis_id} if {first_fals[0]!r}")
        if second_fals:
            fals_parts.append(f"falsify {second.hypothesis_id} if {second_fals[0]!r}")
        clauses.append("Apply falsification criteria: " + "; ".join(fals_parts) + ".")
    if not (first_preds or second_preds or first_fals or second_fals):
        clauses.append(
            f"collect an independent verifier measurement directly separating "
            f"{first.hypothesis_id} ({first.claim!r}) from {second.hypothesis_id} ({second.claim!r})."
        )
    return " ".join(clauses)


def _build_discriminating_test_for_conflict(
    blocking_conflicts: Sequence[ConflictRecord],
    hypotheses_by_id: Mapping[str, CompetingHypothesis],
) -> str:
    worker_failures = [c for c in blocking_conflicts if c.conflict_id.startswith("auto:worker-failure:")]
    if worker_failures:
        failed_ids = sorted({hid for c in worker_failures for hid in c.hypothesis_ids})
        return (
            f"Re-run failed investigator worker(s) for {', '.join(failed_ids)} to restore complete "
            "coverage before arbitrating a winning hypothesis."
        )

    missing_findings = [c for c in blocking_conflicts if c.conflict_id.startswith("auto:missing-finding:")]
    if missing_findings:
        missing_ids = sorted({hid for c in missing_findings for hid in c.hypothesis_ids})
        return (
            f"Collect investigation findings for missing hypothesis(es) {', '.join(missing_ids)} "
            "before arbitrating a winning hypothesis."
        )

    primary = blocking_conflicts[0]
    involved = ", ".join(primary.hypothesis_ids) if primary.hypothesis_ids else "affected hypotheses"
    ev_refs = ", ".join(primary.conflicting_evidence_ids) if primary.conflicting_evidence_ids else "conflicting sources"
    criteria_hints: list[str] = []
    for hid in primary.hypothesis_ids:
        hyp = hypotheses_by_id.get(hid)
        if hyp and hyp.falsification_criteria:
            criteria_hints.append(f"{hid}: {hyp.falsification_criteria[0]!r}")
    hint_text = f" Check falsification criteria ({'; '.join(criteria_hints)})." if criteria_hints else ""
    return (
        f"Resolve conflict {primary.conflict_id} on {involved} by running an independent reproduction "
        f"to arbitrate between {ev_refs}.{hint_text}"
    )


def _build_discriminating_test_for_single(hypothesis: CompetingHypothesis) -> str:
    if hypothesis.falsification_criteria:
        return (
            f"Gather verified evidence testing {hypothesis.hypothesis_id} ({hypothesis.title}) "
            f"against falsification criterion {hypothesis.falsification_criteria[0]!r}."
        )
    if hypothesis.predictions:
        return (
            f"Gather verified evidence checking whether prediction {hypothesis.predictions[0]!r} "
            f"holds for {hypothesis.hypothesis_id} ({hypothesis.title})."
        )
    return (
        f"Gather verified independent evidence evaluating {hypothesis.hypothesis_id} "
        f"({hypothesis.claim!r})."
    )


def reconcile_findings(
    investigation_id: str,
    question: str,
    hypotheses: Sequence[CompetingHypothesis],
    findings: Sequence[InvestigationFinding],
    *,
    conflicts: Sequence[ConflictRecord] = (),
    tie_margin: float = DEFAULT_TIE_MARGIN,
    min_winning_score: float = 0.0,
    allow_partial_workers: bool = False,
    created_at: str | None = None,
) -> ReconciliationVerdict:
    """Arbitrate parallel hypothesis findings into a transparent, auditable verdict.

    Key safety guarantees:
    - Never declares ``resolved`` when any material or blocking conflict is unresolved
      (returns ``outcome="blocked_conflict"``, ``leading_hypothesis_id=None``).
    - Never declares ``resolved`` when the top two non-falsified hypotheses fall within
      ``tie_margin`` (returns ``outcome="inconclusive_tie"``, ``leading_hypothesis_id=None``,
      and emits a concrete ``recommended_discriminating_test`` derived from differing
      predictions and falsification criteria).
    - Never silently drops contradicting evidence or dissenting notes: all dissent is
      always retained in ``preserved_dissent`` even when a winning hypothesis is resolved.
    """
    clean_investigation_id = _require_non_empty(investigation_id, "investigation_id")
    clean_question = _require_non_empty(question, "question")
    clean_tie_margin = _require_finite_float(tie_margin, "tie_margin", minimum=0.0)
    clean_min_score = _require_finite_float(min_winning_score, "min_winning_score")
    if not hypotheses:
        raise CompetingExplanationError("empty_hypotheses", "At least one CompetingHypothesis is required")

    hypotheses_by_id: dict[str, CompetingHypothesis] = {}
    for hypothesis in hypotheses:
        if hypothesis.hypothesis_id in hypotheses_by_id:
            raise CompetingExplanationError(
                "duplicate_hypothesis_id",
                f"Duplicate hypothesis_id {hypothesis.hypothesis_id!r}",
            )
        hypotheses_by_id[hypothesis.hypothesis_id] = hypothesis

    findings_by_id: dict[str, InvestigationFinding] = {}
    for finding in findings:
        if finding.hypothesis_id not in hypotheses_by_id:
            raise CompetingExplanationError(
                "unknown_finding_hypothesis",
                f"Finding references unknown hypothesis_id {finding.hypothesis_id!r}",
            )
        if finding.hypothesis_id in findings_by_id:
            raise CompetingExplanationError(
                "duplicate_finding",
                f"Duplicate InvestigationFinding for hypothesis_id {finding.hypothesis_id!r}",
            )
        findings_by_id[finding.hypothesis_id] = finding

    explicit_conflicts = tuple(conflicts)
    conflict_ids_seen: set[str] = set()
    for record in explicit_conflicts:
        if record.conflict_id in conflict_ids_seen:
            raise CompetingExplanationError(
                "duplicate_conflict_id",
                f"Duplicate conflict_id {record.conflict_id!r}",
            )
        conflict_ids_seen.add(record.conflict_id)

    evidence_by_id = _collect_unified_evidence(findings)
    ordered_evidence = [evidence_by_id[eid] for eid in sorted(evidence_by_id)]

    auto_conflicts = _detect_automatic_conflicts(
        hypotheses_by_id,
        findings_by_id,
        evidence_by_id,
        explicit_conflicts,
        allow_partial_workers=allow_partial_workers,
    )
    all_conflicts_by_id: dict[str, ConflictRecord] = {c.conflict_id: c for c in explicit_conflicts}
    for auto in auto_conflicts:
        if auto.conflict_id not in all_conflicts_by_id:
            all_conflicts_by_id[auto.conflict_id] = auto

    all_conflicts = tuple(all_conflicts_by_id[cid] for cid in sorted(all_conflicts_by_id))
    unresolved_conflicts = tuple(c for c in all_conflicts if not c.resolved)

    # Collect preserved dissent deterministically across every hypothesis.
    preserved_dissent_list: list[PreservedDissent] = []
    dissent_count_by_hyp: dict[str, int] = {hid: 0 for hid in hypotheses_by_id}

    for hid in sorted(hypotheses_by_id):
        finding = findings_by_id.get(hid)
        for ev in ordered_evidence:
            if hid in ev.contradicts_hypothesis_ids:
                preserved_dissent_list.append(
                    PreservedDissent(
                        hypothesis_id=hid,
                        kind="contradicting_evidence",
                        summary=ev.summary,
                        evidence_id=ev.evidence_id,
                        source_kind=ev.source_kind,
                        source_ref=ev.source_ref,
                        weight=ev.weight,
                    )
                )
                dissent_count_by_hyp[hid] += 1
            elif not ev.verified and hid in ev.supports_hypothesis_ids:
                preserved_dissent_list.append(
                    PreservedDissent(
                        hypothesis_id=hid,
                        kind="unverified_evidence",
                        summary=f"Unverified supporting evidence excluded from score: {ev.summary}",
                        evidence_id=ev.evidence_id,
                        source_kind=ev.source_kind,
                        source_ref=ev.source_ref,
                        weight=ev.weight,
                    )
                )
                dissent_count_by_hyp[hid] += 1

        if finding is not None:
            if finding.error is not None:
                preserved_dissent_list.append(
                    PreservedDissent(
                        hypothesis_id=hid,
                        kind="worker_failure",
                        summary=f"Investigator worker failure: {finding.error}",
                    )
                )
                dissent_count_by_hyp[hid] += 1
            for note in finding.dissenting_notes:
                if finding.error is not None and finding.error in note:
                    continue
                preserved_dissent_list.append(
                    PreservedDissent(
                        hypothesis_id=hid,
                        kind="dissenting_note",
                        summary=note,
                    )
                )
                dissent_count_by_hyp[hid] += 1

    # Score and rank every hypothesis.
    ranked_list: list[RankedHypothesis] = []
    for hid in sorted(hypotheses_by_id):
        hypothesis = hypotheses_by_id[hid]
        finding = findings_by_id.get(hid)
        status = finding.status if finding is not None else InvestigationStatus.INCONCLUSIVE

        supporting_all = [ev for ev in ordered_evidence if hid in ev.supports_hypothesis_ids]
        contradicting_all = [ev for ev in ordered_evidence if hid in ev.contradicts_hypothesis_ids]
        relevant_all = [*supporting_all, *contradicting_all]

        verified_sup = [ev for ev in supporting_all if ev.verified]
        verified_con = [ev for ev in contradicting_all if ev.verified]
        support_weight = round(sum(ev.weight for ev in verified_sup), 6)
        contradiction_weight = round(sum(ev.weight for ev in verified_con), 6)
        net_score = round(support_weight - contradiction_weight, 6)

        verified_count = sum(1 for ev in relevant_all if ev.verified)
        unverified_count = sum(1 for ev in relevant_all if not ev.verified)
        source_kinds = tuple(
            sorted(
                {ev.source_kind for ev in relevant_all if ev.verified},
                key=lambda k: k.value,
            )
        )
        ranked_list.append(
            RankedHypothesis(
                hypothesis_id=hid,
                title=hypothesis.title,
                status=status,
                net_score=net_score,
                support_weight=support_weight,
                contradiction_weight=contradiction_weight,
                verified_evidence_count=verified_count,
                unverified_evidence_count=unverified_count,
                independent_source_kinds=source_kinds,
                dissent_count=dissent_count_by_hyp[hid],
                worker_error=finding.error if finding is not None else None,
            )
        )

    ranked_list.sort(
        key=lambda item: (
            1 if item.status is InvestigationStatus.FALSIFIED else 0,
            -item.net_score,
            -item.support_weight,
            -len(item.independent_source_kinds),
            item.hypothesis_id,
        )
    )
    ranked_hypotheses = tuple(ranked_list)

    # Arbitrate final outcome.
    blocking_or_material = [
        conflict
        for conflict in unresolved_conflicts
        if conflict.severity in {ConflictSeverity.MATERIAL, ConflictSeverity.BLOCKING}
    ]
    non_falsified = [
        item for item in ranked_hypotheses if item.status is not InvestigationStatus.FALSIFIED
    ]

    leading_hypothesis_id: str | None = None
    recommended_test: str | None = None

    if blocking_or_material:
        outcome = ReconciliationOutcome.BLOCKED_CONFLICT
        recommended_test = _build_discriminating_test_for_conflict(blocking_or_material, hypotheses_by_id)
    elif not non_falsified:
        outcome = ReconciliationOutcome.ALL_FALSIFIED
        falsified_ids = ", ".join(item.hypothesis_id for item in ranked_hypotheses)
        recommended_test = (
            f"All competing hypotheses ({falsified_ids}) were falsified. "
            "Formulate a new alternative explanation accounting for the contradicting evidence "
            "and test it with an independent verifier."
        )
    elif len(non_falsified) == 1:
        sole = non_falsified[0]
        if (
            sole.net_score > clean_min_score
            and sole.verified_evidence_count > 0
            and sole.status is not InvestigationStatus.INCONCLUSIVE
        ):
            outcome = ReconciliationOutcome.RESOLVED
            leading_hypothesis_id = sole.hypothesis_id
        else:
            outcome = ReconciliationOutcome.INCONCLUSIVE_TIE
            recommended_test = _build_discriminating_test_for_single(hypotheses_by_id[sole.hypothesis_id])
    else:
        top = non_falsified[0]
        runner_up = non_falsified[1]
        margin = round(top.net_score - runner_up.net_score, 6)
        if (
            top.net_score <= clean_min_score
            or top.verified_evidence_count == 0
            or top.status is InvestigationStatus.INCONCLUSIVE
            or margin <= clean_tie_margin
        ):
            outcome = ReconciliationOutcome.INCONCLUSIVE_TIE
            recommended_test = _build_discriminating_test_for_pair(
                hypotheses_by_id[top.hypothesis_id],
                hypotheses_by_id[runner_up.hypothesis_id],
            )
        else:
            outcome = ReconciliationOutcome.RESOLVED
            leading_hypothesis_id = top.hypothesis_id

    evidence_digest = compute_evidence_digest(hypotheses, findings, all_conflicts)
    return ReconciliationVerdict(
        investigation_id=clean_investigation_id,
        question=clean_question,
        leading_hypothesis_id=leading_hypothesis_id,
        outcome=outcome,
        ranked_hypotheses=ranked_hypotheses,
        preserved_dissent=tuple(preserved_dissent_list),
        unresolved_conflicts=unresolved_conflicts,
        recommended_discriminating_test=recommended_test,
        evidence_digest=evidence_digest,
        created_at=created_at or _utc_now_iso(),
    )


def _md_escape_cell(value: str) -> str:
    return " ".join(value.replace("|", "\\|").splitlines())


def render_reconciliation_markdown(verdict: ReconciliationVerdict) -> str:
    """Render a transparent, auditable Markdown report for a ``ReconciliationVerdict``."""
    lines: list[str] = [
        "# Competing Explanations Reconciliation",
        "",
        f"- **Investigation ID:** `{verdict.investigation_id}`",
        f"- **Question:** {verdict.question}",
        f"- **Outcome:** `{verdict.outcome.value}`",
        (
            f"- **Leading Hypothesis:** `{verdict.leading_hypothesis_id}`"
            if verdict.leading_hypothesis_id is not None
            else "- **Leading Hypothesis:** None (unresolved)"
        ),
        f"- **Evidence Digest (SHA-256):** `{verdict.evidence_digest}`",
        f"- **Created At:** `{verdict.created_at}`",
        "",
        "## Ranked Hypotheses",
        "",
        "| Rank | Hypothesis | Status | Net Score | Support | Contradiction | Verified Sources | Dissent |",
        "| ---: | --- | --- | ---: | ---: | ---: | --- | ---: |",
    ]

    for index, item in enumerate(verdict.ranked_hypotheses, start=1):
        sources = (
            ", ".join(kind.value for kind in item.independent_source_kinds)
            if item.independent_source_kinds
            else "none"
        )
        label = f"`{item.hypothesis_id}` — {_md_escape_cell(item.title)}"
        lines.append(
            f"| {index} | {label} | `{item.status.value}` | {item.net_score:.2f} | "
            f"{item.support_weight:.2f} | {item.contradiction_weight:.2f} | "
            f"{_md_escape_cell(sources)} | {item.dissent_count} |"
        )

    lines.extend(["", "## Unresolved Conflicts", ""])
    if verdict.unresolved_conflicts:
        for conflict in verdict.unresolved_conflicts:
            hyps = ", ".join(f"`{hid}`" for hid in conflict.hypothesis_ids) or "none"
            evs = ", ".join(f"`{eid}`" for eid in conflict.conflicting_evidence_ids) or "none"
            lines.append(
                f"- **`{conflict.conflict_id}`** (`{conflict.severity.value}`) — "
                f"hypotheses: {hyps}; evidence: {evs}. {conflict.description}"
            )
    else:
        lines.append("_None._")

    lines.extend(["", "## Preserved Dissent", ""])
    if verdict.preserved_dissent:
        for entry in verdict.preserved_dissent:
            meta_parts: list[str] = [f"`{entry.hypothesis_id}`", f"`{entry.kind}`"]
            if entry.evidence_id is not None:
                meta_parts.append(f"evidence=`{entry.evidence_id}`")
            if entry.source_kind is not None:
                meta_parts.append(f"source=`{entry.source_kind.value}`")
            if entry.weight is not None:
                meta_parts.append(f"weight={entry.weight:.2f}")
            meta = ", ".join(meta_parts)
            ref_suffix = f" ({entry.source_ref})" if entry.source_ref else ""
            lines.append(f"- {meta}: {entry.summary}{ref_suffix}")
    else:
        lines.append("_None recorded._")

    if verdict.recommended_discriminating_test:
        lines.extend(
            [
                "",
                "## Recommended Discriminating Test",
                "",
                verdict.recommended_discriminating_test,
            ]
        )

    return "\n".join(lines) + "\n"
