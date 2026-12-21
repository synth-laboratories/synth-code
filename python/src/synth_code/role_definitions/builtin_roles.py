"""Built-in role definitions (Core, Manager, Advisor, Visualizer) and Statistician template."""

from __future__ import annotations

from collections.abc import Mapping

from .schema import (
    DEFAULT_HARNESS,
    DEFAULT_SERVICE_TIER,
    DelegationLimits,
    DrawerGroup,
    LifecycleKind,
    RoleDefinition,
    RoleLifecyclePolicy,
    RoleModelSettings,
    RoleOrigin,
    WakeCondition,
    WakeKind,
)

__all__ = (
    "ADVISOR_ROLE",
    "BUILTIN_ROLES",
    "CORE_ROLE",
    "MANAGER_ROLE",
    "STATISTICIAN_ROLE_TEMPLATE",
    "VISUALIZER_ROLE",
    "builtin_role_definitions",
    "make_subagent_role_template",
    "statistician_role_template",
)

CORE_ROLE = RoleDefinition(
    role_id="core",
    display_name="Core",
    drawer_group=DrawerGroup.PRIMARY,
    purpose=(
        "Primary owner-facing engineering and research agent that executes workspace edits, "
        "runs bounded evaluations, coordinates delegated subagents, and resolves side-agent handoffs."
    ),
    context_sources=(
        "owner_requests",
        "workspace_files",
        "journal_digest",
        "subagent_results",
        "side_handoffs",
    ),
    context_budget_tokens=128_000,
    skills=("workspace-engineering",),
    wake_conditions=(
        WakeCondition(kind=WakeKind.DIRECT_INPUT, trigger="input.received"),
    ),
    allowed_tools=(
        "read_file",
        "search_workspace",
        "replace_file",
        "write_file",
        "run_command",
        "workspace_evaluate",
        "job_submit",
        "delegate_subagent",
        "message_role",
    ),
    denied_tools=(),
    message_targets=("owner", "manager", "advisor", "visualizer", "statistician"),
    model_settings=RoleModelSettings(
        effort="medium",
        service_tier=DEFAULT_SERVICE_TIER,
        harness=DEFAULT_HARNESS,
        allow_model_override=True,
    ),
    delegation_limits=DelegationLimits(
        can_delegate=True,
        max_children=8,
        max_depth=2,
        max_concurrent_children=4,
    ),
    lifecycle=RoleLifecyclePolicy(
        kind=LifecycleKind.SESSION_BOUND,
        auto_start=True,
        workspace_write=True,
        allow_compute_submit=True,
        allow_policy_edit=True,
        reattach_on_reconnect=True,
    ),
    allow_direct_message=True,
    allow_cancel=True,
    allow_resume=True,
    origin=RoleOrigin.BUILTIN,
)

MANAGER_ROLE = RoleDefinition(
    role_id="manager",
    display_name="Manager",
    drawer_group=DrawerGroup.SIDE_AGENT,
    purpose=(
        "Monitor run progress, unreported failures, task dependencies, active grants, and spend "
        "without mutating workspace files or launching compute jobs."
    ),
    context_sources=(
        "goal",
        "journal_digest_since_last_review",
        "previous_review_notes",
        "active_jobs",
        "active_grants",
    ),
    context_budget_tokens=16_384,
    skills=("run-oversight",),
    wake_conditions=(
        WakeCondition(
            kind=WakeKind.CADENCE,
            trigger="cadence",
            cadence_seconds=300,
            skip_when_unchanged=True,
        ),
        WakeCondition(kind=WakeKind.SIGNAL, trigger="signal:job.failed"),
        WakeCondition(kind=WakeKind.SIGNAL, trigger="signal:approval.pending>10min"),
        WakeCondition(kind=WakeKind.SIGNAL, trigger="signal:turn.settled:core"),
        WakeCondition(kind=WakeKind.DIRECT_INPUT, trigger="signal:user.asked:manager"),
    ),
    allowed_tools=(
        "read_file",
        "read_journal",
        "inspect_jobs",
        "inspect_grants",
        "message_role",
    ),
    denied_tools=("replace_file", "write_file", "workspace_evaluate", "job_submit"),
    message_targets=("owner", "core", "advisor", "visualizer"),
    model_settings=RoleModelSettings(
        effort="low",
        service_tier=DEFAULT_SERVICE_TIER,
        harness=DEFAULT_HARNESS,
        allow_model_override=True,
    ),
    delegation_limits=DelegationLimits(can_delegate=False),
    lifecycle=RoleLifecyclePolicy(
        kind=LifecycleKind.PERSISTENT_SIDE,
        auto_start=True,
        workspace_write=False,
        allow_compute_submit=False,
        allow_policy_edit=False,
        reattach_on_reconnect=True,
    ),
    allow_direct_message=True,
    allow_cancel=True,
    allow_resume=True,
    origin=RoleOrigin.BUILTIN,
)

ADVISOR_ROLE = RoleDefinition(
    role_id="advisor",
    display_name="Advisor",
    drawer_group=DrawerGroup.SIDE_AGENT,
    purpose=(
        "Review matched evidence cohorts and hypotheses, issuing bounded keep/reject "
        "recommendations to Core when improvements are statistically credible."
    ),
    context_sources=(
        "evidence_cohort",
        "hypothesis",
        "prior_recommendations",
        "matched_results",
        "baselines",
    ),
    context_budget_tokens=16_384,
    skills=("evidence-review",),
    wake_conditions=(
        WakeCondition(
            kind=WakeKind.EVENT,
            trigger="experiment.paired_grade",
            filter_fields=("trial_id",),
            cooldown_seconds=60,
        ),
        WakeCondition(
            kind=WakeKind.EVENT,
            trigger="evaluation.completed",
            filter_fields=("trial_id", "candidate_revision"),
            cooldown_seconds=60,
        ),
        WakeCondition(kind=WakeKind.DIRECT_INPUT, trigger="signal:user.asked:advisor"),
    ),
    allowed_tools=(
        "read_evidence",
        "compare_results",
        "read_journal",
        "message_role",
    ),
    denied_tools=("replace_file", "write_file", "workspace_evaluate", "job_submit"),
    message_targets=("core", "manager", "owner"),
    model_settings=RoleModelSettings(
        effort="medium",
        service_tier=DEFAULT_SERVICE_TIER,
        harness=DEFAULT_HARNESS,
        allow_model_override=True,
    ),
    delegation_limits=DelegationLimits(can_delegate=False),
    lifecycle=RoleLifecyclePolicy(
        kind=LifecycleKind.PERSISTENT_SIDE,
        auto_start=True,
        workspace_write=False,
        allow_compute_submit=False,
        allow_policy_edit=False,
        reattach_on_reconnect=True,
    ),
    allow_direct_message=True,
    allow_cancel=True,
    allow_resume=True,
    origin=RoleOrigin.BUILTIN,
)

VISUALIZER_ROLE = RoleDefinition(
    role_id="visualizer",
    display_name="Visualizer",
    drawer_group=DrawerGroup.SIDE_AGENT,
    purpose=(
        "Maintain honest, source-bound evidence views and panels across desktop, TUI, Rex, "
        "Glyph, and pill without labeling stale data as current."
    ),
    context_sources=("active_sources", "panel_specs", "width_tiers", "glyph_skills"),
    context_budget_tokens=12_288,
    skills=("glyph-views",),
    wake_conditions=(
        WakeCondition(kind=WakeKind.SIGNAL, trigger="signal:source.monitorable"),
        WakeCondition(kind=WakeKind.SIGNAL, trigger="signal:glyph.source.registered"),
        WakeCondition(kind=WakeKind.SIGNAL, trigger="signal:panel.stale"),
        WakeCondition(kind=WakeKind.DIRECT_INPUT, trigger="signal:user.asked:visualizer"),
    ),
    allowed_tools=(
        "read_source",
        "mount_panel",
        "update_panel",
        "retire_panel",
        "message_role",
    ),
    denied_tools=("replace_file", "write_file", "workspace_evaluate", "job_submit"),
    message_targets=("core", "manager", "owner"),
    model_settings=RoleModelSettings(
        effort="low",
        service_tier=DEFAULT_SERVICE_TIER,
        harness=DEFAULT_HARNESS,
        allow_model_override=True,
    ),
    delegation_limits=DelegationLimits(can_delegate=False),
    lifecycle=RoleLifecyclePolicy(
        kind=LifecycleKind.PERSISTENT_SIDE,
        auto_start=True,
        workspace_write=False,
        allow_compute_submit=False,
        allow_policy_edit=False,
        reattach_on_reconnect=True,
    ),
    allow_direct_message=True,
    allow_cancel=True,
    allow_resume=True,
    origin=RoleOrigin.BUILTIN,
)

STATISTICIAN_ROLE_TEMPLATE = RoleDefinition(
    role_id="statistician",
    display_name="Statistician",
    drawer_group=DrawerGroup.SIDE_AGENT,
    purpose=(
        "Compare matched Craftax evaluation results against baselines and evaluation history "
        "using paired confidence intervals, messaging Core and Manager without editing policy "
        "or starting compute."
    ),
    context_sources=("matched_results", "baselines", "evaluation_history"),
    context_budget_tokens=8_192,
    skills=("paired-comparison",),
    wake_conditions=(
        WakeCondition(
            kind=WakeKind.EVENT,
            trigger="evaluation.completed",
            filter_fields=("trial_id",),
            cooldown_seconds=60,
        ),
        WakeCondition(kind=WakeKind.DIRECT_INPUT, trigger="signal:user.asked:statistician"),
    ),
    allowed_tools=(
        "read_results",
        "compare_results",
        "read_baselines",
        "read_evaluation_history",
        "message_role",
    ),
    denied_tools=("replace_file", "write_file", "workspace_evaluate", "job_submit"),
    message_targets=("core", "manager"),
    model_settings=RoleModelSettings(
        effort="medium",
        service_tier=DEFAULT_SERVICE_TIER,
        harness=DEFAULT_HARNESS,
        allow_model_override=True,
    ),
    delegation_limits=DelegationLimits(can_delegate=False),
    lifecycle=RoleLifecyclePolicy(
        kind=LifecycleKind.PERSISTENT_SIDE,
        auto_start=False,
        workspace_write=False,
        allow_compute_submit=False,
        allow_policy_edit=False,
        reattach_on_reconnect=True,
    ),
    allow_direct_message=True,
    allow_cancel=True,
    allow_resume=True,
    origin=RoleOrigin.USER_TEMPLATE,
)

BUILTIN_ROLES: Mapping[str, RoleDefinition] = {
    CORE_ROLE.role_id: CORE_ROLE,
    MANAGER_ROLE.role_id: MANAGER_ROLE,
    ADVISOR_ROLE.role_id: ADVISOR_ROLE,
    VISUALIZER_ROLE.role_id: VISUALIZER_ROLE,
}


def builtin_role_definitions() -> tuple[RoleDefinition, ...]:
    """Return the built-in Core, Manager, Advisor, and Visualizer role definitions."""
    return (CORE_ROLE, MANAGER_ROLE, ADVISOR_ROLE, VISUALIZER_ROLE)


def statistician_role_template() -> RoleDefinition:
    """Return the ready-to-install Craftax Statistician role definition template."""
    return STATISTICIAN_ROLE_TEMPLATE


def make_subagent_role_template(
    role_id: str,
    display_name: str,
    *,
    purpose: str,
    context_sources: tuple[str, ...] = ("assignment", "workspace_files"),
    context_budget_tokens: int = 32_768,
    skills: tuple[str, ...] = (),
    allowed_tools: tuple[str, ...] = ("read_file", "search_workspace", "message_role"),
    denied_tools: tuple[str, ...] = ("replace_file", "write_file", "workspace_evaluate", "job_submit"),
    message_targets: tuple[str, ...] = ("core",),
    allow_direct_message: bool = False,
    allow_cancel: bool = True,
    allow_resume: bool = False,
    origin: RoleOrigin = RoleOrigin.USER,
) -> RoleDefinition:
    """Build a bounded delegated subagent role definition placed strictly in the F3 drawer."""
    return RoleDefinition(
        role_id=role_id,
        display_name=display_name,
        drawer_group=DrawerGroup.SUBAGENT,
        purpose=purpose,
        context_sources=context_sources,
        context_budget_tokens=context_budget_tokens,
        skills=skills,
        wake_conditions=(
            WakeCondition(kind=WakeKind.DELEGATION, trigger="delegation.assigned"),
        ),
        allowed_tools=allowed_tools,
        denied_tools=denied_tools,
        message_targets=message_targets,
        model_settings=RoleModelSettings(
            effort="medium",
            service_tier=DEFAULT_SERVICE_TIER,
            harness=DEFAULT_HARNESS,
            allow_model_override=True,
        ),
        delegation_limits=DelegationLimits(can_delegate=False),
        lifecycle=RoleLifecyclePolicy(
            kind=LifecycleKind.EPHEMERAL_TASK,
            auto_start=False,
            workspace_write=False,
            allow_compute_submit=False,
            allow_policy_edit=False,
            reattach_on_reconnect=True,
        ),
        allow_direct_message=allow_direct_message,
        allow_cancel=allow_cancel,
        allow_resume=allow_resume,
        origin=origin,
    )
