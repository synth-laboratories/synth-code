"""Strict paired candidate-vs-baseline evaluation comparison and decision records.

Prevents false improvements from unequal cohorts or mismatched seeds by enforcing
cohort, seed, evaluator, input, and split parity *before* computing any paired delta.
Retains and surfaces the first failing or regressed case even when the overall mean
score improves, and produces deterministic auditable decision records with SHA-256
evidence citations and spend summaries.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "DECISION_SCHEMA",
    "CaseOutcome",
    "CaseStatus",
    "CohortMismatchError",
    "ComparisonDecision",
    "DecisionOutcome",
    "EvaluationRun",
    "EvidenceCitation",
    "MismatchReason",
    "PairedCaseDelta",
    "SpendReceipt",
    "SpendSummary",
    "canonical_json_bytes",
    "canonical_sha256",
    "compare_paired_runs",
    "validate_cohort_parity",
]

DECISION_SCHEMA = "synth.paired-comparison-decision.v1"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_EPSILON = 1e-12


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` deterministically as canonical UTF-8 JSON (rejecting NaN/Inf)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_sha256(payload: Any) -> str:
    """Compute the lowercase 64-char SHA-256 hex digest of canonical JSON ``payload``."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


class MismatchReason(StrEnum):
    """Typed reasons why a paired evaluation comparison is rejected before delta computation."""

    EVALUATOR_DIGEST_MISMATCH = "evaluator_digest_mismatch"
    INPUT_DIGEST_MISMATCH = "input_digest_mismatch"
    SPLIT_MISMATCH = "split_mismatch"
    SEED_MISMATCH = "seed_mismatch"
    COHORT_SIZE_MISMATCH = "cohort_size_mismatch"
    CASE_ID_MISMATCH = "case_id_mismatch"
    EMPTY_COHORT = "empty_cohort"
    INVALID_DIGEST = "invalid_digest"
    INVALID_SCORE = "invalid_score"
    DUPLICATE_CASE = "duplicate_case"


class CohortMismatchError(ValueError):
    """Raised before computing any paired delta when runs are not strictly comparable."""

    def __init__(
        self,
        reason: MismatchReason,
        detail: str,
        *,
        baseline_value: Any = None,
        candidate_value: Any = None,
        mismatched_keys: tuple[str, ...] = (),
    ) -> None:
        self.reason = reason
        self.detail = detail
        self.baseline_value = baseline_value
        self.candidate_value = candidate_value
        self.mismatched_keys = tuple(mismatched_keys)
        super().__init__(f"{reason.value}: {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason.value,
            "detail": self.detail,
            "baseline_value": self.baseline_value,
            "candidate_value": self.candidate_value,
            "mismatched_keys": list(self.mismatched_keys),
        }


class CaseStatus(StrEnum):
    """Per-case execution outcome."""

    PASSED = "passed"
    FAILED = "failed"
    MISSING = "missing"
    ERROR = "error"


class DecisionOutcome(StrEnum):
    """Auditable promotion decision recorded for a paired comparison."""

    KEEP = "keep"
    REJECT = "reject"
    RETEST = "retest"


def _require_hex64(value: str, field: str) -> str:
    if not isinstance(value, str) or _HEX64_RE.fullmatch(value) is None:
        raise CohortMismatchError(
            MismatchReason.INVALID_DIGEST,
            f"{field} must be a 64-character lowercase SHA-256 hex digest",
        )
    return value


def _require_nonempty_str(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise CohortMismatchError(
            MismatchReason.INVALID_DIGEST,
            f"{field} must be a non-empty string",
        )
    return value


def _require_seed(value: int, field: str = "seed") -> int:
    if type(value) is not int or value < 0:
        raise CohortMismatchError(
            MismatchReason.SEED_MISMATCH,
            f"{field} must be a non-negative integer",
        )
    return value


def _require_finite_score(value: float | None, field: str = "score") -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise CohortMismatchError(
            MismatchReason.INVALID_SCORE,
            f"{field} must be a finite number or None",
        )
    return float(value)


@dataclass(frozen=True, slots=True)
class CaseOutcome:
    """One case-seed evaluation outcome inside a baseline or candidate run."""

    case_id: str
    seed: int
    score: float | None
    status: CaseStatus = CaseStatus.PASSED
    failure_reason: str | None = None
    evidence_sha256: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.case_id, "case_id")
        _require_seed(self.seed, "case.seed")
        score = _require_finite_score(self.score, f"case({self.case_id}).score")
        object.__setattr__(self, "score", score)
        if not isinstance(self.status, CaseStatus):
            object.__setattr__(self, "status", CaseStatus(self.status))
        if self.evidence_sha256 is not None:
            _require_hex64(self.evidence_sha256, f"case({self.case_id}).evidence_sha256")
        if self.status is CaseStatus.PASSED and self.score is None:
            raise CohortMismatchError(
                MismatchReason.INVALID_SCORE,
                f"passed case {self.case_id!r} (seed={self.seed}) must carry a finite score",
            )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "case_id": self.case_id,
            "seed": self.seed,
            "score": self.score,
            "status": self.status.value,
        }
        if self.failure_reason is not None:
            payload["failure_reason"] = self.failure_reason
        if self.evidence_sha256 is not None:
            payload["evidence_sha256"] = self.evidence_sha256
        return payload


def _combined_count(first: int | None, second: int | None) -> int | None:
    return first + second if first is not None and second is not None else None


@dataclass(frozen=True, slots=True)
class SpendReceipt:
    """Spend and token usage receipt attached to an evaluation run."""

    cost_usd: float
    input_tokens: int | None = None
    output_tokens: int | None = None
    evaluations: int | None = None
    receipt_sha256: str | None = None
    currency: str = "USD"

    def __post_init__(self) -> None:
        if type(self.cost_usd) not in (int, float) or not math.isfinite(float(self.cost_usd)) or self.cost_usd < 0:
            raise CohortMismatchError(MismatchReason.INVALID_SCORE, "spend.cost_usd must be finite and non-negative")
        object.__setattr__(self, "cost_usd", float(self.cost_usd))
        for field_name in ("input_tokens", "output_tokens", "evaluations"):
            val = getattr(self, field_name)
            if val is not None and (type(val) is not int or val < 0):
                raise CohortMismatchError(MismatchReason.INVALID_SCORE, f"spend.{field_name} must be a non-negative int")
        if self.receipt_sha256 is not None:
            _require_hex64(self.receipt_sha256, "spend.receipt_sha256")
        _require_nonempty_str(self.currency, "spend.currency")

    @property
    def total_tokens(self) -> int | None:
        return _combined_count(self.input_tokens, self.output_tokens)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "cost_usd": self.cost_usd,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "evaluations": self.evaluations,
            "currency": self.currency,
        }
        if self.receipt_sha256 is not None:
            payload["receipt_sha256"] = self.receipt_sha256
        return payload


@dataclass(frozen=True, slots=True)
class EvaluationRun:
    """Complete evaluation run record for either a baseline or candidate."""

    run_id: str
    label: str
    evaluator_digest: str
    input_digest: str
    version_digest: str
    split: str
    seeds: tuple[int, ...]
    cases: tuple[CaseOutcome, ...]
    spend: SpendReceipt
    split_digest: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.run_id, "run_id")
        _require_nonempty_str(self.label, "label")
        _require_hex64(self.evaluator_digest, "evaluator_digest")
        _require_hex64(self.input_digest, "input_digest")
        _require_hex64(self.version_digest, "version_digest")
        _require_nonempty_str(self.split, "split")
        if self.split_digest is not None:
            _require_hex64(self.split_digest, "split_digest")

        seeds_tuple = tuple(_require_seed(s, "seeds") for s in self.seeds)
        object.__setattr__(self, "seeds", seeds_tuple)
        cases_tuple = tuple(self.cases)
        object.__setattr__(self, "cases", cases_tuple)

        if not seeds_tuple or not cases_tuple:
            raise CohortMismatchError(MismatchReason.EMPTY_COHORT, f"run {self.run_id!r} must have non-empty seeds and cases")

        seed_set = set(seeds_tuple)
        seen: set[tuple[str, int]] = set()
        for case in cases_tuple:
            if case.seed not in seed_set:
                raise CohortMismatchError(
                    MismatchReason.SEED_MISMATCH,
                    f"case {case.case_id!r} carries undeclared seed {case.seed} in run {self.run_id!r}",
                    mismatched_keys=(f"{case.case_id}#seed={case.seed}",),
                )
            key = (case.case_id, case.seed)
            if key in seen:
                raise CohortMismatchError(
                    MismatchReason.DUPLICATE_CASE,
                    f"duplicate case/seed ({case.case_id!r}, {case.seed}) in run {self.run_id!r}",
                    mismatched_keys=(f"{case.case_id}#seed={case.seed}",),
                )
            seen.add(key)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": self.run_id,
            "label": self.label,
            "evaluator_digest": self.evaluator_digest,
            "input_digest": self.input_digest,
            "version_digest": self.version_digest,
            "split": self.split,
            "seeds": list(self.seeds),
            "cases": [case.to_dict() for case in self.cases],
            "spend": self.spend.to_dict(),
        }
        if self.split_digest is not None:
            payload["split_digest"] = self.split_digest
        return payload

    @property
    def content_sha256(self) -> str:
        return canonical_sha256(self.to_dict())


@dataclass(frozen=True, slots=True)
class PairedCaseDelta:
    """Paired outcome for a single matched ``(case_id, seed)`` entry."""

    case_id: str
    seed: int
    baseline_score: float | None
    candidate_score: float | None
    delta: float | None
    baseline_status: CaseStatus
    candidate_status: CaseStatus
    regressed: bool
    failure_reason: str | None = None
    baseline_evidence_sha256: str | None = None
    candidate_evidence_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "case_id": self.case_id,
            "seed": self.seed,
            "baseline_score": self.baseline_score,
            "candidate_score": self.candidate_score,
            "delta": self.delta,
            "baseline_status": self.baseline_status.value,
            "candidate_status": self.candidate_status.value,
            "regressed": self.regressed,
        }
        if self.failure_reason is not None:
            payload["failure_reason"] = self.failure_reason
        if self.baseline_evidence_sha256 is not None:
            payload["baseline_evidence_sha256"] = self.baseline_evidence_sha256
        if self.candidate_evidence_sha256 is not None:
            payload["candidate_evidence_sha256"] = self.candidate_evidence_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PairedCaseDelta:
        return cls(
            case_id=str(data["case_id"]),
            seed=int(data["seed"]),
            baseline_score=None if data.get("baseline_score") is None else float(data["baseline_score"]),
            candidate_score=None if data.get("candidate_score") is None else float(data["candidate_score"]),
            delta=None if data.get("delta") is None else float(data["delta"]),
            baseline_status=CaseStatus(data["baseline_status"]),
            candidate_status=CaseStatus(data["candidate_status"]),
            regressed=bool(data["regressed"]),
            failure_reason=data.get("failure_reason"),
            baseline_evidence_sha256=data.get("baseline_evidence_sha256"),
            candidate_evidence_sha256=data.get("candidate_evidence_sha256"),
        )


@dataclass(frozen=True, slots=True)
class EvidenceCitation:
    """Content-addressed citation backing a paired comparison decision."""

    role: str
    locator: str
    content_sha256: str

    def __post_init__(self) -> None:
        _require_nonempty_str(self.role, "citation.role")
        _require_nonempty_str(self.locator, "citation.locator")
        _require_hex64(self.content_sha256, "citation.content_sha256")

    def to_dict(self) -> dict[str, str]:
        return {
            "role": self.role,
            "locator": self.locator,
            "content_sha256": self.content_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceCitation:
        return cls(
            role=str(data["role"]),
            locator=str(data["locator"]),
            content_sha256=str(data["content_sha256"]),
        )


@dataclass(frozen=True, slots=True)
class SpendSummary:
    """Paired spend and token summary across baseline and candidate runs."""

    baseline_cost_usd: float
    candidate_cost_usd: float
    total_cost_usd: float
    delta_cost_usd: float
    baseline_tokens: int | None
    candidate_tokens: int | None
    total_evaluations: int | None
    currency: str = "USD"

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_cost_usd": self.baseline_cost_usd,
            "candidate_cost_usd": self.candidate_cost_usd,
            "total_cost_usd": self.total_cost_usd,
            "delta_cost_usd": self.delta_cost_usd,
            "baseline_tokens": self.baseline_tokens,
            "candidate_tokens": self.candidate_tokens,
            "total_evaluations": self.total_evaluations,
            "currency": self.currency,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpendSummary:
        def count(name: str) -> int | None:
            value = data[name]
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"invalid spend count: {name}")
            return value

        return cls(
            baseline_cost_usd=float(data["baseline_cost_usd"]),
            candidate_cost_usd=float(data["candidate_cost_usd"]),
            total_cost_usd=float(data["total_cost_usd"]),
            delta_cost_usd=float(data["delta_cost_usd"]),
            baseline_tokens=count("baseline_tokens"),
            candidate_tokens=count("candidate_tokens"),
            total_evaluations=count("total_evaluations"),
            currency=str(data.get("currency", "USD")),
        )


@dataclass(frozen=True, slots=True)
class ComparisonDecision:
    """Auditable paired comparison decision record (`keep` | `reject` | `retest`)."""

    schema: str
    decision: DecisionOutcome
    rationale: str
    baseline_run_id: str
    candidate_run_id: str
    split: str
    evaluator_digest: str
    input_digest: str
    baseline_version_digest: str
    candidate_version_digest: str
    cohort_size: int
    scored_pairs: int
    baseline_mean: float | None
    candidate_mean: float | None
    mean_delta: float | None
    improved_count: int
    regressed_count: int
    tied_count: int
    failed_or_missing_cases: tuple[PairedCaseDelta, ...]
    first_failing_case: PairedCaseDelta | None
    case_deltas: tuple[PairedCaseDelta, ...]
    citations: tuple[EvidenceCitation, ...]
    spend: SpendSummary
    decision_sha256: str

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "decision": self.decision.value,
            "rationale": self.rationale,
            "baseline_run_id": self.baseline_run_id,
            "candidate_run_id": self.candidate_run_id,
            "split": self.split,
            "evaluator_digest": self.evaluator_digest,
            "input_digest": self.input_digest,
            "baseline_version_digest": self.baseline_version_digest,
            "candidate_version_digest": self.candidate_version_digest,
            "cohort_size": self.cohort_size,
            "scored_pairs": self.scored_pairs,
            "baseline_mean": self.baseline_mean,
            "candidate_mean": self.candidate_mean,
            "mean_delta": self.mean_delta,
            "improved_count": self.improved_count,
            "regressed_count": self.regressed_count,
            "tied_count": self.tied_count,
            "failed_or_missing_cases": [case.to_dict() for case in self.failed_or_missing_cases],
            "first_failing_case": None if self.first_failing_case is None else self.first_failing_case.to_dict(),
            "case_deltas": [case.to_dict() for case in self.case_deltas],
            "citations": [citation.to_dict() for citation in self.citations],
            "spend": self.spend.to_dict(),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._unsigned_dict()
        payload["decision_sha256"] = self.decision_sha256
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ComparisonDecision:
        if data.get("schema") != DECISION_SCHEMA:
            raise ValueError(f"unexpected decision schema: {data.get('schema')!r}")
        decision = cls(
            schema=str(data["schema"]),
            decision=DecisionOutcome(data["decision"]),
            rationale=str(data["rationale"]),
            baseline_run_id=str(data["baseline_run_id"]),
            candidate_run_id=str(data["candidate_run_id"]),
            split=str(data["split"]),
            evaluator_digest=_require_hex64(str(data["evaluator_digest"]), "evaluator_digest"),
            input_digest=_require_hex64(str(data["input_digest"]), "input_digest"),
            baseline_version_digest=_require_hex64(str(data["baseline_version_digest"]), "baseline_version_digest"),
            candidate_version_digest=_require_hex64(str(data["candidate_version_digest"]), "candidate_version_digest"),
            cohort_size=int(data["cohort_size"]),
            scored_pairs=int(data["scored_pairs"]),
            baseline_mean=None if data.get("baseline_mean") is None else float(data["baseline_mean"]),
            candidate_mean=None if data.get("candidate_mean") is None else float(data["candidate_mean"]),
            mean_delta=None if data.get("mean_delta") is None else float(data["mean_delta"]),
            improved_count=int(data["improved_count"]),
            regressed_count=int(data["regressed_count"]),
            tied_count=int(data["tied_count"]),
            failed_or_missing_cases=tuple(
                PairedCaseDelta.from_dict(item) for item in data.get("failed_or_missing_cases", ())
            ),
            first_failing_case=(
                None
                if data.get("first_failing_case") is None
                else PairedCaseDelta.from_dict(data["first_failing_case"])
            ),
            case_deltas=tuple(PairedCaseDelta.from_dict(item) for item in data.get("case_deltas", ())),
            citations=tuple(EvidenceCitation.from_dict(item) for item in data.get("citations", ())),
            spend=SpendSummary.from_dict(data["spend"]),
            decision_sha256=_require_hex64(str(data["decision_sha256"]), "decision_sha256"),
        )
        expected = canonical_sha256(decision._unsigned_dict())
        if decision.decision_sha256 != expected:
            raise ValueError("decision_sha256 integrity verification failed")
        return decision


def validate_cohort_parity(baseline: EvaluationRun, candidate: EvaluationRun) -> None:
    """Verify strict cohort parity BEFORE computing any paired delta.

    Raises ``CohortMismatchError`` on mismatched evaluator digests, input digests,
    split names/digests, seed sets, cohort sizes, or ``(case_id, seed)`` membership.
    """
    if baseline.evaluator_digest != candidate.evaluator_digest:
        raise CohortMismatchError(
            MismatchReason.EVALUATOR_DIGEST_MISMATCH,
            "baseline and candidate used different evaluator digests",
            baseline_value=baseline.evaluator_digest,
            candidate_value=candidate.evaluator_digest,
        )
    if baseline.input_digest != candidate.input_digest:
        raise CohortMismatchError(
            MismatchReason.INPUT_DIGEST_MISMATCH,
            "baseline and candidate used different input digests",
            baseline_value=baseline.input_digest,
            candidate_value=candidate.input_digest,
        )
    if baseline.split != candidate.split or baseline.split_digest != candidate.split_digest:
        raise CohortMismatchError(
            MismatchReason.SPLIT_MISMATCH,
            "baseline and candidate were evaluated on different splits or split digests",
            baseline_value={"split": baseline.split, "split_digest": baseline.split_digest},
            candidate_value={"split": candidate.split, "split_digest": candidate.split_digest},
        )

    base_seeds = set(baseline.seeds)
    cand_seeds = set(candidate.seeds)
    if base_seeds != cand_seeds or len(baseline.seeds) != len(candidate.seeds):
        diff = tuple(str(seed) for seed in sorted(base_seeds ^ cand_seeds))
        raise CohortMismatchError(
            MismatchReason.SEED_MISMATCH,
            "baseline and candidate seed cohorts do not match",
            baseline_value=list(baseline.seeds),
            candidate_value=list(candidate.seeds),
            mismatched_keys=diff,
        )

    base_keys = {(case.case_id, case.seed) for case in baseline.cases}
    cand_keys = {(case.case_id, case.seed) for case in candidate.cases}
    if base_keys != cand_keys:
        base_ids = {case.case_id for case in baseline.cases}
        cand_ids = {case.case_id for case in candidate.cases}
        diff_keys = tuple(f"{cid}#seed={seed}" for cid, seed in sorted(base_keys ^ cand_keys))
        if base_ids == cand_ids:
            raise CohortMismatchError(
                MismatchReason.SEED_MISMATCH,
                "cases share ids but carry mismatched per-case seeds",
                baseline_value=sorted(f"{cid}#seed={seed}" for cid, seed in base_keys),
                candidate_value=sorted(f"{cid}#seed={seed}" for cid, seed in cand_keys),
                mismatched_keys=diff_keys,
            )
        if len(base_keys) != len(cand_keys):
            raise CohortMismatchError(
                MismatchReason.COHORT_SIZE_MISMATCH,
                f"unequal cohort sizes: baseline={len(base_keys)} candidate={len(cand_keys)}",
                baseline_value=len(base_keys),
                candidate_value=len(cand_keys),
                mismatched_keys=diff_keys,
            )
        raise CohortMismatchError(
            MismatchReason.CASE_ID_MISMATCH,
            "baseline and candidate cover different case ids",
            baseline_value=sorted(base_ids),
            candidate_value=sorted(cand_ids),
            mismatched_keys=diff_keys,
        )


def compare_paired_runs(
    baseline: EvaluationRun,
    candidate: EvaluationRun,
    *,
    min_improvement: float = 0.0,
    max_case_regression: float = 0.0,
    decision_override: DecisionOutcome | None = None,
    rationale_override: str | None = None,
    extra_citations: Sequence[EvidenceCitation] = (),
) -> ComparisonDecision:
    """Compare matched ``baseline`` and ``candidate`` runs and emit an auditable decision.

    Raises ``CohortMismatchError`` strictly *before* computing any delta if evaluator,
    input, split, seed, or case cohorts do not match.
    """
    if type(min_improvement) not in (int, float) or not math.isfinite(float(min_improvement)):
        raise CohortMismatchError(MismatchReason.INVALID_SCORE, "min_improvement must be finite")
    if type(max_case_regression) not in (int, float) or not math.isfinite(float(max_case_regression)) or max_case_regression < 0:
        raise CohortMismatchError(MismatchReason.INVALID_SCORE, "max_case_regression must be finite and non-negative")

    # 1. Fail closed before any delta math if cohorts do not match.
    validate_cohort_parity(baseline, candidate)

    # 2. Pair each (case_id, seed) deterministically in baseline cohort order.
    cand_by_key = {(case.case_id, case.seed): case for case in candidate.cases}
    deltas: list[PairedCaseDelta] = []
    failed_or_missing: list[PairedCaseDelta] = []
    baseline_scores: list[float] = []
    candidate_scores: list[float] = []
    improved_count = 0
    regressed_count = 0
    tied_count = 0
    first_failing_case: PairedCaseDelta | None = None
    unaccepted_regression_case: PairedCaseDelta | None = None
    incomplete_case: PairedCaseDelta | None = None

    for base_case in baseline.cases:
        cand_case = cand_by_key[(base_case.case_id, base_case.seed)]
        both_scored = base_case.score is not None and cand_case.score is not None
        delta = (cand_case.score - base_case.score) if both_scored else None

        cand_hard_fail = cand_case.status is not CaseStatus.PASSED
        base_hard_fail = base_case.status is not CaseStatus.PASSED
        numeric_regression = delta is not None and delta < -_EPSILON
        regressed = numeric_regression or (cand_hard_fail and not base_hard_fail)

        if both_scored:
            assert base_case.score is not None and cand_case.score is not None and delta is not None
            baseline_scores.append(base_case.score)
            candidate_scores.append(cand_case.score)
            if delta > _EPSILON:
                improved_count += 1
            elif delta < -_EPSILON:
                regressed_count += 1
            else:
                tied_count += 1
        elif regressed:
            regressed_count += 1

        reason = cand_case.failure_reason or base_case.failure_reason
        if reason is None and regressed and delta is not None:
            reason = f"score_regressed:{base_case.score}->{cand_case.score} (delta={delta:+.6g})"
        elif reason is None and cand_hard_fail:
            reason = f"candidate_{cand_case.status.value}"
        elif reason is None and base_hard_fail:
            reason = f"baseline_{base_case.status.value}"

        paired = PairedCaseDelta(
            case_id=base_case.case_id,
            seed=base_case.seed,
            baseline_score=base_case.score,
            candidate_score=cand_case.score,
            delta=delta,
            baseline_status=base_case.status,
            candidate_status=cand_case.status,
            regressed=regressed,
            failure_reason=reason,
            baseline_evidence_sha256=base_case.evidence_sha256,
            candidate_evidence_sha256=cand_case.evidence_sha256,
        )
        deltas.append(paired)

        if base_hard_fail or cand_hard_fail or not both_scored:
            failed_or_missing.append(paired)
            if (
                base_case.status in (CaseStatus.MISSING, CaseStatus.ERROR)
                or cand_case.status in (CaseStatus.MISSING, CaseStatus.ERROR)
                or not both_scored
            ) and incomplete_case is None:
                incomplete_case = paired

        if first_failing_case is None and (cand_hard_fail or regressed):
            first_failing_case = paired

        exceeds_drop = delta is not None and delta < -(float(max_case_regression) + _EPSILON)
        if unaccepted_regression_case is None and ((cand_hard_fail and not base_hard_fail) or exceeds_drop):
            unaccepted_regression_case = paired

    if first_failing_case is None and failed_or_missing:
        first_failing_case = failed_or_missing[0]

    scored_pairs = len(baseline_scores)
    if scored_pairs > 0:
        baseline_mean: float | None = math.fsum(baseline_scores) / scored_pairs
        candidate_mean: float | None = math.fsum(candidate_scores) / scored_pairs
        mean_delta: float | None = candidate_mean - baseline_mean
    else:
        baseline_mean = None
        candidate_mean = None
        mean_delta = None

    # 3. Determine auditable decision and rationale.
    if decision_override is not None:
        outcome = DecisionOutcome(decision_override)
        rationale = rationale_override or f"Operator-recorded {outcome.value} decision over {len(deltas)} matched pairs."
    elif scored_pairs == 0 or incomplete_case is not None:
        outcome = DecisionOutcome.RETEST
        ref = incomplete_case or first_failing_case
        case_desc = f"{ref.case_id} (seed={ref.seed})" if ref is not None else "unknown"
        rationale = (
            f"Retest required: incomplete evaluation with {len(failed_or_missing)} failed/missing case(s); "
            f"first affected case {case_desc}."
        )
    elif unaccepted_regression_case is not None:
        assert mean_delta is not None
        if mean_delta > float(min_improvement) + _EPSILON:
            outcome = DecisionOutcome.RETEST
            rationale = (
                f"Retest required: mean improved by {mean_delta:+.6g} over {scored_pairs} matched pairs, "
                f"but case {unaccepted_regression_case.case_id} (seed={unaccepted_regression_case.seed}) regressed/failed."
            )
        else:
            outcome = DecisionOutcome.REJECT
            rationale = (
                f"Rejected: mean delta {mean_delta:+.6g} did not exceed threshold {min_improvement:+.6g} "
                f"and case {unaccepted_regression_case.case_id} (seed={unaccepted_regression_case.seed}) regressed/failed."
            )
    elif mean_delta is not None and mean_delta > float(min_improvement) + _EPSILON:
        outcome = DecisionOutcome.KEEP
        if first_failing_case is not None:
            rationale = (
                f"Kept: mean improved by {mean_delta:+.6g} over {scored_pairs} matched pairs within allowed regression bound; "
                f"retained first regressed case {first_failing_case.case_id} (seed={first_failing_case.seed})."
            )
        else:
            rationale = (
                f"Kept: mean improved by {mean_delta:+.6g} over {scored_pairs} matched pairs "
                f"({improved_count} improved, {tied_count} tied, 0 regressed)."
            )
    else:
        outcome = DecisionOutcome.REJECT
        delta_str = "n/a" if mean_delta is None else f"{mean_delta:+.6g}"
        rationale = f"Rejected: mean delta {delta_str} did not exceed required improvement {min_improvement:+.6g}."

    if rationale_override is not None and decision_override is None:
        rationale = rationale_override

    # 4. Assemble content-addressed evidence citations and spend summary.
    citations: list[EvidenceCitation] = [
        EvidenceCitation(
            role="baseline_run",
            locator=f"run://{baseline.run_id}",
            content_sha256=baseline.content_sha256,
        ),
        EvidenceCitation(
            role="candidate_run",
            locator=f"run://{candidate.run_id}",
            content_sha256=candidate.content_sha256,
        ),
        EvidenceCitation(
            role="baseline_spend",
            locator=f"spend://{baseline.run_id}",
            content_sha256=baseline.spend.receipt_sha256 or canonical_sha256(baseline.spend.to_dict()),
        ),
        EvidenceCitation(
            role="candidate_spend",
            locator=f"spend://{candidate.run_id}",
            content_sha256=candidate.spend.receipt_sha256 or canonical_sha256(candidate.spend.to_dict()),
        ),
    ]
    if first_failing_case is not None:
        citations.append(
            EvidenceCitation(
                role="first_failing_case",
                locator=f"case://{first_failing_case.case_id}#seed={first_failing_case.seed}",
                content_sha256=(
                    first_failing_case.candidate_evidence_sha256
                    or first_failing_case.baseline_evidence_sha256
                    or canonical_sha256(first_failing_case.to_dict())
                ),
            )
        )
    seen_citations = {(c.role, c.locator, c.content_sha256) for c in citations}
    for citation in extra_citations:
        if not isinstance(citation, EvidenceCitation):
            raise CohortMismatchError(
                MismatchReason.INVALID_DIGEST,
                f"extra_citations entries must be EvidenceCitation, got {type(citation).__name__}",
            )
        key = (citation.role, citation.locator, citation.content_sha256)
        if key not in seen_citations:
            seen_citations.add(key)
            citations.append(citation)

    spend = SpendSummary(
        baseline_cost_usd=baseline.spend.cost_usd,
        candidate_cost_usd=candidate.spend.cost_usd,
        total_cost_usd=baseline.spend.cost_usd + candidate.spend.cost_usd,
        delta_cost_usd=candidate.spend.cost_usd - baseline.spend.cost_usd,
        baseline_tokens=baseline.spend.total_tokens,
        candidate_tokens=candidate.spend.total_tokens,
        total_evaluations=_combined_count(baseline.spend.evaluations, candidate.spend.evaluations),
        currency=candidate.spend.currency,
    )

    unsigned = {
        "schema": DECISION_SCHEMA,
        "decision": outcome.value,
        "rationale": rationale,
        "baseline_run_id": baseline.run_id,
        "candidate_run_id": candidate.run_id,
        "split": baseline.split,
        "evaluator_digest": baseline.evaluator_digest,
        "input_digest": baseline.input_digest,
        "baseline_version_digest": baseline.version_digest,
        "candidate_version_digest": candidate.version_digest,
        "cohort_size": len(deltas),
        "scored_pairs": scored_pairs,
        "baseline_mean": baseline_mean,
        "candidate_mean": candidate_mean,
        "mean_delta": mean_delta,
        "improved_count": improved_count,
        "regressed_count": regressed_count,
        "tied_count": tied_count,
        "failed_or_missing_cases": [case.to_dict() for case in failed_or_missing],
        "first_failing_case": None if first_failing_case is None else first_failing_case.to_dict(),
        "case_deltas": [case.to_dict() for case in deltas],
        "citations": [citation.to_dict() for citation in citations],
        "spend": spend.to_dict(),
    }
    return ComparisonDecision(
        schema=DECISION_SCHEMA,
        decision=outcome,
        rationale=rationale,
        baseline_run_id=baseline.run_id,
        candidate_run_id=candidate.run_id,
        split=baseline.split,
        evaluator_digest=baseline.evaluator_digest,
        input_digest=baseline.input_digest,
        baseline_version_digest=baseline.version_digest,
        candidate_version_digest=candidate.version_digest,
        cohort_size=len(deltas),
        scored_pairs=scored_pairs,
        baseline_mean=baseline_mean,
        candidate_mean=candidate_mean,
        mean_delta=mean_delta,
        improved_count=improved_count,
        regressed_count=regressed_count,
        tied_count=tied_count,
        failed_or_missing_cases=tuple(failed_or_missing),
        first_failing_case=first_failing_case,
        case_deltas=tuple(deltas),
        citations=tuple(citations),
        spend=spend,
        decision_sha256=canonical_sha256(unsigned),
    )
