"""Craftax public plugin authoring fixture templates (zero private `_sdk` imports)."""

from __future__ import annotations

import hashlib

__all__ = ("craftax_scaffold_files",)

def _craftax_plugin_toml(plugin_id: str, *, pinned_skill: bytes | None) -> str:
    minimum = 'min_host_version = "0.0.6"'
    pin = ""
    if pinned_skill is not None:
        minimum = 'min_host_version = "0.0.8"'
        pin = f'\nsha256 = "{hashlib.sha256(pinned_skill).hexdigest()}"\nsize_bytes = {len(pinned_skill)}'

    return f'''id = "{plugin_id}"
version = "0.1.0"
sdk_api = 1
{minimum}
kind = "multi_client"
activation = "explicit"
description = "Monitor Craftax experiments, compute paired confidence intervals, and wake Advisor on statistically meaningful gains."
author = "local-author"
entrypoint = "plugin.py:register"
surfaces = ["headless", "tui", "desktop", "pill", "rex", "glyph"]
platforms = ["darwin-arm64", "linux-x86_64", "any"]

[grants]
capabilities = [
    "workspace_read",
    "ui_slots",
    "event_subscribe",
    "agent_message",
    "evaluation_run",
    "policy_narrow",
]
workspace_access = "read_only"
network = false
compute_mode = "on_request"
max_seeds = 12
max_steps = 1200
max_compute_usd = 0.0

[settings.defaults]
min_survival_gain = 15.0
confidence_level = 0.95
max_seeds = 12
max_steps = 1200

[settings.schema]
type = "object"
additionalProperties = false
required = ["min_survival_gain", "confidence_level", "max_seeds", "max_steps"]

[settings.schema.properties.min_survival_gain]
type = "number"
minimum = 0.0

[settings.schema.properties.confidence_level]
type = "number"
minimum = 0.5
maximum = 0.999

[settings.schema.properties.max_seeds]
type = "integer"
minimum = 1
maximum = 12

[settings.schema.properties.max_steps]
type = "integer"
minimum = 100
maximum = 1200

[[dependencies]]
package_id = "jobs"
version_range = ">=0.0.6,<1.0.0"

[[dependencies]]
package_id = "glyph"
version_range = ">=0.0.5,<1.0.0"

[[dependencies]]
package_id = "evaluation"
version_range = ">=0.0.6,<1.0.0"

[[agents]]
id = "statistician"
display_name = "Statistician"
purpose = "Compare matched Craftax trials with paired confidence intervals without widening permissions."
context_sources = ["evidence_cohort", "prior_recommendations"]
context_budget_tokens = 8192
skills = ["paired_comparison"]
wake_conditions = ["grade.recorded"]
allowed_tools = ["read_journal", "glyph_summarize", "hillclimb_evidence"]
message_targets = ["core", "manager"]
denied_actions = ["policy_edit", "job_submit"]
delegation_limit = 0

[[tools]]
id = "craftax_evaluate"
name = "craftax_evaluate"
description = "Compute paired survival and achievement confidence intervals across matched Craftax seeds."
approval = "read"
input_schema_ref = "paired_eval_input"
output_schema_ref = "paired_eval_output"
compute_exposure = "read_only_local"

[[skills]]
id = "paired_comparison"
path = "SKILL.md"{pin}
audience = "agent"
description = "Matched-seed paired confidence interval protocol for Craftax evaluations."

[[data_sources]]
id = "craftax_trials"
dialect = "craftax_paired_metrics"
dialect_version = 1
schema_ref = "paired_eval_output"
transport = "latest_value"
max_payload_bytes = 65536

[[triggers]]
id = "wake_advisor_on_gain"
event_type = "evaluation.completed"
target_roles = ["advisor"]
filter_fields = ["trial_id"]
cooldown_seconds = 60
max_concurrency = 1
dedupe_key_fields = ["trial_id", "candidate_revision"]

[[workflows]]
id = "craftax_paired_review"
steps = ["load_trials", "check_seed_pairing", "estimate_ci", "decide_wake"]
input_schema_ref = "paired_eval_input"
output_schema_ref = "paired_eval_output"
max_steps = 1200
max_seeds = 12
resumable = true

[[evaluators]]
id = "paired_survival"
metric_names = ["survival_steps", "achievements"]
pairing_keys = ["seed"]
estimator = "paired_student_t"
confidence_level = 0.95
min_pairs = 2
input_schema_ref = "paired_eval_input"
output_schema_ref = "paired_eval_output"

[[projections]]
id = "craftax_summary_state"
source_events = ["evaluation.completed"]
state_schema_ref = "paired_eval_output"
deterministic_replay = true

[[policies]]
id = "cap_seeds_and_steps"
target_capability = "evaluation_run"
effect = "limit"
max_seeds = 12
max_steps = 1200
reason = "Keep local Craftax comparisons bounded to 12 seeds and 1,200 steps."

[schemas.paired_eval_input]
type = "object"
additionalProperties = false
required = ["trial_id", "baseline", "candidate"]

[[schemas.paired_eval_input.examples]]
trial_id = "paired-local"
candidate_revision = "candidate-1"
baseline = [
    {{seed = 1, survival_steps = 100, achievements = 1}},
    {{seed = 2, survival_steps = 110, achievements = 2}},
]
candidate = [
    {{seed = 1, survival_steps = 111, achievements = 2}},
    {{seed = 2, survival_steps = 119, achievements = 2}},
]

[schemas.paired_eval_input.properties.trial_id]
type = "string"

[schemas.paired_eval_input.properties.candidate_revision]
type = "string"

[schemas.paired_eval_input.properties.label]
type = "string"

[schemas.paired_eval_input.properties.min_survival_gain]
type = "number"

[schemas.paired_eval_input.properties.baseline]
type = "array"

[schemas.paired_eval_input.properties.baseline.items]
type = "object"
additionalProperties = false
required = ["seed", "survival_steps", "achievements"]

[schemas.paired_eval_input.properties.baseline.items.properties.seed]
type = "integer"

[schemas.paired_eval_input.properties.baseline.items.properties.survival_steps]
type = "number"

[schemas.paired_eval_input.properties.baseline.items.properties.achievements]
type = "number"

[schemas.paired_eval_input.properties.candidate]
type = "array"

[schemas.paired_eval_input.properties.candidate.items]
type = "object"
additionalProperties = false
required = ["seed", "survival_steps", "achievements"]

[schemas.paired_eval_input.properties.candidate.items.properties.seed]
type = "integer"

[schemas.paired_eval_input.properties.candidate.items.properties.survival_steps]
type = "number"

[schemas.paired_eval_input.properties.candidate.items.properties.achievements]
type = "number"

[schemas.paired_eval_output]
type = "object"
additionalProperties = false
required = [
    "trial_id",
    "matched_pairs",
    "mismatch_detected",
    "raw_baseline_survival",
    "raw_candidate_survival",
    "baseline_survival_mean",
    "candidate_survival_mean",
    "survival_delta",
    "ci_low",
    "ci_high",
    "baseline_achievements_mean",
    "candidate_achievements_mean",
    "achievements_delta",
    "decision",
    "wake_advisor",
    "reason",
]

[schemas.paired_eval_output.properties.trial_id]
type = "string"

[schemas.paired_eval_output.properties.matched_pairs]
type = "integer"

[schemas.paired_eval_output.properties.mismatch_detected]
type = "boolean"

[schemas.paired_eval_output.properties.overlap_only_note]
type = ["string", "null"]

[schemas.paired_eval_output.properties.raw_baseline_survival]
type = ["number", "null"]

[schemas.paired_eval_output.properties.raw_candidate_survival]
type = ["number", "null"]

[schemas.paired_eval_output.properties.baseline_survival_mean]
type = ["number", "null"]

[schemas.paired_eval_output.properties.candidate_survival_mean]
type = ["number", "null"]

[schemas.paired_eval_output.properties.survival_delta]
type = ["number", "null"]

[schemas.paired_eval_output.properties.ci_low]
type = ["number", "null"]

[schemas.paired_eval_output.properties.ci_high]
type = ["number", "null"]

[schemas.paired_eval_output.properties.baseline_achievements_mean]
type = ["number", "null"]

[schemas.paired_eval_output.properties.candidate_achievements_mean]
type = ["number", "null"]

[schemas.paired_eval_output.properties.achievements_delta]
type = ["number", "null"]

[schemas.paired_eval_output.properties.decision]
type = "string"

[schemas.paired_eval_output.properties.wake_advisor]
type = "boolean"

[schemas.paired_eval_output.properties.reason]
type = "string"

[schemas.paired_eval_output.properties.label]
type = ["string", "null"]
'''


def _craftax_plugin_py() -> str:
    return '''"""Craftax paired-confidence-interval monitor built purely on the public Synth Plugin SDK."""

from __future__ import annotations

import math
from typing import Any

from synth_code.plugin_sdk import JsonObject, PluginContext

# Two-sided 95% Student-t critical values by degrees of freedom (df = n - 1).
_T_CRIT_95: dict[int, float] = {
    1: 12.7062,
    2: 4.3027,
    3: 3.1824,
    4: 2.7764,
    5: 2.5706,
    6: 2.4469,
    7: 2.3646,
    8: 2.3060,
    9: 2.2622,
    10: 2.2281,
    11: 2.2010,
    12: 2.1788,
    15: 2.1314,
    20: 2.0860,
    30: 2.0423,
}


def _t_critical_95(df: int) -> float:
    if df <= 0:
        return float("inf")
    # A smaller tabulated df gives a conservative interval between entries.
    return _T_CRIT_95[max(bound for bound in _T_CRIT_95 if bound <= df)]


def _measurement(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected a finite trial measurement")
    return float(value)


def _by_seed(rows: list[Any]) -> dict[int, Any]:
    indexed = {}
    for row in rows:
        seed = row["seed"]
        if type(seed) is not int or seed in indexed:
            raise ValueError("expected unique integer seeds in each trial arm")
        _measurement(row["survival_steps"])
        _measurement(row["achievements"])
        indexed[seed] = row
    return indexed


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(_measurement(sum(values) / len(values)), 4)


def evaluate_paired_trials(payload: JsonObject, *, default_min_gain: float = 15.0) -> JsonObject:
    """Compare baseline and candidate Craftax trials by exact seed pairing."""
    trial_id = str(payload["trial_id"])
    baseline_rows = list(payload["baseline"])  # type: ignore[arg-type]
    candidate_rows = list(payload["candidate"])  # type: ignore[arg-type]
    min_gain = _measurement(payload.get("min_survival_gain", default_min_gain))
    label = payload.get("label")

    base_by_seed = _by_seed(baseline_rows)
    cand_by_seed = _by_seed(candidate_rows)
    raw_base_mean = _mean([float(r["survival_steps"]) for r in baseline_rows])
    raw_cand_mean = _mean([float(r["survival_steps"]) for r in candidate_rows])

    shared_seeds = sorted(set(base_by_seed) & set(cand_by_seed))
    mismatch = set(base_by_seed) != set(cand_by_seed)

    overlap_base_surv = [float(base_by_seed[s]["survival_steps"]) for s in shared_seeds]
    overlap_cand_surv = [float(cand_by_seed[s]["survival_steps"]) for s in shared_seeds]
    overlap_base_ach = [float(base_by_seed[s]["achievements"]) for s in shared_seeds]
    overlap_cand_ach = [float(cand_by_seed[s]["achievements"]) for s in shared_seeds]

    base_surv_mean = _mean(overlap_base_surv)
    cand_surv_mean = _mean(overlap_cand_surv)
    base_ach_mean = _mean(overlap_base_ach)
    cand_ach_mean = _mean(overlap_cand_ach)

    surv_deltas = [c - b for b, c in zip(overlap_base_surv, overlap_cand_surv, strict=True)]
    ach_deltas = [c - b for b, c in zip(overlap_base_ach, overlap_cand_ach, strict=True)]
    mean_surv_delta = _mean(surv_deltas)
    mean_ach_delta = _mean(ach_deltas)

    ci_low: float | None = None
    ci_high: float | None = None
    if len(surv_deltas) >= 2 and mean_surv_delta is not None:
        raw_mean = sum(surv_deltas) / len(surv_deltas)
        variance = sum((d - raw_mean) ** 2 for d in surv_deltas) / (len(surv_deltas) - 1)
        std_err = math.sqrt(variance / len(surv_deltas))
        half_width = _t_critical_95(len(surv_deltas) - 1) * std_err
        ci_low = round(raw_mean - half_width, 4)
        ci_high = round(raw_mean + half_width, 4)

    overlap_note: str | None = None
    if mismatch:
        overlap_note = (
            f"seed_mismatch: only {len(shared_seeds)} overlapping seeds "
            f"{shared_seeds}; overlap analysis reported separately and positive wake suppressed"
        )
        decision = "mismatch_refused"
        wake = False
        reason = "seed sets do not match; refusing unmatched comparison"
    elif len(shared_seeds) < 2 or ci_low is None or mean_ach_delta is None:
        decision = "insufficient_pairs"
        wake = False
        reason = "fewer than 2 matched seeds available"
    elif ci_low > min_gain and mean_ach_delta >= 0.0:
        decision = "keep"
        wake = True
        reason = (
            f"matched paired 95% CI [{ci_low}, {ci_high}] clears +{min_gain} steps "
            f"with achievements delta {mean_ach_delta:+.2f}"
        )
    else:
        decision = "reject"
        wake = False
        reason = (
            f"matched paired 95% CI [{ci_low}, {ci_high}] does not clear +{min_gain} steps "
            f"or achievements regressed ({mean_ach_delta:+.2f})"
        )

    return {
        "trial_id": trial_id,
        "matched_pairs": len(shared_seeds),
        "mismatch_detected": mismatch,
        "overlap_only_note": overlap_note,
        "raw_baseline_survival": raw_base_mean,
        "raw_candidate_survival": raw_cand_mean,
        "baseline_survival_mean": base_surv_mean,
        "candidate_survival_mean": cand_surv_mean,
        "survival_delta": mean_surv_delta,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "baseline_achievements_mean": base_ach_mean,
        "candidate_achievements_mean": cand_ach_mean,
        "achievements_delta": mean_ach_delta,
        "decision": decision,
        "wake_advisor": wake,
        "reason": reason,
        "label": str(label) if label is not None else None,
    }


def register(ctx: PluginContext) -> None:
    """Register public SDK tool, evaluator, trigger, and projection hooks."""
    default_min_gain = float(ctx.settings.get("min_survival_gain", 15.0))
    state: dict[str, Any] = {"last_result": None}

    def _run_eval(payload: JsonObject) -> JsonObject:
        result = evaluate_paired_trials(payload, default_min_gain=default_min_gain)
        state["last_result"] = result
        return result

    def _on_evaluation_completed(event: JsonObject) -> dict[str, Any]:
        result = evaluate_paired_trials(event, default_min_gain=default_min_gain)
        state["last_result"] = result
        return {
            "wake": bool(result["wake_advisor"]),
            "decision": result["decision"],
            "reason": result["reason"],
            "trial_id": result["trial_id"],
        }

    def _project(event: JsonObject) -> JsonObject:
        return evaluate_paired_trials(event, default_min_gain=default_min_gain)

    ctx.register_tool("craftax_evaluate", _run_eval)
    ctx.register_evaluator("paired_survival", _run_eval)
    ctx.register_trigger("wake_advisor_on_gain", _on_evaluation_completed)
    ctx.register_projection("craftax_summary_state", _project)
    ctx.register_cleanup(state.clear)
'''


def _craftax_skill_md(plugin_id: str) -> str:
    return f"""---
name: {plugin_id}-paired-comparison
audience: agent
description: Paired seed comparison and confidence interval protocol for Craftax experiments.
---

# Craftax Paired Comparison Skill

1. Always pair baseline and candidate runs by identical `seed`.
2. Reject any comparison where baseline and candidate seed sets differ; label overlap-only numbers separately and never wake Advisor on a mismatch.
3. Compute the exploratory 95% paired Student-t confidence interval on survival steps and verify achievements do not regress before waking Advisor.
4. Keep evaluation read-only against local workspace artifacts with network disabled and compute on request (at most 12 seeds and 1,200 steps).
"""


def _survival_view_toml() -> str:
    return '''id = "craftax_survival"
title = "Craftax Paired Survival"
source_id = "craftax_trials"
primitive = "series"
density = "standard"
surfaces = ["headless", "tui", "desktop", "pill", "rex", "glyph"]
text_fallback = "Survival: {baseline_survival_mean} -> {candidate_survival_mean} steps (delta {survival_delta}, 95% CI [{ci_low}, {ci_high}], decision={decision})"
pill_summary_template = "Survival {survival_delta} steps ({decision})"
fields = ["baseline_survival_mean", "candidate_survival_mean", "survival_delta", "ci_low", "ci_high", "decision"]

[units]
baseline_survival_mean = "steps"
candidate_survival_mean = "steps"
survival_delta = "steps"
'''


def _achievements_view_toml() -> str:
    return '''id = "craftax_achievements"
title = "Craftax Paired Achievements"
source_id = "craftax_trials"
primitive = "metrics"
density = "compact"
surfaces = ["headless", "tui", "desktop", "pill", "rex", "glyph"]
text_fallback = "Achievements: {baseline_achievements_mean} -> {candidate_achievements_mean} (delta {achievements_delta}, matched_pairs={matched_pairs})"
pill_summary_template = "Achievements {achievements_delta} ({matched_pairs} pairs)"
fields = ["baseline_achievements_mean", "candidate_achievements_mean", "achievements_delta", "matched_pairs"]

[units]
baseline_achievements_mean = "count"
candidate_achievements_mean = "count"
achievements_delta = "count"
'''


def _craftax_test_py() -> str:
    return '''"""Offline headless tests for the scaffolded Craftax public SDK plugin."""

from __future__ import annotations

from pathlib import Path

from synth_code.plugin_sdk import (
    ApprovalTier,
    LocalPluginHost,
    assert_no_private_sdk_imports,
    load_plugin_manifest,
)

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _load_host() -> LocalPluginHost:
    manifest = load_plugin_manifest(PLUGIN_DIR)
    assert_no_private_sdk_imports(PLUGIN_DIR, plugin_id=manifest.id)
    host = LocalPluginHost()
    host.load(PLUGIN_DIR, approved_grants=manifest.grants.capabilities)
    return host


def test_matched_regression_rejects_candidate_without_waking_advisor() -> None:
    host = _load_host()
    baseline = [
        {"seed": 100 + i, "survival_steps": s, "achievements": a}
        for i, (s, a) in enumerate(
            [
                (450, 11), (470, 11), (460, 10), (480, 11),
                (455, 11), (465, 11), (440, 10), (475, 11),
                (460, 11), (458, 11), (462, 11), (458, 11),
            ]
        )
    ]
    candidate = [
        {"seed": 100 + i, "survival_steps": s, "achievements": a}
        for i, (s, a) in enumerate(
            [
                (430, 10), (440, 11), (410, 10), (470, 11),
                (420, 10), (445, 11), (425, 10), (435, 11),
                (420, 11), (430, 11), (425, 10), (420, 11),
            ]
        )
    ]
    receipt = host.invoke_tool(
        load_plugin_manifest(PLUGIN_DIR).id,
        "craftax_evaluate",
        {"trial_id": "matched-regression", "baseline": baseline, "candidate": candidate},
        approved_tiers=frozenset({ApprovalTier.READ}),
    )
    out = receipt.output
    assert out["mismatch_detected"] is False
    assert out["matched_pairs"] == 12
    assert out["survival_delta"] < 0  # type: ignore[operator]
    assert out["decision"] == "reject"
    assert out["wake_advisor"] is False


def test_mismatched_seeds_flag_overlap_and_suppress_positive_wake() -> None:
    host = _load_host()
    payload = {
        "trial_id": "mismatch-27",
        "candidate_revision": "rev-m27",
        "baseline": [
            {"seed": 7000001, "survival_steps": 850.0, "achievements": 12},
            {"seed": 7000002, "survival_steps": 847.0, "achievements": 12},
            {"seed": 7000003, "survival_steps": 170.0, "achievements": 7},
            {"seed": 7000004, "survival_steps": 168.0, "achievements": 7},
        ],
        "candidate": [
            {"seed": 7000001, "survival_steps": 340.0, "achievements": 11},
            {"seed": 7000002, "survival_steps": 354.0, "achievements": 11},
            {"seed": 7000005, "survival_steps": 880.0, "achievements": 13},
            {"seed": 7000006, "survival_steps": 885.0, "achievements": 13},
        ],
    }
    manifest = load_plugin_manifest(PLUGIN_DIR)
    receipt = host.invoke_tool(manifest.id, "craftax_evaluate", payload)
    out = receipt.output
    assert out["mismatch_detected"] is True
    assert out["matched_pairs"] == 2
    assert out["raw_candidate_survival"] > out["raw_baseline_survival"]  # type: ignore[operator]
    assert out["candidate_survival_mean"] < out["baseline_survival_mean"]  # type: ignore[operator]
    assert out["decision"] == "mismatch_refused"
    assert out["wake_advisor"] is False
    deliveries = host.dispatch_event("evaluation.completed", payload)
    assert len(deliveries) == 1
    assert deliveries[0].status == "skipped"


def test_synthetic_positive_control_wakes_advisor_once_and_deduplicates_replay() -> None:
    host = _load_host()
    payload = {
        "trial_id": "synthetic-positive",
        "candidate_revision": "rev-pos-1",
        "label": "synthetic",
        "baseline": [
            {"seed": 1000 + i, "survival_steps": 400.0 + i, "achievements": 10}
            for i in range(12)
        ],
        "candidate": [
            {"seed": 1000 + i, "survival_steps": 480.0 + i, "achievements": 11}
            for i in range(12)
        ],
    }
    first = host.dispatch_event("evaluation.completed", payload)
    assert len(first) == 1
    assert first[0].status == "woke"
    assert first[0].target_roles == ("advisor",)

    replay = host.dispatch_event("evaluation.completed", payload)
    assert len(replay) == 1
    assert replay[0].status == "deduplicated"
'''


def craftax_scaffold_files(plugin_id: str, *, agent_usable: bool = False) -> dict[str, str]:
    skill = _craftax_skill_md(plugin_id)
    files = {
        "plugin.toml": _craftax_plugin_toml(plugin_id, pinned_skill=skill.encode() if agent_usable else None),
        "plugin.py": _craftax_plugin_py(),
        "SKILL.md": skill,
        "views/survival.toml": _survival_view_toml(),
        "views/achievements.toml": _achievements_view_toml(),
        "tests/test_evaluation.py": _craftax_test_py(),
    }
    if agent_usable:
        files["plugin.toml"] += """
[agent]
summary = "Compare Craftax policies on matched seeds."
intents = ["Did the candidate beat the baseline on matched seeds?"]
limitations = ["Local measurements only. No training or job submission."]
default_skill = "paired_comparison"

[mcp]
expose = true
tools = ["craftax_evaluate"]
docs = ["docs/overview.md"]
skills = ["paired_comparison"]
"""
        files["docs/overview.md"] = (
            "# Craftax evaluation\n\n"
            "Use craftax_evaluate to compare baseline and candidate results on the same seeds. "
            "Report the paired survival gain and its confidence interval. "
            "This tool reads local measurements and cannot launch a job.\n"
        )
    return files
