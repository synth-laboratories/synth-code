"""Immutable data records for TracePress step citations, findings, diffs, and reports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .policy import (
    ANALYZER_VERSION,
    DEFAULT_LIMITS,
    GLYPH_PAYLOAD_SCHEMA,
    STEP_REF_SCHEMA,
    TRACEPRESS_SCHEMA,
    AnalysisLimits,
    AnalysisScope,
    FailureCategory,
    FindingProvenance,
    OversizePolicy,
    Severity,
    SourceStatus,
    StageName,
    StageStatus,
    TracePressError,
    TracePressErrorCode,
    require_finite_float,
    validate_provider_route,
)

__all__ = (
    "ANALYZER_VERSION",
    "DEFAULT_LIMITS",
    "GLYPH_PAYLOAD_SCHEMA",
    "STEP_REF_SCHEMA",
    "TRACEPRESS_SCHEMA",
    "AnalysisLimits",
    "AnalysisReport",
    "AnalysisScope",
    "FailureCategory",
    "FailureCluster",
    "Finding",
    "FindingProvenance",
    "NormalizedStep",
    "OversizePolicy",
    "Severity",
    "SourceCoverage",
    "SourceStatus",
    "StageName",
    "StageProgress",
    "StageStatus",
    "StepRef",
    "StepWindow",
    "TraceDiff",
    "TracePressError",
    "TracePressErrorCode",
    "UsageSummary",
    "validate_provider_route",
)


@dataclass(frozen=True, slots=True)
class StepRef:
    """Exact immutable jump target into a saved trace file."""

    trace_path: str
    run_id: str | None
    trial_id: str | None
    episode_id: str | None
    step_index: int
    event_id: str | None
    line_number: int
    byte_offset: int

    def __post_init__(self) -> None:
        if not isinstance(self.trace_path, str) or not self.trace_path or "\x00" in self.trace_path:
            raise TracePressError(
                TracePressErrorCode.INVALID_STEP_REF,
                "trace_path",
                "trace_path must be a non-empty string without NUL bytes",
            )
        if type(self.step_index) is not int or self.step_index < 0:
            raise TracePressError(
                TracePressErrorCode.INVALID_STEP_REF, "step_index", "must be an integer >= 0"
            )
        if type(self.line_number) is not int or self.line_number < 1:
            raise TracePressError(
                TracePressErrorCode.INVALID_STEP_REF, "line_number", "must be an integer >= 1"
            )
        if type(self.byte_offset) is not int or self.byte_offset < 0:
            raise TracePressError(
                TracePressErrorCode.INVALID_STEP_REF, "byte_offset", "must be an integer >= 0"
            )

    def uri(self) -> str:
        return (
            f"tracepress://{self.trace_path}"
            f"#step={self.step_index}&line={self.line_number}&offset={self.byte_offset}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": STEP_REF_SCHEMA,
            "trace_path": self.trace_path,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "episode_id": self.episode_id,
            "step_index": self.step_index,
            "event_id": self.event_id,
            "line_number": self.line_number,
            "byte_offset": self.byte_offset,
            "uri": self.uri(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StepRef:
        if not isinstance(data, Mapping):
            raise TracePressError(TracePressErrorCode.INVALID_STEP_REF, "step_ref", "expected a mapping")
        schema = data.get("schema")
        if schema is not None and schema != STEP_REF_SCHEMA:
            raise TracePressError(TracePressErrorCode.INVALID_STEP_REF, "schema", f"unsupported {schema!r}")
        missing = [k for k in ("trace_path", "step_index", "line_number", "byte_offset") if k not in data]
        if missing:
            raise TracePressError(TracePressErrorCode.INVALID_STEP_REF, "step_ref", f"missing {missing}")
        return cls(
            trace_path=data["trace_path"],
            run_id=data.get("run_id"),
            trial_id=data.get("trial_id"),
            episode_id=data.get("episode_id"),
            step_index=data["step_index"],
            event_id=data.get("event_id"),
            line_number=data["line_number"],
            byte_offset=data["byte_offset"],
        )


@dataclass(frozen=True, slots=True)
class NormalizedStep:
    """Unified internal view of a parsed trace step across supported formats."""

    step_ref: StepRef
    source_format: str
    role: str
    kind: str
    tool_name: str | None = None
    text: str = ""
    error: str | None = None
    status: str | None = None
    exit_code: int | None = None
    reward: float | None = None
    baseline_reward: float | None = None
    stop_reason: str | None = None
    duration_ms: float | None = None
    has_tool_calls: bool = False
    tokens_in: int | None = None
    tokens_out: int | None = None
    raw_preview: str = ""
    grader_evidence_ref: str | None = None
    native_grade: float | None = None


@dataclass(frozen=True, slots=True)
class Finding:
    """One cited failure finding bound to a verified source StepRef."""

    finding_id: str
    category: FailureCategory
    severity: Severity
    title: str
    summary: str
    step_ref: StepRef
    evidence_excerpt: str
    provenance: FindingProvenance
    source_format: str
    signature: str
    related_refs: tuple[StepRef, ...] = ()
    grader_evidence_ref: str | None = None
    native_grade: float | None = None
    model: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.step_ref, StepRef):
            raise TracePressError(
                TracePressErrorCode.INVALID_STEP_REF,
                self.finding_id or "finding",
                "every finding must carry a verified StepRef",
            )
        if not self.finding_id or not self.title or not self.summary:
            raise TracePressError(
                TracePressErrorCode.INVALID_SCOPE,
                "finding",
                "finding_id, title, and summary must be non-empty",
            )
        require_finite_float(self.native_grade, "native_grade")

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "category": self.category.value,
            "severity": self.severity.value,
            "title": self.title,
            "summary": self.summary,
            "step_ref": self.step_ref.to_dict(),
            "related_refs": [ref.to_dict() for ref in self.related_refs],
            "evidence_excerpt": self.evidence_excerpt,
            "grader_evidence_ref": self.grader_evidence_ref,
            "native_grade": self.native_grade,
            "overwrites_native_grade": False,
            "provenance": self.provenance.value,
            "model": self.model,
            "source_format": self.source_format,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Finding:
        return cls(
            finding_id=str(data["finding_id"]),
            category=FailureCategory(data["category"]),
            severity=Severity(data["severity"]),
            title=str(data["title"]),
            summary=str(data["summary"]),
            step_ref=StepRef.from_dict(data["step_ref"]),
            related_refs=tuple(StepRef.from_dict(r) for r in data.get("related_refs", ())),
            evidence_excerpt=str(data["evidence_excerpt"]),
            grader_evidence_ref=data.get("grader_evidence_ref"),
            native_grade=data.get("native_grade"),
            provenance=FindingProvenance(data["provenance"]),
            model=data.get("model"),
            source_format=str(data["source_format"]),
            signature=str(data["signature"]),
        )


@dataclass(frozen=True, slots=True)
class FailureCluster:
    """Grouped findings sharing a FailureCategory."""

    category: FailureCategory
    severity: Severity
    count: int
    title: str
    finding_ids: tuple[str, ...]
    representative_ref: StepRef

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category.value,
            "severity": self.severity.value,
            "count": self.count,
            "title": self.title,
            "finding_ids": list(self.finding_ids),
            "representative_ref": self.representative_ref.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class SourceCoverage:
    """Per-source read status, freshness, digest, and read-only native grade."""

    path: str
    format: str
    status: SourceStatus
    records_read: int
    bytes_read: int
    truncated: bool = False
    stale_age_seconds: float | None = None
    content_sha256: str | None = None
    detail: str | None = None
    native_grade: float | None = None
    incomplete_spans: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "format": self.format,
            "status": self.status.value,
            "records_read": self.records_read,
            "bytes_read": self.bytes_read,
            "truncated": self.truncated,
            "stale_age_seconds": self.stale_age_seconds,
            "content_sha256": self.content_sha256,
            "detail": self.detail,
            "native_grade": self.native_grade,
            "incomplete_spans": self.incomplete_spans,
        }


@dataclass(frozen=True, slots=True)
class StageProgress:
    """Progress counter for one map/reduce pipeline stage."""

    stage: StageName
    status: StageStatus
    items_processed: int
    items_total: int
    cache_hits: int = 0
    cache_misses: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "status": self.status.value,
            "items_processed": self.items_processed,
            "items_total": self.items_total,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
        }


@dataclass(frozen=True, slots=True)
class UsageSummary:
    """Observed token/spend summary; unmeasured values stay None (never coerced to zero)."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd_micros: int | None = None
    unavailable_reason: str | None = "offline_deterministic_no_model_calls"
    model: str | None = None
    provider_route: str = "synth-local-offline"

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd_micros": self.cost_usd_micros,
            "unavailable_reason": self.unavailable_reason,
            "model": self.model,
            "provider_route": self.provider_route,
        }


@dataclass(frozen=True, slots=True)
class StepWindow:
    """Bounded, redacted step-inspection slice returned by ``open_step``."""

    target_ref: StepRef
    target_record: Mapping[str, Any]
    before: tuple[Mapping[str, Any], ...]
    after: tuple[Mapping[str, Any], ...]
    context_window_used: int
    truncated: bool
    redacted_kinds: tuple[str, ...]
    source_format: str
    source_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_ref": self.target_ref.to_dict(),
            "target_record": dict(self.target_record),
            "before": [dict(row) for row in self.before],
            "after": [dict(row) for row in self.after],
            "context_window_used": self.context_window_used,
            "truncated": self.truncated,
            "redacted_kinds": list(self.redacted_kinds),
            "source_format": self.source_format,
            "source_sha256": self.source_sha256,
        }


@dataclass(frozen=True, slots=True)
class TraceDiff:
    """Earliest semantic divergence between a failed trace and a healthy reference trace."""

    failed_path: str
    healthy_path: str
    diverged: bool
    earliest_step_index: int | None
    failed_ref: StepRef | None
    healthy_ref: StepRef | None
    reason: str
    failed_summary: str | None
    healthy_summary: str | None
    failed_categories: tuple[FailureCategory, ...]
    healthy_categories: tuple[FailureCategory, ...]
    reward_delta: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "failed_path": self.failed_path,
            "healthy_path": self.healthy_path,
            "diverged": self.diverged,
            "earliest_step_index": self.earliest_step_index,
            "failed_ref": self.failed_ref.to_dict() if self.failed_ref else None,
            "healthy_ref": self.healthy_ref.to_dict() if self.healthy_ref else None,
            "reason": self.reason,
            "failed_summary": self.failed_summary,
            "healthy_summary": self.healthy_summary,
            "failed_categories": [c.value for c in self.failed_categories],
            "healthy_categories": [c.value for c in self.healthy_categories],
            "reward_delta": self.reward_delta,
        }


@dataclass(frozen=True, slots=True)
class AnalysisReport:
    """Complete deterministic TracePress diagnosis report (never overwrites native grades)."""

    report_digest: str
    scope_root: str
    model: str | None
    provider_route: str
    prompt_version: str
    provenance: FindingProvenance
    coverage: tuple[SourceCoverage, ...]
    stages: tuple[StageProgress, ...]
    cache_hits: int
    cache_misses: int
    usage: UsageSummary
    native_grades: Mapping[str, float]
    clusters: tuple[FailureCluster, ...]
    findings: tuple[Finding, ...]
    redacted_secret_kinds: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    insufficient_model_evidence: int = 0
    schema: str = TRACEPRESS_SCHEMA
    overwrites_native_grade: bool = field(default=False)

    def __post_init__(self) -> None:
        if self.overwrites_native_grade is not False:
            raise TracePressError(
                TracePressErrorCode.INVALID_SCOPE,
                "overwrites_native_grade",
                "TracePress findings must never overwrite native run grades",
            )

    def critical_findings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity is Severity.CRITICAL)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "report_digest": self.report_digest,
            "scope_root": self.scope_root,
            "model": self.model,
            "provider_route": self.provider_route,
            "prompt_version": self.prompt_version,
            "provenance": self.provenance.value,
            "overwrites_native_grade": False,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "usage": self.usage.to_dict(),
            "native_grades": dict(sorted(self.native_grades.items())),
            "coverage": [c.to_dict() for c in self.coverage],
            "stages": [s.to_dict() for s in self.stages],
            "clusters": [cl.to_dict() for cl in self.clusters],
            "findings": [f.to_dict() for f in self.findings],
            "redacted_secret_kinds": list(self.redacted_secret_kinds),
            "warnings": list(self.warnings),
            "insufficient_model_evidence": self.insufficient_model_evidence,
        }
