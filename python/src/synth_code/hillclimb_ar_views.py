"""Hillclimb Autoresearch Single & Swarm TUI and Glyph view models and renderers (SUB-323, SUB-324).

Provides deterministic, pure-stdlib view models, strict invariants, custom Glyph JSON
view specifications, and compact width-aware TUI renderers for:

1. **SUB-323 (Hillclimb AR-Single View)**:
   - Active hypothesis, current running experiment, and last committed
     ``keep`` / ``reject`` / ``rerun`` decision.
   - Side-panel reviews and blockers strictly scoped to the selected attempt ID.
   - Chronological research log linking each attempt to its baseline comparison,
     prediction-vs-observation delta (``PredictionObservationPair``), artifact/diff
     reference, and verified SHA-256 verifier evidence digest.
   - Custom Glyph JSON view spec (``build_ar_single_glyph_spec``) comparing
     predictions vs observations across chronological attempts.

2. **SUB-324 (Hillclimb AR-Swarm View)**:
   - Active worker lanes (``WorkerLane``), current shared incumbent
     (``SharedIncumbent``), and next consequential decision.
   - Side-panel attribution identifying the exact worker or side agent behind
     each finding, plus explicit blocked or late worker detection
     (``is_late`` / ``blocker_reason``).
   - Cross-worker comparison (``build_cross_worker_comparison``) enforcing strict
     same evaluation slice/dataset parity (raising ``EvaluationSliceMismatchError``
     whenever candidates were evaluated on different slices or datasets).
   - Disagreement and conflict reconciliation cards linked to shared candidate
     history, plus custom Glyph JSON view spec (``build_ar_swarm_glyph_spec``)
     and compact TUI renderers (``render_ar_single_tui``, ``render_ar_swarm_tui``).

Pure Python standard library implementation — zero third-party or network dependencies.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "AR_SINGLE_GLYPH_SCHEMA",
    "AR_SINGLE_VIEW_ID",
    "AR_SWARM_GLYPH_SCHEMA",
    "AR_SWARM_VIEW_ID",
    "ARSingleViewModel",
    "ARSwarmViewModel",
    "ActiveHypothesis",
    "ArtifactDiffRef",
    "AttemptDecision",
    "AttemptScopeMismatchError",
    "AttemptSidePanelItem",
    "AttributionActorKind",
    "BaselineComparison",
    "CandidateHistoryEntry",
    "CommittedDecision",
    "ConflictReconciliationCard",
    "ConflictResolutionStatus",
    "CrossWorkerCandidateRank",
    "CrossWorkerComparison",
    "DisagreementPosition",
    "EvaluationSlice",
    "EvaluationSliceMismatchError",
    "ExperimentStatus",
    "HillclimbARViewError",
    "NextConsequentialDecision",
    "PredictionObservationPair",
    "ResearchLogEntry",
    "RunningExperiment",
    "SharedIncumbent",
    "SidePanelAttribution",
    "SidePanelNoteKind",
    "SidePanelSeverity",
    "SliceMismatchReason",
    "WorkerCandidateResult",
    "WorkerLane",
    "WorkerStatus",
    "build_ar_single_glyph_spec",
    "build_ar_single_view",
    "build_ar_swarm_glyph_spec",
    "build_ar_swarm_view",
    "build_cross_worker_comparison",
    "canonical_json_bytes",
    "canonical_sha256",
    "detect_blocked_and_late_workers",
    "is_valid_sha256",
    "render_ar_single_tui",
    "render_ar_swarm_tui",
]

AR_SINGLE_GLYPH_SCHEMA = "synth.glyph.hillclimb-ar-single.v1"
AR_SWARM_GLYPH_SCHEMA = "synth.glyph.hillclimb-ar-swarm.v1"
AR_SINGLE_VIEW_ID = "hillclimb-ar-single"
AR_SWARM_VIEW_ID = "hillclimb-ar-swarm"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_EPSILON = 1e-12
_MIN_TUI_WIDTH = 40
_VALID_URGENCY = frozenset({"low", "normal", "high", "critical"})


# ---------------------------------------------------------------------------
# Canonical serialization, digests, and sanitization helpers
# ---------------------------------------------------------------------------


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` deterministically as canonical UTF-8 JSON (rejecting NaN/Inf)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


def canonical_sha256(payload: Any) -> str:
    """Return the canonical lowercase 64-char SHA-256 hex digest of ``payload``."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def is_valid_sha256(value: str) -> bool:
    """Return True iff ``value`` is a canonical lowercase 64-character hex SHA-256 digest."""
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def _sanitize_text(value: str, *, max_chars: int | None = None) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", value)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())
    if max_chars is not None and len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)] + "…"
    return cleaned


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HillclimbARViewError("empty_field", f"Field {field_name!r} must be a non-empty string")
    return _sanitize_text(value)


def _optional_text(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HillclimbARViewError("invalid_type", f"Field {field_name!r} must be a string or None")
    cleaned = _sanitize_text(value)
    return cleaned if cleaned else None


def _require_finite_float(
    value: float,
    field_name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise HillclimbARViewError(
            "invalid_number",
            f"Field {field_name!r} must be a finite number, got {type(value).__name__}",
        )
    result = float(value)
    if not math.isfinite(result):
        raise HillclimbARViewError(
            "non_finite_number",
            f"Field {field_name!r} must be finite, got {value!r}",
        )
    if minimum is not None and result < minimum:
        raise HillclimbARViewError(
            "out_of_range",
            f"Field {field_name!r} must be >= {minimum}, got {result}",
        )
    if maximum is not None and result > maximum:
        raise HillclimbARViewError(
            "out_of_range",
            f"Field {field_name!r} must be <= {maximum}, got {result}",
        )
    return result


def _require_non_neg_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HillclimbARViewError(
            "invalid_integer",
            f"Field {field_name!r} must be a non-negative integer, got {value!r}",
        )
    return value


def _require_sha256(value: str, field_name: str) -> str:
    if not is_valid_sha256(value):
        raise HillclimbARViewError(
            "invalid_sha256",
            f"Field {field_name!r} must be a 64-character lowercase SHA-256 hex digest",
        )
    return value


def _normalize_str_tuple(
    values: Sequence[str],
    field_name: str,
    *,
    deduplicate: bool = True,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if isinstance(values, str):
        raise HillclimbARViewError(
            "invalid_sequence",
            f"Field {field_name!r} must be a sequence of strings, not a bare string",
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        cleaned = _require_non_empty(item, f"{field_name}[]")
        if deduplicate:
            if cleaned in seen:
                continue
            seen.add(cleaned)
        out.append(cleaned)
    if not allow_empty and not out:
        raise HillclimbARViewError(
            "empty_sequence",
            f"Field {field_name!r} must contain at least one entry",
        )
    return tuple(out)


def _normalize_int_tuple(values: Sequence[int], field_name: str) -> tuple[int, ...]:
    if isinstance(values, str | bytes):
        raise HillclimbARViewError(
            "invalid_sequence",
            f"Field {field_name!r} must be a sequence of integers",
        )
    out: list[int] = []
    seen: set[int] = set()
    for item in values:
        if isinstance(item, bool) or not isinstance(item, int):
            raise HillclimbARViewError(
                "invalid_integer",
                f"Field {field_name}[] must be an integer, got {item!r}",
            )
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _short_digest(digest: str | None, chars: int = 10) -> str:
    if not digest:
        return "none"
    return digest[:chars]


def _fmt_float(value: float | None, *, signed: bool = False, precision: int = 4) -> str:
    if value is None:
        return "?"
    if signed:
        return f"{value:+.{precision}f}"
    return f"{value:.{precision}f}"


def _truncate_line(text: str, width: int) -> str:
    clean = _sanitize_text(text)
    if len(clean) <= width:
        return clean
    if width <= 1:
        return clean[:width]
    return clean[: width - 1] + "…"


def _wrap_block(text: str, width: int, *, indent: str = "") -> list[str]:
    clean = _sanitize_text(text)
    usable = max(8, width - len(indent))
    if not clean:
        return [indent] if indent else []
    wrapped = textwrap.wrap(
        clean,
        width=usable,
        break_long_words=True,
        break_on_hyphens=False,
    )
    return [f"{indent}{line}"[:width] for line in wrapped]


# ---------------------------------------------------------------------------
# Typed errors and enumerations
# ---------------------------------------------------------------------------


class HillclimbARViewError(ValueError):
    """Base fail-closed validation error for Hillclimb AR view models and specs."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class AttemptScopeMismatchError(HillclimbARViewError):
    """Raised when a side-panel review/blocker or selection violates strict attempt-ID scoping."""

    def __init__(
        self,
        detail: str,
        *,
        attempt_id: str | None = None,
        known_attempt_ids: Sequence[str] = (),
    ) -> None:
        self.attempt_id = attempt_id
        self.known_attempt_ids = tuple(sorted(set(known_attempt_ids)))
        super().__init__("attempt_scope_mismatch", detail)


class SliceMismatchReason(StrEnum):
    """Typed reasons why cross-worker comparison refuses to compare candidates."""

    EMPTY_CANDIDATES = "empty_candidates"
    SLICE_ID_MISMATCH = "slice_id_mismatch"
    DATASET_ID_MISMATCH = "dataset_id_mismatch"
    SPLIT_MISMATCH = "split_mismatch"
    EVALUATOR_DIGEST_MISMATCH = "evaluator_digest_mismatch"
    CASE_SET_MISMATCH = "case_set_mismatch"
    SEED_SET_MISMATCH = "seed_set_mismatch"
    MULTIPLE_MISMATCHES = "multiple_slice_mismatches"


class EvaluationSliceMismatchError(HillclimbARViewError):
    """Raised when comparing candidates evaluated on different evaluation slices or datasets."""

    def __init__(
        self,
        reason: SliceMismatchReason,
        detail: str,
        *,
        baseline_slice: EvaluationSlice | None = None,
        candidate_slice: EvaluationSlice | None = None,
        mismatched_fields: Sequence[str] = (),
    ) -> None:
        self.reason = reason
        self.baseline_slice = baseline_slice
        self.candidate_slice = candidate_slice
        self.mismatched_fields = tuple(mismatched_fields)
        super().__init__(reason.value, detail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "reason": self.reason.value,
            "detail": self.detail,
            "mismatched_fields": list(self.mismatched_fields),
            "baseline_slice": self.baseline_slice.to_dict() if self.baseline_slice else None,
            "candidate_slice": self.candidate_slice.to_dict() if self.candidate_slice else None,
        }


class AttemptDecision(StrEnum):
    """Decision state for an autoresearch experiment attempt."""

    KEEP = "keep"
    REJECT = "reject"
    RERUN = "rerun"
    PENDING = "pending"


_COMMITTED_DECISIONS = frozenset(
    {AttemptDecision.KEEP, AttemptDecision.REJECT, AttemptDecision.RERUN}
)


class ExperimentStatus(StrEnum):
    """Execution status of a running or historical autoresearch experiment."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


class SidePanelNoteKind(StrEnum):
    """Category of a side-panel review, blocker, critique, or recommendation."""

    REVIEW = "review"
    BLOCKER = "blocker"
    CRITIQUE = "critique"
    RECOMMENDATION = "recommendation"
    WARNING = "warning"


class SidePanelSeverity(StrEnum):
    """Severity level for side-panel items and attributions."""

    INFO = "info"
    WARNING = "warning"
    BLOCKER = "blocker"
    CRITICAL = "critical"


class WorkerStatus(StrEnum):
    """Lifecycle status of an autoresearch swarm worker lane."""

    ACTIVE = "active"
    RUNNING = "running"
    IDLE = "idle"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    LATE = "late"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttributionActorKind(StrEnum):
    """Actor category behind a swarm side-panel finding or disagreement position."""

    WORKER = "worker"
    SIDE_AGENT = "side_agent"
    VERIFIER = "verifier"
    COORDINATOR = "coordinator"
    CRITIC = "critic"


class ConflictResolutionStatus(StrEnum):
    """Resolution state of a swarm disagreement / conflict reconciliation card."""

    OPEN = "open"
    RECONCILED = "reconciled"
    DEFERRED = "deferred"
    ESCALATED = "escalated"


# ---------------------------------------------------------------------------
# Shared domain primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EvaluationSlice:
    """Identifies the exact evaluation slice/dataset contract for comparable scores."""

    slice_id: str
    dataset_id: str
    split: str = "dev"
    evaluator_digest: str | None = None
    case_ids: tuple[str, ...] = ()
    seeds: tuple[int, ...] = ()
    sample_count: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "slice_id", _require_non_empty(self.slice_id, "slice_id"))
        object.__setattr__(self, "dataset_id", _require_non_empty(self.dataset_id, "dataset_id"))
        object.__setattr__(self, "split", _require_non_empty(self.split, "split"))
        if self.evaluator_digest is not None:
            object.__setattr__(
                self,
                "evaluator_digest",
                _require_sha256(self.evaluator_digest, "evaluator_digest"),
            )
        normalized_cases = _normalize_str_tuple(self.case_ids, "case_ids")
        object.__setattr__(self, "case_ids", normalized_cases)
        normalized_seeds = _normalize_int_tuple(self.seeds, "seeds")
        object.__setattr__(self, "seeds", normalized_seeds)
        if self.sample_count is not None:
            _require_non_neg_int(self.sample_count, "sample_count")
            if normalized_cases and self.sample_count != len(normalized_cases):
                raise HillclimbARViewError(
                    "sample_count_mismatch",
                    f"sample_count ({self.sample_count}) does not match len(case_ids) ({len(normalized_cases)})",
                )

    def signature_sha256(self) -> str:
        """Deterministic content hash over the canonical slice identity."""
        return canonical_sha256(
            {
                "slice_id": self.slice_id,
                "dataset_id": self.dataset_id,
                "split": self.split,
                "evaluator_digest": self.evaluator_digest,
                "case_ids": sorted(self.case_ids),
                "seeds": sorted(self.seeds),
            }
        )

    def assert_compatible(self, other: EvaluationSlice, *, context: str = "") -> None:
        """Fail closed with ``EvaluationSliceMismatchError`` if ``other`` is not the exact same slice."""
        if not isinstance(other, EvaluationSlice):
            raise HillclimbARViewError(
                "invalid_slice",
                f"Expected EvaluationSlice, got {type(other).__name__}",
            )
        mismatches: list[tuple[SliceMismatchReason, str, str]] = []
        if self.slice_id != other.slice_id:
            mismatches.append(
                (
                    SliceMismatchReason.SLICE_ID_MISMATCH,
                    "slice_id",
                    f"slice_id {self.slice_id!r} != {other.slice_id!r}",
                )
            )
        if self.dataset_id != other.dataset_id:
            mismatches.append(
                (
                    SliceMismatchReason.DATASET_ID_MISMATCH,
                    "dataset_id",
                    f"dataset_id {self.dataset_id!r} != {other.dataset_id!r}",
                )
            )
        if self.split != other.split:
            mismatches.append(
                (
                    SliceMismatchReason.SPLIT_MISMATCH,
                    "split",
                    f"split {self.split!r} != {other.split!r}",
                )
            )
        if self.evaluator_digest != other.evaluator_digest:
            mismatches.append(
                (
                    SliceMismatchReason.EVALUATOR_DIGEST_MISMATCH,
                    "evaluator_digest",
                    f"evaluator_digest {self.evaluator_digest!r} != {other.evaluator_digest!r}",
                )
            )
        if frozenset(self.case_ids) != frozenset(other.case_ids):
            mismatches.append(
                (
                    SliceMismatchReason.CASE_SET_MISMATCH,
                    "case_ids",
                    f"case_ids differ ({len(self.case_ids)} vs {len(other.case_ids)})",
                )
            )
        if frozenset(self.seeds) != frozenset(other.seeds):
            mismatches.append(
                (
                    SliceMismatchReason.SEED_SET_MISMATCH,
                    "seeds",
                    f"seeds {sorted(self.seeds)!r} != {sorted(other.seeds)!r}",
                )
            )
        if mismatches:
            reason = (
                mismatches[0][0]
                if len(mismatches) == 1
                else SliceMismatchReason.MULTIPLE_MISMATCHES
            )
            prefix = f"{context}: " if context else ""
            detail = prefix + "; ".join(msg for _, _, msg in mismatches)
            raise EvaluationSliceMismatchError(
                reason,
                detail,
                baseline_slice=self,
                candidate_slice=other,
                mismatched_fields=tuple(field for _, field, _ in mismatches),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "slice_id": self.slice_id,
            "dataset_id": self.dataset_id,
            "split": self.split,
            "evaluator_digest": self.evaluator_digest,
            "case_ids": list(self.case_ids),
            "seeds": list(self.seeds),
            "sample_count": self.sample_count if self.sample_count is not None else len(self.case_ids) or None,
            "signature_sha256": self.signature_sha256(),
        }


@dataclass(frozen=True, slots=True)
class BaselineComparison:
    """Comparison of an attempt's measured score against its reference baseline."""

    baseline_id: str
    metric_name: str
    baseline_score: float
    candidate_score: float
    evaluation_slice: EvaluationSlice | None = None
    higher_is_better: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "baseline_id", _require_non_empty(self.baseline_id, "baseline_id"))
        object.__setattr__(self, "metric_name", _require_non_empty(self.metric_name, "metric_name"))
        object.__setattr__(
            self,
            "baseline_score",
            _require_finite_float(self.baseline_score, "baseline_score"),
        )
        object.__setattr__(
            self,
            "candidate_score",
            _require_finite_float(self.candidate_score, "candidate_score"),
        )
        if not isinstance(self.higher_is_better, bool):
            raise HillclimbARViewError("invalid_type", "higher_is_better must be bool")

    @property
    def delta(self) -> float:
        return self.candidate_score - self.baseline_score

    @property
    def relative_delta_pct(self) -> float | None:
        if abs(self.baseline_score) <= _EPSILON:
            return None
        return (self.delta / abs(self.baseline_score)) * 100.0

    @property
    def improved(self) -> bool:
        if self.higher_is_better:
            return self.delta > _EPSILON
        return self.delta < -_EPSILON

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_id": self.baseline_id,
            "metric_name": self.metric_name,
            "baseline_score": self.baseline_score,
            "candidate_score": self.candidate_score,
            "delta": self.delta,
            "relative_delta_pct": self.relative_delta_pct,
            "improved": self.improved,
            "higher_is_better": self.higher_is_better,
            "evaluation_slice": self.evaluation_slice.to_dict() if self.evaluation_slice else None,
        }


@dataclass(frozen=True, slots=True)
class PredictionObservationPair:
    """Pairs an experiment's pre-run prediction with its verified observed measurement."""

    metric_name: str
    predicted_value: float
    observed_value: float
    unit: str = ""
    baseline_value: float | None = None
    confidence: float | None = None
    higher_is_better: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "metric_name", _require_non_empty(self.metric_name, "metric_name"))
        object.__setattr__(
            self,
            "predicted_value",
            _require_finite_float(self.predicted_value, "predicted_value"),
        )
        object.__setattr__(
            self,
            "observed_value",
            _require_finite_float(self.observed_value, "observed_value"),
        )
        object.__setattr__(self, "unit", _sanitize_text(self.unit) if isinstance(self.unit, str) else "")
        if self.baseline_value is not None:
            object.__setattr__(
                self,
                "baseline_value",
                _require_finite_float(self.baseline_value, "baseline_value"),
            )
        if self.confidence is not None:
            object.__setattr__(
                self,
                "confidence",
                _require_finite_float(self.confidence, "confidence", minimum=0.0, maximum=1.0),
            )
        if not isinstance(self.higher_is_better, bool):
            raise HillclimbARViewError("invalid_type", "higher_is_better must be bool")

    @property
    def delta(self) -> float:
        """Signed prediction-vs-observation delta (``observed_value - predicted_value``)."""
        return self.observed_value - self.predicted_value

    @property
    def error(self) -> float:
        """Alias for ``delta`` (``observed_value - predicted_value``)."""
        return self.delta

    @property
    def abs_error(self) -> float:
        return abs(self.delta)

    @property
    def surprise_direction(self) -> str:
        if abs(self.delta) <= _EPSILON:
            return "on_target"
        return "above_prediction" if self.delta > 0.0 else "below_prediction"

    @property
    def direction_matched(self) -> bool | None:
        if self.baseline_value is None:
            return None
        pred_shift = self.predicted_value - self.baseline_value
        obs_shift = self.observed_value - self.baseline_value
        if abs(pred_shift) <= _EPSILON and abs(obs_shift) <= _EPSILON:
            return True
        if abs(pred_shift) <= _EPSILON or abs(obs_shift) <= _EPSILON:
            return False
        return (pred_shift > 0.0) == (obs_shift > 0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "predicted_value": self.predicted_value,
            "observed_value": self.observed_value,
            "delta": self.delta,
            "abs_error": self.abs_error,
            "surprise_direction": self.surprise_direction,
            "direction_matched": self.direction_matched,
            "baseline_value": self.baseline_value,
            "confidence": self.confidence,
            "unit": self.unit,
            "higher_is_better": self.higher_is_better,
        }


@dataclass(frozen=True, slots=True)
class ArtifactDiffRef:
    """Reference to an experiment's code/policy diff or artifact bundle."""

    ref_id: str
    path: str
    diff_sha256: str | None = None
    summary: str = ""
    lines_added: int | None = None
    lines_removed: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "ref_id", _require_non_empty(self.ref_id, "ref_id"))
        object.__setattr__(self, "path", _require_non_empty(self.path, "path"))
        if self.diff_sha256 is not None:
            object.__setattr__(
                self,
                "diff_sha256",
                _require_sha256(self.diff_sha256, "diff_sha256"),
            )
        object.__setattr__(self, "summary", _sanitize_text(self.summary))
        if self.lines_added is not None:
            _require_non_neg_int(self.lines_added, "lines_added")
        if self.lines_removed is not None:
            _require_non_neg_int(self.lines_removed, "lines_removed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "path": self.path,
            "diff_sha256": self.diff_sha256,
            "summary": self.summary,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
        }


# ---------------------------------------------------------------------------
# SUB-323: Hillclimb AR-Single View Model, Glyph Spec, and TUI Renderer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ActiveHypothesis:
    """Current working hypothesis under test in a single-lane AR session."""

    hypothesis_id: str
    statement: str
    rationale: str = ""
    target_metric: str = "score"
    expected_delta: float | None = None
    created_at: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "hypothesis_id", _require_non_empty(self.hypothesis_id, "hypothesis_id")
        )
        object.__setattr__(self, "statement", _require_non_empty(self.statement, "statement"))
        object.__setattr__(self, "rationale", _sanitize_text(self.rationale))
        object.__setattr__(
            self, "target_metric", _require_non_empty(self.target_metric, "target_metric")
        )
        if self.expected_delta is not None:
            object.__setattr__(
                self,
                "expected_delta",
                _require_finite_float(self.expected_delta, "expected_delta"),
            )
        object.__setattr__(self, "created_at", _optional_text(self.created_at, "created_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "statement": self.statement,
            "rationale": self.rationale,
            "target_metric": self.target_metric,
            "expected_delta": self.expected_delta,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class RunningExperiment:
    """Currently executing experiment attempt in a single-lane AR session."""

    attempt_id: str
    hypothesis_id: str
    status: ExperimentStatus = ExperimentStatus.RUNNING
    stage: str = "evaluating"
    progress_done: int = 0
    progress_total: int | None = None
    started_at: str | None = None
    elapsed_seconds: float | None = None
    predicted_metric: str | None = None
    predicted_value: float | None = None
    evaluation_slice: EvaluationSlice | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "attempt_id", _require_non_empty(self.attempt_id, "attempt_id"))
        object.__setattr__(
            self, "hypothesis_id", _require_non_empty(self.hypothesis_id, "hypothesis_id")
        )
        if not isinstance(self.status, ExperimentStatus):
            object.__setattr__(self, "status", ExperimentStatus(self.status))
        object.__setattr__(self, "stage", _require_non_empty(self.stage, "stage"))
        _require_non_neg_int(self.progress_done, "progress_done")
        if self.progress_total is not None:
            _require_non_neg_int(self.progress_total, "progress_total")
            if self.progress_done > self.progress_total:
                raise HillclimbARViewError(
                    "invalid_progress",
                    f"progress_done ({self.progress_done}) exceeds progress_total ({self.progress_total})",
                )
        object.__setattr__(self, "started_at", _optional_text(self.started_at, "started_at"))
        if self.elapsed_seconds is not None:
            object.__setattr__(
                self,
                "elapsed_seconds",
                _require_finite_float(self.elapsed_seconds, "elapsed_seconds", minimum=0.0),
            )
        object.__setattr__(
            self,
            "predicted_metric",
            _optional_text(self.predicted_metric, "predicted_metric"),
        )
        if self.predicted_value is not None:
            object.__setattr__(
                self,
                "predicted_value",
                _require_finite_float(self.predicted_value, "predicted_value"),
            )

    @property
    def progress_ratio(self) -> float | None:
        if self.progress_total is None or self.progress_total == 0:
            return None
        return self.progress_done / self.progress_total

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "hypothesis_id": self.hypothesis_id,
            "status": self.status.value,
            "stage": self.stage,
            "progress_done": self.progress_done,
            "progress_total": self.progress_total,
            "progress_ratio": self.progress_ratio,
            "started_at": self.started_at,
            "elapsed_seconds": self.elapsed_seconds,
            "predicted_metric": self.predicted_metric,
            "predicted_value": self.predicted_value,
            "evaluation_slice": self.evaluation_slice.to_dict() if self.evaluation_slice else None,
        }


@dataclass(frozen=True, slots=True)
class CommittedDecision:
    """Last committed keep / reject / rerun decision bound to verifier evidence."""

    attempt_id: str
    decision: AttemptDecision
    rationale: str
    decided_at: str
    verifier_evidence_digest: str
    decided_by: str = "researcher"

    def __post_init__(self) -> None:
        object.__setattr__(self, "attempt_id", _require_non_empty(self.attempt_id, "attempt_id"))
        decision = (
            self.decision
            if isinstance(self.decision, AttemptDecision)
            else AttemptDecision(self.decision)
        )
        if decision not in _COMMITTED_DECISIONS:
            raise HillclimbARViewError(
                "uncommitted_decision",
                f"CommittedDecision requires keep/reject/rerun, got {decision.value!r}",
            )
        object.__setattr__(self, "decision", decision)
        object.__setattr__(self, "rationale", _require_non_empty(self.rationale, "rationale"))
        object.__setattr__(self, "decided_at", _require_non_empty(self.decided_at, "decided_at"))
        object.__setattr__(
            self,
            "verifier_evidence_digest",
            _require_sha256(self.verifier_evidence_digest, "verifier_evidence_digest"),
        )
        object.__setattr__(self, "decided_by", _require_non_empty(self.decided_by, "decided_by"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "decision": self.decision.value,
            "rationale": self.rationale,
            "decided_at": self.decided_at,
            "verifier_evidence_digest": self.verifier_evidence_digest,
            "decided_by": self.decided_by,
        }


@dataclass(frozen=True, slots=True)
class AttemptSidePanelItem:
    """Side-panel review or blocker tied strictly to one exact attempt ID."""

    item_id: str
    attempt_id: str
    kind: SidePanelNoteKind
    severity: SidePanelSeverity
    author: str
    summary: str
    detail: str = ""
    evidence_digest: str | None = None
    created_at: str | None = None
    resolved: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", _require_non_empty(self.item_id, "item_id"))
        object.__setattr__(self, "attempt_id", _require_non_empty(self.attempt_id, "attempt_id"))
        if not isinstance(self.kind, SidePanelNoteKind):
            object.__setattr__(self, "kind", SidePanelNoteKind(self.kind))
        if not isinstance(self.severity, SidePanelSeverity):
            object.__setattr__(self, "severity", SidePanelSeverity(self.severity))
        object.__setattr__(self, "author", _require_non_empty(self.author, "author"))
        object.__setattr__(self, "summary", _require_non_empty(self.summary, "summary"))
        object.__setattr__(self, "detail", _sanitize_text(self.detail))
        if self.evidence_digest is not None:
            object.__setattr__(
                self,
                "evidence_digest",
                _require_sha256(self.evidence_digest, "evidence_digest"),
            )
        object.__setattr__(self, "created_at", _optional_text(self.created_at, "created_at"))
        if not isinstance(self.resolved, bool):
            raise HillclimbARViewError("invalid_type", "resolved must be bool")

    @property
    def is_blocker(self) -> bool:
        return (
            self.kind is SidePanelNoteKind.BLOCKER
            or self.severity in (SidePanelSeverity.BLOCKER, SidePanelSeverity.CRITICAL)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "attempt_id": self.attempt_id,
            "kind": self.kind.value,
            "severity": self.severity.value,
            "is_blocker": self.is_blocker,
            "author": self.author,
            "summary": self.summary,
            "detail": self.detail,
            "evidence_digest": self.evidence_digest,
            "created_at": self.created_at,
            "resolved": self.resolved,
        }


@dataclass(frozen=True, slots=True)
class ResearchLogEntry:
    """One chronological attempt in the AR-Single research log."""

    attempt_id: str
    sequence_index: int
    timestamp: str
    hypothesis_id: str
    hypothesis_summary: str
    decision: AttemptDecision
    baseline_comparison: BaselineComparison
    prediction_observation: PredictionObservationPair
    artifact_ref: ArtifactDiffRef
    verifier_evidence_digest: str
    decision_rationale: str = ""
    additional_predictions: tuple[PredictionObservationPair, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "attempt_id", _require_non_empty(self.attempt_id, "attempt_id"))
        _require_non_neg_int(self.sequence_index, "sequence_index")
        object.__setattr__(self, "timestamp", _require_non_empty(self.timestamp, "timestamp"))
        object.__setattr__(
            self, "hypothesis_id", _require_non_empty(self.hypothesis_id, "hypothesis_id")
        )
        object.__setattr__(
            self,
            "hypothesis_summary",
            _require_non_empty(self.hypothesis_summary, "hypothesis_summary"),
        )
        if not isinstance(self.decision, AttemptDecision):
            object.__setattr__(self, "decision", AttemptDecision(self.decision))
        if not isinstance(self.baseline_comparison, BaselineComparison):
            raise HillclimbARViewError(
                "invalid_type", "baseline_comparison must be a BaselineComparison"
            )
        if not isinstance(self.prediction_observation, PredictionObservationPair):
            raise HillclimbARViewError(
                "invalid_type", "prediction_observation must be a PredictionObservationPair"
            )
        if not isinstance(self.artifact_ref, ArtifactDiffRef):
            raise HillclimbARViewError("invalid_type", "artifact_ref must be an ArtifactDiffRef")
        object.__setattr__(
            self,
            "verifier_evidence_digest",
            _require_sha256(self.verifier_evidence_digest, "verifier_evidence_digest"),
        )
        object.__setattr__(self, "decision_rationale", _sanitize_text(self.decision_rationale))
        extra = tuple(self.additional_predictions)
        if any(not isinstance(pair, PredictionObservationPair) for pair in extra):
            raise HillclimbARViewError(
                "invalid_type",
                "additional_predictions must contain PredictionObservationPair instances",
            )
        object.__setattr__(self, "additional_predictions", extra)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "sequence_index": self.sequence_index,
            "timestamp": self.timestamp,
            "hypothesis_id": self.hypothesis_id,
            "hypothesis_summary": self.hypothesis_summary,
            "decision": self.decision.value,
            "decision_rationale": self.decision_rationale,
            "baseline_comparison": self.baseline_comparison.to_dict(),
            "prediction_observation": self.prediction_observation.to_dict(),
            "additional_predictions": [pair.to_dict() for pair in self.additional_predictions],
            "artifact_ref": self.artifact_ref.to_dict(),
            "verifier_evidence_digest": self.verifier_evidence_digest,
        }


@dataclass(frozen=True, slots=True)
class ARSingleViewModel:
    """First-class view model for Hillclimb AR-Single (SUB-323)."""

    run_id: str
    active_hypothesis: ActiveHypothesis | None = None
    running_experiment: RunningExperiment | None = None
    last_committed_decision: CommittedDecision | None = None
    research_log: tuple[ResearchLogEntry, ...] = ()
    side_panel_items: tuple[AttemptSidePanelItem, ...] = ()
    selected_attempt_id: str | None = None
    incumbent_id: str | None = None
    incumbent_score: float | None = None
    lifecycle: str = "running"

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _require_non_empty(self.run_id, "run_id"))
        object.__setattr__(self, "lifecycle", _require_non_empty(self.lifecycle, "lifecycle"))
        object.__setattr__(self, "incumbent_id", _optional_text(self.incumbent_id, "incumbent_id"))
        if self.incumbent_score is not None:
            object.__setattr__(
                self,
                "incumbent_score",
                _require_finite_float(self.incumbent_score, "incumbent_score"),
            )

        log_entries = tuple(self.research_log)
        seen_attempts: set[str] = set()
        for entry in log_entries:
            if not isinstance(entry, ResearchLogEntry):
                raise HillclimbARViewError(
                    "invalid_type", "research_log must contain ResearchLogEntry instances"
                )
            if entry.attempt_id in seen_attempts:
                raise HillclimbARViewError(
                    "duplicate_attempt_id",
                    f"Duplicate attempt_id {entry.attempt_id!r} in research_log",
                )
            seen_attempts.add(entry.attempt_id)

        sorted_log = tuple(
            sorted(log_entries, key=lambda e: (e.sequence_index, e.timestamp, e.attempt_id))
        )
        object.__setattr__(self, "research_log", sorted_log)

        known = set(seen_attempts)
        if self.running_experiment is not None:
            known.add(self.running_experiment.attempt_id)
        if self.last_committed_decision is not None:
            known.add(self.last_committed_decision.attempt_id)

        panel_items = tuple(self.side_panel_items)
        for item in panel_items:
            if not isinstance(item, AttemptSidePanelItem):
                raise HillclimbARViewError(
                    "invalid_type", "side_panel_items must contain AttemptSidePanelItem instances"
                )
            if item.attempt_id not in known:
                raise AttemptScopeMismatchError(
                    f"Side-panel item {item.item_id!r} references unknown attempt_id {item.attempt_id!r}",
                    attempt_id=item.attempt_id,
                    known_attempt_ids=tuple(known),
                )
        object.__setattr__(self, "side_panel_items", panel_items)

        selected = _optional_text(self.selected_attempt_id, "selected_attempt_id")
        if selected is not None and selected not in known:
            raise AttemptScopeMismatchError(
                f"selected_attempt_id {selected!r} is not present in AR-Single view attempts",
                attempt_id=selected,
                known_attempt_ids=tuple(known),
            )
        object.__setattr__(self, "selected_attempt_id", selected)

    def known_attempt_ids(self) -> frozenset[str]:
        ids = {entry.attempt_id for entry in self.research_log}
        if self.running_experiment is not None:
            ids.add(self.running_experiment.attempt_id)
        if self.last_committed_decision is not None:
            ids.add(self.last_committed_decision.attempt_id)
        return frozenset(ids)

    def effective_selected_attempt_id(self) -> str | None:
        if self.selected_attempt_id is not None:
            return self.selected_attempt_id
        if self.running_experiment is not None:
            return self.running_experiment.attempt_id
        if self.research_log:
            return self.research_log[-1].attempt_id
        if self.last_committed_decision is not None:
            return self.last_committed_decision.attempt_id
        return None

    def select_attempt(self, attempt_id: str) -> ARSingleViewModel:
        """Return a new view model strictly scoped to ``attempt_id``."""
        target = _require_non_empty(attempt_id, "attempt_id")
        known = self.known_attempt_ids()
        if target not in known:
            raise AttemptScopeMismatchError(
                f"Cannot select unknown attempt_id {target!r}",
                attempt_id=target,
                known_attempt_ids=tuple(known),
            )
        return ARSingleViewModel(
            run_id=self.run_id,
            active_hypothesis=self.active_hypothesis,
            running_experiment=self.running_experiment,
            last_committed_decision=self.last_committed_decision,
            research_log=self.research_log,
            side_panel_items=self.side_panel_items,
            selected_attempt_id=target,
            incumbent_id=self.incumbent_id,
            incumbent_score=self.incumbent_score,
            lifecycle=self.lifecycle,
        )

    def scoped_side_panel_items(
        self,
        attempt_id: str | None = None,
        *,
        strict: bool = True,
    ) -> tuple[AttemptSidePanelItem, ...]:
        """Return ONLY side-panel reviews/blockers tied strictly to ``attempt_id``."""
        target = (
            _require_non_empty(attempt_id, "attempt_id")
            if attempt_id is not None
            else self.effective_selected_attempt_id()
        )
        if target is None:
            return ()
        known = self.known_attempt_ids()
        if strict and target not in known:
            raise AttemptScopeMismatchError(
                f"Attempt {target!r} is outside this AR-Single view scope",
                attempt_id=target,
                known_attempt_ids=tuple(known),
            )
        return tuple(item for item in self.side_panel_items if item.attempt_id == target)

    def scoped_blockers(
        self,
        attempt_id: str | None = None,
        *,
        unresolved_only: bool = True,
        strict: bool = True,
    ) -> tuple[AttemptSidePanelItem, ...]:
        """Return blockers strictly scoped to ``attempt_id``."""
        items = self.scoped_side_panel_items(attempt_id, strict=strict)
        return tuple(
            item
            for item in items
            if item.is_blocker and (not unresolved_only or not item.resolved)
        )

    def prediction_accuracy_summary(self) -> dict[str, Any]:
        """Aggregate prediction-vs-observation calibration metrics across chronological attempts."""
        pairs = [entry.prediction_observation for entry in self.research_log]
        decisions = {d.value: 0 for d in AttemptDecision}
        for entry in self.research_log:
            decisions[entry.decision.value] += 1
        if not pairs:
            return {
                "attempt_count": 0,
                "mean_abs_error": None,
                "mean_signed_delta": None,
                "direction_hit_rate": None,
                "decision_counts": decisions,
            }
        abs_errors = [pair.abs_error for pair in pairs]
        signed_deltas = [pair.delta for pair in pairs]
        dir_checks = [pair.direction_matched for pair in pairs if pair.direction_matched is not None]
        hit_rate = (
            sum(1 for ok in dir_checks if ok) / len(dir_checks) if dir_checks else None
        )
        return {
            "attempt_count": len(pairs),
            "mean_abs_error": sum(abs_errors) / len(abs_errors),
            "mean_signed_delta": sum(signed_deltas) / len(signed_deltas),
            "direction_hit_rate": hit_rate,
            "decision_counts": decisions,
        }

    def to_dict(self) -> dict[str, Any]:
        selected = self.effective_selected_attempt_id()
        scoped_items = self.scoped_side_panel_items(selected, strict=False)
        return {
            "run_id": self.run_id,
            "lifecycle": self.lifecycle,
            "incumbent_id": self.incumbent_id,
            "incumbent_score": self.incumbent_score,
            "selected_attempt_id": selected,
            "active_hypothesis": self.active_hypothesis.to_dict() if self.active_hypothesis else None,
            "running_experiment": self.running_experiment.to_dict() if self.running_experiment else None,
            "last_committed_decision": (
                self.last_committed_decision.to_dict() if self.last_committed_decision else None
            ),
            "research_log": [entry.to_dict() for entry in self.research_log],
            "scoped_side_panel_items": [item.to_dict() for item in scoped_items],
            "prediction_accuracy": self.prediction_accuracy_summary(),
        }

    def content_sha256(self) -> str:
        return canonical_sha256(self.to_dict())


def build_ar_single_view(
    *,
    run_id: str,
    active_hypothesis: ActiveHypothesis | None = None,
    running_experiment: RunningExperiment | None = None,
    last_committed_decision: CommittedDecision | None = None,
    research_log: Sequence[ResearchLogEntry] = (),
    side_panel_items: Sequence[AttemptSidePanelItem] = (),
    selected_attempt_id: str | None = None,
    incumbent_id: str | None = None,
    incumbent_score: float | None = None,
    lifecycle: str = "running",
) -> ARSingleViewModel:
    """Build a validated ``ARSingleViewModel``, auto-deriving last committed decision when omitted."""
    ordered_log = tuple(
        sorted(research_log, key=lambda e: (e.sequence_index, e.timestamp, e.attempt_id))
    )
    resolved_decision = last_committed_decision
    if resolved_decision is None:
        for entry in reversed(ordered_log):
            if entry.decision in _COMMITTED_DECISIONS:
                resolved_decision = CommittedDecision(
                    attempt_id=entry.attempt_id,
                    decision=entry.decision,
                    rationale=entry.decision_rationale or entry.hypothesis_summary,
                    decided_at=entry.timestamp,
                    verifier_evidence_digest=entry.verifier_evidence_digest,
                )
                break
    return ARSingleViewModel(
        run_id=run_id,
        active_hypothesis=active_hypothesis,
        running_experiment=running_experiment,
        last_committed_decision=resolved_decision,
        research_log=ordered_log,
        side_panel_items=tuple(side_panel_items),
        selected_attempt_id=selected_attempt_id,
        incumbent_id=incumbent_id,
        incumbent_score=incumbent_score,
        lifecycle=lifecycle,
    )


def build_ar_single_glyph_spec(
    view: ARSingleViewModel,
    *,
    selected_attempt_id: str | None = None,
    stale_after_ms: int = 5000,
) -> dict[str, Any]:
    """Build a deterministic custom Glyph JSON view spec for Hillclimb AR-Single (SUB-323).

    Includes a chronological ``prediction_vs_observation`` chart comparing predictions
    against verified observations across attempts, the linked research log table, and a
    side-panel block strictly scoped to ``selected_attempt_id``.
    """
    if not isinstance(view, ARSingleViewModel):
        raise HillclimbARViewError("invalid_type", "view must be an ARSingleViewModel")
    _require_non_neg_int(stale_after_ms, "stale_after_ms")
    if stale_after_ms < 1:
        raise HillclimbARViewError("invalid_stale_after_ms", "stale_after_ms must be >= 1")

    scoped_attempt = (
        _require_non_empty(selected_attempt_id, "selected_attempt_id")
        if selected_attempt_id is not None
        else view.effective_selected_attempt_id()
    )
    scoped_items = view.scoped_side_panel_items(scoped_attempt, strict=True)
    scoped_reviews = [item.to_dict() for item in scoped_items if not item.is_blocker]
    scoped_blockers = [item.to_dict() for item in scoped_items if item.is_blocker]

    pvo_points: list[dict[str, Any]] = []
    log_rows: list[dict[str, Any]] = []
    for entry in view.research_log:
        pair = entry.prediction_observation
        base = entry.baseline_comparison
        pvo_points.append(
            {
                "sequence_index": entry.sequence_index,
                "attempt_id": entry.attempt_id,
                "timestamp": entry.timestamp,
                "metric_name": pair.metric_name,
                "predicted": pair.predicted_value,
                "observed": pair.observed_value,
                "delta": pair.delta,
                "abs_error": pair.abs_error,
                "baseline": base.baseline_score,
                "baseline_delta": base.delta,
                "direction_matched": pair.direction_matched,
                "surprise_direction": pair.surprise_direction,
                "decision": entry.decision.value,
                "artifact_ref_id": entry.artifact_ref.ref_id,
                "verifier_evidence_digest": entry.verifier_evidence_digest,
            }
        )
        log_rows.append(
            {
                "sequence_index": entry.sequence_index,
                "attempt_id": entry.attempt_id,
                "timestamp": entry.timestamp,
                "hypothesis_id": entry.hypothesis_id,
                "hypothesis_summary": entry.hypothesis_summary,
                "decision": entry.decision.value,
                "baseline_id": base.baseline_id,
                "metric_name": base.metric_name,
                "baseline_score": base.baseline_score,
                "observed_score": base.candidate_score,
                "baseline_delta": base.delta,
                "predicted_value": pair.predicted_value,
                "prediction_delta": pair.delta,
                "artifact_ref": entry.artifact_ref.to_dict(),
                "verifier_evidence_digest": entry.verifier_evidence_digest,
            }
        )

    accuracy = view.prediction_accuracy_summary()
    body: dict[str, Any] = {
        "schema_version": AR_SINGLE_GLYPH_SCHEMA,
        "view": AR_SINGLE_VIEW_ID,
        "stale_after_ms": stale_after_ms,
        "run_id": view.run_id,
        "lifecycle": view.lifecycle,
        "selected_attempt_id": scoped_attempt,
        "summary": {
            "incumbent_id": view.incumbent_id,
            "incumbent_score": view.incumbent_score,
            "total_attempts": len(view.research_log),
            "active_hypothesis_id": (
                view.active_hypothesis.hypothesis_id if view.active_hypothesis else None
            ),
            "running_attempt_id": (
                view.running_experiment.attempt_id if view.running_experiment else None
            ),
            "last_decision": (
                view.last_committed_decision.decision.value
                if view.last_committed_decision
                else None
            ),
            "prediction_accuracy": accuracy,
        },
        "active_hypothesis": view.active_hypothesis.to_dict() if view.active_hypothesis else None,
        "running_experiment": (
            view.running_experiment.to_dict() if view.running_experiment else None
        ),
        "last_committed_decision": (
            view.last_committed_decision.to_dict() if view.last_committed_decision else None
        ),
        "charts": [
            {
                "id": "prediction_vs_observation",
                "title": "Predictions vs Observations (Chronological Attempts)",
                "kind": "paired_series",
                "x_field": "sequence_index",
                "x_label": "Attempt",
                "y_label": (
                    view.research_log[0].prediction_observation.metric_name
                    if view.research_log
                    else (
                        view.active_hypothesis.target_metric
                        if view.active_hypothesis
                        else "metric"
                    )
                ),
                "series": [
                    {"id": "predicted", "label": "Predicted", "field": "predicted", "style": "dashed"},
                    {"id": "observed", "label": "Observed", "field": "observed", "style": "solid"},
                    {"id": "delta", "label": "Obs - Pred Delta", "field": "delta", "style": "bar"},
                    {"id": "baseline", "label": "Baseline", "field": "baseline", "style": "dotted"},
                ],
                "points": pvo_points,
                "summary": accuracy,
            }
        ],
        "tables": [
            {
                "id": "research_log",
                "title": "Chronological Research Log",
                "order": "chronological",
                "columns": [
                    "sequence_index",
                    "attempt_id",
                    "decision",
                    "baseline_delta",
                    "predicted_value",
                    "observed_score",
                    "prediction_delta",
                    "artifact_ref",
                    "verifier_evidence_digest",
                ],
                "rows": log_rows,
            }
        ],
        "side_panel": {
            "scoped_attempt_id": scoped_attempt,
            "strict_attempt_scope": True,
            "item_count": len(scoped_items),
            "blocker_count": len(scoped_blockers),
            "reviews": scoped_reviews,
            "blockers": scoped_blockers,
        },
    }
    body["spec_sha256"] = canonical_sha256(body)
    return body


def render_ar_single_tui(
    view: ARSingleViewModel,
    *,
    width: int = 80,
    selected_attempt_id: str | None = None,
    max_log_rows: int = 12,
    include_side_panel: bool = True,
) -> str:
    """Render a compact, width-aware TUI summary for Hillclimb AR-Single (SUB-323)."""
    if not isinstance(view, ARSingleViewModel):
        raise HillclimbARViewError("invalid_type", "view must be an ARSingleViewModel")
    cols = max(_MIN_TUI_WIDTH, int(width))
    _require_non_neg_int(max_log_rows, "max_log_rows")

    scoped_attempt = (
        _require_non_empty(selected_attempt_id, "selected_attempt_id")
        if selected_attempt_id is not None
        else view.effective_selected_attempt_id()
    )
    scoped_items = view.scoped_side_panel_items(scoped_attempt, strict=True)

    lines: list[str] = []
    rule = "-" * cols

    inc_part = (
        f"incumbent {view.incumbent_id}={_fmt_float(view.incumbent_score)}"
        if view.incumbent_id
        else "incumbent none"
    )
    lines.append(
        _truncate_line(
            f"HILLCLIMB AR-SINGLE | run={view.run_id} | {view.lifecycle.upper()} | {inc_part}",
            cols,
        )
    )
    lines.append(rule)

    # 1. Active hypothesis
    if view.active_hypothesis is not None:
        hyp = view.active_hypothesis
        exp_str = (
            f" (expected {_fmt_float(hyp.expected_delta, signed=True)} {hyp.target_metric})"
            if hyp.expected_delta is not None
            else f" (target {hyp.target_metric})"
        )
        lines.extend(_wrap_block(f"Hypothesis [{hyp.hypothesis_id}]: {hyp.statement}{exp_str}", cols))
        if hyp.rationale:
            lines.extend(_wrap_block(f"Rationale: {hyp.rationale}", cols, indent="  "))
    else:
        lines.append(_truncate_line("Hypothesis: (none active)", cols))

    # 2. Current running experiment
    if view.running_experiment is not None:
        exp = view.running_experiment
        prog = (
            f"{exp.progress_done}/{exp.progress_total}"
            if exp.progress_total is not None
            else str(exp.progress_done)
        )
        pred = (
            f" | pred {exp.predicted_metric or 'score'}={_fmt_float(exp.predicted_value)}"
            if exp.predicted_value is not None
            else ""
        )
        elapsed = f" | {exp.elapsed_seconds:.1f}s" if exp.elapsed_seconds is not None else ""
        lines.append(
            _truncate_line(
                f"Running [{exp.attempt_id}]: {exp.status.value.upper()} ({exp.stage}) {prog}{pred}{elapsed}",
                cols,
            )
        )
    else:
        lines.append(_truncate_line("Running: (idle)", cols))

    # 3. Last committed decision
    if view.last_committed_decision is not None:
        dec = view.last_committed_decision
        lines.extend(
            _wrap_block(
                f"Last Decision [{dec.attempt_id}]: {dec.decision.value.upper()} "
                f"| verifier={_short_digest(dec.verifier_evidence_digest)} | {dec.rationale}",
                cols,
            )
        )
    else:
        lines.append(_truncate_line("Last Decision: (none committed)", cols))

    # 4. Chronological research log
    lines.append(rule)
    acc = view.prediction_accuracy_summary()
    mae = _fmt_float(acc["mean_abs_error"]) if acc["mean_abs_error"] is not None else "?"
    lines.append(
        _truncate_line(
            f"Research Log ({len(view.research_log)} attempts, MAE={mae}):",
            cols,
        )
    )
    if not view.research_log:
        lines.append(_truncate_line("  (no attempts logged yet)", cols))
    else:
        visible = view.research_log[-max_log_rows:] if max_log_rows > 0 else ()
        for entry in visible:
            marker = ">" if entry.attempt_id == scoped_attempt else " "
            pair = entry.prediction_observation
            base = entry.baseline_comparison
            row = (
                f"{marker} #{entry.sequence_index} {entry.attempt_id} "
                f"[{entry.decision.value.upper()}] "
                f"base {_fmt_float(base.baseline_score)}->{_fmt_float(base.candidate_score)} "
                f"({_fmt_float(base.delta, signed=True)}) | "
                f"pred {_fmt_float(pair.predicted_value)} vs obs {_fmt_float(pair.observed_value)} "
                f"(Δ{_fmt_float(pair.delta, signed=True)}) | "
                f"ref={entry.artifact_ref.ref_id} | "
                f"ev={_short_digest(entry.verifier_evidence_digest)}"
            )
            lines.append(_truncate_line(row, cols))

    # 5. Scoped side panel tied strictly to selected attempt ID
    if include_side_panel:
        lines.append(rule)
        scope_label = scoped_attempt or "none"
        lines.append(_truncate_line(f"Side Panel [attempt={scope_label}]:", cols))
        if not scoped_items:
            lines.append(
                _truncate_line(f"  (no reviews or blockers for attempt {scope_label})", cols)
            )
        else:
            for item in scoped_items:
                tag = "BLOCKER" if item.is_blocker else item.kind.value.upper()
                resolved_tag = " RESOLVED" if item.resolved else ""
                ev_part = (
                    f" [ev={_short_digest(item.evidence_digest)}]" if item.evidence_digest else ""
                )
                lines.extend(
                    _wrap_block(
                        f"[{tag}{resolved_tag}] ({item.author}) {item.summary}{ev_part}",
                        cols,
                        indent="  ",
                    )
                )
                if item.detail:
                    lines.extend(_wrap_block(item.detail, cols, indent="    "))

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# SUB-324: Hillclimb AR-Swarm View Model, Cross-Worker Comparison, Glyph & TUI
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkerLane:
    """State of one worker lane in an autoresearch swarm (SUB-324)."""

    worker_id: str
    lane_name: str
    role: str = "worker"
    status: WorkerStatus = WorkerStatus.ACTIVE
    current_attempt_id: str | None = None
    current_hypothesis: str | None = None
    best_candidate_id: str | None = None
    best_score: float | None = None
    progress_done: int = 0
    progress_total: int | None = None
    heartbeat_age_seconds: float | None = None
    late_threshold_seconds: float = 300.0
    is_late: bool = False
    blocker_reason: str | None = None
    provider: str | None = None
    evaluation_slice: EvaluationSlice | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "worker_id", _require_non_empty(self.worker_id, "worker_id"))
        object.__setattr__(self, "lane_name", _require_non_empty(self.lane_name, "lane_name"))
        object.__setattr__(self, "role", _require_non_empty(self.role, "role"))
        status = (
            self.status if isinstance(self.status, WorkerStatus) else WorkerStatus(self.status)
        )
        object.__setattr__(self, "status", status)
        object.__setattr__(
            self,
            "current_attempt_id",
            _optional_text(self.current_attempt_id, "current_attempt_id"),
        )
        object.__setattr__(
            self,
            "current_hypothesis",
            _optional_text(self.current_hypothesis, "current_hypothesis"),
        )
        object.__setattr__(
            self,
            "best_candidate_id",
            _optional_text(self.best_candidate_id, "best_candidate_id"),
        )
        if self.best_score is not None:
            object.__setattr__(
                self, "best_score", _require_finite_float(self.best_score, "best_score")
            )
        _require_non_neg_int(self.progress_done, "progress_done")
        if self.progress_total is not None:
            _require_non_neg_int(self.progress_total, "progress_total")
            if self.progress_done > self.progress_total:
                raise HillclimbARViewError(
                    "invalid_progress",
                    f"Worker {self.worker_id!r} progress_done ({self.progress_done}) > progress_total ({self.progress_total})",
                )
        threshold = _require_finite_float(
            self.late_threshold_seconds,
            "late_threshold_seconds",
            minimum=_EPSILON,
        )
        object.__setattr__(self, "late_threshold_seconds", threshold)
        if self.heartbeat_age_seconds is not None:
            hb = _require_finite_float(
                self.heartbeat_age_seconds, "heartbeat_age_seconds", minimum=0.0
            )
            object.__setattr__(self, "heartbeat_age_seconds", hb)
        else:
            hb = None
        if not isinstance(self.is_late, bool):
            raise HillclimbARViewError("invalid_type", "is_late must be bool")
        computed_late = (
            self.is_late
            or status is WorkerStatus.LATE
            or (hb is not None and hb > threshold)
        )
        object.__setattr__(self, "is_late", computed_late)

        cleaned_blocker = _optional_text(self.blocker_reason, "blocker_reason")
        if status is WorkerStatus.BLOCKED and cleaned_blocker is None:
            raise HillclimbARViewError(
                "missing_blocker_reason",
                f"Blocked worker lane {self.worker_id!r} must specify a non-empty blocker_reason",
            )
        object.__setattr__(self, "blocker_reason", cleaned_blocker)
        object.__setattr__(self, "provider", _optional_text(self.provider, "provider"))

    @property
    def is_blocked(self) -> bool:
        return self.blocker_reason is not None or self.status is WorkerStatus.BLOCKED

    @property
    def needs_attention(self) -> bool:
        return self.is_blocked or self.is_late or self.status is WorkerStatus.FAILED

    def to_dict(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "lane_name": self.lane_name,
            "role": self.role,
            "status": self.status.value,
            "current_attempt_id": self.current_attempt_id,
            "current_hypothesis": self.current_hypothesis,
            "best_candidate_id": self.best_candidate_id,
            "best_score": self.best_score,
            "progress_done": self.progress_done,
            "progress_total": self.progress_total,
            "heartbeat_age_seconds": self.heartbeat_age_seconds,
            "late_threshold_seconds": self.late_threshold_seconds,
            "is_late": self.is_late,
            "is_blocked": self.is_blocked,
            "blocker_reason": self.blocker_reason,
            "needs_attention": self.needs_attention,
            "provider": self.provider,
            "evaluation_slice": self.evaluation_slice.to_dict() if self.evaluation_slice else None,
        }


@dataclass(frozen=True, slots=True)
class SharedIncumbent:
    """Current swarm-wide promoted incumbent bound to its evaluation slice and verifier digest."""

    candidate_id: str
    score: float
    metric_name: str
    origin_worker_id: str
    evaluation_slice: EvaluationSlice
    promoted_at: str
    verifier_evidence_digest: str
    parent_candidate_id: str | None = None
    delta_vs_parent: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "candidate_id", _require_non_empty(self.candidate_id, "candidate_id")
        )
        object.__setattr__(self, "score", _require_finite_float(self.score, "score"))
        object.__setattr__(self, "metric_name", _require_non_empty(self.metric_name, "metric_name"))
        object.__setattr__(
            self,
            "origin_worker_id",
            _require_non_empty(self.origin_worker_id, "origin_worker_id"),
        )
        if not isinstance(self.evaluation_slice, EvaluationSlice):
            raise HillclimbARViewError(
                "invalid_type", "evaluation_slice must be an EvaluationSlice"
            )
        object.__setattr__(
            self, "promoted_at", _require_non_empty(self.promoted_at, "promoted_at")
        )
        object.__setattr__(
            self,
            "verifier_evidence_digest",
            _require_sha256(self.verifier_evidence_digest, "verifier_evidence_digest"),
        )
        object.__setattr__(
            self,
            "parent_candidate_id",
            _optional_text(self.parent_candidate_id, "parent_candidate_id"),
        )
        if self.delta_vs_parent is not None:
            object.__setattr__(
                self,
                "delta_vs_parent",
                _require_finite_float(self.delta_vs_parent, "delta_vs_parent"),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "score": self.score,
            "metric_name": self.metric_name,
            "origin_worker_id": self.origin_worker_id,
            "evaluation_slice": self.evaluation_slice.to_dict(),
            "promoted_at": self.promoted_at,
            "verifier_evidence_digest": self.verifier_evidence_digest,
            "parent_candidate_id": self.parent_candidate_id,
            "delta_vs_parent": self.delta_vs_parent,
        }


@dataclass(frozen=True, slots=True)
class NextConsequentialDecision:
    """Next high-impact swarm decision awaiting researcher or coordinator action."""

    decision_id: str
    summary: str
    action_options: tuple[str, ...]
    blocking: bool = False
    owner: str = "researcher"
    candidate_ids: tuple[str, ...] = ()
    worker_ids: tuple[str, ...] = ()
    rationale: str = ""
    urgency: str = "normal"

    def __post_init__(self) -> None:
        object.__setattr__(self, "decision_id", _require_non_empty(self.decision_id, "decision_id"))
        object.__setattr__(self, "summary", _require_non_empty(self.summary, "summary"))
        object.__setattr__(
            self,
            "action_options",
            _normalize_str_tuple(self.action_options, "action_options", allow_empty=False),
        )
        if not isinstance(self.blocking, bool):
            raise HillclimbARViewError("invalid_type", "blocking must be bool")
        object.__setattr__(self, "owner", _require_non_empty(self.owner, "owner"))
        object.__setattr__(
            self, "candidate_ids", _normalize_str_tuple(self.candidate_ids, "candidate_ids")
        )
        object.__setattr__(self, "worker_ids", _normalize_str_tuple(self.worker_ids, "worker_ids"))
        object.__setattr__(self, "rationale", _sanitize_text(self.rationale))
        urgency = _require_non_empty(self.urgency, "urgency").lower()
        if urgency not in _VALID_URGENCY:
            raise HillclimbARViewError(
                "invalid_urgency",
                f"urgency must be one of {sorted(_VALID_URGENCY)}, got {self.urgency!r}",
            )
        object.__setattr__(self, "urgency", urgency)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "summary": self.summary,
            "action_options": list(self.action_options),
            "blocking": self.blocking,
            "owner": self.owner,
            "candidate_ids": list(self.candidate_ids),
            "worker_ids": list(self.worker_ids),
            "rationale": self.rationale,
            "urgency": self.urgency,
        }


@dataclass(frozen=True, slots=True)
class SidePanelAttribution:
    """Swarm side-panel finding explicitly attributing the exact worker or side agent."""

    finding_id: str
    actor_id: str
    actor_kind: AttributionActorKind
    kind: SidePanelNoteKind
    severity: SidePanelSeverity
    summary: str
    detail: str = ""
    candidate_id: str | None = None
    attempt_id: str | None = None
    target_worker_id: str | None = None
    evidence_digest: str | None = None
    timestamp: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "finding_id", _require_non_empty(self.finding_id, "finding_id"))
        object.__setattr__(self, "actor_id", _require_non_empty(self.actor_id, "actor_id"))
        if not isinstance(self.actor_kind, AttributionActorKind):
            object.__setattr__(self, "actor_kind", AttributionActorKind(self.actor_kind))
        if not isinstance(self.kind, SidePanelNoteKind):
            object.__setattr__(self, "kind", SidePanelNoteKind(self.kind))
        if not isinstance(self.severity, SidePanelSeverity):
            object.__setattr__(self, "severity", SidePanelSeverity(self.severity))
        object.__setattr__(self, "summary", _require_non_empty(self.summary, "summary"))
        object.__setattr__(self, "detail", _sanitize_text(self.detail))
        object.__setattr__(self, "candidate_id", _optional_text(self.candidate_id, "candidate_id"))
        object.__setattr__(self, "attempt_id", _optional_text(self.attempt_id, "attempt_id"))
        object.__setattr__(
            self,
            "target_worker_id",
            _optional_text(self.target_worker_id, "target_worker_id"),
        )
        if self.evidence_digest is not None:
            object.__setattr__(
                self,
                "evidence_digest",
                _require_sha256(self.evidence_digest, "evidence_digest"),
            )
        object.__setattr__(self, "timestamp", _optional_text(self.timestamp, "timestamp"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "actor_id": self.actor_id,
            "actor_kind": self.actor_kind.value,
            "kind": self.kind.value,
            "severity": self.severity.value,
            "summary": self.summary,
            "detail": self.detail,
            "candidate_id": self.candidate_id,
            "attempt_id": self.attempt_id,
            "target_worker_id": self.target_worker_id,
            "evidence_digest": self.evidence_digest,
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True, slots=True)
class WorkerCandidateResult:
    """Measured candidate produced by one swarm worker on a declared evaluation slice."""

    candidate_id: str
    worker_id: str
    metric_name: str
    score: float
    evaluation_slice: EvaluationSlice
    verifier_evidence_digest: str
    higher_is_better: bool = True
    attempt_id: str | None = None
    artifact_ref: ArtifactDiffRef | None = None
    parent_candidate_id: str | None = None
    timestamp: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "candidate_id", _require_non_empty(self.candidate_id, "candidate_id")
        )
        object.__setattr__(self, "worker_id", _require_non_empty(self.worker_id, "worker_id"))
        object.__setattr__(self, "metric_name", _require_non_empty(self.metric_name, "metric_name"))
        object.__setattr__(self, "score", _require_finite_float(self.score, "score"))
        if not isinstance(self.evaluation_slice, EvaluationSlice):
            raise HillclimbARViewError(
                "invalid_type", "evaluation_slice must be an EvaluationSlice"
            )
        object.__setattr__(
            self,
            "verifier_evidence_digest",
            _require_sha256(self.verifier_evidence_digest, "verifier_evidence_digest"),
        )
        if not isinstance(self.higher_is_better, bool):
            raise HillclimbARViewError("invalid_type", "higher_is_better must be bool")
        object.__setattr__(self, "attempt_id", _optional_text(self.attempt_id, "attempt_id"))
        if self.artifact_ref is not None and not isinstance(self.artifact_ref, ArtifactDiffRef):
            raise HillclimbARViewError("invalid_type", "artifact_ref must be ArtifactDiffRef")
        object.__setattr__(
            self,
            "parent_candidate_id",
            _optional_text(self.parent_candidate_id, "parent_candidate_id"),
        )
        object.__setattr__(self, "timestamp", _optional_text(self.timestamp, "timestamp"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "worker_id": self.worker_id,
            "metric_name": self.metric_name,
            "score": self.score,
            "higher_is_better": self.higher_is_better,
            "evaluation_slice": self.evaluation_slice.to_dict(),
            "verifier_evidence_digest": self.verifier_evidence_digest,
            "attempt_id": self.attempt_id,
            "artifact_ref": self.artifact_ref.to_dict() if self.artifact_ref else None,
            "parent_candidate_id": self.parent_candidate_id,
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True, slots=True)
class CrossWorkerCandidateRank:
    """Single ranked row in a same-slice cross-worker comparison."""

    rank: int
    candidate_id: str
    worker_id: str
    score: float
    delta_vs_incumbent: float | None
    delta_vs_leader: float
    beats_incumbent: bool | None
    verifier_evidence_digest: str
    attempt_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "candidate_id": self.candidate_id,
            "worker_id": self.worker_id,
            "score": self.score,
            "delta_vs_incumbent": self.delta_vs_incumbent,
            "delta_vs_leader": self.delta_vs_leader,
            "beats_incumbent": self.beats_incumbent,
            "verifier_evidence_digest": self.verifier_evidence_digest,
            "attempt_id": self.attempt_id,
        }


@dataclass(frozen=True, slots=True)
class CrossWorkerComparison:
    """Verified same-slice ranking of candidates produced across swarm workers."""

    evaluation_slice: EvaluationSlice
    metric_name: str
    higher_is_better: bool
    incumbent_candidate_id: str | None
    incumbent_score: float | None
    ranked_candidates: tuple[CrossWorkerCandidateRank, ...]
    leader_candidate_id: str
    leader_worker_id: str
    score_spread: float
    comparison_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluation_slice": self.evaluation_slice.to_dict(),
            "metric_name": self.metric_name,
            "higher_is_better": self.higher_is_better,
            "incumbent_candidate_id": self.incumbent_candidate_id,
            "incumbent_score": self.incumbent_score,
            "ranked_candidates": [row.to_dict() for row in self.ranked_candidates],
            "leader_candidate_id": self.leader_candidate_id,
            "leader_worker_id": self.leader_worker_id,
            "score_spread": self.score_spread,
            "comparison_sha256": self.comparison_sha256,
        }


def build_cross_worker_comparison(
    candidates: Sequence[WorkerCandidateResult],
    *,
    incumbent: SharedIncumbent | None = None,
) -> CrossWorkerComparison:
    """Compare candidates across swarm workers after enforcing strict same-slice parity.

    Raises ``EvaluationSliceMismatchError`` before computing any rank or delta whenever
    any candidate (or ``incumbent``) was evaluated on a different slice, dataset, split,
    evaluator digest, case set, or seed set.
    """
    items = tuple(candidates)
    if not items:
        raise EvaluationSliceMismatchError(
            SliceMismatchReason.EMPTY_CANDIDATES,
            "At least one WorkerCandidateResult is required for cross-worker comparison",
        )
    for item in items:
        if not isinstance(item, WorkerCandidateResult):
            raise HillclimbARViewError(
                "invalid_type",
                "candidates must contain WorkerCandidateResult instances",
            )
    if incumbent is not None and not isinstance(incumbent, SharedIncumbent):
        raise HillclimbARViewError("invalid_type", "incumbent must be a SharedIncumbent")

    reference_slice = incumbent.evaluation_slice if incumbent is not None else items[0].evaluation_slice
    metric_name = incumbent.metric_name if incumbent is not None else items[0].metric_name
    higher_is_better = items[0].higher_is_better

    seen_ids: set[str] = set()
    for item in items:
        if item.candidate_id in seen_ids:
            raise HillclimbARViewError(
                "duplicate_candidate_id",
                f"Duplicate candidate_id {item.candidate_id!r} in cross-worker comparison",
            )
        seen_ids.add(item.candidate_id)

        if item.metric_name != metric_name:
            raise HillclimbARViewError(
                "metric_mismatch",
                f"Candidate {item.candidate_id!r} metric {item.metric_name!r} != {metric_name!r}",
            )
        if item.higher_is_better != higher_is_better:
            raise HillclimbARViewError(
                "direction_mismatch",
                f"Candidate {item.candidate_id!r} higher_is_better conflicts with comparison direction",
            )

        reference_slice.assert_compatible(
            item.evaluation_slice,
            context=f"candidate {item.candidate_id} (worker {item.worker_id})",
        )

    ordered = sorted(
        items,
        key=lambda c: (
            -c.score if higher_is_better else c.score,
            c.candidate_id,
            c.worker_id,
        ),
    )
    leader = ordered[0]
    worst = ordered[-1]
    spread = abs(leader.score - worst.score)

    ranked: list[CrossWorkerCandidateRank] = []
    for idx, cand in enumerate(ordered, start=1):
        delta_inc = (cand.score - incumbent.score) if incumbent is not None else None
        if delta_inc is None:
            beats_inc: bool | None = None
        elif higher_is_better:
            beats_inc = delta_inc > _EPSILON
        else:
            beats_inc = delta_inc < -_EPSILON
        ranked.append(
            CrossWorkerCandidateRank(
                rank=idx,
                candidate_id=cand.candidate_id,
                worker_id=cand.worker_id,
                score=cand.score,
                delta_vs_incumbent=delta_inc,
                delta_vs_leader=cand.score - leader.score,
                beats_incumbent=beats_inc,
                verifier_evidence_digest=cand.verifier_evidence_digest,
                attempt_id=cand.attempt_id,
            )
        )

    payload_for_hash = {
        "evaluation_slice": reference_slice.to_dict(),
        "metric_name": metric_name,
        "higher_is_better": higher_is_better,
        "incumbent_candidate_id": incumbent.candidate_id if incumbent else None,
        "incumbent_score": incumbent.score if incumbent else None,
        "ranked_candidates": [row.to_dict() for row in ranked],
    }
    return CrossWorkerComparison(
        evaluation_slice=reference_slice,
        metric_name=metric_name,
        higher_is_better=higher_is_better,
        incumbent_candidate_id=incumbent.candidate_id if incumbent else None,
        incumbent_score=incumbent.score if incumbent else None,
        ranked_candidates=tuple(ranked),
        leader_candidate_id=leader.candidate_id,
        leader_worker_id=leader.worker_id,
        score_spread=spread,
        comparison_sha256=canonical_sha256(payload_for_hash),
    )


@dataclass(frozen=True, slots=True)
class CandidateHistoryEntry:
    """Shared candidate lineage record in the swarm history."""

    candidate_id: str
    worker_id: str
    parent_candidate_id: str | None
    score: float
    evaluation_slice: EvaluationSlice
    decision: AttemptDecision
    timestamp: str
    verifier_evidence_digest: str
    artifact_ref: ArtifactDiffRef | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "candidate_id", _require_non_empty(self.candidate_id, "candidate_id")
        )
        object.__setattr__(self, "worker_id", _require_non_empty(self.worker_id, "worker_id"))
        object.__setattr__(
            self,
            "parent_candidate_id",
            _optional_text(self.parent_candidate_id, "parent_candidate_id"),
        )
        object.__setattr__(self, "score", _require_finite_float(self.score, "score"))
        if not isinstance(self.evaluation_slice, EvaluationSlice):
            raise HillclimbARViewError(
                "invalid_type", "evaluation_slice must be an EvaluationSlice"
            )
        if not isinstance(self.decision, AttemptDecision):
            object.__setattr__(self, "decision", AttemptDecision(self.decision))
        object.__setattr__(self, "timestamp", _require_non_empty(self.timestamp, "timestamp"))
        object.__setattr__(
            self,
            "verifier_evidence_digest",
            _require_sha256(self.verifier_evidence_digest, "verifier_evidence_digest"),
        )
        if self.artifact_ref is not None and not isinstance(self.artifact_ref, ArtifactDiffRef):
            raise HillclimbARViewError("invalid_type", "artifact_ref must be ArtifactDiffRef")

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "worker_id": self.worker_id,
            "parent_candidate_id": self.parent_candidate_id,
            "score": self.score,
            "evaluation_slice": self.evaluation_slice.to_dict(),
            "decision": self.decision.value,
            "timestamp": self.timestamp,
            "verifier_evidence_digest": self.verifier_evidence_digest,
            "artifact_ref": self.artifact_ref.to_dict() if self.artifact_ref else None,
        }


@dataclass(frozen=True, slots=True)
class DisagreementPosition:
    """One attributed stance inside a swarm disagreement / conflict reconciliation card."""

    actor_id: str
    actor_kind: AttributionActorKind
    claim: str
    preferred_candidate_id: str | None = None
    evidence_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor_id", _require_non_empty(self.actor_id, "actor_id"))
        if not isinstance(self.actor_kind, AttributionActorKind):
            object.__setattr__(self, "actor_kind", AttributionActorKind(self.actor_kind))
        object.__setattr__(self, "claim", _require_non_empty(self.claim, "claim"))
        object.__setattr__(
            self,
            "preferred_candidate_id",
            _optional_text(self.preferred_candidate_id, "preferred_candidate_id"),
        )
        if self.evidence_digest is not None:
            object.__setattr__(
                self,
                "evidence_digest",
                _require_sha256(self.evidence_digest, "evidence_digest"),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "actor_id": self.actor_id,
            "actor_kind": self.actor_kind.value,
            "claim": self.claim,
            "preferred_candidate_id": self.preferred_candidate_id,
            "evidence_digest": self.evidence_digest,
        }


@dataclass(frozen=True, slots=True)
class ConflictReconciliationCard:
    """Disagreement & conflict reconciliation card linked to shared candidate history."""

    card_id: str
    title: str
    topic: str
    status: ConflictResolutionStatus
    candidate_ids: tuple[str, ...]
    positions: tuple[DisagreementPosition, ...]
    reconciliation_summary: str = ""
    recommended_action: str | None = None
    resolved_by: str | None = None
    created_at: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "card_id", _require_non_empty(self.card_id, "card_id"))
        object.__setattr__(self, "title", _require_non_empty(self.title, "title"))
        object.__setattr__(self, "topic", _require_non_empty(self.topic, "topic"))
        if not isinstance(self.status, ConflictResolutionStatus):
            object.__setattr__(self, "status", ConflictResolutionStatus(self.status))
        object.__setattr__(
            self,
            "candidate_ids",
            _normalize_str_tuple(self.candidate_ids, "candidate_ids", allow_empty=False),
        )
        pos_tuple = tuple(self.positions)
        if len(pos_tuple) < 2:
            raise HillclimbARViewError(
                "insufficient_positions",
                f"ConflictReconciliationCard {self.card_id!r} requires at least 2 competing positions",
            )
        if any(not isinstance(pos, DisagreementPosition) for pos in pos_tuple):
            raise HillclimbARViewError(
                "invalid_type",
                "positions must contain DisagreementPosition instances",
            )
        object.__setattr__(self, "positions", pos_tuple)
        object.__setattr__(
            self, "reconciliation_summary", _sanitize_text(self.reconciliation_summary)
        )
        object.__setattr__(
            self,
            "recommended_action",
            _optional_text(self.recommended_action, "recommended_action"),
        )
        object.__setattr__(self, "resolved_by", _optional_text(self.resolved_by, "resolved_by"))
        object.__setattr__(self, "created_at", _optional_text(self.created_at, "created_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "title": self.title,
            "topic": self.topic,
            "status": self.status.value,
            "candidate_ids": list(self.candidate_ids),
            "positions": [pos.to_dict() for pos in self.positions],
            "reconciliation_summary": self.reconciliation_summary,
            "recommended_action": self.recommended_action,
            "resolved_by": self.resolved_by,
            "created_at": self.created_at,
        }


def detect_blocked_and_late_workers(
    workers: Sequence[WorkerLane],
    *,
    late_threshold_seconds: float | None = None,
) -> dict[str, tuple[WorkerLane, ...]]:
    """Explicitly classify blocked and late workers across swarm lanes."""
    if late_threshold_seconds is not None:
        _require_finite_float(
            late_threshold_seconds, "late_threshold_seconds", minimum=_EPSILON
        )
    blocked: list[WorkerLane] = []
    late: list[WorkerLane] = []
    attention: list[WorkerLane] = []
    seen_attention: set[str] = set()

    for worker in workers:
        if not isinstance(worker, WorkerLane):
            raise HillclimbARViewError("invalid_type", "workers must contain WorkerLane instances")
        is_blocked = worker.is_blocked
        is_late = worker.is_late or (
            late_threshold_seconds is not None
            and worker.heartbeat_age_seconds is not None
            and worker.heartbeat_age_seconds > late_threshold_seconds
        )
        if is_blocked:
            blocked.append(worker)
        if is_late:
            late.append(worker)
        if (is_blocked or is_late or worker.status is WorkerStatus.FAILED) and (
            worker.worker_id not in seen_attention
        ):
            seen_attention.add(worker.worker_id)
            attention.append(worker)

    return {
        "blocked": tuple(blocked),
        "late": tuple(late),
        "attention_required": tuple(attention),
    }


@dataclass(frozen=True, slots=True)
class ARSwarmViewModel:
    """First-class view model for Hillclimb AR-Swarm (SUB-324)."""

    run_id: str
    workers: tuple[WorkerLane, ...] = ()
    shared_incumbent: SharedIncumbent | None = None
    next_decision: NextConsequentialDecision | None = None
    side_panel_attributions: tuple[SidePanelAttribution, ...] = ()
    candidate_history: tuple[CandidateHistoryEntry, ...] = ()
    cross_worker_comparison: CrossWorkerComparison | None = None
    conflict_cards: tuple[ConflictReconciliationCard, ...] = ()
    lifecycle: str = "running"

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _require_non_empty(self.run_id, "run_id"))
        object.__setattr__(self, "lifecycle", _require_non_empty(self.lifecycle, "lifecycle"))

        worker_tuple = tuple(self.workers)
        seen_workers: set[str] = set()
        for worker in worker_tuple:
            if not isinstance(worker, WorkerLane):
                raise HillclimbARViewError(
                    "invalid_type", "workers must contain WorkerLane instances"
                )
            if worker.worker_id in seen_workers:
                raise HillclimbARViewError(
                    "duplicate_worker_id",
                    f"Duplicate worker_id {worker.worker_id!r} in AR-Swarm view",
                )
            seen_workers.add(worker.worker_id)
        object.__setattr__(self, "workers", worker_tuple)

        history_tuple = tuple(
            sorted(self.candidate_history, key=lambda h: (h.timestamp, h.candidate_id))
        )
        seen_candidates: set[str] = set()
        for entry in history_tuple:
            if not isinstance(entry, CandidateHistoryEntry):
                raise HillclimbARViewError(
                    "invalid_type",
                    "candidate_history must contain CandidateHistoryEntry instances",
                )
            if entry.candidate_id in seen_candidates:
                raise HillclimbARViewError(
                    "duplicate_candidate_id",
                    f"Duplicate candidate_id {entry.candidate_id!r} in candidate_history",
                )
            seen_candidates.add(entry.candidate_id)
        object.__setattr__(self, "candidate_history", history_tuple)

        if (
            self.shared_incumbent is not None
            and self.cross_worker_comparison is not None
        ):
            self.shared_incumbent.evaluation_slice.assert_compatible(
                self.cross_worker_comparison.evaluation_slice,
                context="shared_incumbent vs cross_worker_comparison",
            )

        known_candidates = set(seen_candidates)
        if self.shared_incumbent is not None:
            known_candidates.add(self.shared_incumbent.candidate_id)
        if self.cross_worker_comparison is not None:
            known_candidates.update(
                row.candidate_id for row in self.cross_worker_comparison.ranked_candidates
            )

        cards = tuple(self.conflict_cards)
        seen_cards: set[str] = set()
        for card in cards:
            if not isinstance(card, ConflictReconciliationCard):
                raise HillclimbARViewError(
                    "invalid_type",
                    "conflict_cards must contain ConflictReconciliationCard instances",
                )
            if card.card_id in seen_cards:
                raise HillclimbARViewError(
                    "duplicate_card_id",
                    f"Duplicate conflict card_id {card.card_id!r}",
                )
            seen_cards.add(card.card_id)
            missing = [cid for cid in card.candidate_ids if cid not in known_candidates]
            if missing:
                raise HillclimbARViewError(
                    "unlinked_conflict_candidate",
                    f"Conflict card {card.card_id!r} references candidate(s) not in shared candidate history: {missing}",
                )
        object.__setattr__(self, "conflict_cards", cards)

        attrs = tuple(self.side_panel_attributions)
        if any(not isinstance(attr, SidePanelAttribution) for attr in attrs):
            raise HillclimbARViewError(
                "invalid_type",
                "side_panel_attributions must contain SidePanelAttribution instances",
            )
        object.__setattr__(self, "side_panel_attributions", attrs)

    def blocked_workers(self) -> tuple[WorkerLane, ...]:
        return detect_blocked_and_late_workers(self.workers)["blocked"]

    def late_workers(self, *, late_threshold_seconds: float | None = None) -> tuple[WorkerLane, ...]:
        return detect_blocked_and_late_workers(
            self.workers, late_threshold_seconds=late_threshold_seconds
        )["late"]

    def attributions_for_actor(self, actor_id: str) -> tuple[SidePanelAttribution, ...]:
        target = _require_non_empty(actor_id, "actor_id")
        return tuple(attr for attr in self.side_panel_attributions if attr.actor_id == target)

    def attributions_by_kind(
        self, actor_kind: AttributionActorKind
    ) -> tuple[SidePanelAttribution, ...]:
        kind = (
            actor_kind
            if isinstance(actor_kind, AttributionActorKind)
            else AttributionActorKind(actor_kind)
        )
        return tuple(attr for attr in self.side_panel_attributions if attr.actor_kind is kind)

    def linked_history_for_conflict(self, card_id: str) -> tuple[CandidateHistoryEntry, ...]:
        target = _require_non_empty(card_id, "card_id")
        card = next((c for c in self.conflict_cards if c.card_id == target), None)
        if card is None:
            raise HillclimbARViewError("unknown_conflict_card", f"Unknown conflict card {target!r}")
        by_id = {entry.candidate_id: entry for entry in self.candidate_history}
        return tuple(by_id[cid] for cid in card.candidate_ids if cid in by_id)

    def open_conflicts(self) -> tuple[ConflictReconciliationCard, ...]:
        return tuple(
            card
            for card in self.conflict_cards
            if card.status in (ConflictResolutionStatus.OPEN, ConflictResolutionStatus.ESCALATED)
        )

    def to_dict(self) -> dict[str, Any]:
        alerts = detect_blocked_and_late_workers(self.workers)
        return {
            "run_id": self.run_id,
            "lifecycle": self.lifecycle,
            "workers": [w.to_dict() for w in self.workers],
            "blocked_worker_ids": [w.worker_id for w in alerts["blocked"]],
            "late_worker_ids": [w.worker_id for w in alerts["late"]],
            "shared_incumbent": self.shared_incumbent.to_dict() if self.shared_incumbent else None,
            "next_decision": self.next_decision.to_dict() if self.next_decision else None,
            "cross_worker_comparison": (
                self.cross_worker_comparison.to_dict() if self.cross_worker_comparison else None
            ),
            "candidate_history": [entry.to_dict() for entry in self.candidate_history],
            "conflict_cards": [card.to_dict() for card in self.conflict_cards],
            "side_panel_attributions": [attr.to_dict() for attr in self.side_panel_attributions],
        }

    def content_sha256(self) -> str:
        return canonical_sha256(self.to_dict())


def build_ar_swarm_view(
    *,
    run_id: str,
    workers: Sequence[WorkerLane] = (),
    shared_incumbent: SharedIncumbent | None = None,
    next_decision: NextConsequentialDecision | None = None,
    side_panel_attributions: Sequence[SidePanelAttribution] = (),
    candidate_history: Sequence[CandidateHistoryEntry] = (),
    comparison_candidates: Sequence[WorkerCandidateResult] | None = None,
    cross_worker_comparison: CrossWorkerComparison | None = None,
    conflict_cards: Sequence[ConflictReconciliationCard] = (),
    lifecycle: str = "running",
) -> ARSwarmViewModel:
    """Build a validated ``ARSwarmViewModel``, computing verified cross-worker comparison if supplied."""
    if comparison_candidates is not None and cross_worker_comparison is not None:
        raise HillclimbARViewError(
            "ambiguous_comparison",
            "Provide either comparison_candidates or cross_worker_comparison, not both",
        )
    comparison = cross_worker_comparison
    if comparison_candidates is not None:
        comparison = build_cross_worker_comparison(
            comparison_candidates, incumbent=shared_incumbent
        )
    return ARSwarmViewModel(
        run_id=run_id,
        workers=tuple(workers),
        shared_incumbent=shared_incumbent,
        next_decision=next_decision,
        side_panel_attributions=tuple(side_panel_attributions),
        candidate_history=tuple(candidate_history),
        cross_worker_comparison=comparison,
        conflict_cards=tuple(conflict_cards),
        lifecycle=lifecycle,
    )


def build_ar_swarm_glyph_spec(
    view: ARSwarmViewModel,
    *,
    stale_after_ms: int = 5000,
) -> dict[str, Any]:
    """Build a deterministic custom Glyph JSON view spec for Hillclimb AR-Swarm (SUB-324)."""
    if not isinstance(view, ARSwarmViewModel):
        raise HillclimbARViewError("invalid_type", "view must be an ARSwarmViewModel")
    _require_non_neg_int(stale_after_ms, "stale_after_ms")
    if stale_after_ms < 1:
        raise HillclimbARViewError("invalid_stale_after_ms", "stale_after_ms must be >= 1")

    alerts = detect_blocked_and_late_workers(view.workers)
    history_by_id = {entry.candidate_id: entry.to_dict() for entry in view.candidate_history}

    conflict_cards_payload: list[dict[str, Any]] = []
    for card in view.conflict_cards:
        linked_history = [history_by_id[cid] for cid in card.candidate_ids if cid in history_by_id]
        conflict_cards_payload.append(
            {
                **card.to_dict(),
                "linked_history": linked_history,
            }
        )

    charts: list[dict[str, Any]] = []
    if view.cross_worker_comparison is not None:
        comp = view.cross_worker_comparison
        charts.append(
            {
                "id": "cross_worker_scores",
                "title": f"Cross-Worker Candidates ({comp.evaluation_slice.slice_id})",
                "kind": "ranked_bar",
                "metric_name": comp.metric_name,
                "higher_is_better": comp.higher_is_better,
                "evaluation_slice": comp.evaluation_slice.to_dict(),
                "incumbent_score": comp.incumbent_score,
                "bars": [
                    {
                        "rank": row.rank,
                        "candidate_id": row.candidate_id,
                        "worker_id": row.worker_id,
                        "score": row.score,
                        "delta_vs_incumbent": row.delta_vs_incumbent,
                        "delta_vs_leader": row.delta_vs_leader,
                        "beats_incumbent": row.beats_incumbent,
                        "verifier_evidence_digest": row.verifier_evidence_digest,
                    }
                    for row in comp.ranked_candidates
                ],
            }
        )

    active_count = sum(
        1 for w in view.workers if w.status in (WorkerStatus.ACTIVE, WorkerStatus.RUNNING)
    )
    body: dict[str, Any] = {
        "schema_version": AR_SWARM_GLYPH_SCHEMA,
        "view": AR_SWARM_VIEW_ID,
        "stale_after_ms": stale_after_ms,
        "run_id": view.run_id,
        "lifecycle": view.lifecycle,
        "summary": {
            "worker_count": len(view.workers),
            "active_worker_count": active_count,
            "blocked_worker_count": len(alerts["blocked"]),
            "late_worker_count": len(alerts["late"]),
            "open_conflict_count": len(view.open_conflicts()),
            "attribution_count": len(view.side_panel_attributions),
            "incumbent_candidate_id": (
                view.shared_incumbent.candidate_id if view.shared_incumbent else None
            ),
            "incumbent_score": view.shared_incumbent.score if view.shared_incumbent else None,
        },
        "shared_incumbent": view.shared_incumbent.to_dict() if view.shared_incumbent else None,
        "next_decision": view.next_decision.to_dict() if view.next_decision else None,
        "worker_lanes": [worker.to_dict() for worker in view.workers],
        "worker_alerts": {
            "blocked_workers": [
                {
                    "worker_id": w.worker_id,
                    "lane_name": w.lane_name,
                    "blocker_reason": w.blocker_reason,
                    "status": w.status.value,
                }
                for w in alerts["blocked"]
            ],
            "late_workers": [
                {
                    "worker_id": w.worker_id,
                    "lane_name": w.lane_name,
                    "heartbeat_age_seconds": w.heartbeat_age_seconds,
                    "late_threshold_seconds": w.late_threshold_seconds,
                    "is_late": w.is_late,
                }
                for w in alerts["late"]
            ],
        },
        "cross_worker_comparison": (
            view.cross_worker_comparison.to_dict() if view.cross_worker_comparison else None
        ),
        "conflict_reconciliation_cards": conflict_cards_payload,
        "side_panel_attributions": [attr.to_dict() for attr in view.side_panel_attributions],
        "charts": charts,
    }
    body["spec_sha256"] = canonical_sha256(body)
    return body


def render_ar_swarm_tui(
    view: ARSwarmViewModel,
    *,
    width: int = 80,
    max_workers: int = 16,
    include_side_panel: bool = True,
) -> str:
    """Render a compact, width-aware TUI summary for Hillclimb AR-Swarm (SUB-324)."""
    if not isinstance(view, ARSwarmViewModel):
        raise HillclimbARViewError("invalid_type", "view must be an ARSwarmViewModel")
    cols = max(_MIN_TUI_WIDTH, int(width))
    _require_non_neg_int(max_workers, "max_workers")

    alerts = detect_blocked_and_late_workers(view.workers)
    lines: list[str] = []
    rule = "-" * cols

    lines.append(
        _truncate_line(
            f"HILLCLIMB AR-SWARM | run={view.run_id} | {view.lifecycle.upper()} | "
            f"workers={len(view.workers)} blocked={len(alerts['blocked'])} late={len(alerts['late'])}",
            cols,
        )
    )
    lines.append(rule)

    # 1. Shared incumbent
    if view.shared_incumbent is not None:
        inc = view.shared_incumbent
        delta_part = (
            f" ({_fmt_float(inc.delta_vs_parent, signed=True)} vs {inc.parent_candidate_id})"
            if inc.delta_vs_parent is not None and inc.parent_candidate_id
            else ""
        )
        lines.extend(
            _wrap_block(
                f"Shared Incumbent: {inc.candidate_id} {inc.metric_name}={_fmt_float(inc.score)}{delta_part} "
                f"| worker={inc.origin_worker_id} | slice={inc.evaluation_slice.slice_id} "
                f"({inc.evaluation_slice.dataset_id}) | ev={_short_digest(inc.verifier_evidence_digest)}",
                cols,
            )
        )
    else:
        lines.append(_truncate_line("Shared Incumbent: (none promoted)", cols))

    # 2. Next consequential decision
    if view.next_decision is not None:
        dec = view.next_decision
        badge = "BLOCKING" if dec.blocking else dec.urgency.upper()
        options = ", ".join(dec.action_options)
        lines.extend(
            _wrap_block(
                f"Next Decision [{badge} | owner={dec.owner}]: {dec.summary} | options: {options}",
                cols,
            )
        )
    else:
        lines.append(_truncate_line("Next Decision: (none pending)", cols))

    # 3. Worker lanes with explicit blocked/late flags
    lines.append(rule)
    lines.append(_truncate_line(f"Worker Lanes ({len(view.workers)}):", cols))
    if not view.workers:
        lines.append(_truncate_line("  (no workers registered)", cols))
    else:
        for worker in view.workers[:max_workers]:
            prog = (
                f"{worker.progress_done}/{worker.progress_total}"
                if worker.progress_total is not None
                else str(worker.progress_done)
            )
            best = (
                f" best={_fmt_float(worker.best_score)}"
                if worker.best_score is not None
                else ""
            )
            flags: list[str] = []
            if worker.is_blocked:
                flags.append(f"BLOCKED: {worker.blocker_reason or 'unspecified'}")
            if worker.is_late:
                age = (
                    f"{worker.heartbeat_age_seconds:.0f}s"
                    if worker.heartbeat_age_seconds is not None
                    else "overdue"
                )
                flags.append(f"LATE: {age}")
            row = (
                f"{worker.worker_id} ({worker.lane_name}/{worker.role}) "
                f"{worker.status.value.upper()} {prog}{best}"
            )
            if flags and len(row) + len(" | ".join(flags)) + 5 <= cols:
                lines.append(_truncate_line(f"  {row} [{' | '.join(flags)}]", cols))
            else:
                lines.append(_truncate_line(f"  {row}", cols))
                if flags:
                    lines.extend(_wrap_block(f"[{' | '.join(flags)}]", cols, indent="    "))

    # 4. Cross-worker comparison (same evaluation slice)
    if view.cross_worker_comparison is not None:
        comp = view.cross_worker_comparison
        lines.append(rule)
        lines.append(
            _truncate_line(
                f"Cross-Worker Comparison [slice={comp.evaluation_slice.slice_id} | "
                f"dataset={comp.evaluation_slice.dataset_id} | metric={comp.metric_name}]:",
                cols,
            )
        )
        for rank_row in comp.ranked_candidates:
            inc_delta = (
                f" vs_inc={_fmt_float(rank_row.delta_vs_incumbent, signed=True)}"
                if rank_row.delta_vs_incumbent is not None
                else ""
            )
            row = (
                f"  #{rank_row.rank} {rank_row.candidate_id} ({rank_row.worker_id}) "
                f"score={_fmt_float(rank_row.score)}{inc_delta} "
                f"vs_lead={_fmt_float(rank_row.delta_vs_leader, signed=True)} "
                f"ev={_short_digest(rank_row.verifier_evidence_digest)}"
            )
            lines.append(_truncate_line(row, cols))

    # 5. Conflict reconciliation cards linked to shared candidate history
    if view.conflict_cards:
        lines.append(rule)
        lines.append(_truncate_line(f"Conflict Reconciliation ({len(view.conflict_cards)}):", cols))
        history_by_id = {entry.candidate_id: entry for entry in view.candidate_history}
        for card in view.conflict_cards:
            linked_summary = ", ".join(
                f"{cid}({_fmt_float(history_by_id[cid].score)})"
                if cid in history_by_id
                else cid
                for cid in card.candidate_ids
            )
            lines.extend(
                _wrap_block(
                    f"[{card.status.value.upper()}] {card.card_id}: {card.title} | candidates: {linked_summary}",
                    cols,
                    indent="  ",
                )
            )
            for pos in card.positions:
                pref = f" -> {pos.preferred_candidate_id}" if pos.preferred_candidate_id else ""
                lines.extend(
                    _wrap_block(
                        f"{pos.actor_kind.value}:{pos.actor_id}{pref}: {pos.claim}",
                        cols,
                        indent="    ",
                    )
                )
            if card.recommended_action:
                lines.extend(
                    _wrap_block(f"Action: {card.recommended_action}", cols, indent="    ")
                )

    # 6. Side-panel attribution identifying exact worker or side agent
    if include_side_panel:
        lines.append(rule)
        lines.append(
            _truncate_line(
                f"Side Panel Attribution ({len(view.side_panel_attributions)}):",
                cols,
            )
        )
        if not view.side_panel_attributions:
            lines.append(_truncate_line("  (no attributed findings)", cols))
        else:
            for attr in view.side_panel_attributions:
                target_parts = []
                if attr.target_worker_id:
                    target_parts.append(f"worker={attr.target_worker_id}")
                if attr.candidate_id:
                    target_parts.append(f"cand={attr.candidate_id}")
                target_str = f" ({', '.join(target_parts)})" if target_parts else ""
                lines.extend(
                    _wrap_block(
                        f"[{attr.actor_kind.value}:{attr.actor_id}] "
                        f"<{attr.kind.value.upper()}/{attr.severity.value}> "
                        f"{attr.summary}{target_str}",
                        cols,
                        indent="  ",
                    )
                )

    return "\n".join(lines)
