"""Parity replay runners for local GEPA comparisons and matched Craftax trials (SUB-600).

Exercises the shared plugin contracts (`ServiceRegistry`, `PermissionEnforcer`,
`EvidenceViewRegistry`, `WorkflowRunner`, `MatchedEvaluator`, `TriggerRouter`)
and compares outputs bit-for-bit against legacy comparison paths and recorded
fixtures — including disabled-plugin refusal and permission denial.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from synth_code.paired_comparison import (
    CaseOutcome,
    CohortMismatchError,
    ComparisonDecision,
    DecisionOutcome,
    EvaluationRun,
    SpendReceipt,
    canonical_sha256,
    compare_paired_runs,
)
from synth_code.research_platform.evaluators import (
    DecisionRule,
    EvaluationDecision,
    EvaluatorProvenance,
    MatchedEvaluationResult,
    RawReceiptRef,
    TrialMeasurement,
    load_craftax_public_pair,
)
from synth_code.research_platform.events import (
    EventProvenance,
    PlatformEvent,
    PlatformEventKind,
    WakeReceipt,
)
from synth_code.research_platform.views import (
    EvidenceRow,
    MeasurementValue,
    ProjectedSurfaces,
    SourceCursorUpdate,
    ViewFreshness,
    declare_achievements_view,
    declare_survival_view,
    project_all_surfaces,
    verify_surface_parity,
)
from synth_code.research_platform.workflows import (
    NodeExecutionContext,
    WorkflowCheckpoint,
    WorkflowRunner,
    make_evaluator_executor,
)

from .adapters import (
    AdapterReceipt,
    BundledResearchRuntime,
    MigrationError,
    build_craftax_trial_workflow,
    build_gepa_comparison_workflow,
    declare_gepa_comparison_view,
)

__all__ = (
    "DEFAULT_CRAFTAX_PUBLIC_PAIR_PATH",
    "DEFAULT_GEPA_COHORT",
    "CraftaxReplayParityResult",
    "GepaComparisonCase",
    "GepaReplayParityResult",
    "build_gepa_scenario_cases",
    "replay_craftax_trial",
    "replay_gepa_comparison",
)

def _default_craftax_fixture(relative: str) -> Path:
    subpath = Path("artifacts") / "synth-code-v0.0.6" / "research-1218" / relative
    for parent in Path(__file__).resolve().parents:
        candidate = parent / subpath
        if candidate.is_file():
            return candidate
    return subpath


DEFAULT_CRAFTAX_PUBLIC_PAIR_PATH: Final[Path] = _default_craftax_fixture("app/Craftax/public-pair.json")

DEFAULT_GEPA_COHORT: Final[tuple[dict[str, Any], ...]] = (
    {"case_id": "route-refund", "seed": 1, "required_rule": "rule:refund"},
    {"case_id": "route-card", "seed": 2, "required_rule": "rule:card"},
    {"case_id": "route-pin", "seed": 3, "required_rule": "rule:pin"},
    {"case_id": "route-transfer", "seed": 4, "required_rule": "rule:wire"},
)

_EVALUATOR_SPEC_DIGEST: Final[str] = hashlib.sha256(b"deterministic-keyword-router-v1").hexdigest()
_INPUT_COHORT_DIGEST: Final[str] = canonical_sha256(list(DEFAULT_GEPA_COHORT))


@dataclass(frozen=True, slots=True)
class GepaComparisonCase:
    """Deterministic zero-spend GEPA candidate-vs-baseline replay case."""

    scenario: str
    baseline_prompt: str
    candidate_prompt: str
    baseline_scores: Mapping[str, float]
    candidate_scores: Mapping[str, float]
    baseline_seeds: Mapping[str, int]
    candidate_seeds: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class GepaReplayParityResult:
    """Side-by-side parity proof for legacy `paired_comparison` vs contract GEPA replay."""

    scenario: str
    legacy_decision: ComparisonDecision | None
    legacy_mismatch_reason: str | None
    contract_result: MatchedEvaluationResult
    workflow_checkpoint: WorkflowCheckpoint
    surfaces: ProjectedSurfaces
    event_projection_digest: str
    receipts: tuple[AdapterReceipt, ...]
    parity_verified: bool
    parity_diffs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CraftaxReplayParityResult:
    """Side-by-side parity proof for `public-pair.json` vs contract Craftax workflow replay."""

    expected_metrics: Mapping[str, Any]
    contract_result: MatchedEvaluationResult
    workflow_checkpoint: WorkflowCheckpoint
    survival_surfaces: ProjectedSurfaces
    achievements_surfaces: ProjectedSurfaces
    wake_receipts: tuple[WakeReceipt, ...]
    event_projection_digest: str
    receipts: tuple[AdapterReceipt, ...]
    parity_verified: bool
    parity_diffs: tuple[str, ...]


def _score_prompt(prompt: str) -> dict[str, float]:
    return {
        str(item["case_id"]): (1.0 if str(item["required_rule"]) in prompt else 0.0)
        for item in DEFAULT_GEPA_COHORT
    }


def build_gepa_scenario_cases(scenario: str = "improved") -> GepaComparisonCase:
    """Build deterministic zero-spend GEPA replay cases: improved, regressed, flat, or mismatched."""
    baseline_prompt = "Route customer messages.\nrule:refund"
    base_seeds = {str(item["case_id"]): int(item["seed"]) for item in DEFAULT_GEPA_COHORT}
    if scenario == "improved":
        cand_prompt = "Route customer messages.\nrule:refund\nrule:card\nrule:pin\nrule:wire"
        cand_seeds = dict(base_seeds)
    elif scenario == "regressed":
        cand_prompt = "Route customer messages.\nrule:card\nrule:pin\nrule:wire"
        cand_seeds = dict(base_seeds)
    elif scenario == "flat":
        cand_prompt = baseline_prompt + "\n# no-op comment"
        cand_seeds = dict(base_seeds)
    elif scenario == "mismatched":
        cand_prompt = "Route customer messages.\nrule:refund\nrule:card\nrule:pin\nrule:wire"
        cand_seeds = dict(base_seeds)
        cand_seeds["route-transfer"] = 99
    else:
        raise MigrationError("unknown_gepa_scenario", f"unsupported GEPA scenario {scenario!r}")

    return GepaComparisonCase(
        scenario=scenario,
        baseline_prompt=baseline_prompt,
        candidate_prompt=cand_prompt,
        baseline_scores=MappingProxyType(_score_prompt(baseline_prompt)),
        candidate_scores=MappingProxyType(_score_prompt(cand_prompt)),
        baseline_seeds=MappingProxyType(base_seeds),
        candidate_seeds=MappingProxyType(cand_seeds),
    )


def _legacy_gepa_compare(case: GepaComparisonCase) -> tuple[ComparisonDecision | None, str | None]:
    def _build_run(run_id: str, label: str, prompt: str, scores: Mapping[str, float], seeds: Mapping[str, int]) -> EvaluationRun:
        ver_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        spend_sha = canonical_sha256({"run_id": run_id, "cost_usd": 0.0, "evaluations": len(scores)})
        cases = tuple(
            CaseOutcome(
                case_id=str(item["case_id"]),
                seed=seeds[str(item["case_id"])],
                score=scores[str(item["case_id"])],
                evidence_sha256=canonical_sha256(
                    {"run_id": run_id, "case_id": item["case_id"], "seed": seeds[str(item["case_id"])], "score": scores[str(item["case_id"])]}
                ),
            )
            for item in DEFAULT_GEPA_COHORT
        )
        return EvaluationRun(
            run_id=run_id,
            label=label,
            evaluator_digest=_EVALUATOR_SPEC_DIGEST,
            input_digest=_INPUT_COHORT_DIGEST,
            version_digest=ver_sha,
            split="final_test",
            seeds=tuple(seeds[str(item["case_id"])] for item in DEFAULT_GEPA_COHORT),
            cases=cases,
            spend=SpendReceipt(0.0, 0, 0, len(scores), spend_sha),
        )

    base_run = _build_run("gepa-base-01", "c0", case.baseline_prompt, case.baseline_scores, case.baseline_seeds)
    cand_run = _build_run("gepa-cand-01", "c1", case.candidate_prompt, case.candidate_scores, case.candidate_seeds)
    try:
        return compare_paired_runs(base_run, cand_run), None
    except CohortMismatchError as exc:
        return None, exc.reason.value


def replay_gepa_comparison(
    runtime: BundledResearchRuntime,
    *,
    scenario: str = "improved",
    role: str | None = None,
    read_paths: tuple[str, ...] = (),
    now_s: float = 1_700_000_100.0,
) -> GepaReplayParityResult:
    """Replay a local GEPA candidate-vs-baseline comparison across legacy and shared contract APIs."""
    case = build_gepa_scenario_cases(scenario)

    # 1. Fail closed BEFORE any workflow/view/event side effect if required plugins are disabled.
    for plugin_id in ("gepa-ai", "evals", "glyph"):
        runtime.require_active(plugin_id)

    collected_receipts: list[AdapterReceipt] = []
    comparison_id = f"gepa-{scenario}-cmp"
    trial_id = f"gepa-{scenario}-trial"
    base_rev = hashlib.sha256(case.baseline_prompt.encode("utf-8")).hexdigest()
    cand_rev = hashlib.sha256(case.candidate_prompt.encode("utf-8")).hexdigest()
    declared_seeds = tuple(case.baseline_seeds[str(item["case_id"])] for item in DEFAULT_GEPA_COHORT)
    provenance = EvaluatorProvenance(
        baseline_rev=base_rev,
        candidate_rev=cand_rev,
        seed_set=declared_seeds,
        scoring_version="gepa-local-router-v1",
        env_digest=_EVALUATOR_SPEC_DIGEST,
        raw_receipts=(
            RawReceiptRef(
                receipt_id=f"gepa-{scenario}-raw",
                arm="paired",
                sha256=canonical_sha256(
                    {
                        "scenario": scenario,
                        "baseline": dict(case.baseline_scores),
                        "candidate": dict(case.candidate_scores),
                    }
                ),
            ),
        ),
        is_synthetic=False,
    )
    gepa_rule = DecisionRule(
        min_mean_step_delta=0.0,
        require_ci_lower_above=None,
        confidence_level=0.95,
        preserve_achievements=True,
        min_achievement_delta=0.0,
        require_no_per_seed_achievement_loss=True,
        require_score_non_decreasing=True,
        min_matched_pairs=2,
    )

    # 2. Pre-authorize all three participating plugins through PermissionEnforcer before execution.
    def _build_arm(scores: Mapping[str, float], seeds: Mapping[str, int]) -> tuple[TrialMeasurement, ...]:
        return tuple(
            TrialMeasurement(
                seed=seeds[str(item["case_id"])],
                steps=scores[str(item["case_id"])],
                achievements=1.0 if scores[str(item["case_id"])] >= 1.0 else 0.0,
                score=scores[str(item["case_id"])],
            )
            for item in DEFAULT_GEPA_COHORT
        )

    base_rcpt = runtime.dispatch_action(
        "gepa-ai",
        "compare",
        lambda: _build_arm(case.baseline_scores, case.baseline_seeds),
        role=role,
        read_paths=read_paths,
        tool_name="gepa_ai_manage",
    )
    cand_rcpt = runtime.dispatch_action(
        "gepa-ai",
        "compare",
        lambda: _build_arm(case.candidate_scores, case.candidate_seeds),
        role=role,
        read_paths=read_paths,
        tool_name="gepa_ai_manage",
    )
    eval_gate_rcpt = runtime.dispatch_action(
        "evals",
        "evaluate",
        lambda: runtime.evaluator.name,
        role=role,
        read_paths=read_paths,
        tool_name="evals_compare",
    )
    glyph_gate_rcpt = runtime.dispatch_action(
        "glyph",
        "render",
        lambda: "gepa.comparison",
        role=role,
        tool_name="glyph_manage",
    )
    collected_receipts.extend((base_rcpt, cand_rcpt, eval_gate_rcpt, glyph_gate_rcpt))

    # 3. Execute through the shared WorkflowRunner + MatchedEvaluator + EvidenceViewRegistry APIs.
    view_spec = declare_gepa_comparison_view(
        session_id=runtime.session_id,
        trial_id=trial_id,
        comparison_id=comparison_id,
        default_selection_id=f"seed-{declared_seeds[0]}",
    )
    eval_executor = make_evaluator_executor(
        runtime.evaluator,
        baseline_node_id="eval_baseline",
        candidate_node_id="eval_candidate",
        provenance=provenance,
        rule=gepa_rule,
        trigger_router=runtime.triggers,
        event_source_id="gepa-ai.eval.stream",
        session_id=runtime.session_id,
        plugin_id="gepa-ai",
        plugin_revision=runtime.services.spec("gepa-ai").revision,
        event_seq=1,
        now=now_s,
    )

    projected_box: dict[str, ProjectedSurfaces] = {}

    def _publish_gepa_view(ctx: NodeExecutionContext) -> dict[str, Any]:
        eval_res: MatchedEvaluationResult = ctx.upstream_outputs["matched_compare"]
        runtime.views.register_view(view_spec)
        rows = tuple(
            EvidenceRow(
                selection_id=f"seed-{pair.seed}",
                label=f"Seed {pair.seed}",
                comparison_id=comparison_id,
                values={
                    "baseline_score": MeasurementValue.measured(pair.baseline_steps, unit="score")
                    if pair.baseline_steps is not None
                    else MeasurementValue.unavailable("missing", unit="score"),
                    "candidate_score": MeasurementValue.measured(pair.candidate_steps, unit="score")
                    if pair.candidate_steps is not None
                    else MeasurementValue.unavailable("missing", unit="score"),
                    "delta_score": MeasurementValue.measured(pair.step_delta, unit="score")
                    if pair.step_delta is not None
                    else MeasurementValue.unavailable("missing", unit="score"),
                },
                accessibility_label=f"GEPA seed {pair.seed} delta={pair.step_delta}",
                status="matched" if pair.valid else "issue",
            )
            for pair in eval_res.pairs
        )
        summary = {
            "delta_score": MeasurementValue.measured(eval_res.mean_step_delta, unit="score")
            if eval_res.mean_step_delta is not None
            else MeasurementValue.unavailable("incompatible_cohort", unit="score"),
        }
        snap = runtime.views.apply_update(
            view_spec.view_id,
            SourceCursorUpdate(
                session_id=runtime.session_id,
                trial_id=trial_id,
                comparison_id=comparison_id,
                source_cursor=f"gepa:{eval_res.result_sha256[:12]}",
                seq=1,
                measured_at=now_s,
                freshness=ViewFreshness.FINAL,
                rows=rows,
                summary_metrics=summary,
            ),
        )
        projected = project_all_surfaces(snap)
        verify_surface_parity(projected)
        projected_box["surfaces"] = projected
        return {"view_id": view_spec.view_id, "cursor": snap.source_cursor}

    workflow = build_gepa_comparison_workflow(f"gepa.local_comparison.{scenario}")
    runner = WorkflowRunner(
        workflow,
        executors={
            "eval_baseline": lambda _ctx: base_rcpt.value,
            "eval_candidate": lambda _ctx: cand_rcpt.value,
            "matched_compare": eval_executor,
            "publish_evidence": _publish_gepa_view,
        },
    )
    checkpoint = runner.run()
    runtime.record_checkpoint(checkpoint)
    contract_res: MatchedEvaluationResult = checkpoint.receipts["matched_compare"].output

    event = PlatformEvent(
        source_id="gepa-ai.eval.stream",
        seq=len(runtime.journal.retained_events()) + 1,
        cursor=f"gepa-ev:{contract_res.result_sha256[:12]}",
        dedup_key=f"gepa-eval:{scenario}:{contract_res.result_sha256[:16]}",
        provenance=EventProvenance(
            plugin_id="gepa-ai",
            plugin_revision=runtime.services.spec("gepa-ai").revision,
            session_id=runtime.session_id,
            run_id=workflow.workflow_id,
            actor_role=role or runtime.role,
            emitted_at=now_s,
        ),
        kind=PlatformEventKind.EVALUATION_COMPLETED,
        payload={
            "evaluation_id": contract_res.evaluation_id,
            "decision": contract_res.decision.value,
            "mean_delta": contract_res.mean_step_delta,
            "cohort_compatible": contract_res.cohort_compatible,
        },
    )
    runtime.journal.append(event)
    runtime.projection.apply(event)

    # 4. Run legacy comparison and assert exact parity.
    legacy_decision, legacy_mismatch = _legacy_gepa_compare(case)
    diffs: list[str] = []
    if legacy_mismatch is not None:
        if contract_res.cohort_compatible or contract_res.decision is not EvaluationDecision.INCOMPATIBLE:
            diffs.append(
                f"legacy refused ({legacy_mismatch}) but contract returned {contract_res.decision.value}"
            )
    else:
        assert legacy_decision is not None
        if not contract_res.cohort_compatible:
            diffs.append("contract marked compatible cohort incompatible")
        if contract_res.mean_step_delta is None or not math.isclose(
            contract_res.mean_step_delta, legacy_decision.mean_delta, rel_tol=1e-9, abs_tol=1e-9
        ):
            diffs.append(f"mean_delta mismatch: legacy={legacy_decision.mean_delta} contract={contract_res.mean_step_delta}")
        if contract_res.matched_seed_count != legacy_decision.scored_pairs:
            diffs.append(f"pair count mismatch: legacy={legacy_decision.scored_pairs} contract={contract_res.matched_seed_count}")
        legacy_keep = legacy_decision.decision is DecisionOutcome.KEEP
        contract_keep = contract_res.decision is EvaluationDecision.KEEP
        if legacy_keep != contract_keep:
            diffs.append(f"decision polarity mismatch: legacy={legacy_decision.decision.value} contract={contract_res.decision.value}")

    return GepaReplayParityResult(
        scenario=scenario,
        legacy_decision=legacy_decision,
        legacy_mismatch_reason=legacy_mismatch,
        contract_result=contract_res,
        workflow_checkpoint=checkpoint,
        surfaces=projected_box["surfaces"],
        event_projection_digest=runtime.projection.snapshot().state_digest,
        receipts=tuple(collected_receipts),
        parity_verified=(len(diffs) == 0),
        parity_diffs=tuple(diffs),
    )


def replay_craftax_trial(
    runtime: BundledResearchRuntime,
    *,
    fixture_path: Path | None = None,
    fixture_data: Mapping[str, Any] | None = None,
    role: str | None = None,
    read_paths: tuple[str, ...] = (),
    now_s: float = 1_700_000_200.0,
) -> CraftaxReplayParityResult:
    """Replay a matched Craftax trial (`public-pair.json`) through the shared plugin contracts."""
    # 1. Fail closed BEFORE any side effects if any required plugin is disabled/unloaded.
    for plugin_id in ("craftax", "jobs", "glyph", "evals"):
        runtime.require_active(plugin_id)

    if fixture_data is not None:
        raw_data = dict(fixture_data)
        resolved_path: Path | None = fixture_path
    else:
        resolved_path = fixture_path or DEFAULT_CRAFTAX_PUBLIC_PAIR_PATH
        if not resolved_path.is_file():
            raise MigrationError("craftax_fixture_missing", f"Craftax fixture not found at {resolved_path}")
        raw_data = json.loads(resolved_path.read_text(encoding="utf-8"))

    # 2. Enforce permissions across all participating plugins before executing any workflow node.
    collected_receipts: list[AdapterReceipt] = []
    craftax_rcpt = runtime.dispatch_action(
        "craftax",
        "replay",
        lambda: load_craftax_public_pair(
            raw_data, receipt_path=str(resolved_path) if resolved_path is not None else None
        ),
        role=role,
        read_paths=read_paths,
        tool_name="craftax_replay",
    )
    jobs_rcpt = runtime.dispatch_action(
        "jobs",
        "status",
        lambda: {"mode": "recorded_replay", "seeds": len(raw_data["pairs"])},
        role=role,
        tool_name="jobs_manage",
    )
    evals_rcpt = runtime.dispatch_action(
        "evals",
        "evaluate",
        lambda: runtime.evaluator.name,
        role=role,
        read_paths=read_paths,
        tool_name="evals_compare",
    )
    glyph_rcpt = runtime.dispatch_action(
        "glyph",
        "render",
        lambda: ("craftax.survival", "craftax.achievements"),
        role=role,
        tool_name="glyph_manage",
    )
    collected_receipts.extend((craftax_rcpt, jobs_rcpt, evals_rcpt, glyph_rcpt))

    baseline_arm, candidate_arm, provenance = craftax_rcpt.value
    comparison_id = f"craftax-{provenance.baseline_rev[:8]}-vs-{provenance.candidate_rev[:8]}"
    trial_id = f"craftax-trial-{raw_data.get('split', 'public')}"
    default_sel = f"seed-{provenance.seed_set[0]}"

    survival_spec = declare_survival_view(
        session_id=runtime.session_id,
        trial_id=trial_id,
        comparison_id=comparison_id,
        default_selection_id=default_sel,
    )
    achievements_spec = declare_achievements_view(
        session_id=runtime.session_id,
        trial_id=trial_id,
        comparison_id=comparison_id,
        default_selection_id=default_sel,
    )

    wake_sink: list[WakeReceipt] = []
    eval_executor = make_evaluator_executor(
        runtime.evaluator,
        baseline_node_id="load_baseline",
        candidate_node_id="load_candidate",
        provenance=provenance,
        rule=DecisionRule(),
        trigger_router=runtime.triggers,
        event_source_id="craftax.eval.stream",
        session_id=runtime.session_id,
        plugin_id="craftax",
        plugin_revision=runtime.services.spec("craftax").revision,
        event_seq=1,
        now=now_s,
        wake_sink=wake_sink,
    )

    surfaces_box: dict[str, ProjectedSurfaces] = {}

    def _publish_craftax_views(ctx: NodeExecutionContext) -> dict[str, Any]:
        eval_res: MatchedEvaluationResult = ctx.upstream_outputs["evaluate_pairs"]
        runtime.views.register_view(survival_spec)
        runtime.views.register_view(achievements_spec)

        surv_rows = tuple(
            EvidenceRow(
                selection_id=f"seed-{pair.seed}",
                label=f"Seed {pair.seed}",
                comparison_id=comparison_id,
                values={
                    "baseline_steps": MeasurementValue.measured(pair.baseline_steps, unit="steps", precision=1)
                    if pair.baseline_steps is not None
                    else MeasurementValue.unavailable("missing", unit="steps", precision=1),
                    "candidate_steps": MeasurementValue.measured(pair.candidate_steps, unit="steps", precision=1)
                    if pair.candidate_steps is not None
                    else MeasurementValue.unavailable("missing", unit="steps", precision=1),
                    "delta_steps": MeasurementValue.measured(pair.step_delta, unit="steps", precision=1)
                    if pair.step_delta is not None
                    else MeasurementValue.unavailable("missing", unit="steps", precision=1),
                },
                accessibility_label=f"Craftax survival seed {pair.seed} delta={pair.step_delta}",
            )
            for pair in eval_res.pairs
        )
        ach_rows = tuple(
            EvidenceRow(
                selection_id=f"seed-{pair.seed}",
                label=f"Seed {pair.seed}",
                comparison_id=comparison_id,
                values={
                    "baseline_achievements": MeasurementValue.measured(
                        pair.baseline_achievements, unit="achievements", precision=2
                    )
                    if pair.baseline_achievements is not None
                    else MeasurementValue.unavailable("missing", unit="achievements", precision=2),
                    "candidate_achievements": MeasurementValue.measured(
                        pair.candidate_achievements, unit="achievements", precision=2
                    )
                    if pair.candidate_achievements is not None
                    else MeasurementValue.unavailable("missing", unit="achievements", precision=2),
                    "delta_achievements": MeasurementValue.measured(
                        pair.achievement_delta, unit="achievements", precision=2
                    )
                    if pair.achievement_delta is not None
                    else MeasurementValue.unavailable("missing", unit="achievements", precision=2),
                },
                accessibility_label=f"Craftax achievements seed {pair.seed} delta={pair.achievement_delta}",
            )
            for pair in eval_res.pairs
        )

        cursor = f"craftax:{eval_res.result_sha256[:12]}"
        surv_snap = runtime.views.apply_update(
            survival_spec.view_id,
            SourceCursorUpdate(
                session_id=runtime.session_id,
                trial_id=trial_id,
                comparison_id=comparison_id,
                source_cursor=cursor,
                seq=1,
                measured_at=now_s,
                freshness=ViewFreshness.FINAL,
                rows=surv_rows,
                summary_metrics={
                    "delta_steps": MeasurementValue.measured(eval_res.mean_step_delta, unit="steps", precision=2)
                    if eval_res.mean_step_delta is not None
                    else MeasurementValue.unavailable("missing", unit="steps", precision=2)
                },
            ),
        )
        ach_snap = runtime.views.apply_update(
            achievements_spec.view_id,
            SourceCursorUpdate(
                session_id=runtime.session_id,
                trial_id=trial_id,
                comparison_id=comparison_id,
                source_cursor=cursor,
                seq=1,
                measured_at=now_s,
                freshness=ViewFreshness.FINAL,
                rows=ach_rows,
                summary_metrics={
                    "delta_achievements": MeasurementValue.measured(
                        eval_res.mean_achievement_delta, unit="achievements", precision=2
                    )
                    if eval_res.mean_achievement_delta is not None
                    else MeasurementValue.unavailable("missing", unit="achievements", precision=2)
                },
            ),
        )
        surv_proj = project_all_surfaces(surv_snap)
        ach_proj = project_all_surfaces(ach_snap)
        verify_surface_parity(surv_proj)
        verify_surface_parity(ach_proj)
        surfaces_box["survival"] = surv_proj
        surfaces_box["achievements"] = ach_proj
        return {"cursor": cursor, "views": [survival_spec.view_id, achievements_spec.view_id]}

    workflow = build_craftax_trial_workflow()
    runner = WorkflowRunner(
        workflow,
        executors={
            "load_baseline": lambda _ctx: baseline_arm,
            "load_candidate": lambda _ctx: candidate_arm,
            "evaluate_pairs": eval_executor,
            "publish_views": _publish_craftax_views,
        },
    )
    checkpoint = runner.run()
    runtime.record_checkpoint(checkpoint)
    contract_res: MatchedEvaluationResult = checkpoint.receipts["evaluate_pairs"].output

    event = PlatformEvent(
        source_id="craftax.eval.stream",
        seq=len(runtime.journal.retained_events()) + 1,
        cursor=f"craftax-ev:{contract_res.result_sha256[:12]}",
        dedup_key=f"craftax-eval:{contract_res.result_sha256[:16]}",
        provenance=EventProvenance(
            plugin_id="craftax",
            plugin_revision=runtime.services.spec("craftax").revision,
            session_id=runtime.session_id,
            run_id=workflow.workflow_id,
            actor_role=role or runtime.role,
            emitted_at=now_s,
        ),
        kind=PlatformEventKind.EVALUATION_COMPLETED,
        payload={
            "evaluation_id": contract_res.evaluation_id,
            "decision": contract_res.decision.value,
            "mean_step_delta": contract_res.mean_step_delta,
            "mean_achievement_delta": contract_res.mean_achievement_delta,
            "wake_advisor": contract_res.wake_advisor,
        },
    )
    runtime.journal.append(event)
    runtime.projection.apply(event)

    # 3. Verify strict numerical & decision parity against `public-pair.json`.
    expected = {
        "baseline_mean_steps": float(raw_data["baseline"]["steps"]),
        "candidate_mean_steps": float(raw_data["candidate"]["steps"]),
        "mean_step_delta": float(raw_data["mean_step_delta"]),
        "baseline_mean_achievements": float(raw_data["baseline"]["achievements"]),
        "candidate_mean_achievements": float(raw_data["candidate"]["achievements"]),
        "gains": int(raw_data["gains"]),
        "losses": int(raw_data["losses"]),
        "ties": int(raw_data["ties"]),
        "decision": str(raw_data["decision"]),
        "exploratory_paired_t95": tuple(float(x) for x in raw_data["exploratory_paired_t95"]),
    }

    diffs: list[str] = []
    numeric_checks: tuple[tuple[str, float | None, float], ...] = (
        ("baseline_mean_steps", contract_res.baseline_mean_steps, expected["baseline_mean_steps"]),
        ("candidate_mean_steps", contract_res.candidate_mean_steps, expected["candidate_mean_steps"]),
        ("mean_step_delta", contract_res.mean_step_delta, expected["mean_step_delta"]),
        ("baseline_mean_achievements", contract_res.baseline_mean_achievements, expected["baseline_mean_achievements"]),
        ("candidate_mean_achievements", contract_res.candidate_mean_achievements, expected["candidate_mean_achievements"]),
    )
    for field_name, actual_val, exp_val in numeric_checks:
        if actual_val is None or not math.isclose(actual_val, exp_val, rel_tol=1e-9, abs_tol=1e-9):
            diffs.append(f"{field_name}: expected={exp_val} actual={actual_val}")
    for count_name in ("gains", "losses", "ties"):
        if getattr(contract_res, count_name) != expected[count_name]:
            diffs.append(f"{count_name}: expected={expected[count_name]} actual={getattr(contract_res, count_name)}")
    if contract_res.decision.value != expected["decision"]:
        diffs.append(f"decision: expected={expected['decision']} actual={contract_res.decision.value}")
    if contract_res.step_ci is None:
        diffs.append("step_ci missing")
    else:
        exp_lo, exp_hi = expected["exploratory_paired_t95"]
        if not math.isclose(contract_res.step_ci.lower, exp_lo, rel_tol=1e-4, abs_tol=1e-2):
            diffs.append(f"ci_lower: expected={exp_lo} actual={contract_res.step_ci.lower}")
        if not math.isclose(contract_res.step_ci.upper, exp_hi, rel_tol=1e-4, abs_tol=1e-2):
            diffs.append(f"ci_upper: expected={exp_hi} actual={contract_res.step_ci.upper}")
        if not contract_res.step_ci.includes_zero:
            diffs.append("expected exploratory 95% CI to include zero")

    return CraftaxReplayParityResult(
        expected_metrics=MappingProxyType(expected),
        contract_result=contract_res,
        workflow_checkpoint=checkpoint,
        survival_surfaces=surfaces_box["survival"],
        achievements_surfaces=surfaces_box["achievements"],
        wake_receipts=tuple(wake_sink),
        event_projection_digest=runtime.projection.snapshot().state_digest,
        receipts=tuple(collected_receipts),
        parity_verified=(len(diffs) == 0),
        parity_diffs=tuple(diffs),
    )
