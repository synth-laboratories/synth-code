"""Swappable matched evaluators and paired confidence-interval analysis.

Implements SUB-599 evaluator contracts:
- Binds every evaluation result to exact `(baseline_rev, candidate_rev, seed_set,
  scoring_version, env_digest, raw_receipts)` and explicit `is_synthetic` labeling.
- Rejects mismatched cohorts cleanly (`EvaluationDecision.INCOMPATIBLE`), separates
  overlap-only diagnostics (`OverlapDiagnostic`) from authoritative results, and
  suppresses positive wakes.
- Preserves missing and failed measurements without coercing `None` to `0`.
- Provides `PairedConfidenceEvaluator` (exact Student-t paired CI) and swappable
  `SignTestPairedEvaluator` conforming to the `MatchedEvaluator` protocol.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from statistics import fmean, stdev
from typing import Any, Final, Protocol, runtime_checkable

from ._stats import SUPPORTED_CONFIDENCE_LEVELS, paired_t_critical

__all__ = (
    "EVALUATION_RESULT_SCHEMA",
    "ConfidenceInterval",
    "DecisionRule",
    "EvaluationDecision",
    "EvaluatorError",
    "EvaluatorProvenance",
    "MatchedEvaluationResult",
    "MatchedEvaluator",
    "MatchedSeedPair",
    "OverlapDiagnostic",
    "PairedConfidenceEvaluator",
    "RawReceiptRef",
    "SignTestPairedEvaluator",
    "TrialMeasurement",
    "evaluate_matched_pairs",
    "load_craftax_public_pair",
    "load_craftax_runs",
    "paired_t_critical",
)

EVALUATION_RESULT_SCHEMA: Final[str] = "synth.matched-evaluation-result.v1"
_HEX64_RE: Final[re.Pattern[str]] = re.compile(r"^(?:sha256:)?[0-9a-f]{64}\Z")


class EvaluationDecision(StrEnum):
    """Traceable verdict emitted by a MatchedEvaluator."""

    KEEP = "keep"
    REJECT = "reject"
    INCOMPATIBLE = "incompatible"
    INCONCLUSIVE = "inconclusive"


class EvaluatorError(ValueError):
    """Typed boundary error raised on invalid evaluator contracts or inputs."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _require_nonempty(value: object, field_name: str) -> str:
    if type(value) is not str or not value.strip() or "\x00" in value:
        raise EvaluatorError(f"invalid_{field_name}", f"{field_name} must be a non-empty string.")
    return value.strip()


def _require_digest(value: object, field_name: str) -> str:
    cleaned = _require_nonempty(value, field_name)
    if _HEX64_RE.fullmatch(cleaned) is None:
        raise EvaluatorError(
            f"invalid_{field_name}",
            f"{field_name} must be a 64-char hex SHA-256 digest (optional 'sha256:' prefix).",
        )
    return cleaned


def _require_finite_opt(value: object, field_name: str) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise EvaluatorError(f"invalid_{field_name}", f"{field_name} must be a finite number or None.")
    return float(value)


def _canonical_sha256(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class RawReceiptRef:
    """Immutable reference binding an evaluation to its raw source receipt."""

    receipt_id: str
    arm: str
    sha256: str
    path: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "receipt_id", _require_nonempty(self.receipt_id, "receipt_id"))
        arm = _require_nonempty(self.arm, "arm")
        if arm not in {"baseline", "candidate", "paired"}:
            raise EvaluatorError("invalid_arm", f"arm must be baseline, candidate, or paired (got {arm!r}).")
        object.__setattr__(self, "arm", arm)
        object.__setattr__(self, "sha256", _require_digest(self.sha256, "receipt.sha256"))
        if self.path is not None:
            object.__setattr__(self, "path", _require_nonempty(self.path, "receipt.path"))

    def to_dict(self) -> dict[str, Any]:
        return {"receipt_id": self.receipt_id, "arm": self.arm, "sha256": self.sha256, "path": self.path}


@dataclass(frozen=True, slots=True)
class EvaluatorProvenance:
    """Exact immutable provenance binding an evaluation to revisions, seeds, env, and receipts."""

    baseline_rev: str
    candidate_rev: str
    seed_set: tuple[int, ...]
    scoring_version: str
    env_digest: str
    raw_receipts: tuple[RawReceiptRef, ...]
    is_synthetic: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "baseline_rev", _require_nonempty(self.baseline_rev, "baseline_rev"))
        object.__setattr__(self, "candidate_rev", _require_nonempty(self.candidate_rev, "candidate_rev"))
        seeds = tuple(self.seed_set)
        if not seeds or any(type(s) is not int or s < 0 for s in seeds):
            raise EvaluatorError("invalid_seed_set", "seed_set must be non-empty non-negative ints.")
        if len(set(seeds)) != len(seeds):
            raise EvaluatorError("duplicate_seed_set", "seed_set must not contain duplicate seeds.")
        object.__setattr__(self, "seed_set", seeds)
        object.__setattr__(self, "scoring_version", _require_nonempty(self.scoring_version, "scoring_version"))
        object.__setattr__(self, "env_digest", _require_digest(self.env_digest, "env_digest"))
        receipts = tuple(self.raw_receipts)
        if not receipts:
            raise EvaluatorError("missing_raw_receipts", "raw_receipts must contain at least one receipt ref.")
        object.__setattr__(self, "raw_receipts", receipts)
        if type(self.is_synthetic) is not bool:
            raise EvaluatorError("invalid_is_synthetic", "is_synthetic must be bool.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_rev": self.baseline_rev,
            "candidate_rev": self.candidate_rev,
            "seed_set": list(self.seed_set),
            "scoring_version": self.scoring_version,
            "env_digest": self.env_digest,
            "raw_receipts": [r.to_dict() for r in self.raw_receipts],
            "is_synthetic": self.is_synthetic,
        }


@dataclass(frozen=True, slots=True)
class TrialMeasurement:
    """Single seed measurement; missing values stay None with an explicit reason."""

    seed: int
    steps: float | None
    achievements: float | None
    score: float | None = None
    died: bool | None = None
    invalid_actions: int = 0
    policy_error: bool = False
    error: str | None = None
    unavailable_reason: str | None = None
    receipt_sha256: str | None = None

    def __post_init__(self) -> None:
        if type(self.seed) is not int or self.seed < 0:
            raise EvaluatorError("invalid_seed", "seed must be a non-negative int.")
        steps = _require_finite_opt(self.steps, "steps")
        ach = _require_finite_opt(self.achievements, "achievements")
        score = _require_finite_opt(self.score, "score")
        object.__setattr__(self, "steps", steps)
        object.__setattr__(self, "achievements", ach)
        object.__setattr__(self, "score", score)
        if type(self.invalid_actions) is not int or self.invalid_actions < 0:
            raise EvaluatorError("invalid_invalid_actions", "invalid_actions must be a non-negative int.")
        if type(self.policy_error) is not bool:
            raise EvaluatorError("invalid_policy_error", "policy_error must be bool.")
        if self.receipt_sha256 is not None:
            object.__setattr__(self, "receipt_sha256", _require_digest(self.receipt_sha256, "receipt_sha256"))
        if (steps is None or ach is None) and self.unavailable_reason is None and self.error is None:
            raise EvaluatorError(
                "missing_unavailable_reason",
                f"seed {self.seed} has missing measurement without unavailable_reason or error.",
            )

    @property
    def is_valid_measurement(self) -> bool:
        return (
            self.steps is not None
            and self.achievements is not None
            and not self.policy_error
            and self.invalid_actions == 0
            and self.error is None
        )


@dataclass(frozen=True, slots=True)
class DecisionRule:
    """Declared pre-evaluation decision rule (recorded before replay or scoring)."""

    min_mean_step_delta: float = 0.0
    require_ci_lower_above: float | None = 0.0
    confidence_level: float = 0.95
    preserve_achievements: bool = True
    min_achievement_delta: float = 0.0
    require_no_per_seed_achievement_loss: bool = False
    require_score_non_decreasing: bool = False
    min_matched_pairs: int = 2
    estimator: str = "paired_t_interval"

    def __post_init__(self) -> None:
        if self.confidence_level not in SUPPORTED_CONFIDENCE_LEVELS:
            raise EvaluatorError("invalid_confidence_level", f"Unsupported confidence {self.confidence_level}.")
        if type(self.min_matched_pairs) is not int or self.min_matched_pairs < 2:
            raise EvaluatorError("invalid_min_matched_pairs", "min_matched_pairs must be >= 2.")
        object.__setattr__(self, "estimator", _require_nonempty(self.estimator, "estimator"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_mean_step_delta": self.min_mean_step_delta,
            "require_ci_lower_above": self.require_ci_lower_above,
            "confidence_level": self.confidence_level,
            "preserve_achievements": self.preserve_achievements,
            "min_achievement_delta": self.min_achievement_delta,
            "require_no_per_seed_achievement_loss": self.require_no_per_seed_achievement_loss,
            "require_score_non_decreasing": self.require_score_non_decreasing,
            "min_matched_pairs": self.min_matched_pairs,
            "estimator": self.estimator,
        }


@dataclass(frozen=True, slots=True)
class ConfidenceInterval:
    """Paired confidence interval preserving uncertainty explicitly."""

    level: float
    lower: float
    upper: float
    includes_zero: bool
    df: int
    estimator: str
    exploratory: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "lower": self.lower,
            "upper": self.upper,
            "includes_zero": self.includes_zero,
            "df": self.df,
            "estimator": self.estimator,
            "exploratory": self.exploratory,
        }


@dataclass(frozen=True, slots=True)
class MatchedSeedPair:
    """One strictly paired baseline-vs-candidate seed observation."""

    seed: int
    baseline_steps: float | None
    candidate_steps: float | None
    step_delta: float | None
    baseline_achievements: float | None
    candidate_achievements: float | None
    achievement_delta: float | None
    valid: bool
    issue_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "baseline_steps": self.baseline_steps,
            "candidate_steps": self.candidate_steps,
            "step_delta": self.step_delta,
            "baseline_achievements": self.baseline_achievements,
            "candidate_achievements": self.candidate_achievements,
            "achievement_delta": self.achievement_delta,
            "valid": self.valid,
            "issue_reason": self.issue_reason,
        }


@dataclass(frozen=True, slots=True)
class OverlapDiagnostic:
    """Non-authoritative overlap analysis surfaced ONLY when cohorts are mismatched."""

    overlapping_seeds: tuple[int, ...]
    baseline_only_seeds: tuple[int, ...]
    candidate_only_seeds: tuple[int, ...]
    raw_baseline_mean_steps: float | None
    raw_candidate_mean_steps: float | None
    overlap_baseline_mean_steps: float | None
    overlap_candidate_mean_steps: float | None
    overlap_mean_step_delta: float | None
    overlap_baseline_mean_achievements: float | None
    overlap_candidate_mean_achievements: float | None
    overlap_mean_achievement_delta: float | None
    label: str = "diagnostic_overlap_only_non_authoritative"

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "overlapping_seeds": list(self.overlapping_seeds),
            "baseline_only_seeds": list(self.baseline_only_seeds),
            "candidate_only_seeds": list(self.candidate_only_seeds),
            "raw_baseline_mean_steps": self.raw_baseline_mean_steps,
            "raw_candidate_mean_steps": self.raw_candidate_mean_steps,
            "overlap_baseline_mean_steps": self.overlap_baseline_mean_steps,
            "overlap_candidate_mean_steps": self.overlap_candidate_mean_steps,
            "overlap_mean_step_delta": self.overlap_mean_step_delta,
            "overlap_baseline_mean_achievements": self.overlap_baseline_mean_achievements,
            "overlap_candidate_mean_achievements": self.overlap_candidate_mean_achievements,
            "overlap_mean_achievement_delta": self.overlap_mean_achievement_delta,
        }


@dataclass(frozen=True, slots=True)
class MatchedEvaluationResult:
    """Immutable revision-bound result from a MatchedEvaluator."""

    evaluation_id: str
    evaluator_name: str
    provenance: EvaluatorProvenance
    decision_rule: DecisionRule
    decision: EvaluationDecision
    cohort_compatible: bool
    mismatch_reasons: tuple[str, ...]
    wake_advisor: bool
    summary_reason: str
    matched_seed_count: int
    missing_seed_count: int
    failed_seed_count: int
    baseline_mean_steps: float | None
    candidate_mean_steps: float | None
    mean_step_delta: float | None
    step_ci: ConfidenceInterval | None
    baseline_mean_achievements: float | None
    candidate_mean_achievements: float | None
    mean_achievement_delta: float | None
    baseline_mean_score: float | None
    candidate_mean_score: float | None
    gains: int
    losses: int
    ties: int
    pairs: tuple[MatchedSeedPair, ...]
    overlap_diagnostic: OverlapDiagnostic | None
    result_sha256: str
    schema_version: str = EVALUATION_RESULT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "evaluation_id": self.evaluation_id,
            "evaluator_name": self.evaluator_name,
            "provenance": self.provenance.to_dict(),
            "decision_rule": self.decision_rule.to_dict(),
            "decision": self.decision.value,
            "cohort_compatible": self.cohort_compatible,
            "mismatch_reasons": list(self.mismatch_reasons),
            "wake_advisor": self.wake_advisor,
            "summary_reason": self.summary_reason,
            "matched_seed_count": self.matched_seed_count,
            "missing_seed_count": self.missing_seed_count,
            "failed_seed_count": self.failed_seed_count,
            "baseline_mean_steps": self.baseline_mean_steps,
            "candidate_mean_steps": self.candidate_mean_steps,
            "mean_step_delta": self.mean_step_delta,
            "step_ci": self.step_ci.to_dict() if self.step_ci is not None else None,
            "baseline_mean_achievements": self.baseline_mean_achievements,
            "candidate_mean_achievements": self.candidate_mean_achievements,
            "mean_achievement_delta": self.mean_achievement_delta,
            "baseline_mean_score": self.baseline_mean_score,
            "candidate_mean_score": self.candidate_mean_score,
            "gains": self.gains,
            "losses": self.losses,
            "ties": self.ties,
            "pairs": [p.to_dict() for p in self.pairs],
            "overlap_diagnostic": (
                self.overlap_diagnostic.to_dict() if self.overlap_diagnostic is not None else None
            ),
            "result_sha256": self.result_sha256,
        }


@runtime_checkable
class MatchedEvaluator(Protocol):
    """Swappable matched-pair evaluator interface."""

    @property
    def name(self) -> str: ...

    def evaluate(
        self,
        baseline: Sequence[TrialMeasurement],
        candidate: Sequence[TrialMeasurement],
        *,
        provenance: EvaluatorProvenance,
        rule: DecisionRule | None = None,
        evaluation_id: str | None = None,
    ) -> MatchedEvaluationResult: ...


def _mean_or_none(values: Sequence[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return fmean(present) if present else None


def _index_arm(measurements: Sequence[TrialMeasurement], arm_name: str) -> tuple[dict[int, TrialMeasurement], list[str]]:
    indexed: dict[int, TrialMeasurement] = {}
    errors: list[str] = []
    for item in measurements:
        if item.seed in indexed:
            errors.append(f"duplicate_{arm_name}_seed:{item.seed}")
        else:
            indexed[item.seed] = item
    return indexed, errors


def _build_overlap_diagnostic(
    base_map: Mapping[int, TrialMeasurement], cand_map: Mapping[int, TrialMeasurement]
) -> OverlapDiagnostic:
    base_seeds, cand_seeds = set(base_map), set(cand_map)
    overlap = tuple(sorted(base_seeds & cand_seeds))
    ov_b_steps = _mean_or_none([base_map[s].steps for s in overlap])
    ov_c_steps = _mean_or_none([cand_map[s].steps for s in overlap])
    ov_b_ach = _mean_or_none([base_map[s].achievements for s in overlap])
    ov_c_ach = _mean_or_none([cand_map[s].achievements for s in overlap])
    return OverlapDiagnostic(
        overlapping_seeds=overlap,
        baseline_only_seeds=tuple(sorted(base_seeds - cand_seeds)),
        candidate_only_seeds=tuple(sorted(cand_seeds - base_seeds)),
        raw_baseline_mean_steps=_mean_or_none([m.steps for m in base_map.values()]),
        raw_candidate_mean_steps=_mean_or_none([m.steps for m in cand_map.values()]),
        overlap_baseline_mean_steps=ov_b_steps,
        overlap_candidate_mean_steps=ov_c_steps,
        overlap_mean_step_delta=(
            ov_c_steps - ov_b_steps if ov_b_steps is not None and ov_c_steps is not None else None
        ),
        overlap_baseline_mean_achievements=ov_b_ach,
        overlap_candidate_mean_achievements=ov_c_ach,
        overlap_mean_achievement_delta=(
            ov_c_ach - ov_b_ach if ov_b_ach is not None and ov_c_ach is not None else None
        ),
    )


def evaluate_matched_pairs(
    baseline: Sequence[TrialMeasurement],
    candidate: Sequence[TrialMeasurement],
    *,
    provenance: EvaluatorProvenance,
    rule: DecisionRule | None = None,
    evaluator_name: str = "paired_t_ci_v1",
    evaluation_id: str | None = None,
) -> MatchedEvaluationResult:
    """Evaluate strictly matched baseline/candidate pairs with exact CI & mismatch guardrails."""
    active_rule = rule if rule is not None else DecisionRule()
    base_map, base_dups = _index_arm(baseline, "baseline")
    cand_map, cand_dups = _index_arm(candidate, "candidate")
    mismatch_reasons: list[str] = [*base_dups, *cand_dups]
    if provenance.baseline_rev == provenance.candidate_rev:
        mismatch_reasons.append("identical_baseline_and_candidate_revision")

    base_seeds, cand_seeds, declared_seeds = set(base_map), set(cand_map), set(provenance.seed_set)
    if base_seeds != cand_seeds:
        mismatch_reasons.append("seed_set_mismatch")
    if base_seeds != declared_seeds or cand_seeds != declared_seeds:
        mismatch_reasons.append("declared_seed_set_mismatch")

    eval_id = evaluation_id or f"eval:{provenance.baseline_rev[:8]}_vs_{provenance.candidate_rev[:8]}"
    if mismatch_reasons:
        diagnostic = _build_overlap_diagnostic(base_map, cand_map)
        digest = _canonical_sha256(
            {
                "evaluation_id": eval_id,
                "evaluator_name": evaluator_name,
                "provenance": provenance.to_dict(),
                "rule": active_rule.to_dict(),
                "decision": EvaluationDecision.INCOMPATIBLE.value,
                "mismatch_reasons": mismatch_reasons,
                "overlap_diagnostic": diagnostic.to_dict(),
            }
        )
        return MatchedEvaluationResult(
            eval_id, evaluator_name, provenance, active_rule, EvaluationDecision.INCOMPATIBLE, False,
            tuple(mismatch_reasons), False,
            f"Incompatible cohort ({', '.join(mismatch_reasons)}); positive wake suppressed.",
            0, len(declared_seeds - (base_seeds & cand_seeds)), 0,
            None, None, None, None, None, None, None, None, None, 0, 0, 0, (), diagnostic, digest,
        )

    pairs: list[MatchedSeedPair] = []
    vb_steps: list[float] = []
    vc_steps: list[float] = []
    v_deltas: list[float] = []
    vb_ach: list[float] = []
    vc_ach: list[float] = []
    vb_scores: list[float] = []
    vc_scores: list[float] = []
    missing_count = failed_count = 0

    for seed in provenance.seed_set:
        b, c = base_map[seed], cand_map[seed]
        issue: str | None = None
        if b.steps is None or b.achievements is None or c.steps is None or c.achievements is None:
            missing_count += 1
            issue = b.unavailable_reason or c.unavailable_reason or "missing_measurement"
        elif not b.is_valid_measurement or not c.is_valid_measurement:
            failed_count += 1
            issue = b.error or c.error or "episode_policy_or_action_error"

        if issue is not None:
            pairs.append(
                MatchedSeedPair(seed, b.steps, c.steps, None, b.achievements, c.achievements, None, False, issue)
            )
            continue

        assert b.steps is not None and c.steps is not None and b.achievements is not None and c.achievements is not None
        sd_val, ad_val = c.steps - b.steps, c.achievements - b.achievements
        vb_steps.append(b.steps)
        vc_steps.append(c.steps)
        v_deltas.append(sd_val)
        vb_ach.append(b.achievements)
        vc_ach.append(c.achievements)
        if b.score is not None and c.score is not None:
            vb_scores.append(b.score)
            vc_scores.append(c.score)
        pairs.append(MatchedSeedPair(seed, b.steps, c.steps, sd_val, b.achievements, c.achievements, ad_val, True, None))

    matched_n = len(v_deltas)
    base_ms = fmean(vb_steps) if matched_n else None
    cand_ms = fmean(vc_steps) if matched_n else None
    mean_sd = fmean(v_deltas) if matched_n else None
    base_ma = fmean(vb_ach) if matched_n else None
    cand_ma = fmean(vc_ach) if matched_n else None
    mean_ad = cand_ma - base_ma if base_ma is not None and cand_ma is not None else None
    base_sc = fmean(vb_scores) if vb_scores else None
    cand_sc = fmean(vc_scores) if vc_scores else None

    ci: ConfidenceInterval | None = None
    if matched_n >= 2 and mean_sd is not None:
        df = matched_n - 1
        margin = paired_t_critical(df, active_rule.confidence_level) * stdev(v_deltas) / math.sqrt(matched_n)
        lower, upper = mean_sd - margin, mean_sd + margin
        ci = ConfidenceInterval(
            active_rule.confidence_level, lower, upper, lower <= 0.0 <= upper, df, active_rule.estimator, True
        )

    decision, wake_advisor, reason = _decide(
        rule=active_rule,
        matched_n=matched_n,
        missing_count=missing_count,
        failed_count=failed_count,
        mean_step_delta=mean_sd,
        step_ci=ci,
        mean_ach_delta=mean_ad,
        base_mean_score=base_sc,
        cand_mean_score=cand_sc,
        pairs=pairs,
    )
    digest = _canonical_sha256(
        {
            "evaluation_id": eval_id,
            "evaluator_name": evaluator_name,
            "provenance": provenance.to_dict(),
            "rule": active_rule.to_dict(),
            "decision": decision.value,
            "wake_advisor": wake_advisor,
            "mean_step_delta": mean_sd,
            "mean_achievement_delta": mean_ad,
            "step_ci": ci.to_dict() if ci is not None else None,
            "matched_seed_count": matched_n,
            "missing_seed_count": missing_count,
            "failed_seed_count": failed_count,
        }
    )
    return MatchedEvaluationResult(
        evaluation_id=eval_id,
        evaluator_name=evaluator_name,
        provenance=provenance,
        decision_rule=active_rule,
        decision=decision,
        cohort_compatible=True,
        mismatch_reasons=(),
        wake_advisor=wake_advisor,
        summary_reason=reason,
        matched_seed_count=matched_n,
        missing_seed_count=missing_count,
        failed_seed_count=failed_count,
        baseline_mean_steps=base_ms,
        candidate_mean_steps=cand_ms,
        mean_step_delta=mean_sd,
        step_ci=ci,
        baseline_mean_achievements=base_ma,
        candidate_mean_achievements=cand_ma,
        mean_achievement_delta=mean_ad,
        baseline_mean_score=base_sc,
        candidate_mean_score=cand_sc,
        gains=sum(d > 0 for d in v_deltas),
        losses=sum(d < 0 for d in v_deltas),
        ties=sum(d == 0 for d in v_deltas),
        pairs=tuple(pairs),
        overlap_diagnostic=None,
        result_sha256=digest,
    )


def _decide(
    *,
    rule: DecisionRule,
    matched_n: int,
    missing_count: int,
    failed_count: int,
    mean_step_delta: float | None,
    step_ci: ConfidenceInterval | None,
    mean_ach_delta: float | None,
    base_mean_score: float | None,
    cand_mean_score: float | None,
    pairs: Sequence[MatchedSeedPair],
) -> tuple[EvaluationDecision, bool, str]:
    if missing_count > 0 or failed_count > 0:
        return EvaluationDecision.INCONCLUSIVE, False, f"Incomplete evidence ({missing_count} missing, {failed_count} failed)."
    if matched_n < rule.min_matched_pairs or mean_step_delta is None or step_ci is None:
        return EvaluationDecision.INCONCLUSIVE, False, f"Insufficient matched pairs ({matched_n} < {rule.min_matched_pairs})."
    if mean_step_delta <= 0.0:
        return EvaluationDecision.REJECT, False, f"Survival regressed/flat (delta={mean_step_delta:.2f})."
    if rule.preserve_achievements:
        if mean_ach_delta is None or mean_ach_delta < rule.min_achievement_delta:
            return EvaluationDecision.REJECT, False, f"Achievements regressed (delta={mean_ach_delta})."
        if rule.require_no_per_seed_achievement_loss and any(
            p.achievement_delta is not None and p.achievement_delta < 0.0 for p in pairs
        ):
            return EvaluationDecision.REJECT, False, "Per-seed achievement loss detected."
    if (
        rule.require_score_non_decreasing
        and base_mean_score is not None
        and cand_mean_score is not None
        and cand_mean_score < base_mean_score
    ):
        return EvaluationDecision.REJECT, False, f"Mean score regressed ({base_mean_score:.4f} -> {cand_mean_score:.4f})."
    if mean_step_delta < rule.min_mean_step_delta:
        return EvaluationDecision.INCONCLUSIVE, False, f"Gain {mean_step_delta:.2f} below {rule.min_mean_step_delta:.2f}."
    if rule.require_ci_lower_above is not None and step_ci.lower <= rule.require_ci_lower_above:
        return EvaluationDecision.INCONCLUSIVE, False, f"CI lower {step_ci.lower:.2f} <= {rule.require_ci_lower_above:.2f}."
    return EvaluationDecision.KEEP, True, f"Credible gain +{mean_step_delta:.2f} steps, achievements delta {mean_ach_delta:+.2f}."


class PairedConfidenceEvaluator:
    """Default swappable evaluator computing paired Student-t confidence intervals."""

    def __init__(self, *, name: str = "paired_t_ci_v1") -> None:
        self._name = _require_nonempty(name, "name")

    @property
    def name(self) -> str:
        return self._name

    def evaluate(
        self,
        baseline: Sequence[TrialMeasurement],
        candidate: Sequence[TrialMeasurement],
        *,
        provenance: EvaluatorProvenance,
        rule: DecisionRule | None = None,
        evaluation_id: str | None = None,
    ) -> MatchedEvaluationResult:
        return evaluate_matched_pairs(
            baseline, candidate, provenance=provenance, rule=rule, evaluator_name=self._name, evaluation_id=evaluation_id
        )


class SignTestPairedEvaluator:
    """Swappable non-parametric paired sign-test evaluator using the same contract."""

    def __init__(self, *, name: str = "paired_sign_test_v1", max_p_value: float = 0.05) -> None:
        self._name = _require_nonempty(name, "name")
        if not (0.0 < max_p_value < 1.0):
            raise EvaluatorError("invalid_max_p_value", "max_p_value must be in (0, 1).")
        self._max_p_value = max_p_value

    @property
    def name(self) -> str:
        return self._name

    def evaluate(
        self,
        baseline: Sequence[TrialMeasurement],
        candidate: Sequence[TrialMeasurement],
        *,
        provenance: EvaluatorProvenance,
        rule: DecisionRule | None = None,
        evaluation_id: str | None = None,
    ) -> MatchedEvaluationResult:
        base_res = evaluate_matched_pairs(
            baseline, candidate, provenance=provenance, rule=rule, evaluator_name=self._name, evaluation_id=evaluation_id
        )
        if not base_res.cohort_compatible or base_res.decision is not EvaluationDecision.KEEP:
            return base_res
        non_ties = base_res.gains + base_res.losses
        p_val = (
            1.0
            if non_ties == 0
            else min(1.0, 2.0 * sum(math.comb(non_ties, k) for k in range(base_res.gains, non_ties + 1)) / (2**non_ties))
        )
        if p_val > self._max_p_value:
            body = base_res.to_dict()
            body["decision"] = EvaluationDecision.INCONCLUSIVE.value
            body["wake_advisor"] = False
            body["sign_test_p_value"] = p_val
            return replace(
                base_res,
                decision=EvaluationDecision.INCONCLUSIVE,
                wake_advisor=False,
                summary_reason=f"Sign test not significant (gains={base_res.gains}/{non_ties}, p={p_val:.4f}).",
                result_sha256=_canonical_sha256(body),
            )
        return base_res


def load_craftax_public_pair(
    data: Mapping[str, Any], *, receipt_path: str | None = None
) -> tuple[tuple[TrialMeasurement, ...], tuple[TrialMeasurement, ...], EvaluatorProvenance]:
    """Load `public-pair.json` into typed baseline/candidate measurements + provenance."""
    baseline: list[TrialMeasurement] = []
    candidate: list[TrialMeasurement] = []
    seeds: list[int] = []
    for row in data["pairs"]:
        seed = int(row["seed"])
        seeds.append(seed)
        b, c = row["baseline"], row["candidate"]
        baseline.append(
            TrialMeasurement(
                seed, b["steps"], b["achievements"], b.get("score"), b.get("died"),
                int(b.get("invalid_actions", 0)), bool(b.get("policy_error", False)),
            )
        )
        candidate.append(
            TrialMeasurement(
                seed, c["steps"], c["achievements"], c.get("score"), c.get("died"),
                int(c.get("invalid_actions", 0)), bool(c.get("policy_error", False)),
            )
        )
    provenance = EvaluatorProvenance(
        baseline_rev=str(data["parent"]),
        candidate_rev=str(data["policy"]),
        seed_set=tuple(seeds),
        scoring_version="craftax-public-pair-v1",
        env_digest=str(data["evaluator"]),
        raw_receipts=(RawReceiptRef("craftax-public-pair", "paired", _canonical_sha256(data), receipt_path),),
        is_synthetic=False,
    )
    return tuple(baseline), tuple(candidate), provenance


def load_craftax_runs(
    data: Mapping[str, Any],
) -> tuple[tuple[TrialMeasurement, ...], tuple[TrialMeasurement, ...]]:
    """Load `mismatch27/Craftax/runs.json` into typed baseline and candidate arms."""
    baseline = tuple(
        TrialMeasurement(int(r["seed"]), r.get("steps"), r.get("achievements"), r.get("score"))
        for r in data["baseline"]
    )
    candidate = tuple(
        TrialMeasurement(int(r["seed"]), r.get("steps"), r.get("achievements"), r.get("score"))
        for r in data["candidate"]
    )
    return baseline, candidate
