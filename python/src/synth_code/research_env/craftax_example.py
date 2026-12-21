"""Locked Craftax reproducible research environment example and 5-surface replay helpers (SUB-602)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from synth_code.plugin_sdk.bundle import DEFAULT_HOST_DEPS
from synth_code.plugin_sdk.bundle_models import LockedDependency
from synth_code.plugin_sdk.contracts import (
    PUBLIC_SDK_API_VERSION,
    Capability,
    ClientSurface,
    ComputeMode,
    GrantRequestSpec,
    PluginKind,
    WorkspaceAccess,
)
from synth_code.plugin_sdk.craftax_template import craftax_scaffold_files
from synth_code.research_platform.evaluators import (
    DecisionRule,
    MatchedEvaluationResult,
)
from synth_code.research_platform.views import (
    EvidenceRow,
    EvidenceViewRegistry,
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
    ArtifactType,
    WorkflowCheckpoint,
    WorkflowGraph,
    WorkflowNodeSpec,
    WorkflowResourceLimits,
)

from .bundle import (
    ENV_BUNDLE_SCHEMA,
    EnvDefaultsSpec,
    EnvErrorCode,
    EnvEvaluatorSpec,
    EnvManifest,
    EnvPluginRef,
    EnvRoleSpec,
    EnvSkillSpec,
    EnvViewSpec,
    EnvWorkflowSpec,
    ExecutionMode,
    PublicDatasetRef,
    ResearchEnvError,
    ResearchEnvSpec,
    VerifiedEnvBundle,
    export_environment_bundle,
)
from .scrub import ScrubPolicy

__all__ = (
    "CRAFTAX_BASELINE_PREFIX",
    "CRAFTAX_CANDIDATE_PREFIX",
    "CRAFTAX_DEFAULT_VERSION",
    "CRAFTAX_ENV_ID",
    "CRAFTAX_MAX_STEPS",
    "CRAFTAX_PUBLIC_DATASET_ID",
    "CRAFTAX_PUBLIC_DATASET_RELPATH",
    "CRAFTAX_SEEDS_COUNT",
    "CraftaxReplayResult",
    "build_craftax_environment_spec",
    "build_craftax_evidence_views",
    "build_craftax_workflow_graph",
    "default_craftax_fixture_path",
    "export_craftax_environment",
    "load_craftax_public_fixture_bytes",
)

CRAFTAX_ENV_ID: Final[str] = "craftax-repro-env"
CRAFTAX_DEFAULT_VERSION: Final[str] = "1.0.0"
CRAFTAX_SEEDS_COUNT: Final[int] = 12
CRAFTAX_MAX_STEPS: Final[int] = 1200
CRAFTAX_PUBLIC_DATASET_ID: Final[str] = "craftax-public-pair-12"
CRAFTAX_PUBLIC_DATASET_RELPATH: Final[str] = "datasets/craftax/public-pair.json"
CRAFTAX_BASELINE_PREFIX: Final[str] = "f135b1fe"
CRAFTAX_CANDIDATE_PREFIX: Final[str] = "e06fa761"

_CRAFTAX_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.WORKSPACE_READ,
        Capability.UI_SLOTS,
        Capability.EVENT_SUBSCRIBE,
        Capability.AGENT_MESSAGE,
        Capability.EVALUATION_RUN,
        Capability.WORKFLOW_RUN,
        Capability.POLICY_NARROW,
    }
)

_ALL_SURFACES: Final[tuple[ClientSurface, ...]] = (
    ClientSurface.HEADLESS,
    ClientSurface.TUI,
    ClientSurface.DESKTOP,
    ClientSurface.PILL,
    ClientSurface.REX,
    ClientSurface.GLYPH,
)


@dataclass(frozen=True, slots=True)
class CraftaxReplayResult:
    """Result of executing a locked Craftax environment in replay or fresh-scoring mode."""

    run_id: str
    env_id: str
    env_version: str
    bundle_digest: str
    dataset_sha256: str
    execution_mode: ExecutionMode
    baseline_rev: str
    candidate_rev: str
    evaluation: MatchedEvaluationResult
    survival_surfaces: ProjectedSurfaces
    achievements_surfaces: ProjectedSurfaces
    workflow_checkpoint: WorkflowCheckpoint

    @property
    def is_recorded_replay(self) -> bool:
        return self.execution_mode is ExecutionMode.RECORDED_REPLAY

    @property
    def is_fresh_scoring(self) -> bool:
        return self.execution_mode is ExecutionMode.FRESH_SCORING


def default_craftax_fixture_path() -> Path:
    """Locate the read-only Craftax public-pair fixture relative to the repository workspace."""
    rel = Path("artifacts/synth-code-v0.0.6/research-1218/app/Craftax/public-pair.json")
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / rel
        if candidate.is_file():
            return candidate
    raise ResearchEnvError(
        EnvErrorCode.BUNDLE_INVALID,
        CRAFTAX_PUBLIC_DATASET_ID,
        "Craftax public-pair.json fixture not found; pass fixture_path or fixture_bytes explicitly",
    )


def load_craftax_public_fixture_bytes(
    *, fixture_path: Path | None = None, fixture_bytes: bytes | None = None
) -> tuple[bytes, dict[str, Any]]:
    """Read and validate the 12-seed, 1,200-step Craftax public fixture."""
    raw_bytes = (
        bytes(fixture_bytes)
        if fixture_bytes is not None
        else (fixture_path if fixture_path is not None else default_craftax_fixture_path()).read_bytes()
    )
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID,
            CRAFTAX_PUBLIC_DATASET_ID,
            f"invalid Craftax public fixture JSON: {exc}",
        ) from exc
    if not isinstance(parsed, dict) or "pairs" not in parsed:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID,
            CRAFTAX_PUBLIC_DATASET_ID,
            "Craftax public fixture missing required 'pairs' payload",
        )
    if len(parsed["pairs"]) != CRAFTAX_SEEDS_COUNT:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID,
            CRAFTAX_PUBLIC_DATASET_ID,
            f"expected {CRAFTAX_SEEDS_COUNT} paired seeds, got {len(parsed['pairs'])}",
            expected=str(CRAFTAX_SEEDS_COUNT),
            actual=str(len(parsed["pairs"])),
        )
    if int(parsed.get("limit", 0)) != CRAFTAX_MAX_STEPS:
        raise ResearchEnvError(
            EnvErrorCode.BUNDLE_INVALID,
            CRAFTAX_PUBLIC_DATASET_ID,
            f"expected max_steps limit {CRAFTAX_MAX_STEPS}, got {parsed.get('limit')!r}",
            expected=str(CRAFTAX_MAX_STEPS),
            actual=str(parsed.get("limit")),
        )
    return raw_bytes, parsed


def build_craftax_workflow_graph(*, workflow_id: str = "craftax_paired_eval_v1") -> WorkflowGraph:
    """Build the canonical Craftax paired evaluation DAG."""
    return WorkflowGraph(
        workflow_id=workflow_id,
        limits=WorkflowResourceLimits(
            max_cost_usd_micros=0,
            node_cost_cap_usd_micros=0,
            max_concurrency=2,
            max_retries_per_node=1,
            max_total_nodes=8,
        ),
        nodes=(
            WorkflowNodeSpec(
                node_id="load_baseline",
                kind="fixture_arm",
                output_type=ArtifactType.TRIAL_BATCH,
                estimated_cost_usd_micros=0,
                required_grants=frozenset({Capability.WORKSPACE_READ.value}),
            ),
            WorkflowNodeSpec(
                node_id="load_candidate",
                kind="fixture_arm",
                output_type=ArtifactType.TRIAL_BATCH,
                estimated_cost_usd_micros=0,
                required_grants=frozenset({Capability.WORKSPACE_READ.value}),
            ),
            WorkflowNodeSpec(
                node_id="evaluate_paired",
                kind="matched_evaluator",
                output_type=ArtifactType.EVALUATION_RESULT,
                depends_on=("load_baseline", "load_candidate"),
                input_types={
                    "load_baseline": ArtifactType.TRIAL_BATCH,
                    "load_candidate": ArtifactType.TRIAL_BATCH,
                },
                estimated_cost_usd_micros=0,
                required_grants=frozenset({Capability.EVALUATION_RUN.value}),
            ),
            WorkflowNodeSpec(
                node_id="publish_views",
                kind="evidence_views",
                output_type=ArtifactType.VIEW_UPDATE,
                depends_on=("evaluate_paired",),
                input_types={"evaluate_paired": ArtifactType.EVALUATION_RESULT},
                estimated_cost_usd_micros=0,
                required_grants=frozenset({Capability.UI_SLOTS.value}),
            ),
        ),
    )


def _compute_tree_digest(files: Mapping[str, bytes]) -> str:
    agg = hashlib.sha256()
    for rel in sorted(files):
        digest = hashlib.sha256(files[rel]).hexdigest()
        agg.update(f"{rel}:{digest}\n".encode("utf-8"))
    return agg.hexdigest()


def build_craftax_environment_spec(
    *,
    env_id: str = CRAFTAX_ENV_ID,
    version: str = CRAFTAX_DEFAULT_VERSION,
    defaults_version: str = "1.0.0",
    fixture_path: Path | None = None,
    fixture_bytes: bytes | None = None,
    execution_mode: ExecutionMode = ExecutionMode.RECORDED_REPLAY,
    extra_dependencies: Sequence[LockedDependency] = (),
    min_host_version: str = "0.0.6",
    sdk_api: int = PUBLIC_SDK_API_VERSION,
    description: str | None = None,
    skill_text_override: str | None = None,
    extra_defaults: Mapping[str, Any] | None = None,
) -> ResearchEnvSpec:
    """Assemble the locked Craftax reproducible research environment specification."""
    raw_fixture, parsed_fixture = load_craftax_public_fixture_bytes(
        fixture_path=fixture_path, fixture_bytes=fixture_bytes
    )
    fixture_sha = hashlib.sha256(raw_fixture).hexdigest()

    plugin_text_files = craftax_scaffold_files("craftax")
    plugin_bytes = {rel: text.encode("utf-8") for rel, text in plugin_text_files.items()}
    plugin_digest = _compute_tree_digest(plugin_bytes)

    skill_text = skill_text_override if skill_text_override is not None else plugin_text_files["SKILL.md"]
    skill_bytes = skill_text.encode("utf-8")
    skill_sha = hashlib.sha256(skill_bytes).hexdigest()

    survival_toml_bytes = plugin_text_files["views/survival.toml"].encode("utf-8")
    achievements_toml_bytes = plugin_text_files["views/achievements.toml"].encode("utf-8")

    payload: dict[str, bytes] = {
        CRAFTAX_PUBLIC_DATASET_RELPATH: raw_fixture,
        "skills/paired_comparison/SKILL.md": skill_bytes,
        "views/survival.toml": survival_toml_bytes,
        "views/achievements.toml": achievements_toml_bytes,
    }
    for rel, content in sorted(plugin_bytes.items()):
        payload[f"plugins/craftax/{rel}"] = content

    base_deps = (
        LockedDependency("jobs", ">=0.0.6,<1.0.0", DEFAULT_HOST_DEPS.get("jobs")),
        LockedDependency("glyph", ">=0.0.5,<1.0.0", DEFAULT_HOST_DEPS.get("glyph")),
        LockedDependency("evaluation", ">=0.0.6,<1.0.0", DEFAULT_HOST_DEPS.get("evaluation")),
    )
    all_deps = (*base_deps, *tuple(extra_dependencies))

    plugin_grants = GrantRequestSpec(
        capabilities=frozenset(
            {
                Capability.WORKSPACE_READ,
                Capability.UI_SLOTS,
                Capability.EVENT_SUBSCRIBE,
                Capability.AGENT_MESSAGE,
                Capability.EVALUATION_RUN,
                Capability.POLICY_NARROW,
            }
        ),
        workspace_access=WorkspaceAccess.READ_ONLY,
        network=False,
        compute_mode=ComputeMode.ON_REQUEST,
        max_seeds=CRAFTAX_SEEDS_COUNT,
        max_steps=CRAFTAX_MAX_STEPS,
        max_compute_usd=0.0,
    )
    env_grants = GrantRequestSpec(
        capabilities=_CRAFTAX_CAPABILITIES,
        workspace_access=WorkspaceAccess.READ_ONLY,
        network=False,
        compute_mode=ComputeMode.ON_REQUEST,
        max_seeds=CRAFTAX_SEEDS_COUNT,
        max_steps=CRAFTAX_MAX_STEPS,
        max_compute_usd=0.0,
    )

    plugin_ref = EnvPluginRef(
        plugin_id="craftax",
        version="0.1.0",
        root_relpath="plugins/craftax",
        content_digest=plugin_digest,
        kind=PluginKind.MULTI_CLIENT,
        executable=True,
        dependencies=base_deps,
        requested_grants=plugin_grants,
    )

    roles = (
        EnvRoleSpec(
            id="statistician",
            display_name="Statistician",
            purpose="Compare matched Craftax trials with paired confidence intervals without widening permissions.",
            context_sources=("craftax.eval.stream", "craftax.public_pair"),
            context_budget_tokens=8192,
            skills=("paired_comparison",),
            wake_conditions=("evaluation.completed",),
            allowed_tools=("craftax_evaluate",),
            message_targets=("core", "manager"),
            denied_actions=("policy_edit", "job_submit"),
            delegation_limit=0,
        ),
        EnvRoleSpec(
            id="advisor",
            display_name="Advisor",
            purpose="Review statistically meaningful matched Craftax gains once per verified comparison.",
            context_sources=("craftax.eval.stream",),
            context_budget_tokens=8192,
            skills=("paired_comparison",),
            wake_conditions=("evaluation.completed",),
            allowed_tools=(),
            message_targets=("core", "manager"),
            denied_actions=("policy_edit", "job_submit"),
            delegation_limit=0,
        ),
    )

    skills = (
        EnvSkillSpec(
            id="paired_comparison",
            relpath="skills/paired_comparison/SKILL.md",
            audience="agent",
            description="Matched-seed paired confidence interval protocol for Craftax evaluations.",
            sha256=skill_sha,
        ),
    )

    views = (
        EnvViewSpec(
            view_id="craftax.survival",
            title="Craftax Survival",
            view_kind="survival",
            source_id="craftax.eval.stream",
            relpath="views/survival.toml",
            primary_metric_key="delta_steps",
            surfaces=_ALL_SURFACES,
            units={"baseline_steps": "steps", "candidate_steps": "steps", "delta_steps": "steps"},
        ),
        EnvViewSpec(
            view_id="craftax.achievements",
            title="Craftax Achievements",
            view_kind="achievements",
            source_id="craftax.eval.stream",
            relpath="views/achievements.toml",
            primary_metric_key="delta_achievements",
            surfaces=_ALL_SURFACES,
            units={
                "baseline_achievements": "achievements",
                "candidate_achievements": "achievements",
                "delta_achievements": "achievements",
            },
        ),
    )

    graph = build_craftax_workflow_graph()
    workflows = (
        EnvWorkflowSpec(
            workflow_id=graph.workflow_id,
            graph=graph,
            graph_sha256=graph.graph_sha256(),
        ),
    )

    evaluator = EnvEvaluatorSpec(
        evaluator_id="craftax_paired_survival",
        evaluator_name="paired_t_ci_v1",
        scoring_version="craftax-public-pair-v1",
        evaluator_digest=str(parsed_fixture["evaluator"]),
        decision_rule=DecisionRule(
            min_mean_step_delta=0.0,
            require_ci_lower_above=0.0,
            confidence_level=0.95,
            preserve_achievements=True,
            min_achievement_delta=0.0,
            min_matched_pairs=2,
            estimator="paired_t_interval",
        ),
        pairing_keys=("seed",),
        metric_names=("survival_steps", "achievements"),
    )

    datasets = (
        PublicDatasetRef(
            dataset_id=CRAFTAX_PUBLIC_DATASET_ID,
            relpath=CRAFTAX_PUBLIC_DATASET_RELPATH,
            sha256=fixture_sha,
            split=str(parsed_fixture.get("split", "public")),
            seed_count=CRAFTAX_SEEDS_COUNT,
            max_steps=CRAFTAX_MAX_STEPS,
            is_synthetic=False,
            description="Public 12-seed, 1,200-step Craftax matched baseline-vs-candidate fixture.",
        ),
    )

    defaults = EnvDefaultsSpec(
        defaults_version=defaults_version,
        execution_mode=execution_mode,
        workspace_access=WorkspaceAccess.READ_ONLY,
        network=False,
        compute_mode=ComputeMode.ON_REQUEST,
        seeds=CRAFTAX_SEEDS_COUNT,
        max_steps=CRAFTAX_MAX_STEPS,
        max_compute_usd=0.0,
        extra=dict(extra_defaults or {"replay_only_default": True}),
    )

    manifest = EnvManifest(
        schema=ENV_BUNDLE_SCHEMA,
        env_id=env_id,
        version=version,
        title="Craftax Reproducible Research Environment",
        description=(
            description
            or "Locked 12-seed, 1,200-step Craftax paired evaluation workspace with read-only access, network off, and compute on request."
        ),
        sdk_api=sdk_api,
        min_host_version=min_host_version,
        defaults=defaults,
        requested_grants=env_grants,
        dependencies=all_deps,
        plugins=(plugin_ref,),
        roles=roles,
        skills=skills,
        views=views,
        workflows=workflows,
        evaluator=evaluator,
        datasets=datasets,
    )
    return ResearchEnvSpec(manifest=manifest, payload_files=payload)


def export_craftax_environment(
    output_path: Path,
    *,
    env_id: str = CRAFTAX_ENV_ID,
    version: str = CRAFTAX_DEFAULT_VERSION,
    defaults_version: str = "1.0.0",
    fixture_path: Path | None = None,
    fixture_bytes: bytes | None = None,
    execution_mode: ExecutionMode = ExecutionMode.RECORDED_REPLAY,
    extra_dependencies: Sequence[LockedDependency] = (),
    min_host_version: str = "0.0.6",
    sdk_api: int = PUBLIC_SDK_API_VERSION,
    description: str | None = None,
    skill_text_override: str | None = None,
    extra_defaults: Mapping[str, Any] | None = None,
    available_dependencies: Mapping[str, str] | None = None,
    scrub_policy: ScrubPolicy | None = None,
    workspace_extras: Mapping[str, bytes] | None = None,
    workspace_metadata: Mapping[str, Any] | None = None,
) -> VerifiedEnvBundle:
    """Build, scrub, verify, and export the locked Craftax `.synth-env` bundle."""
    spec = build_craftax_environment_spec(
        env_id=env_id,
        version=version,
        defaults_version=defaults_version,
        fixture_path=fixture_path,
        fixture_bytes=fixture_bytes,
        execution_mode=execution_mode,
        extra_dependencies=extra_dependencies,
        min_host_version=min_host_version,
        sdk_api=sdk_api,
        description=description,
        skill_text_override=skill_text_override,
        extra_defaults=extra_defaults,
    )
    return export_environment_bundle(
        spec,
        output_path,
        available_dependencies=available_dependencies,
        scrub_policy=scrub_policy,
        workspace_extras=workspace_extras,
        workspace_metadata=workspace_metadata,
    )


def build_craftax_evidence_views(
    result: MatchedEvaluationResult,
    *,
    session_id: str,
    trial_id: str,
    measured_at: float = 1_700_000_000.0,
    columns: int = 84,
) -> tuple[ProjectedSurfaces, ProjectedSurfaces]:
    """Project matched Craftax survival & achievements views across all 5 surfaces and verify parity."""
    comparison_id = f"{result.provenance.baseline_rev[:8]}_vs_{result.provenance.candidate_rev[:8]}"
    default_sel = f"seed:{result.pairs[0].seed}" if result.pairs else None

    registry = EvidenceViewRegistry()
    surv_spec = declare_survival_view(
        session_id=session_id,
        trial_id=trial_id,
        comparison_id=comparison_id,
        default_selection_id=default_sel,
    )
    ach_spec = declare_achievements_view(
        session_id=session_id,
        trial_id=trial_id,
        comparison_id=comparison_id,
        default_selection_id=default_sel,
    )
    registry.register_view(surv_spec)
    registry.register_view(ach_spec)

    surv_rows: list[EvidenceRow] = []
    ach_rows: list[EvidenceRow] = []
    for pair in result.pairs:
        sel_id = f"seed:{pair.seed}"
        b_steps = (
            MeasurementValue.measured(pair.baseline_steps, unit="steps", precision=1)
            if pair.baseline_steps is not None
            else MeasurementValue.unavailable(pair.issue_reason or "missing", unit="steps", precision=1)
        )
        c_steps = (
            MeasurementValue.measured(pair.candidate_steps, unit="steps", precision=1)
            if pair.candidate_steps is not None
            else MeasurementValue.unavailable(pair.issue_reason or "missing", unit="steps", precision=1)
        )
        d_steps = (
            MeasurementValue.measured(pair.step_delta, unit="steps", precision=1)
            if pair.step_delta is not None
            else MeasurementValue.unavailable(pair.issue_reason or "missing", unit="steps", precision=1)
        )
        surv_rows.append(
            EvidenceRow(
                selection_id=sel_id,
                label=f"Seed {pair.seed}",
                comparison_id=comparison_id,
                values={
                    "baseline_steps": b_steps,
                    "candidate_steps": c_steps,
                    "delta_steps": d_steps,
                },
                accessibility_label=(
                    f"Seed {pair.seed} survival {b_steps.format_value()} -> {c_steps.format_value()} "
                    f"(delta {d_steps.format_value(signed=True)} steps)"
                ),
                status="matched" if pair.valid else "invalid",
            )
        )

        b_ach = (
            MeasurementValue.measured(pair.baseline_achievements, unit="achievements", precision=2)
            if pair.baseline_achievements is not None
            else MeasurementValue.unavailable(
                pair.issue_reason or "missing", unit="achievements", precision=2
            )
        )
        c_ach = (
            MeasurementValue.measured(pair.candidate_achievements, unit="achievements", precision=2)
            if pair.candidate_achievements is not None
            else MeasurementValue.unavailable(
                pair.issue_reason or "missing", unit="achievements", precision=2
            )
        )
        d_ach = (
            MeasurementValue.measured(pair.achievement_delta, unit="achievements", precision=2)
            if pair.achievement_delta is not None
            else MeasurementValue.unavailable(
                pair.issue_reason or "missing", unit="achievements", precision=2
            )
        )
        ach_rows.append(
            EvidenceRow(
                selection_id=sel_id,
                label=f"Seed {pair.seed}",
                comparison_id=comparison_id,
                values={
                    "baseline_achievements": b_ach,
                    "candidate_achievements": c_ach,
                    "delta_achievements": d_ach,
                },
                accessibility_label=(
                    f"Seed {pair.seed} achievements {b_ach.format_value()} -> {c_ach.format_value()} "
                    f"(delta {d_ach.format_value(signed=True)} achievements)"
                ),
                status="matched" if pair.valid else "invalid",
            )
        )

    surv_summary = {
        "baseline_steps": (
            MeasurementValue.measured(result.baseline_mean_steps, unit="steps", precision=2)
            if result.baseline_mean_steps is not None
            else MeasurementValue.unavailable("unavailable", unit="steps", precision=2)
        ),
        "candidate_steps": (
            MeasurementValue.measured(result.candidate_mean_steps, unit="steps", precision=2)
            if result.candidate_mean_steps is not None
            else MeasurementValue.unavailable("unavailable", unit="steps", precision=2)
        ),
        "delta_steps": (
            MeasurementValue.measured(result.mean_step_delta, unit="steps", precision=2)
            if result.mean_step_delta is not None
            else MeasurementValue.unavailable("unavailable", unit="steps", precision=2)
        ),
    }
    ach_summary = {
        "baseline_achievements": (
            MeasurementValue.measured(result.baseline_mean_achievements, unit="achievements", precision=2)
            if result.baseline_mean_achievements is not None
            else MeasurementValue.unavailable("unavailable", unit="achievements", precision=2)
        ),
        "candidate_achievements": (
            MeasurementValue.measured(result.candidate_mean_achievements, unit="achievements", precision=2)
            if result.candidate_mean_achievements is not None
            else MeasurementValue.unavailable("unavailable", unit="achievements", precision=2)
        ),
        "delta_achievements": (
            MeasurementValue.measured(result.mean_achievement_delta, unit="achievements", precision=2)
            if result.mean_achievement_delta is not None
            else MeasurementValue.unavailable("unavailable", unit="achievements", precision=2)
        ),
    }

    cursor = f"eval:{result.result_sha256[:12]}"
    surv_snap = registry.apply_update(
        surv_spec.view_id,
        SourceCursorUpdate(
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            source_cursor=cursor,
            seq=1,
            measured_at=measured_at,
            freshness=ViewFreshness.FINAL,
            rows=tuple(surv_rows),
            summary_metrics=surv_summary,
        ),
    )
    ach_snap = registry.apply_update(
        ach_spec.view_id,
        SourceCursorUpdate(
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            source_cursor=cursor,
            seq=1,
            measured_at=measured_at,
            freshness=ViewFreshness.FINAL,
            rows=tuple(ach_rows),
            summary_metrics=ach_summary,
        ),
    )

    surv_surfaces = project_all_surfaces(surv_snap, columns=columns)
    ach_surfaces = project_all_surfaces(ach_snap, columns=columns)
    verify_surface_parity(surv_surfaces)
    verify_surface_parity(ach_surfaces)
    return surv_surfaces, ach_surfaces
