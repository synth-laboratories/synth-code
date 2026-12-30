"""Phase 2: Authorized isolated offline test harness for staged plugins (SUB-601)."""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from synth_code.plugin_sdk import (
    ApprovalTier,
    JsonObject,
    SdkValidationError,
    assert_no_private_sdk_imports,
    compute_plugin_tree_digest,
)
from synth_code.research_platform.evaluators import (
    DecisionRule,
    EvaluationDecision,
    EvaluatorProvenance,
    PairedConfidenceEvaluator,
    RawReceiptRef,
    TrialMeasurement,
    load_craftax_public_pair,
    load_craftax_runs,
)
from synth_code.research_platform.events import (
    EventProvenance,
    FilterClause,
    FilterOp,
    PlatformEvent,
    PlatformEventKind,
    RuntimeGrantAuthority,
    TriggerRouter,
    TriggerRule,
    WakeDisposition,
    WakeReason,
)

from .models import (
    AuthoringError,
    AuthoringErrorCode,
    AuthoringPhase,
    AuthoringReviewPacket,
    SandboxCaseResult,
    SandboxTestReport,
)

__all__ = (
    "MISMATCH_RUNS",
    "PUBLIC_PAIR",
    "build_missing_evidence_payload",
    "build_synthetic_positive_control_payload",
    "recorded_fixture",
    "run_isolated_sandbox_tests",
)

PUBLIC_PAIR: Final = "app/Craftax/public-pair.json"
MISMATCH_RUNS: Final = "mismatch27/Craftax/runs.json"


def _readable_file(path: Path) -> bool:
    """A file behind a folder that may not be read counts as absent."""
    try:
        return path.is_file()
    except PermissionError:
        return False


def recorded_fixture(relative: str) -> Path:
    """Where RELATIVE of the recorded Craftax runs is. Looked for when a test needs it, never at import: the Mac
    app's bridge imports this module where a sandbox forbids the look."""
    subpath = Path("artifacts") / "synth-code-v0.0.6" / "research-1218" / relative
    for parent in Path(__file__).resolve().parents:
        candidate = parent / subpath
        if _readable_file(candidate):
            return candidate
    return subpath


def _sha256_json(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_json_fixture(
    explicit_data: Mapping[str, Any] | None,
    given_path: Path | None,
    fixture: str,
    *,
    plugin_id: str,
    fixture_name: str,
) -> Mapping[str, Any]:
    if explicit_data is not None:
        return explicit_data
    fixture_path = recorded_fixture(fixture) if given_path is None else given_path
    if not _readable_file(fixture_path):
        raise AuthoringError(
            AuthoringErrorCode.TEST_HARNESS_FAILED,
            plugin_id,
            f"required Craftax fixture {fixture_name!r} is missing at {fixture_path}",
        )
    try:
        loaded = json.loads(fixture_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuthoringError(
            AuthoringErrorCode.TEST_HARNESS_FAILED,
            plugin_id,
            f"failed to read fixture {fixture_name!r}: {exc}",
        ) from exc
    if not isinstance(loaded, dict):
        raise AuthoringError(
            AuthoringErrorCode.TEST_HARNESS_FAILED,
            plugin_id,
            f"fixture {fixture_name!r} must be a JSON object",
        )
    return loaded


def build_synthetic_positive_control_payload(
    *, min_survival_gain: float = 15.0
) -> tuple[JsonObject, tuple[TrialMeasurement, ...], tuple[TrialMeasurement, ...], EvaluatorProvenance]:
    """Build deterministic 12-seed synthetic matched pairs that clear the declared decision rule."""
    baseline_rows: list[dict[str, Any]] = []
    candidate_rows: list[dict[str, Any]] = []
    base_meas: list[TrialMeasurement] = []
    cand_meas: list[TrialMeasurement] = []
    seeds: list[int] = []
    for idx in range(12):
        seed = 7100000 + idx
        seeds.append(seed)
        b_steps = 400.0 + (idx % 4) * 5.0
        c_steps = b_steps + 80.0 + (idx % 3) * 2.0
        b_ach = 10.0
        c_ach = 11.0
        baseline_rows.append({"seed": seed, "survival_steps": b_steps, "achievements": b_ach})
        candidate_rows.append({"seed": seed, "survival_steps": c_steps, "achievements": c_ach})
        base_meas.append(TrialMeasurement(seed=seed, steps=b_steps, achievements=b_ach, score=0.45))
        cand_meas.append(TrialMeasurement(seed=seed, steps=c_steps, achievements=c_ach, score=0.52))

    payload: JsonObject = {
        "trial_id": "synthetic-positive-control",
        "candidate_revision": "rev-synthetic-pos-1",
        "label": "synthetic",
        "min_survival_gain": min_survival_gain,
        "baseline": baseline_rows,
        "candidate": candidate_rows,
    }
    provenance = EvaluatorProvenance(
        baseline_rev="synthetic-base-v1",
        candidate_rev="rev-synthetic-pos-1",
        seed_set=tuple(seeds),
        scoring_version="craftax-synthetic-control-v1",
        env_digest=_sha256_json({"case": "synthetic_positive_control", "seeds": seeds}),
        raw_receipts=(
            RawReceiptRef("synthetic-positive-control", "paired", _sha256_json(payload)),
        ),
        is_synthetic=True,
    )
    return payload, tuple(base_meas), tuple(cand_meas), provenance


def build_missing_evidence_payload() -> (
    tuple[JsonObject, tuple[TrialMeasurement, ...], tuple[TrialMeasurement, ...], EvaluatorProvenance]
):
    """Build a missing-evidence case preserving `None` measurements and insufficient pairs."""
    # Plugin payload with only 1 matched seed (cannot compute paired CI).
    plugin_payload: JsonObject = {
        "trial_id": "missing-evidence-check",
        "candidate_revision": "rev-missing-1",
        "label": "missing_evidence",
        "baseline": [{"seed": 7200000, "survival_steps": 450.0, "achievements": 10}],
        "candidate": [{"seed": 7200000, "survival_steps": 540.0, "achievements": 11}],
    }
    # Research-platform evaluator cohort with explicit None measurement (never coerced to 0).
    base_meas = (
        TrialMeasurement(seed=7200000, steps=450.0, achievements=10.0),
        TrialMeasurement(seed=7200001, steps=460.0, achievements=10.0),
        TrialMeasurement(seed=7200002, steps=470.0, achievements=11.0),
    )
    cand_meas = (
        TrialMeasurement(seed=7200000, steps=540.0, achievements=11.0),
        TrialMeasurement(
            seed=7200001,
            steps=None,
            achievements=None,
            unavailable_reason="worker_telemetry_missing",
        ),
        TrialMeasurement(seed=7200002, steps=560.0, achievements=11.0),
    )
    provenance = EvaluatorProvenance(
        baseline_rev="missing-base-v1",
        candidate_rev="rev-missing-1",
        seed_set=(7200000, 7200001, 7200002),
        scoring_version="craftax-missing-evidence-v1",
        env_digest=_sha256_json({"case": "missing_evidence"}),
        raw_receipts=(
            RawReceiptRef("missing-evidence-receipt", "paired", _sha256_json(plugin_payload)),
        ),
        is_synthetic=True,
    )
    return plugin_payload, base_meas, cand_meas, provenance


def _to_plugin_eval_payload(
    *,
    trial_id: str,
    candidate_revision: str,
    baseline: tuple[TrialMeasurement, ...],
    candidate: tuple[TrialMeasurement, ...],
    min_survival_gain: float,
    label: str | None = None,
) -> JsonObject:
    payload: JsonObject = {
        "trial_id": trial_id,
        "candidate_revision": candidate_revision,
        "min_survival_gain": min_survival_gain,
        "baseline": [
            {
                "seed": m.seed,
                "survival_steps": float(m.steps),
                "achievements": float(m.achievements),
            }
            for m in baseline
            if m.steps is not None and m.achievements is not None
        ],
        "candidate": [
            {
                "seed": m.seed,
                "survival_steps": float(m.steps),
                "achievements": float(m.achievements),
            }
            for m in candidate
            if m.steps is not None and m.achievements is not None
        ],
    }
    if label is not None:
        payload["label"] = label
    return payload


def _build_router(woke_events: list[tuple[str, str]]) -> TriggerRouter:
    authority = RuntimeGrantAuthority(
        grants_by_role={"advisor": frozenset({"agent_message", "event_subscribe"})},
        budget_limit_usd_micros=0,
    )
    rule = TriggerRule(
        rule_id="wake_advisor_on_gain",
        target_role="advisor",
        event_kinds=(PlatformEventKind.EVALUATION_COMPLETED,),
        eligible_roles=frozenset({"advisor"}),
        filters=(
            FilterClause("decision", FilterOp.EQ, "keep"),
            FilterClause("wake_advisor", FilterOp.EQ, True),
        ),
        max_concurrency=1,
        cooldown_seconds=0.0,
        required_grants=frozenset({"agent_message", "event_subscribe"}),
        estimated_cost_usd_micros=0,
        suppress_on_gap=True,
        suppress_on_mismatch=True,
    )
    return TriggerRouter(
        authority=authority,
        rules=(rule,),
        deliver=lambda r, ev, wid: woke_events.append((r.target_role, ev.dedup_key)),
    )


def _eval_event(
    *,
    plugin_id: str,
    revision_digest: str,
    seq: int,
    dedup_key: str,
    payload: Mapping[str, Any],
) -> PlatformEvent:
    return PlatformEvent(
        source_id=f"{plugin_id}:sandbox",
        seq=seq,
        cursor=f"sandbox:{seq}",
        dedup_key=dedup_key,
        provenance=EventProvenance(
            plugin_id=plugin_id,
            plugin_revision=revision_digest,
            session_id="sandbox-session",
            run_id="sandbox-run",
            actor_role="statistician",
            emitted_at=1000.0 + float(seq),
        ),
        kind=PlatformEventKind.EVALUATION_COMPLETED,
        payload=dict(payload),
    )


def run_isolated_sandbox_tests(
    review_packet: AuthoringReviewPacket,
    *,
    authorized: bool = True,
    public_pair_path: Path | None = None,
    mismatch_runs_path: Path | None = None,
    public_pair_data: Mapping[str, Any] | None = None,
    mismatch_runs_data: Mapping[str, Any] | None = None,
) -> SandboxTestReport:
    """Phase 2: Run recorded Craftax fixtures, missing evidence, synthetic positive control, and duplicate replay.

    Executes strictly inside a disposable isolated directory and never mutates
    the active workspace or initiates paid compute.
    """
    plugin_id = review_packet.plugin_id
    if not authorized:
        raise AuthoringError(
            AuthoringErrorCode.EXECUTION_NOT_AUTHORIZED,
            plugin_id,
            "isolated test execution requires explicit authorization",
        )
    if not review_packet.staged_dir.is_dir():
        raise AuthoringError(
            AuthoringErrorCode.TEST_HARNESS_FAILED,
            plugin_id,
            f"staged plugin directory does not exist: {review_packet.staged_dir}",
        )

    pub_raw = _load_json_fixture(
        public_pair_data, public_pair_path, PUBLIC_PAIR, plugin_id=plugin_id, fixture_name="public-pair.json"
    )
    mismatch_raw = _load_json_fixture(
        mismatch_runs_data,
        mismatch_runs_path,
        MISMATCH_RUNS,
        plugin_id=plugin_id,
        fixture_name="mismatch27/Craftax/runs.json",
    )

    min_gain = float(review_packet.configured_limits.min_survival_gain or 15.0)
    confidence = float(review_packet.configured_limits.confidence_level or 0.95)
    rule = DecisionRule(
        min_mean_step_delta=min_gain,
        require_ci_lower_above=min_gain,
        confidence_level=confidence,
        preserve_achievements=True,
        min_achievement_delta=0.0,
        min_matched_pairs=2,
        estimator="paired_student_t",
    )
    evaluator = PairedConfidenceEvaluator(name="craftax_paired_student_t")
    advisor_wakes: list[tuple[str, str]] = []
    router = _build_router(advisor_wakes)

    sandbox_root = Path(tempfile.mkdtemp(prefix=f"synth_plugin_sandbox_{plugin_id}_"))
    sandbox_plugin_dir = sandbox_root / ".synth" / "plugins" / plugin_id
    from synth_code.plugin_runtime.confined import ConfinedPluginHost
    host = ConfinedPluginHost(expected_digest=review_packet.revision_digest)
    cases: list[SandboxCaseResult] = []
    rendered_views: dict[str, str] = {}

    try:
        shutil.copytree(
            review_packet.staged_dir,
            sandbox_plugin_dir,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        assert_no_private_sdk_imports(sandbox_plugin_dir, plugin_id=plugin_id)
        sandbox_digest = compute_plugin_tree_digest(sandbox_plugin_dir)
        if not hmac.compare_digest(sandbox_digest, review_packet.revision_digest):
            raise AuthoringError(
                AuthoringErrorCode.DIGEST_MISMATCH,
                plugin_id,
                "staged plugin files changed before isolated test execution",
                expected=review_packet.revision_digest,
                actual=sandbox_digest,
            )

        host.load(
            sandbox_plugin_dir,
            approved_grants=review_packet.manifest.grants.capabilities,
        )

        # Case 1: Recorded matched regression (public-pair.json)
        pub_base, pub_cand, pub_prov = load_craftax_public_pair(
            pub_raw, receipt_path=str(public_pair_path) if public_pair_data is None else None
        )
        pub_eval = evaluator.evaluate(pub_base, pub_cand, provenance=pub_prov, rule=rule)
        pub_payload = _to_plugin_eval_payload(
            trial_id="craftax-public-pair",
            candidate_revision=pub_prov.candidate_rev,
            baseline=pub_base,
            candidate=pub_cand,
            min_survival_gain=min_gain,
            label="recorded_public_pair",
        )
        pub_tool_out = host.invoke_tool(
            plugin_id,
            "craftax_evaluate",
            pub_payload,
            approved_tiers=frozenset({ApprovalTier.READ}),
        ).output
        pub_deliveries = host.dispatch_event("evaluation.completed", pub_payload)
        pub_wake_receipts = router.route_event(
            _eval_event(
                plugin_id=plugin_id,
                revision_digest=sandbox_digest,
                seq=0,
                dedup_key="craftax-public-pair|rev",
                payload={
                    "decision": pub_eval.decision.value,
                    "wake_advisor": pub_eval.wake_advisor,
                    "cohort_compatible": pub_eval.cohort_compatible,
                },
            ),
            now=1000.0,
        )
        pub_passed = bool(
            pub_tool_out["matched_pairs"] == 12
            and pub_tool_out["mismatch_detected"] is False
            and pub_tool_out["decision"] == "reject"
            and pub_tool_out["wake_advisor"] is False
            and pub_eval.decision is EvaluationDecision.REJECT
            and pub_eval.step_ci is not None
            and pub_eval.step_ci.includes_zero
            and len(pub_deliveries) == 1
            and pub_deliveries[0].status == "skipped"
            and pub_wake_receipts[0].disposition is WakeDisposition.SKIPPED
        )
        cases.append(
            SandboxCaseResult(
                case_id="matched_regression",
                label="recorded_public_pair",
                is_synthetic=False,
                passed=pub_passed,
                matched_pairs=int(pub_tool_out["matched_pairs"]),  # type: ignore[arg-type]
                mismatch_detected=bool(pub_tool_out["mismatch_detected"]),
                raw_baseline_survival=pub_tool_out["raw_baseline_survival"],  # type: ignore[arg-type]
                raw_candidate_survival=pub_tool_out["raw_candidate_survival"],  # type: ignore[arg-type]
                baseline_survival_mean=pub_tool_out["baseline_survival_mean"],  # type: ignore[arg-type]
                candidate_survival_mean=pub_tool_out["candidate_survival_mean"],  # type: ignore[arg-type]
                survival_delta=pub_tool_out["survival_delta"],  # type: ignore[arg-type]
                ci_low=pub_tool_out["ci_low"],  # type: ignore[arg-type]
                ci_high=pub_tool_out["ci_high"],  # type: ignore[arg-type]
                confidence_level=confidence,
                estimator=rule.estimator,
                pairing_keys=("seed",),
                decision_rule=rule.to_dict(),
                decision=str(pub_tool_out["decision"]),
                wake_advisor=bool(pub_tool_out["wake_advisor"]),
                wake_disposition=pub_deliveries[0].status,
                wake_reason=pub_wake_receipts[0].reason.value,
                overlap_note=None,
                summary=str(pub_tool_out["reason"]),
                raw_output=dict(pub_tool_out),
            )
        )
        for view in review_packet.manifest.views:
            rendered_views[view.id] = host.render_view_headless(plugin_id, view.id, pub_tool_out)

        # Case 2: Recorded mismatched-seed counterexample (mismatch27/Craftax/runs.json)
        mis_base, mis_cand = load_craftax_runs(mismatch_raw)
        mis_union_seeds = tuple(sorted({m.seed for m in mis_base} | {m.seed for m in mis_cand}))
        mis_prov = EvaluatorProvenance(
            baseline_rev="mismatch27-base",
            candidate_rev="mismatch27-cand",
            seed_set=mis_union_seeds,
            scoring_version="craftax-mismatch27-v1",
            env_digest=_sha256_json(mismatch_raw),
            raw_receipts=(
                RawReceiptRef(
                    "craftax-mismatch27",
                    "paired",
                    _sha256_json(mismatch_raw),
                    str(mismatch_runs_path) if mismatch_runs_data is None else None,
                ),
            ),
            is_synthetic=False,
        )
        mis_eval = evaluator.evaluate(mis_base, mis_cand, provenance=mis_prov, rule=rule)
        mis_payload = _to_plugin_eval_payload(
            trial_id="craftax-mismatch27",
            candidate_revision="mismatch27-cand",
            baseline=mis_base,
            candidate=mis_cand,
            min_survival_gain=min_gain,
            label="recorded_mismatch27",
        )
        mis_tool_out = host.invoke_tool(
            plugin_id,
            "craftax_evaluate",
            mis_payload,
            approved_tiers=frozenset({ApprovalTier.READ}),
        ).output
        mis_deliveries = host.dispatch_event("evaluation.completed", mis_payload)
        mis_wake_receipts = router.route_event(
            _eval_event(
                plugin_id=plugin_id,
                revision_digest=sandbox_digest,
                seq=1,
                dedup_key="craftax-mismatch27|rev",
                payload={
                    "decision": mis_eval.decision.value,
                    "wake_advisor": mis_eval.wake_advisor,
                    "cohort_compatible": mis_eval.cohort_compatible,
                },
            ),
            now=1001.0,
        )
        mis_passed = bool(
            mis_tool_out["mismatch_detected"] is True
            and mis_tool_out["matched_pairs"] == 2
            and mis_tool_out["raw_baseline_survival"] == 508.75
            and mis_tool_out["raw_candidate_survival"] == 614.75
            and mis_tool_out["baseline_survival_mean"] == 848.5
            and mis_tool_out["candidate_survival_mean"] == 347.0
            and mis_tool_out["baseline_achievements_mean"] == 12.0
            and mis_tool_out["candidate_achievements_mean"] == 11.0
            and mis_tool_out["decision"] == "mismatch_refused"
            and mis_tool_out["wake_advisor"] is False
            and mis_eval.decision is EvaluationDecision.INCOMPATIBLE
            and mis_eval.overlap_diagnostic is not None
            and mis_eval.overlap_diagnostic.overlapping_seeds == (7000001, 7000002)
            and len(mis_deliveries) == 1
            and mis_deliveries[0].status == "skipped"
            and mis_wake_receipts[0].disposition is WakeDisposition.SKIPPED
            and mis_wake_receipts[0].reason is WakeReason.MISMATCH_SUPPRESSED
        )
        cases.append(
            SandboxCaseResult(
                case_id="mismatched_seeds",
                label="recorded_mismatch27",
                is_synthetic=False,
                passed=mis_passed,
                matched_pairs=int(mis_tool_out["matched_pairs"]),  # type: ignore[arg-type]
                mismatch_detected=bool(mis_tool_out["mismatch_detected"]),
                raw_baseline_survival=mis_tool_out["raw_baseline_survival"],  # type: ignore[arg-type]
                raw_candidate_survival=mis_tool_out["raw_candidate_survival"],  # type: ignore[arg-type]
                baseline_survival_mean=mis_tool_out["baseline_survival_mean"],  # type: ignore[arg-type]
                candidate_survival_mean=mis_tool_out["candidate_survival_mean"],  # type: ignore[arg-type]
                survival_delta=mis_tool_out["survival_delta"],  # type: ignore[arg-type]
                ci_low=mis_tool_out["ci_low"],  # type: ignore[arg-type]
                ci_high=mis_tool_out["ci_high"],  # type: ignore[arg-type]
                confidence_level=confidence,
                estimator=rule.estimator,
                pairing_keys=("seed",),
                decision_rule=rule.to_dict(),
                decision=str(mis_tool_out["decision"]),
                wake_advisor=bool(mis_tool_out["wake_advisor"]),
                wake_disposition=mis_deliveries[0].status,
                wake_reason=mis_wake_receipts[0].reason.value,
                overlap_note=str(mis_tool_out["overlap_only_note"]),
                summary=str(mis_tool_out["reason"]),
                raw_output=dict(mis_tool_out),
            )
        )

        # Case 3: Missing evidence (incomplete measurements + insufficient pairs)
        miss_payload, miss_base, miss_cand, miss_prov = build_missing_evidence_payload()
        miss_eval = evaluator.evaluate(miss_base, miss_cand, provenance=miss_prov, rule=rule)
        miss_tool_out = host.invoke_tool(
            plugin_id,
            "craftax_evaluate",
            miss_payload,
            approved_tiers=frozenset({ApprovalTier.READ}),
        ).output
        miss_deliveries = host.dispatch_event("evaluation.completed", miss_payload)
        miss_wake_receipts = router.route_event(
            _eval_event(
                plugin_id=plugin_id,
                revision_digest=sandbox_digest,
                seq=2,
                dedup_key="missing-evidence|rev",
                payload={
                    "decision": miss_eval.decision.value,
                    "wake_advisor": miss_eval.wake_advisor,
                    "cohort_compatible": miss_eval.cohort_compatible,
                },
            ),
            now=1002.0,
        )
        miss_passed = bool(
            miss_tool_out["decision"] == "insufficient_pairs"
            and miss_tool_out["wake_advisor"] is False
            and miss_tool_out["ci_low"] is None
            and miss_tool_out["ci_high"] is None
            and miss_eval.decision is EvaluationDecision.INCONCLUSIVE
            and miss_eval.missing_seed_count == 1
            and miss_eval.wake_advisor is False
            and len(miss_deliveries) == 1
            and miss_deliveries[0].status == "skipped"
            and miss_wake_receipts[0].disposition is WakeDisposition.SKIPPED
        )
        cases.append(
            SandboxCaseResult(
                case_id="missing_evidence",
                label="missing_evidence",
                is_synthetic=True,
                passed=miss_passed,
                matched_pairs=int(miss_tool_out["matched_pairs"]),  # type: ignore[arg-type]
                mismatch_detected=bool(miss_tool_out["mismatch_detected"]),
                raw_baseline_survival=miss_tool_out["raw_baseline_survival"],  # type: ignore[arg-type]
                raw_candidate_survival=miss_tool_out["raw_candidate_survival"],  # type: ignore[arg-type]
                baseline_survival_mean=miss_tool_out["baseline_survival_mean"],  # type: ignore[arg-type]
                candidate_survival_mean=miss_tool_out["candidate_survival_mean"],  # type: ignore[arg-type]
                survival_delta=miss_tool_out["survival_delta"],  # type: ignore[arg-type]
                ci_low=None,
                ci_high=None,
                confidence_level=confidence,
                estimator=rule.estimator,
                pairing_keys=("seed",),
                decision_rule=rule.to_dict(),
                decision=str(miss_tool_out["decision"]),
                wake_advisor=False,
                wake_disposition=miss_deliveries[0].status,
                wake_reason=miss_wake_receipts[0].reason.value,
                overlap_note=None,
                summary=f"{miss_tool_out['reason']}; evaluator={miss_eval.summary_reason}",
                raw_output=dict(miss_tool_out),
            )
        )

        # Case 4: Synthetic positive control (deterministic 12-seed gain -> wakes Advisor once)
        syn_payload, syn_base, syn_cand, syn_prov = build_synthetic_positive_control_payload(
            min_survival_gain=min_gain
        )
        syn_eval = evaluator.evaluate(syn_base, syn_cand, provenance=syn_prov, rule=rule)
        syn_tool_out = host.invoke_tool(
            plugin_id,
            "craftax_evaluate",
            syn_payload,
            approved_tiers=frozenset({ApprovalTier.READ}),
        ).output
        syn_deliveries = host.dispatch_event("evaluation.completed", syn_payload)
        syn_event = _eval_event(
            plugin_id=plugin_id,
            revision_digest=sandbox_digest,
            seq=3,
            dedup_key="synthetic-positive-control|rev-synthetic-pos-1",
            payload={
                "decision": syn_eval.decision.value,
                "wake_advisor": syn_eval.wake_advisor,
                "cohort_compatible": syn_eval.cohort_compatible,
                "label": "synthetic",
            },
        )
        syn_wake_receipts = router.route_event(syn_event, now=1003.0)
        syn_passed = bool(
            syn_tool_out["matched_pairs"] == 12
            and syn_tool_out["mismatch_detected"] is False
            and syn_tool_out["decision"] == "keep"
            and syn_tool_out["wake_advisor"] is True
            and syn_tool_out["label"] == "synthetic"
            and syn_eval.decision is EvaluationDecision.KEEP
            and syn_eval.wake_advisor is True
            and len(syn_deliveries) == 1
            and syn_deliveries[0].status == "woke"
            and syn_deliveries[0].target_roles == ("advisor",)
            and syn_wake_receipts[0].disposition is WakeDisposition.ACCEPTED
            and len(advisor_wakes) == 1
        )
        cases.append(
            SandboxCaseResult(
                case_id="synthetic_positive_control",
                label="synthetic",
                is_synthetic=True,
                passed=syn_passed,
                matched_pairs=int(syn_tool_out["matched_pairs"]),  # type: ignore[arg-type]
                mismatch_detected=bool(syn_tool_out["mismatch_detected"]),
                raw_baseline_survival=syn_tool_out["raw_baseline_survival"],  # type: ignore[arg-type]
                raw_candidate_survival=syn_tool_out["raw_candidate_survival"],  # type: ignore[arg-type]
                baseline_survival_mean=syn_tool_out["baseline_survival_mean"],  # type: ignore[arg-type]
                candidate_survival_mean=syn_tool_out["candidate_survival_mean"],  # type: ignore[arg-type]
                survival_delta=syn_tool_out["survival_delta"],  # type: ignore[arg-type]
                ci_low=syn_tool_out["ci_low"],  # type: ignore[arg-type]
                ci_high=syn_tool_out["ci_high"],  # type: ignore[arg-type]
                confidence_level=confidence,
                estimator=rule.estimator,
                pairing_keys=("seed",),
                decision_rule=rule.to_dict(),
                decision=str(syn_tool_out["decision"]),
                wake_advisor=bool(syn_tool_out["wake_advisor"]),
                wake_disposition=syn_deliveries[0].status,
                wake_reason=syn_wake_receipts[0].reason.value,
                overlap_note=None,
                summary=str(syn_tool_out["reason"]),
                raw_output=dict(syn_tool_out),
            )
        )

        # Case 5: Duplicate event replay (exact same positive control -> MUST NOT wake again)
        dup_deliveries = host.dispatch_event("evaluation.completed", syn_payload)
        dup_wake_receipts = router.route_event(syn_event, now=1004.0)
        dup_passed = bool(
            len(dup_deliveries) == 1
            and dup_deliveries[0].status == "deduplicated"
            and dup_wake_receipts[0].disposition is WakeDisposition.SKIPPED
            and dup_wake_receipts[0].reason in {WakeReason.ALREADY_DISPATCHED, WakeReason.DUPLICATE_EVENT}
            and len(advisor_wakes) == 1
        )
        cases.append(
            SandboxCaseResult(
                case_id="duplicate_event_replay",
                label="synthetic_duplicate_replay",
                is_synthetic=True,
                passed=dup_passed,
                matched_pairs=int(syn_tool_out["matched_pairs"]),  # type: ignore[arg-type]
                mismatch_detected=False,
                raw_baseline_survival=syn_tool_out["raw_baseline_survival"],  # type: ignore[arg-type]
                raw_candidate_survival=syn_tool_out["raw_candidate_survival"],  # type: ignore[arg-type]
                baseline_survival_mean=syn_tool_out["baseline_survival_mean"],  # type: ignore[arg-type]
                candidate_survival_mean=syn_tool_out["candidate_survival_mean"],  # type: ignore[arg-type]
                survival_delta=syn_tool_out["survival_delta"],  # type: ignore[arg-type]
                ci_low=syn_tool_out["ci_low"],  # type: ignore[arg-type]
                ci_high=syn_tool_out["ci_high"],  # type: ignore[arg-type]
                confidence_level=confidence,
                estimator=rule.estimator,
                pairing_keys=("seed",),
                decision_rule=rule.to_dict(),
                decision="deduplicated",
                wake_advisor=False,
                wake_disposition=dup_deliveries[0].status,
                wake_reason=dup_wake_receipts[0].reason.value,
                overlap_note=None,
                summary="duplicate evaluation.completed replay suppressed without second Advisor wake",
                raw_output={
                    "dedupe_key": dup_deliveries[0].dedupe_key,
                    "host_status": dup_deliveries[0].status,
                    "router_reason": dup_wake_receipts[0].reason.value,
                    "total_advisor_wakes": len(advisor_wakes),
                },
            )
        )

    except SdkValidationError as exc:
        raise AuthoringError(
            AuthoringErrorCode.TEST_HARNESS_FAILED,
            plugin_id,
            f"sandbox plugin validation/execution failed: {exc}",
        ) from exc
    finally:
        host.unload(plugin_id)
        shutil.rmtree(sandbox_root, ignore_errors=True)

    cleaned = not sandbox_root.exists()
    all_passed = cleaned and len(advisor_wakes) == 1 and all(c.passed for c in cases)
    return SandboxTestReport(
        proposal_id=review_packet.proposal_id,
        plugin_id=plugin_id,
        revision_digest=review_packet.revision_digest,
        phase=AuthoringPhase.ISOLATED_TEST,
        passed=all_passed,
        advisor_wake_count=len(advisor_wakes),
        cases=tuple(cases),
        rendered_views=rendered_views,
        isolated_workspace_cleaned=cleaned,
        paid_work_initiated=False,
    )
