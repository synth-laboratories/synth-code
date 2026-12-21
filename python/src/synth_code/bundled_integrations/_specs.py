"""Typed contract specs, declarative views, workflow DAGs, and legacy alias/config helpers (SUB-600)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from synth_code.edition import Edition
from synth_code.plugin_config import ResolvedConfig, resolve_layered_config
from synth_code.plugin_runtime.permissions import DecisionReceipt
from synth_code.plugin_runtime.services import (
    ServiceLifecycleState,
    ServicePluginSpec,
    ServiceProvision,
    ServiceRequirement,
    ServiceScope,
)
from synth_code.research_platform.views import (
    ChartKind,
    DataSourceBinding,
    EvidenceViewKind,
    EvidenceViewSpec,
    MetricKind,
    ViewMetricColumn,
    declare_achievements_view,
    declare_survival_view,
)
from synth_code.research_platform.workflows import (
    ArtifactType,
    WorkflowGraph,
    WorkflowNodeSpec,
    WorkflowResourceLimits,
)

from .inventory import resolve_integration_alias

__all__ = (
    "LEGACY_COMMAND_ALIASES",
    "MIGRATED_ADAPTER_SPECS",
    "AliasResolutionError",
    "EditionRefusalError",
    "LegacyCommandTarget",
    "MigratedIntegrationSpec",
    "MigrationError",
    "PermissionRefusedError",
    "PluginDisabledError",
    "SessionRestoreError",
    "UndoUnavailableError",
    "build_craftax_trial_workflow",
    "build_gepa_comparison_workflow",
    "declare_achievements_view",
    "declare_evals_comparison_view",
    "declare_gepa_comparison_view",
    "declare_glyph_view",
    "declare_harbor_view",
    "declare_hillclimb_view",
    "declare_jobs_view",
    "declare_survival_view",
    "migrate_saved_config",
    "resolve_legacy_command",
)

_LEGACY_CONFIG_KEY_REMAP: Final[dict[str, str]] = {
    "pack_enabled": "enabled",
    "timeout": "timeout_seconds",
}


class MigrationError(RuntimeError):
    """Base typed error for bundled integration contract operations."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class EditionRefusalError(MigrationError):
    """Raised when a development-only integration or capability is requested on Edition.PUBLIC."""

    def __init__(self, integration_id: str, edition: Edition, detail: str | None = None) -> None:
        self.integration_id = integration_id
        self.edition = edition
        msg = detail or f"{integration_id!r} is development-only and unavailable in {edition.value} edition"
        super().__init__("edition_unavailable", msg)


class PluginDisabledError(MigrationError):
    """Raised when invoking a disabled, unloaded, or suspended plugin."""

    def __init__(self, integration_id: str, state: ServiceLifecycleState) -> None:
        self.integration_id = integration_id
        self.state = state
        super().__init__(
            "plugin_disabled",
            f"plugin {integration_id!r} is not active (state={state.value}); zero effects executed",
        )


class PermissionRefusedError(MigrationError):
    """Raised when PermissionEnforcer denies dispatch; carries the exact DecisionReceipt."""

    def __init__(self, receipt: DecisionReceipt) -> None:
        self.receipt = receipt
        super().__init__(receipt.code.value, receipt.detail)


class AliasResolutionError(MigrationError):
    """Raised when a legacy command alias is unrecognized (no implicit fallback)."""

    def __init__(self, command: str) -> None:
        self.command = command
        super().__init__("unknown_legacy_command", f"unrecognized legacy command {command!r}")


class UndoUnavailableError(MigrationError):
    """Raised when plugin undo has no recorded prior state to restore."""

    def __init__(self, integration_id: str) -> None:
        self.integration_id = integration_id
        super().__init__(
            "plugin_undo_unavailable",
            f"no prior recorded setting available to undo for {integration_id!r}",
        )


class SessionRestoreError(MigrationError):
    """Raised when a session snapshot is malformed, tampered, or incompatible."""


@dataclass(frozen=True, slots=True)
class LegacyCommandTarget:
    """Typed resolution of a legacy CLI/slash/tool alias to a migrated contract action."""

    alias: str
    integration_id: str
    action: str
    canonical_command: str


LEGACY_COMMAND_ALIASES: Final[dict[str, LegacyCommandTarget]] = {
    "job": LegacyCommandTarget("job", "jobs", "status", "jobs.status"),
    "jobs": LegacyCommandTarget("jobs", "jobs", "status", "jobs.status"),
    "jobs_manage": LegacyCommandTarget("jobs_manage", "jobs", "status", "jobs.status"),
    "glyph": LegacyCommandTarget("glyph", "glyph", "render", "glyph.render"),
    "glyph_manage": LegacyCommandTarget("glyph_manage", "glyph", "render", "glyph.render"),
    "visuals": LegacyCommandTarget("visuals", "glyph", "render", "glyph.render"),
    "harbor": LegacyCommandTarget("harbor", "harbor", "status", "harbor.status"),
    "harbor_manage": LegacyCommandTarget("harbor_manage", "harbor", "status", "harbor.status"),
    "job harbor": LegacyCommandTarget("job harbor", "harbor", "launch", "harbor.launch"),
    "hillclimb": LegacyCommandTarget("hillclimb", "hillclimb", "status", "hillclimb.status"),
    "hillclimb_manage": LegacyCommandTarget("hillclimb_manage", "hillclimb", "status", "hillclimb.status"),
    "gepa": LegacyCommandTarget("gepa", "gepa-ai", "compare", "gepa-ai.compare"),
    "gepa-ai": LegacyCommandTarget("gepa-ai", "gepa-ai", "compare", "gepa-ai.compare"),
    "gepa_ai": LegacyCommandTarget("gepa_ai", "gepa-ai", "compare", "gepa-ai.compare"),
    "gepa_ai_manage": LegacyCommandTarget("gepa_ai_manage", "gepa-ai", "status", "gepa-ai.status"),
    "eval": LegacyCommandTarget("eval", "evals", "evaluate", "evals.evaluate"),
    "grade": LegacyCommandTarget("grade", "evals", "evaluate", "evals.evaluate"),
    "workspace-eval": LegacyCommandTarget("workspace-eval", "evals", "evaluate", "evals.evaluate"),
    "craftax": LegacyCommandTarget("craftax", "craftax", "replay", "craftax.replay"),
    "craftax-eval": LegacyCommandTarget("craftax-eval", "craftax", "replay", "craftax.replay"),
    "craftax-replay": LegacyCommandTarget("craftax-replay", "craftax", "replay", "craftax.replay"),
    "docker": LegacyCommandTarget("docker", "docker", "status", "docker.status"),
    "docker_manage": LegacyCommandTarget("docker_manage", "docker", "status", "docker.status"),
}


def resolve_legacy_command(command: str) -> LegacyCommandTarget:
    """Resolve an explicit legacy CLI/tool command alias; fail closed on unknown strings."""
    if type(command) is not str or not command.strip():
        raise AliasResolutionError(str(command))
    normalized = " ".join(command.strip().lower().split())
    target = LEGACY_COMMAND_ALIASES.get(normalized)
    if target is None:
        raise AliasResolutionError(command)
    return target


def migrate_saved_config(
    integration_name: str,
    raw_config: Mapping[str, Any],
    *,
    built_in_enabled: bool = False,
) -> ResolvedConfig:
    """Migrate legacy saved configuration keys and validate strictly via `resolve_layered_config`."""
    integration_id = resolve_integration_alias(integration_name)
    migrated: dict[str, Any] = {}
    for key, value in raw_config.items():
        migrated[_LEGACY_CONFIG_KEY_REMAP.get(key, key)] = value
    return resolve_layered_config(
        integration_id,
        built_in={"enabled": built_in_enabled, "scope": "project", "network": False},
        project=migrated,
        strict=True,
    )


def declare_jobs_view(*, session_id: str, trial_id: str = "jobs-run", comparison_id: str = "jobs-active") -> EvidenceViewSpec:
    return EvidenceViewSpec(
        view_id="jobs.status",
        title="Jobs Status",
        view_kind=EvidenceViewKind.CUSTOM,
        binding=DataSourceBinding(
            source_id="jobs.stream",
            schema_version="jobs.evidence.v2",
            dialect="jobs-state",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            required_fields=("running_jobs", "completed_jobs"),
        ),
        columns=(
            ViewMetricColumn("running_jobs", "Running", "jobs", MetricKind.COUNT, precision=0),
            ViewMetricColumn("completed_jobs", "Done", "jobs", MetricKind.COUNT, precision=0),
        ),
        primary_metric_key="running_jobs",
        chart_kind=ChartKind.TABLE,
    )


def declare_glyph_view(*, session_id: str, trial_id: str = "glyph-run", comparison_id: str = "glyph-panels") -> EvidenceViewSpec:
    return EvidenceViewSpec(
        view_id="glyph.status",
        title="Glyph Evidence Renderer",
        view_kind=EvidenceViewKind.CUSTOM,
        binding=DataSourceBinding(
            source_id="glyph.stream",
            schema_version="glyph.evidence.v2",
            dialect="glyph-state",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            required_fields=("active_panels",),
        ),
        columns=(ViewMetricColumn("active_panels", "Panels", "panels", MetricKind.COUNT, precision=0),),
        primary_metric_key="active_panels",
        chart_kind=ChartKind.TABLE,
    )


def declare_harbor_view(*, session_id: str, trial_id: str = "harbor-job", comparison_id: str = "harbor-rollouts") -> EvidenceViewSpec:
    return EvidenceViewSpec(
        view_id="harbor.progress",
        title="Harbor Rollout Progress",
        view_kind=EvidenceViewKind.CUSTOM,
        binding=DataSourceBinding(
            source_id="harbor.stream",
            schema_version="harbor.evidence.v2",
            dialect="harbor-state",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            required_fields=("completed_rollouts", "pass_rate"),
        ),
        columns=(
            ViewMetricColumn("completed_rollouts", "Done", "rollouts", MetricKind.COUNT, precision=0),
            ViewMetricColumn("pass_rate", "Pass", "ratio", MetricKind.BAR, precision=2),
        ),
        primary_metric_key="pass_rate",
        chart_kind=ChartKind.BAR,
    )


def declare_hillclimb_view(*, session_id: str, trial_id: str = "hillclimb-exp", comparison_id: str = "hillclimb-frontier") -> EvidenceViewSpec:
    return EvidenceViewSpec(
        view_id="hillclimb.experiments",
        title="Hillclimb Experiments",
        view_kind=EvidenceViewKind.COMPARISON,
        binding=DataSourceBinding(
            source_id="hillclimb.stream",
            schema_version="hillclimb.evidence.v2",
            dialect="hillclimb-experiments",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            required_fields=("baseline_reward", "candidate_reward", "delta_reward"),
        ),
        columns=(
            ViewMetricColumn("baseline_reward", "Base", "reward", MetricKind.SCALAR, precision=3),
            ViewMetricColumn("candidate_reward", "Cand", "reward", MetricKind.BAR, precision=3),
            ViewMetricColumn("delta_reward", "Delta", "reward", MetricKind.DELTA, precision=3),
        ),
        primary_metric_key="delta_reward",
        chart_kind=ChartKind.PAIRED_DELTA,
    )


def declare_gepa_comparison_view(
    *,
    session_id: str,
    trial_id: str,
    comparison_id: str,
    default_selection_id: str | None = None,
) -> EvidenceViewSpec:
    return EvidenceViewSpec(
        view_id="gepa.comparison",
        title="GEPA Candidate Comparison",
        view_kind=EvidenceViewKind.COMPARISON,
        binding=DataSourceBinding(
            source_id="gepa-ai.eval.stream",
            schema_version="gepa.evidence.v1",
            dialect="gepa.paired",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            required_fields=("baseline_score", "candidate_score", "delta_score"),
        ),
        columns=(
            ViewMetricColumn("baseline_score", "Base", "score", MetricKind.SCALAR, precision=2),
            ViewMetricColumn("candidate_score", "Cand", "score", MetricKind.BAR, precision=2),
            ViewMetricColumn("delta_score", "Delta", "score", MetricKind.DELTA, precision=2),
        ),
        primary_metric_key="delta_score",
        chart_kind=ChartKind.PAIRED_DELTA,
        default_selection_id=default_selection_id,
        accessibility_summary=f"GEPA paired candidate comparison for {comparison_id}",
    )


def declare_evals_comparison_view(
    *,
    session_id: str,
    trial_id: str = "evals-trial",
    comparison_id: str = "evals-paired",
) -> EvidenceViewSpec:
    return EvidenceViewSpec(
        view_id="evals.paired_comparison",
        title="Matched Pair Evaluation",
        view_kind=EvidenceViewKind.COMPARISON,
        binding=DataSourceBinding(
            source_id="evals.stream",
            schema_version="evals.evidence.v1",
            dialect="evals.paired",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            required_fields=("baseline_score", "candidate_score", "delta_score"),
        ),
        columns=(
            ViewMetricColumn("baseline_score", "Base", "score", MetricKind.SCALAR, precision=2),
            ViewMetricColumn("candidate_score", "Cand", "score", MetricKind.BAR, precision=2),
            ViewMetricColumn("delta_score", "Delta", "score", MetricKind.DELTA, precision=2),
        ),
        primary_metric_key="delta_score",
        chart_kind=ChartKind.PAIRED_DELTA,
    )


def build_gepa_comparison_workflow(workflow_id: str = "gepa.local_comparison") -> WorkflowGraph:
    """Build the typed DAG for local GEPA baseline-vs-candidate comparison."""
    return WorkflowGraph(
        workflow_id=workflow_id,
        nodes=(
            WorkflowNodeSpec(
                node_id="eval_baseline",
                kind="gepa.evaluate_arm",
                output_type=ArtifactType.TRIAL_BATCH,
                required_grants=frozenset({"gepa-ai:compare", "evals:evaluate"}),
            ),
            WorkflowNodeSpec(
                node_id="eval_candidate",
                kind="gepa.evaluate_arm",
                output_type=ArtifactType.TRIAL_BATCH,
                required_grants=frozenset({"gepa-ai:compare", "evals:evaluate"}),
            ),
            WorkflowNodeSpec(
                node_id="matched_compare",
                kind="evals.matched_evaluator",
                output_type=ArtifactType.EVALUATION_RESULT,
                depends_on=("eval_baseline", "eval_candidate"),
                input_types={
                    "eval_baseline": ArtifactType.TRIAL_BATCH,
                    "eval_candidate": ArtifactType.TRIAL_BATCH,
                },
                required_grants=frozenset({"evals:evaluate"}),
            ),
            WorkflowNodeSpec(
                node_id="publish_evidence",
                kind="glyph.publish_view",
                output_type=ArtifactType.VIEW_UPDATE,
                depends_on=("matched_compare",),
                input_types={"matched_compare": ArtifactType.EVALUATION_RESULT},
                required_grants=frozenset({"glyph:render"}),
            ),
        ),
        limits=WorkflowResourceLimits(max_cost_usd_micros=0, node_cost_cap_usd_micros=0),
    )


def build_craftax_trial_workflow(workflow_id: str = "craftax.matched_trial") -> WorkflowGraph:
    """Build the typed DAG for matched Craftax survival & achievements replay/evaluation."""
    return WorkflowGraph(
        workflow_id=workflow_id,
        nodes=(
            WorkflowNodeSpec(
                node_id="load_baseline",
                kind="craftax.load_arm",
                output_type=ArtifactType.TRIAL_BATCH,
                required_grants=frozenset({"craftax:replay", "jobs:status"}),
            ),
            WorkflowNodeSpec(
                node_id="load_candidate",
                kind="craftax.load_arm",
                output_type=ArtifactType.TRIAL_BATCH,
                required_grants=frozenset({"craftax:replay", "jobs:status"}),
            ),
            WorkflowNodeSpec(
                node_id="evaluate_pairs",
                kind="evals.matched_evaluator",
                output_type=ArtifactType.EVALUATION_RESULT,
                depends_on=("load_baseline", "load_candidate"),
                input_types={
                    "load_baseline": ArtifactType.TRIAL_BATCH,
                    "load_candidate": ArtifactType.TRIAL_BATCH,
                },
                required_grants=frozenset({"evals:evaluate"}),
            ),
            WorkflowNodeSpec(
                node_id="publish_views",
                kind="glyph.publish_view",
                output_type=ArtifactType.VIEW_UPDATE,
                depends_on=("evaluate_pairs",),
                input_types={"evaluate_pairs": ArtifactType.EVALUATION_RESULT},
                required_grants=frozenset({"glyph:render"}),
            ),
        ),
        limits=WorkflowResourceLimits(max_cost_usd_micros=0, node_cost_cap_usd_micros=0),
    )


@dataclass(frozen=True, slots=True)
class MigratedIntegrationSpec:
    """Complete typed contract registration for one migrated bundled integration."""

    integration_id: str
    service_spec: ServicePluginSpec
    source_ids: tuple[str, ...]
    default_actions: tuple[str, ...]
    default_tools: tuple[str, ...]
    workflow_ids: tuple[str, ...] = ()


MIGRATED_ADAPTER_SPECS: Final[dict[str, MigratedIntegrationSpec]] = {
    "jobs": MigratedIntegrationSpec(
        integration_id="jobs",
        service_spec=ServicePluginSpec(
            plugin_id="jobs",
            revision="1.1.0",
            provides=(ServiceProvision.create("jobs.scheduler", "1.1.0", ServiceScope.PROJECT),),
        ),
        source_ids=("jobs.stream",),
        default_actions=("status", "launch", "stop"),
        default_tools=("jobs_manage",),
    ),
    "glyph": MigratedIntegrationSpec(
        integration_id="glyph",
        service_spec=ServicePluginSpec(
            plugin_id="glyph",
            revision="1.0.0",
            provides=(ServiceProvision.create("glyph.evidence_renderer", "1.0.0", ServiceScope.PROJECT),),
        ),
        source_ids=("glyph.stream",),
        default_actions=("render", "status"),
        default_tools=("glyph_manage",),
    ),
    "evals": MigratedIntegrationSpec(
        integration_id="evals",
        service_spec=ServicePluginSpec(
            plugin_id="evals",
            revision="1.0.0",
            provides=(ServiceProvision.create("evals.matched_evaluator", "1.0.0", ServiceScope.PROJECT),),
        ),
        source_ids=("evals.stream",),
        default_actions=("evaluate",),
        default_tools=("evals_compare",),
    ),
    "harbor": MigratedIntegrationSpec(
        integration_id="harbor",
        service_spec=ServicePluginSpec(
            plugin_id="harbor",
            revision="1.0.0",
            provides=(ServiceProvision.create("harbor.runner", "1.0.0", ServiceScope.PROJECT),),
            requires=(ServiceRequirement.create("jobs.scheduler", "^1.0.0", ServiceScope.PROJECT),),
        ),
        source_ids=("harbor.stream",),
        default_actions=("status", "launch", "cancel"),
        default_tools=("harbor_manage",),
    ),
    "hillclimb": MigratedIntegrationSpec(
        integration_id="hillclimb",
        service_spec=ServicePluginSpec(
            plugin_id="hillclimb",
            revision="1.1.0",
            provides=(
                ServiceProvision.create("hillclimb.optimizer", "1.1.0", ServiceScope.PROJECT),
                ServiceProvision.create("hillclimb.ledger_reader", "1.1.0", ServiceScope.PROJECT),
            ),
            requires=(
                ServiceRequirement.create("jobs.scheduler", "^1.0.0", ServiceScope.PROJECT),
                ServiceRequirement.create("glyph.evidence_renderer", "^1.0.0", ServiceScope.PROJECT),
                ServiceRequirement.create(
                    "evals.matched_evaluator", "^1.0.0", ServiceScope.PROJECT, required=False
                ),
            ),
        ),
        source_ids=("hillclimb.stream",),
        default_actions=("status", "results"),
        default_tools=("hillclimb_manage",),
    ),
    "gepa-ai": MigratedIntegrationSpec(
        integration_id="gepa-ai",
        service_spec=ServicePluginSpec(
            plugin_id="gepa-ai",
            revision="0.1.0",
            provides=(ServiceProvision.create("gepa.optimizer", "0.1.0", ServiceScope.PROJECT),),
            requires=(
                ServiceRequirement.create("glyph.evidence_renderer", "^1.0.0", ServiceScope.PROJECT),
                ServiceRequirement.create("evals.matched_evaluator", "^1.0.0", ServiceScope.PROJECT),
            ),
        ),
        source_ids=("gepa-ai.eval.stream",),
        default_actions=("compare", "status"),
        default_tools=("gepa_ai_manage",),
        workflow_ids=("gepa.local_comparison",),
    ),
    "craftax": MigratedIntegrationSpec(
        integration_id="craftax",
        service_spec=ServicePluginSpec(
            plugin_id="craftax",
            revision="1.0.0",
            provides=(ServiceProvision.create("craftax.workflow", "1.0.0", ServiceScope.PROJECT),),
            requires=(
                ServiceRequirement.create("jobs.scheduler", "^1.0.0", ServiceScope.PROJECT),
                ServiceRequirement.create("glyph.evidence_renderer", "^1.0.0", ServiceScope.PROJECT),
                ServiceRequirement.create("evals.matched_evaluator", "^1.0.0", ServiceScope.PROJECT),
            ),
        ),
        source_ids=("craftax.eval.stream",),
        default_actions=("replay", "evaluate"),
        default_tools=("craftax_replay",),
        workflow_ids=("craftax.matched_trial",),
    ),
}
