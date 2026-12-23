"""Built-in Hillclimb promotion review workflow and executor (SYN-6536)."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, NoReturn

from .limits import LIMITS
from .workflow_runtime import (
    AdmissionStatus,
    CommittedEvent,
    RoleGrant,
    ScalarPredicate,
    StoppingConditions,
    TriggerSpec,
    WorkflowDefinition,
    WorkflowEffect,
    WorkflowError,
    WorkflowInputSpec,
    WorkflowLedger,
    WorkflowRefusalCode,
    WorkflowRuntime,
    WorkflowStep,
    WorkspacePolicy,
    _atomic_write_replace,
    _to_plain,
    canonical_digest,
)

__all__ = [
    "PROMOTION_EVENT_KIND",
    "PROMOTION_WORKFLOW_NAME",
    "PROMOTION_WORKFLOW_SLUG",
    "AchievementSummary",
    "ConfirmationAuthorization",
    "EvidenceSplit",
    "Measurement",
    "MeasurementState",
    "OwnerDecision",
    "OwnerDecisionKind",
    "PromotionCriteria",
    "PromotionRefusalCode",
    "PromotionReviewError",
    "PromotionReviewExecutor",
    "PromotionReviewReceipt",
    "PromotionVerdict",
    "RunnerCapabilities",
    "SeedEvaluation",
    "available_execution_modes",
    "build_promotion_workflow_definition",
    "evaluate_promotion_candidate",
]

PROMOTION_WORKFLOW_NAME = "Review a Hillclimb candidate for promotion"
PROMOTION_WORKFLOW_SLUG = "hillclimb-promotion-review"
PROMOTION_EVENT_KIND = "hillclimb.candidate.evaluated"
_RECEIPT_FORMAT = "synth.hillclimb-promotion-review.v1"
_MAX_PAIRED_SEEDS = LIMITS.hillclimb_glyph_heldout_pairs_max
_DEFAULT_MAX_RUNS = LIMITS.artifact_comparison_events_max
_DEFAULT_MAX_EFFECTS = LIMITS.approval_preview_lines

_t_crit_95_table: Mapping[int, float] = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
    8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145,
    15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086, 25: 2.060, 30: 2.042,
}


def _t_critical_95(df: int) -> float:
    if df <= 0:
        raise ValueError("Degrees of freedom must be positive.")
    if df in _t_crit_95_table:
        return _t_crit_95_table[df]
    if df < 25:
        return 2.074
    return 2.048 if df < 30 else 1.960


class PromotionRefusalCode(StrEnum):
    """Typed refusals for Hillclimb promotion review validation and confirmation."""

    INVALID_MEASUREMENT = "promotion_invalid_measurement"
    SEALED_DATA_CONTAMINATION = "promotion_sealed_data_contamination"
    CROSS_RUN_CONTAMINATION = "promotion_cross_run_contamination"
    SEED_LIMIT_EXCEEDED = "promotion_seed_limit_exceeded"
    DUPLICATE_SEED = "promotion_duplicate_seed"
    STALE_CANDIDATE_INPUT = "promotion_stale_candidate_input"
    INVALID_CONFIRMATION = "promotion_invalid_confirmation"
    RECEIPT_NOT_FOUND = "promotion_receipt_not_found"


class PromotionReviewError(ValueError):
    """Typed failure for promotion review boundary checks."""

    def __init__(self, code: PromotionRefusalCode, detail: str, *, context: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail
        self.context = dict(context) if context is not None else {}


def _refuse(code: PromotionRefusalCode, detail: str, **context: Any) -> NoReturn:
    raise PromotionReviewError(code, detail, context=context or None)


class MeasurementState(StrEnum):
    """Distinct measurement state; missing measurements never collapse to zero."""

    MEASURED = "measured"
    UNAVAILABLE = "unavailable"


class EvidenceSplit(StrEnum):
    """Strict isolation boundary between proposer-visible dev data and sealed confirmation."""

    DEV = "dev"
    SEALED_CONFIRMATION = "sealed_confirmation"


class PromotionVerdict(StrEnum):
    """Deterministic promotion review outcome."""

    PROMOTE_ELIGIBLE = "promote_eligible"
    REFUSE_REGRESSION = "refuse_regression"
    REFUSE_SEED_MIX_ARTIFACT = "refuse_seed_mix_artifact"
    ABSTAIN_INCOMPLETE = "abstain_incomplete"
    ABSTAIN_INCOMPARABLE = "abstain_incomparable"
    INCONCLUSIVE = "inconclusive"


class OwnerDecisionKind(StrEnum):
    """Explicit owner decisions after inspecting a promotion review."""

    RETAIN_BASELINE = "retain_baseline"
    RECORD_INCONCLUSIVE = "record_inconclusive"
    AUTHORIZE_CONFIRMATION = "authorize_confirmation"


@dataclass(frozen=True, slots=True)
class Measurement:
    """Typed scalar measurement preserving Unavailable distinctly from numeric 0."""

    state: MeasurementState
    value: float | None = None
    reason_code: str | None = None

    def __post_init__(self) -> None:
        if self.state is MeasurementState.MEASURED:
            if isinstance(self.value, bool) or type(self.value) not in (int, float):
                _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, "Measured value must be finite int or float.")
            numeric = float(self.value)
            if not math.isfinite(numeric):
                _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, "Measured value must be finite.")
            object.__setattr__(self, "value", numeric)
            if self.reason_code is not None:
                _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, "Measured value cannot carry reason_code.")
        else:
            if self.value is not None:
                _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, "Unavailable measurement must have value=None.")
            if not isinstance(self.reason_code, str) or not self.reason_code.strip():
                _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, "Unavailable measurement requires reason_code.")

    @classmethod
    def measured(cls, value: float) -> Measurement:
        return cls(state=MeasurementState.MEASURED, value=value, reason_code=None)

    @classmethod
    def unavailable(cls, reason_code: str) -> Measurement:
        return cls(state=MeasurementState.UNAVAILABLE, value=None, reason_code=reason_code)

    @classmethod
    def from_raw(cls, raw: Any, *, missing_reason: str = "measurement_missing") -> Measurement:
        if raw is None or raw == "unavailable":
            return cls.unavailable(missing_reason)
        if isinstance(raw, Measurement):
            return raw
        if isinstance(raw, Mapping):
            state_raw = raw.get("state")
            if state_raw == MeasurementState.UNAVAILABLE.value:
                return cls.unavailable(str(raw.get("reason_code") or missing_reason))
            if state_raw == MeasurementState.MEASURED.value:
                return cls.measured(raw.get("value"))
            _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, f"Unknown measurement state {state_raw!r}.")
        return cls.measured(raw)

    @property
    def is_measured(self) -> bool:
        return self.state is MeasurementState.MEASURED

    def _plain_override(self) -> dict[str, Any]:
        return self.to_dict()

    def to_dict(self) -> dict[str, Any]:
        if self.is_measured:
            return {"state": self.state.value, "value": self.value}
        return {"state": self.state.value, "reason_code": self.reason_code}


@dataclass(frozen=True, slots=True)
class SeedEvaluation:
    """Single deterministic seed observation for baseline or candidate."""

    seed_id: str
    evaluator_revision: str
    hillclimb_run_id: str
    policy_id: str
    policy_sha256: str
    reward: Measurement
    achievements: Mapping[str, bool | None]
    trace_ref: str
    split: EvidenceSplit = EvidenceSplit.DEV
    withdrawn: bool = False
    withdrawal_reason: str | None = None

    def __post_init__(self) -> None:
        for name in ("seed_id", "evaluator_revision", "hillclimb_run_id", "policy_id", "policy_sha256", "trace_ref"):
            val = getattr(self, name)
            if not isinstance(val, str) or not val.strip():
                _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, f"SeedEvaluation.{name} must be a non-empty string.")
        for key, achieved in self.achievements.items():
            if achieved is not None and type(achieved) is not bool:
                _refuse(PromotionRefusalCode.INVALID_MEASUREMENT, f"Achievement {key!r} on {self.seed_id!r} must be bool or None.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed_id": self.seed_id, "evaluator_revision": self.evaluator_revision,
            "hillclimb_run_id": self.hillclimb_run_id, "policy_id": self.policy_id,
            "policy_sha256": self.policy_sha256, "reward": self.reward.to_dict(),
            "achievements": {
                k: ({"state": "measured", "value": v} if type(v) is bool else {"state": "unavailable", "reason_code": "achievement_unreported"})
                for k, v in sorted(self.achievements.items())
            },
            "trace_ref": self.trace_ref, "split": self.split.value,
            "withdrawn": self.withdrawn, "withdrawal_reason": self.withdrawal_reason,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> SeedEvaluation:
        split_raw = raw.get("split", EvidenceSplit.DEV.value)
        try:
            split = EvidenceSplit(split_raw)
        except ValueError as exc:
            raise PromotionReviewError(PromotionRefusalCode.INVALID_MEASUREMENT, f"Unsupported split {split_raw!r}.") from exc
        parsed_ach = {
            key: (item["value"] if isinstance(item, Mapping) and item.get("state") == "measured" else None if isinstance(item, Mapping) else item)
            for key, item in raw.get("achievements", {}).items()
        }
        return cls(
            seed_id=raw["seed_id"], evaluator_revision=raw["evaluator_revision"],
            hillclimb_run_id=raw["hillclimb_run_id"], policy_id=raw["policy_id"],
            policy_sha256=raw["policy_sha256"],
            reward=Measurement.from_raw(raw.get("reward"), missing_reason="reward_unreported"),
            achievements=parsed_ach, trace_ref=raw["trace_ref"], split=split,
            withdrawn=bool(raw.get("withdrawn", False)), withdrawal_reason=raw.get("withdrawal_reason"),
        )


@dataclass(frozen=True, slots=True)
class PromotionCriteria:
    """Explicit deterministic thresholds for candidate promotion review."""

    protected_achievements: tuple[str, ...] = ("iron",)
    min_matched_seeds: int = 2
    min_coverage_ratio: float = 0.8
    min_mean_delta: float = 0.0
    min_ci_low: float = 0.0
    allow_cross_run_baseline: bool = False


@dataclass(frozen=True, slots=True)
class RunnerCapabilities:
    """Local runner capability declaration; experimental AR-swarm stays hidden unless supported."""

    supports_ar_swarm: bool = False
    supports_local_confirmation: bool = True


def available_execution_modes(capabilities: RunnerCapabilities) -> tuple[str, ...]:
    """Always expose solo path; show experimental AR-swarm only when runner explicitly supports it."""
    return ("solo", "experimental_ar_swarm") if capabilities.supports_ar_swarm is True else ("solo",)


_DEFAULT_CRITERIA = PromotionCriteria()
_DEFAULT_RUNNER = RunnerCapabilities()


@dataclass(frozen=True, slots=True)
class AchievementSummary:
    """Matched-seed attainment counts for one protected achievement (e.g. iron)."""

    name: str
    baseline_attained: int
    candidate_attained: int
    measured_pairs: int
    gained_seeds: tuple[str, ...]
    lost_seeds: tuple[str, ...]
    preserved_seeds: tuple[str, ...]
    unavailable_seeds: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True, slots=True)
class ConfirmationAuthorization:
    """Bounded local confirmation request bound to the existing job path."""

    authorization_id: str
    workflow_run_id: str
    prediction: str
    job_path: str
    baseline_policy_sha256: str
    candidate_policy_sha256: str
    evaluator_revision: str
    max_seeds: int
    max_spend_usd_micros: int
    approval_digest: str
    approved_by: str
    status: str = "authorized_pending_dispatch"
    dispatched: bool = False

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True, slots=True)
class OwnerDecision:
    """Committed owner decision recorded against a promotion review."""

    kind: OwnerDecisionKind
    actor: str
    rationale: str
    prediction: str | None
    input_digest: str
    recorded_at_seconds: int
    confirmation: ConfirmationAuthorization | None = None

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True, slots=True)
class PromotionReviewReceipt:
    """Durable, revision-bound receipt for one Hillclimb candidate promotion review."""

    workflow_run_id: str
    workflow_revision: str
    workspace_id: str
    hillclimb_run_id: str
    baseline_policy_id: str
    candidate_policy_id: str
    baseline_policy_sha256: str
    candidate_policy_sha256: str
    evaluator_revision: str | None
    verdict: PromotionVerdict
    reason: str
    missing_prerequisites: tuple[str, ...]
    coverage: Mapping[str, Any]
    raw_mean_delta: Measurement
    paired_mean_delta: Measurement
    ci_95_low: Measurement
    ci_95_high: Measurement
    achievements: Mapping[str, AchievementSummary]
    glyph_drilldown: tuple[dict[str, Any], ...]
    advisor_findings: Mapping[str, Any]
    proposer_visible_evidence: Mapping[str, Any]
    sealed_confirmation: Mapping[str, Any] | None
    input_digest: str
    input_status: str
    affected_findings: tuple[str, ...]
    pending_actions: tuple[dict[str, Any], ...]
    owner_decisions: tuple[dict[str, Any], ...]
    incurred_spend_usd_micros: int
    execution_modes: tuple[str, ...]
    experiments_launched: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"format": _RECEIPT_FORMAT} | _to_plain(self)


def build_promotion_workflow_definition(
    *,
    workspace_id: str,
    origin_run: str = "hillclimb-origin",
    origin_event: int = 1,
    cooldown_seconds: int = 0,
    max_runs_per_workspace: int = _DEFAULT_MAX_RUNS,
    predicates: tuple[ScalarPredicate, ...] = (ScalarPredicate(field="status", value="completed"),),
) -> WorkflowDefinition:
    """Build the canonical built-in 'Review a Hillclimb candidate for promotion' workflow."""
    return WorkflowDefinition(
        workflow_id=PROMOTION_WORKFLOW_SLUG,
        name=PROMOTION_WORKFLOW_NAME,
        goal="Compare a completed local Hillclimb candidate against baseline on matched dev seeds and iron attainment.",
        inputs=(
            WorkflowInputSpec("baseline_seeds", "hillclimb.seed_evaluations.dev"),
            WorkflowInputSpec("candidate_seeds", "hillclimb.seed_evaluations.dev"),
            WorkflowInputSpec("evaluator_revision", "sha256_or_semver"),
            WorkflowInputSpec("sealed_confirmation", "hillclimb.sealed_result", required=False),
        ),
        trigger=TriggerSpec(on=PROMOTION_EVENT_KIND, predicates=predicates, require_approved_probe=True),
        steps=(
            WorkflowStep("pair_seeds", "Match baseline and candidate dev seeds", "core"),
            WorkflowStep("glyph_drilldown", "Open relevant seeds and exact traces in Glyph", "visualizer", ("pair_seeds",)),
            WorkflowStep("advisor_review", "Record rival explanations and bounded checks", "advisor", ("pair_seeds", "glyph_drilldown")),
            WorkflowStep("core_decision", "Synthesize verdict and owner confirmation choices", "core", ("advisor_review",)),
        ),
        stopping_conditions=StoppingConditions(
            max_runs_per_workspace=max_runs_per_workspace,
            max_effects_per_run=_DEFAULT_MAX_EFFECTS,
            cooldown_seconds=cooldown_seconds,
            stop_on_verdicts=(PromotionVerdict.REFUSE_REGRESSION.value, PromotionVerdict.REFUSE_SEED_MIX_ARTIFACT.value),
        ),
        role_grants=(
            RoleGrant("core", ("read_dev_evidence", "record_verdict", "propose_confirmation")),
            RoleGrant("advisor", ("read_dev_evidence", "record_note")),
            RoleGrant("visualizer", ("read_dev_evidence", "open_glyph_seeds")),
        ),
        effects=(
            WorkflowEffect("emit_verdict", "promotion_verdict", "core", {"workflow": PROMOTION_WORKFLOW_SLUG}),
            WorkflowEffect("open_lost_seeds", "glyph_open_seeds", "visualizer", {"focus": "iron_regressions"}),
            WorkflowEffect("record_advisor_rivals", "advisor_note", "advisor", {"separate_sealed_split": True}),
            WorkflowEffect("propose_local_confirmation", "confirmation_proposal", "core", {"requires_owner_approval": True, "auto_launch": False}),
        ),
        origin={"workspace_id": workspace_id, "run": origin_run, "event": origin_event, "builtin": PROMOTION_WORKFLOW_SLUG},
    )


def _index_dev_seeds(rows: Sequence[SeedEvaluation], label: str) -> dict[str, SeedEvaluation]:
    if len(rows) > _MAX_PAIRED_SEEDS:
        _refuse(PromotionRefusalCode.SEED_LIMIT_EXCEEDED, f"{label} supplies {len(rows)} seeds, exceeding cap {_MAX_PAIRED_SEEDS}.")
    indexed: dict[str, SeedEvaluation] = {}
    for row in rows:
        if row.split is not EvidenceSplit.DEV:
            _refuse(PromotionRefusalCode.SEALED_DATA_CONTAMINATION, f"{label} seed {row.seed_id!r} uses split {row.split.value!r}; sealed data cannot enter proposer-visible dev review.", seed_id=row.seed_id, split=row.split.value)
        if row.seed_id in indexed:
            _refuse(PromotionRefusalCode.DUPLICATE_SEED, f"Duplicate {label} seed_id {row.seed_id!r}.", seed_id=row.seed_id)
        indexed[row.seed_id] = row
    return indexed


def _paired_stats(deltas: Sequence[float]) -> tuple[Measurement, Measurement, Measurement]:
    n = len(deltas)
    if n == 0:
        unavail = Measurement.unavailable("no_measured_pairs")
        return unavail, unavail, unavail
    mean = sum(deltas) / n
    if n == 1:
        unavail = Measurement.unavailable("insufficient_paired_samples_for_ci")
        return Measurement.measured(mean), unavail, unavail
    variance = sum((d - mean) ** 2 for d in deltas) / (n - 1)
    margin = _t_critical_95(n - 1) * math.sqrt(variance / n)
    return Measurement.measured(mean), Measurement.measured(mean - margin), Measurement.measured(mean + margin)


def _raw_delta(base_map: Mapping[str, SeedEvaluation], cand_map: Mapping[str, SeedEvaluation]) -> Measurement:
    bv = [r.reward.value for r in base_map.values() if r.reward.is_measured and not r.withdrawn and r.reward.value is not None]
    cv = [r.reward.value for r in cand_map.values() if r.reward.is_measured and not r.withdrawn and r.reward.value is not None]
    if not bv or not cv:
        return Measurement.unavailable("missing_raw_reward_observations")
    return Measurement.measured((sum(cv) / len(cv)) - (sum(bv) / len(bv)))


def _summarize_achievement(name: str, active: Sequence[str], base_map: Mapping[str, SeedEvaluation], cand_map: Mapping[str, SeedEvaluation]) -> AchievementSummary:
    b_cnt = c_cnt = pairs = 0
    gained, lost, preserved, unavail = [], [], [], []
    for sid in active:
        bv, cv = base_map[sid].achievements.get(name), cand_map[sid].achievements.get(name)
        if type(bv) is not bool or type(cv) is not bool:
            unavail.append(sid)
            continue
        pairs += 1
        b_cnt += int(bv)
        c_cnt += int(cv)
        if bv and not cv:
            lost.append(sid)
        elif not bv and cv:
            gained.append(sid)
        elif bv and cv:
            preserved.append(sid)
    return AchievementSummary(name, b_cnt, c_cnt, pairs, tuple(gained), tuple(lost), tuple(preserved), tuple(unavail))


def evaluate_promotion_candidate(
    *,
    workflow_run_id: str,
    workflow_revision: str,
    workspace_id: str,
    baseline: Sequence[SeedEvaluation],
    candidate: Sequence[SeedEvaluation],
    criteria: PromotionCriteria = _DEFAULT_CRITERIA,
    sealed_confirmation: Mapping[str, Any] | None = None,
    runner_capabilities: RunnerCapabilities = _DEFAULT_RUNNER,
    incurred_spend_usd_micros: int = 0,
) -> PromotionReviewReceipt:
    """Deterministically evaluate a Hillclimb candidate against baseline on matched dev seeds."""
    base_map = _index_dev_seeds(baseline, "baseline")
    cand_map = _index_dev_seeds(candidate, "candidate")
    runs_b, runs_c = {r.hillclimb_run_id for r in base_map.values()}, {r.hillclimb_run_id for r in cand_map.values()}
    if len(runs_b) > 1 or len(runs_c) > 1:
        _refuse(PromotionRefusalCode.CROSS_RUN_CONTAMINATION, "Each cohort must belong to one Hillclimb run.")
    if not criteria.allow_cross_run_baseline and runs_b and runs_c and runs_b != runs_c:
        _refuse(PromotionRefusalCode.CROSS_RUN_CONTAMINATION, f"Baseline run {sorted(runs_b)} differs from candidate run {sorted(runs_c)}.")

    sample_b, sample_c = next(iter(base_map.values()), None), next(iter(cand_map.values()), None)
    evals_b, evals_c = {r.evaluator_revision for r in base_map.values()}, {r.evaluator_revision for r in cand_map.values()}
    missing_prereqs: list[str] = []
    if not base_map:
        missing_prereqs.append("baseline_dev_seeds_missing")
    if not cand_map:
        missing_prereqs.append("candidate_dev_seeds_missing")
    evaluator_rev = next(iter(evals_b)) if len(evals_b) == 1 and evals_b == evals_c else None
    if base_map and cand_map and evaluator_rev is None:
        missing_prereqs.append(f"matching_evaluator_revision_required(baseline={sorted(evals_b)},candidate={sorted(evals_c)})")

    matched = sorted(set(base_map) & set(cand_map))
    unmatched_b, unmatched_c = sorted(set(base_map) - set(cand_map)), sorted(set(cand_map) - set(base_map))
    union_n = len(set(base_map) | set(cand_map))
    coverage_ratio = Measurement.measured(len(matched) / union_n) if union_n else Measurement.unavailable("empty_seed_union")
    raw_d = _raw_delta(base_map, cand_map)
    withdrawn = sorted(sid for sid in matched if base_map[sid].withdrawn or cand_map[sid].withdrawn)
    active = [sid for sid in matched if sid not in withdrawn]

    deltas, unavail_rewards = [], []
    for sid in active:
        br, cr = base_map[sid].reward, cand_map[sid].reward
        if br.is_measured and cr.is_measured and br.value is not None and cr.value is not None:
            deltas.append(cr.value - br.value)
        else:
            unavail_rewards.append(sid)
    paired_mean, ci_low, ci_high = _paired_stats(deltas)

    ach = {name: _summarize_achievement(name, active, base_map, cand_map) for name in criteria.protected_achievements}
    lost_any = sorted({sid for s in ach.values() for sid in s.lost_seeds})
    unavail_ach = sorted({f"{name}:{sid}" for name, s in ach.items() for sid in s.unavailable_seeds})

    drilldown = tuple(
        {
            "seed_id": sid, "reason": "lost_protected_achievement",
            "baseline_trace_ref": base_map[sid].trace_ref, "candidate_trace_ref": cand_map[sid].trace_ref,
            "baseline_reward": base_map[sid].reward.to_dict(), "candidate_reward": cand_map[sid].reward.to_dict(),
            "reward_delta": (
                Measurement.measured(cand_map[sid].reward.value - base_map[sid].reward.value)
                if base_map[sid].reward.value is not None and cand_map[sid].reward.value is not None
                else Measurement.unavailable("reward_unreported")
            ).to_dict(),
            "lost_achievements": [n for n, s in sorted(ach.items()) if sid in s.lost_seeds],
        }
        for sid in lost_any
    )
    iron = ach.get("iron")
    reward_up_iron_down = bool(paired_mean.value is not None and paired_mean.value > 0.0 and iron is not None and iron.candidate_attained < iron.baseline_attained)

    if missing_prereqs or not matched:
        if not matched:
            missing_prereqs.append("overlapping_development_seeds_required")
        verdict, reason = PromotionVerdict.ABSTAIN_INCOMPARABLE, "incomparable_inputs"
    elif (unmatched_b or unmatched_c) and (
        (raw_d.value is not None and raw_d.value > 0.0 and paired_mean.value is not None and paired_mean.value <= criteria.min_mean_delta)
        or (coverage_ratio.value is not None and coverage_ratio.value < criteria.min_coverage_ratio)
    ):
        verdict, reason = PromotionVerdict.REFUSE_SEED_MIX_ARTIFACT, "seed_mix_artifact_detected"
    elif unavail_rewards or unavail_ach or withdrawn:
        verdict, reason = PromotionVerdict.ABSTAIN_INCOMPLETE, "incomplete_or_withdrawn_measurements"
        missing_prereqs.extend([*(f"reward:{s}" for s in unavail_rewards), *unavail_ach, *(f"withdrawn:{s}" for s in withdrawn)])
    elif lost_any:
        verdict = PromotionVerdict.REFUSE_REGRESSION
        reason = "reward_up_iron_attainment_down" if reward_up_iron_down else "protected_achievement_regression"
    elif len(deltas) < criteria.min_matched_seeds or not ci_low.is_measured:
        verdict, reason = PromotionVerdict.ABSTAIN_INCOMPLETE, "insufficient_matched_seeds"
        missing_prereqs.append(f"min_matched_seeds={criteria.min_matched_seeds}")
    elif paired_mean.value is not None and paired_mean.value <= criteria.min_mean_delta:
        verdict, reason = PromotionVerdict.REFUSE_REGRESSION, "paired_mean_reward_regressed"
    elif ci_low.value is not None and ci_low.value >= criteria.min_ci_low and paired_mean.value is not None and paired_mean.value > criteria.min_mean_delta:
        verdict, reason = PromotionVerdict.PROMOTE_ELIGIBLE, "paired_gain_ci_and_achievements_verified"
    else:
        verdict, reason = PromotionVerdict.INCONCLUSIVE, "confidence_interval_crosses_threshold"

    rivals: list[dict[str, str]] = []
    if reward_up_iron_down:
        rivals = [
            {"id": "reward_shaping_proxy", "hypothesis": "Intermediate reward rose while late iron attainment dropped.", "evidence_seeds": ",".join(lost_any)},
            {"id": "risk_aversion_tradeoff", "hypothesis": "Candidate avoided mining/combat risk at iron cost.", "evidence_seeds": ",".join(lost_any)},
        ]
    elif verdict is PromotionVerdict.REFUSE_SEED_MIX_ARTIFACT:
        rivals = [{"id": "unmatched_seed_difficulty", "hypothesis": "Raw gain comes from unmatched seeds rather than paired improvement.", "evidence_seeds": ",".join(unmatched_c)}]

    advisor_findings = {
        "reward_up_iron_down": reward_up_iron_down,
        "rival_explanations": rivals,
        "delegated_checks": [{"owner_role": "visualizer", "action": "glyph_open_seeds", "seeds": lost_any, "status": "returned_to_core"}] if drilldown else [],
        "returned_to_core": bool(rivals or drilldown),
        "decision_informed": verdict.value,
    }
    coverage = {
        "baseline_seed_count": len(base_map), "candidate_seed_count": len(cand_map),
        "matched_seed_count": len(matched), "active_matched_seed_count": len(active),
        "withdrawn_seeds": withdrawn, "unmatched_baseline_seeds": unmatched_b,
        "unmatched_candidate_seeds": unmatched_c, "measured_reward_pairs": len(deltas),
        "unavailable_reward_seeds": unavail_rewards,
        "measured_iron_pairs": 0 if iron is None else iron.measured_pairs,
        "unavailable_iron_seeds": [] if iron is None else list(iron.unavailable_seeds),
        "coverage_ratio": coverage_ratio.to_dict(),
    }
    proposer_visible = {
        "split": EvidenceSplit.DEV.value, "matched_seeds": matched,
        "baseline_traces": {sid: base_map[sid].trace_ref for sid in matched},
        "candidate_traces": {sid: cand_map[sid].trace_ref for sid in matched},
        "sealed_included": False,
    }
    input_digest = canonical_digest({"baseline": [base_map[s].to_dict() for s in sorted(base_map)], "candidate": [cand_map[s].to_dict() for s in sorted(cand_map)]})
    return PromotionReviewReceipt(
        workflow_run_id=workflow_run_id, workflow_revision=workflow_revision, workspace_id=workspace_id,
        hillclimb_run_id=next(iter(runs_c or runs_b), "unknown-run"),
        baseline_policy_id=sample_b.policy_id if sample_b else "unavailable",
        candidate_policy_id=sample_c.policy_id if sample_c else "unavailable",
        baseline_policy_sha256=sample_b.policy_sha256 if sample_b else "unavailable",
        candidate_policy_sha256=sample_c.policy_sha256 if sample_c else "unavailable",
        evaluator_revision=evaluator_rev, verdict=verdict, reason=reason,
        missing_prerequisites=tuple(missing_prereqs), coverage=coverage, raw_mean_delta=raw_d,
        paired_mean_delta=paired_mean, ci_95_low=ci_low, ci_95_high=ci_high, achievements=ach,
        glyph_drilldown=drilldown, advisor_findings=advisor_findings,
        proposer_visible_evidence=proposer_visible,
        sealed_confirmation=None if sealed_confirmation is None else dict(sealed_confirmation),
        input_digest=input_digest, input_status="withdrawn" if withdrawn else "active",
        affected_findings=tuple(f"seed:{sid}" for sid in withdrawn),
        pending_actions=(), owner_decisions=(), incurred_spend_usd_micros=incurred_spend_usd_micros,
        execution_modes=available_execution_modes(runner_capabilities), experiments_launched=0,
    )


class PromotionReviewExecutor:
    """'Run on the next candidate' executor backed by WorkflowRuntime and immutable receipts."""

    def __init__(self, ledger: WorkflowLedger) -> None:
        self.ledger = ledger
        self.runtime = WorkflowRuntime(ledger)
        self._receipts_dir = ledger.root / "promotion_reviews"

    def _receipt_path(self, workflow_run_id: str) -> Path:
        return self._receipts_dir / f"{workflow_run_id}.json"

    def _write(self, workflow_run_id: str, doc: Mapping[str, Any]) -> None:
        _atomic_write_replace(self._receipt_path(workflow_run_id), json.dumps(doc, indent=2, sort_keys=True, allow_nan=False).encode("utf-8") + b"\n")

    def _read(self, workflow_run_id: str) -> dict[str, Any]:
        path = self._receipt_path(workflow_run_id)
        if not path.is_file():
            _refuse(PromotionRefusalCode.RECEIPT_NOT_FOUND, f"Promotion review receipt {workflow_run_id!r} not found.")
        return json.loads(path.read_bytes().decode("utf-8"))

    def run_on_next_candidate(
        self,
        *,
        event: CommittedEvent,
        baseline: Sequence[SeedEvaluation],
        candidate: Sequence[SeedEvaluation],
        policy: WorkspacePolicy,
        criteria: PromotionCriteria = _DEFAULT_CRITERIA,
        sealed_confirmation: Mapping[str, Any] | None = None,
        runner_capabilities: RunnerCapabilities = _DEFAULT_RUNNER,
        revision: str | None = None,
    ) -> dict[str, Any]:
        """Admit a candidate evaluation event and persist its promotion review idempotently."""
        admission = self.runtime.admit_event(event, policy, revision=revision)
        if admission.status is AdmissionStatus.PAUSED or admission.workflow_run_id is None:
            return {"admission": admission.to_dict(), "receipt": None, "experiments_launched": 0}
        if admission.deduplicated and self._receipt_path(admission.workflow_run_id).is_file():
            return {"admission": admission.to_dict(), "receipt": self._read(admission.workflow_run_id), "experiments_launched": 0}
        if admission.status not in (AdmissionStatus.FIRED, AdmissionStatus.UNCONFIRMED_DELIVERY):
            return {"admission": admission.to_dict(), "receipt": None, "experiments_launched": 0}
        doc = evaluate_promotion_candidate(
            workflow_run_id=admission.workflow_run_id, workflow_revision=admission.revision,
            workspace_id=policy.workspace_id, baseline=baseline, candidate=candidate,
            criteria=criteria, sealed_confirmation=sealed_confirmation,
            runner_capabilities=runner_capabilities,
        ).to_dict()
        self._write(admission.workflow_run_id, doc)
        return {"admission": admission.to_dict(), "receipt": doc, "experiments_launched": 0}

    def inspect_review(self, workflow_run_id: str) -> dict[str, Any]:
        """Read-only inspection: never mutates state or launches an experiment."""
        return self._read(workflow_run_id) | {"experiments_launched": 0}

    def replay_review(self, *, workflow_run_id: str, baseline: Sequence[SeedEvaluation], candidate: Sequence[SeedEvaluation], criteria: PromotionCriteria = _DEFAULT_CRITERIA) -> dict[str, Any]:
        """Pure side-effect-free replay verifying determinism without launching experiments."""
        saved = self._read(workflow_run_id)
        recomputed = evaluate_promotion_candidate(
            workflow_run_id=saved["workflow_run_id"], workflow_revision=saved["workflow_revision"],
            workspace_id=saved["workspace_id"], baseline=baseline, candidate=candidate,
            criteria=criteria, sealed_confirmation=saved["sealed_confirmation"],
            incurred_spend_usd_micros=saved["incurred_spend_usd_micros"],
        ).to_dict()
        return {
            "workflow_run_id": workflow_run_id,
            "matches_committed_verdict": recomputed["verdict"] == saved["verdict"],
            "matches_input_digest": recomputed["input_digest"] == saved["input_digest"],
            "committed_verdict": saved["verdict"], "replayed_verdict": recomputed["verdict"],
            "experiments_launched": 0,
        }

    def record_owner_decision(
        self,
        *,
        workflow_run_id: str,
        kind: OwnerDecisionKind,
        actor: str,
        rationale: str,
        recorded_at_seconds: int,
        prediction: str | None = None,
        job_path: str | None = None,
        max_seeds: int = 0,
        max_spend_usd_micros: int = 0,
        incurred_spend_usd_micros: int = 0,
    ) -> dict[str, Any]:
        """Record retain-baseline, inconclusive, or bounded local confirmation approval."""
        doc = self._read(workflow_run_id)
        run_record = self.ledger.open_run(workflow_run_id)
        confirmation: ConfirmationAuthorization | None = None
        if kind is OwnerDecisionKind.AUTHORIZE_CONFIRMATION:
            if doc["input_status"] != "active" or run_record.input_status != "active":
                _refuse(PromotionRefusalCode.STALE_CANDIDATE_INPUT, f"Cannot authorize confirmation for stale input ({doc['input_status']}).", workflow_run_id=workflow_run_id)
            if not prediction or not job_path or max_seeds <= 0 or max_spend_usd_micros < 0 or doc["evaluator_revision"] is None:
                _refuse(PromotionRefusalCode.INVALID_CONFIRMATION, "Confirmation requires prediction, job_path, matched evaluator_revision, max_seeds > 0, and non-negative budget.")
            approval_digest = canonical_digest({
                "workflow_run_id": workflow_run_id, "workflow_revision": doc["workflow_revision"],
                "input_digest": doc["input_digest"], "job_path": job_path, "prediction": prediction,
                "max_seeds": max_seeds, "max_spend_usd_micros": max_spend_usd_micros,
            })
            confirmation = ConfirmationAuthorization(
                f"cfm-{approval_digest}", workflow_run_id, prediction, job_path,
                doc["baseline_policy_sha256"], doc["candidate_policy_sha256"],
                doc["evaluator_revision"], max_seeds, max_spend_usd_micros, approval_digest, actor,
            )
            doc["pending_actions"].append(confirmation.to_dict())
        decision = OwnerDecision(kind, actor, rationale, prediction, doc["input_digest"], recorded_at_seconds, confirmation)
        doc["owner_decisions"].append(decision.to_dict())
        if incurred_spend_usd_micros > 0:
            doc["incurred_spend_usd_micros"] += incurred_spend_usd_micros
            self.runtime.record_incurred_spend(workflow_run_id, incurred_spend_usd_micros)
        self._write(workflow_run_id, doc)
        return doc

    def withdraw_or_correct_observation(self, *, workflow_run_id: str, seed_ids: Sequence[str], reason: str, replacement_event_seq: int | None = None) -> dict[str, Any]:
        """Flag affected findings & pending actions as stale while retaining prior decisions & spend."""
        doc = self._read(workflow_run_id)
        run_record = self.ledger.open_run(workflow_run_id)
        if run_record.event_seq is not None:
            self.runtime.retract_event(workspace_id=run_record.workspace_id, source_run_id=run_record.source_run_id, event_seq=run_record.event_seq, reason=reason, superseded_by_seq=replacement_event_seq)
        doc["input_status"] = "corrected_stale" if replacement_event_seq is not None else "withdrawn"
        affected = list(doc["affected_findings"])
        for marker in (*(f"seed:{sid}:{reason}" for sid in sorted(set(seed_ids))), "paired_mean_delta"):
            if marker not in affected:
                affected.append(marker)
        doc["affected_findings"] = affected
        for action in doc["pending_actions"]:
            if not action.get("dispatched"):
                action["status"] = "blocked_stale_input"
        self._write(workflow_run_id, doc)
        return doc

    def pre_dispatch_check(self, workflow_run_id: str, authorization_id: str) -> dict[str, Any]:
        """Recheck stale inputs immediately before dispatching an authorized confirmation."""
        doc = self._read(workflow_run_id)
        run_record = self.ledger.open_run(workflow_run_id)
        action = next((a for a in doc["pending_actions"] if a["authorization_id"] == authorization_id), None)
        if action is None:
            raise WorkflowError(WorkflowRefusalCode.RUN_NOT_FOUND, f"Authorization {authorization_id!r} not found.")
        if doc["input_status"] != "active" or run_record.input_status != "active":
            _refuse(PromotionRefusalCode.STALE_CANDIDATE_INPUT, f"Confirmation {authorization_id!r} blocked: input is {doc['input_status']!r}.", affected_findings=doc["affected_findings"])
        return {"eligible_for_dispatch": True, "authorization": action}
