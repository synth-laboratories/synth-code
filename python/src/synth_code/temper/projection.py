"""Shared Temper automation projection builders and control gating (SUB-641)."""

from __future__ import annotations

from collections.abc import Sequence

from .dag import DagRunner, DagRunStatus, NodeStatus
from .errors import (
    TemperControlRefusalError,
    TemperValidationError,
    sha256_digest,
    validate_timestamp_ms,
)
from .machine import AutomationKind, MachineLifecycle, StateMachineRuntime
from .projection_models import (
    TEMPER_PROJECTION_SCHEMA,
    AutomationDetailView,
    AutomationDrawerProjection,
    AutomationDrawerRow,
    ControlAction,
    ControlAvailability,
    HistoryEntryView,
    OutputRefView,
    StateMachineView,
    StatusBadgeKind,
    TriggerView,
)
from .scheduler import CronScheduler, CronWakeSpec, EventTriggerRouter, format_due_badge
from .streams import StreamHealth, StreamSubscription, SubscriptionLifecycle

__all__ = [
    "TEMPER_PROJECTION_SCHEMA",
    "AutomationDetailView",
    "AutomationDrawerProjection",
    "AutomationDrawerRow",
    "ControlAction",
    "ControlAvailability",
    "HistoryEntryView",
    "OutputRefView",
    "StateMachineView",
    "StatusBadgeKind",
    "TriggerView",
    "assert_control_allowed",
    "compute_controls",
    "project_automation_drawer",
    "project_cron_detail",
    "project_dag_detail",
    "project_machine_detail",
    "project_stream_detail",
]


def compute_controls(
    *,
    kind: AutomationKind,
    status_kind: StatusBadgeKind,
    is_terminal: bool = False,
    has_in_flight_work: bool = False,
    editable: bool = True,
    removable: bool = True,
) -> tuple[ControlAvailability, ...]:
    """Compute canonical control availability and refusal reasons for any automation state."""
    if status_kind is StatusBadgeKind.PAUSED:
        pause = ControlAvailability(
            ControlAction.PAUSE, False, "already_paused", "Automation is already paused."
        )
    elif status_kind is StatusBadgeKind.LIMIT_REACHED:
        pause = ControlAvailability(
            ControlAction.PAUSE, False, "limit_reached", "Transition limit already reached."
        )
    elif is_terminal:
        pause = ControlAvailability(
            ControlAction.PAUSE,
            False,
            "already_terminal",
            "Completed or cancelled automation cannot be paused.",
        )
    elif status_kind is StatusBadgeKind.FAILED:
        pause = ControlAvailability(
            ControlAction.PAUSE,
            False,
            "automation_failed",
            "Failed automation is not actively running.",
        )
    else:
        pause = ControlAvailability(ControlAction.PAUSE, True)

    if status_kind is StatusBadgeKind.PAUSED:
        resume = ControlAvailability(ControlAction.RESUME, True)
    elif status_kind is StatusBadgeKind.LIMIT_REACHED:
        resume = ControlAvailability(
            ControlAction.RESUME,
            False,
            "limit_reached",
            "Edit the transition limit or start a new revision to resume.",
        )
    elif is_terminal:
        resume = ControlAvailability(
            ControlAction.RESUME, False, "already_terminal", "Terminal automation cannot be resumed."
        )
    elif status_kind is StatusBadgeKind.FAILED:
        resume = ControlAvailability(
            ControlAction.RESUME,
            False,
            "failed_requires_retry",
            "Retry failed work or edit the automation before resuming.",
        )
    else:
        resume = ControlAvailability(
            ControlAction.RESUME, False, "already_active", "Automation is already active."
        )

    if kind is AutomationKind.STREAM:
        run_now = ControlAvailability(
            ControlAction.RUN_NOW,
            False,
            "stream_passive_subscription",
            "Live stream subscriptions consume source events continuously rather than manual runs.",
        )
    elif status_kind is StatusBadgeKind.PAUSED:
        run_now = ControlAvailability(
            ControlAction.RUN_NOW,
            False,
            "paused_resume_first",
            "Resume the automation before running now.",
        )
    elif status_kind is StatusBadgeKind.LIMIT_REACHED:
        run_now = ControlAvailability(
            ControlAction.RUN_NOW,
            False,
            "limit_reached",
            "Transition limit reached; edit limit to run again.",
        )
    elif is_terminal:
        run_now = ControlAvailability(
            ControlAction.RUN_NOW,
            False,
            "already_terminal",
            "Terminal automation cannot be triggered.",
        )
    elif has_in_flight_work:
        run_now = ControlAvailability(
            ControlAction.RUN_NOW, False, "already_running", "Execution is already in progress."
        )
    else:
        run_now = ControlAvailability(ControlAction.RUN_NOW, True)

    if is_terminal:
        cancel = ControlAvailability(
            ControlAction.CANCEL, False, "already_terminal", "Automation is already terminal."
        )
    elif has_in_flight_work or status_kind in {StatusBadgeKind.LIVE, StatusBadgeKind.PAUSED}:
        cancel = ControlAvailability(ControlAction.CANCEL, True)
    else:
        cancel = ControlAvailability(
            ControlAction.CANCEL,
            False,
            "no_active_execution",
            "No active or paused execution to cancel.",
        )

    inspect = ControlAvailability(ControlAction.INSPECT, True)
    edit = (
        ControlAvailability(ControlAction.EDIT, True)
        if editable
        else ControlAvailability(
            ControlAction.EDIT, False, "edit_locked", "Automation definition is locked."
        )
    )
    remove = (
        ControlAvailability(ControlAction.REMOVE, True)
        if removable
        else ControlAvailability(
            ControlAction.REMOVE,
            False,
            "remove_protected",
            "Protected automation cannot be removed.",
        )
    )

    return (pause, resume, run_now, cancel, inspect, edit, remove)


def assert_control_allowed(detail: AutomationDetailView, action: ControlAction) -> None:
    """Enforce single-source control gating, raising TemperControlRefusalError when refused."""
    availability = detail.control_for(action)
    if not availability.allowed:
        raise TemperControlRefusalError(
            automation_id=detail.row.id,
            action=action.value,
            refusal_code=availability.refusal_code or "control_refused",
            reason=availability.refusal_reason or "Control refused.",
        )


def project_machine_detail(
    runtime: StateMachineRuntime,
    *,
    event_router: EventTriggerRouter | None = None,
    next_wake_ms: int | None = None,
    timezone_name: str = "UTC",
    recent_outputs: Sequence[OutputRefView] = (),
) -> AutomationDetailView:
    """Project one Temper state machine into the canonical drawer row + detail view."""
    spec = runtime.spec
    lifecycle = runtime.lifecycle
    is_terminal = lifecycle in {
        MachineLifecycle.COMPLETED,
        MachineLifecycle.CANCELLED,
        MachineLifecycle.LIMIT_REACHED,
    }
    due_label = (
        format_due_badge(next_wake_ms, timezone_name=timezone_name)
        if next_wake_ms is not None
        else None
    )

    if lifecycle is MachineLifecycle.LIMIT_REACHED:
        status_kind, badge = StatusBadgeKind.LIMIT_REACHED, "Limit reached"
    elif lifecycle is MachineLifecycle.FAILED:
        status_kind, badge = StatusBadgeKind.FAILED, "Failed"
    elif lifecycle is MachineLifecycle.PAUSED:
        status_kind, badge = StatusBadgeKind.PAUSED, "Paused"
    elif lifecycle is MachineLifecycle.CANCELLED:
        status_kind, badge = StatusBadgeKind.PAUSED, "Paused"
    elif lifecycle is MachineLifecycle.COMPLETED:
        status_kind, badge = StatusBadgeKind.WATCHING, "Watching"
    elif due_label is not None:
        status_kind, badge = StatusBadgeKind.DUE, due_label
    else:
        status_kind, badge = StatusBadgeKind.WATCHING, "Watching"

    target_summary = spec.target_summary or f"{spec.label} → {spec.owner_role}"
    row = AutomationDrawerRow(
        id=spec.automation_id,
        label=spec.label,
        kind=spec.kind,
        target_summary=target_summary,
        status_kind=status_kind,
        status_badge=badge,
        next_wake_ms=next_wake_ms if lifecycle is MachineLifecycle.ACTIVE else None,
        active_alert=status_kind in {StatusBadgeKind.FAILED, StatusBadgeKind.LIMIT_REACHED},
    )

    triggers: list[TriggerView] = []
    if event_router is not None:
        for trig in event_router.triggers_for_automation(spec.automation_id):
            triggers.append(
                TriggerView(
                    trigger_id=trig.trigger_id,
                    kind="event",
                    summary=f"on {trig.event_kind} → {trig.action.kind.value}:{trig.action.target}",
                    cooldown_ms=trig.cooldown_ms,
                    enabled=trig.enabled,
                )
            )
    if not triggers:
        for idx, summary in enumerate(spec.trigger_summaries, start=1):
            triggers.append(
                TriggerView(
                    trigger_id=f"{spec.automation_id}:trigger-{idx}",
                    kind="event",
                    summary=summary,
                    next_wake_ms=next_wake_ms if idx == 1 else None,
                    next_wake_label=due_label if idx == 1 else None,
                )
            )

    history = tuple(
        HistoryEntryView(
            seq=rec.seq,
            timestamp_ms=rec.timestamp_ms,
            kind="transition",
            summary=f"{rec.from_state} → {rec.to_state} ({rec.event_kind})",
            disposition=rec.disposition.value,
            from_state=rec.from_state,
            to_state=rec.to_state,
            reason=rec.reason,
        )
        for rec in reversed(runtime.history)
    )

    sm_view = StateMachineView(
        states=spec.states,
        current_state=runtime.current_state,
        lifecycle=lifecycle,
        transitions=spec.transitions,
        transition_count=runtime.transition_count,
        transition_limit=runtime.transition_limit,
        limit_reached=lifecycle is MachineLifecycle.LIMIT_REACHED,
    )

    controls = compute_controls(
        kind=spec.kind,
        status_kind=status_kind,
        is_terminal=is_terminal,
        has_in_flight_work=False,
    )
    return AutomationDetailView(
        row=row,
        revision=spec.revision,
        spec_digest=runtime.spec_digest,
        owner_role=spec.owner_role,
        grants=tuple(sorted(spec.grants, key=lambda g: g.value)),
        state_machine=sm_view,
        triggers=tuple(triggers),
        next_wake_ms=row.next_wake_ms,
        next_wake_label=due_label if row.next_wake_ms is not None else None,
        history=history,
        recent_outputs=tuple(recent_outputs),
        linked_panels=spec.linked_panels,
        controls=controls,
    )


def project_stream_detail(
    subscription: StreamSubscription,
    *,
    now_ms: int,
    recent_outputs: Sequence[OutputRefView] = (),
) -> AutomationDetailView:
    """Project one live stream subscription into the canonical drawer row + detail view."""
    spec = subscription.spec
    health = subscription.evaluate_health(now_ms=now_ms)
    lifecycle = subscription.lifecycle
    is_terminal = lifecycle is SubscriptionLifecycle.REMOVED

    if health is StreamHealth.FAILED:
        status_kind, badge = StatusBadgeKind.FAILED, "Failed"
    elif lifecycle in {
        SubscriptionLifecycle.PAUSED,
        SubscriptionLifecycle.DISABLED,
        SubscriptionLifecycle.REMOVED,
    }:
        status_kind, badge = StatusBadgeKind.PAUSED, "Paused"
    elif health is StreamHealth.LIVE:
        status_kind, badge = StatusBadgeKind.LIVE, "Live"
    else:
        status_kind, badge = StatusBadgeKind.WATCHING, "Watching"

    row = AutomationDrawerRow(
        id=spec.subscription_id,
        label=spec.label,
        kind=AutomationKind.STREAM,
        target_summary=spec.target_summary,
        status_kind=status_kind,
        status_badge=badge,
        active_alert=health in {StreamHealth.STALE, StreamHealth.OFFLINE, StreamHealth.FAILED},
    )

    history = tuple(
        HistoryEntryView(
            seq=idx,
            timestamp_ms=rec.timestamp_ms,
            kind="stream_cleanup",
            summary=f"{rec.prior_lifecycle.value} → {rec.new_lifecycle.value} (cursor {rec.retained_cursor})",
            disposition="cleaned_up",
            reason=rec.reason,
        )
        for idx, rec in enumerate(reversed(subscription.cleanup_history), start=1)
    )

    controls = compute_controls(
        kind=AutomationKind.STREAM,
        status_kind=status_kind,
        is_terminal=is_terminal,
        has_in_flight_work=lifecycle is SubscriptionLifecycle.ACTIVE,
    )
    return AutomationDetailView(
        row=row,
        revision=1,
        spec_digest=sha256_digest(spec.to_dict()),
        owner_role=spec.owner_role,
        stream_health=health,
        stream_cursor=subscription.last_committed_cursor,
        triggers=(
            TriggerView(
                trigger_id=f"stream:{spec.subscription_id}",
                kind="stream",
                summary=f"{spec.source_kind.value}:{spec.source_id} → {spec.sink_target}",
                enabled=lifecycle is SubscriptionLifecycle.ACTIVE,
            ),
        ),
        history=history,
        recent_outputs=tuple(recent_outputs),
        linked_panels=spec.linked_panels,
        controls=controls,
    )


def project_cron_detail(
    spec: CronWakeSpec,
    scheduler: CronScheduler,
    *,
    recent_outputs: Sequence[OutputRefView] = (),
) -> AutomationDetailView:
    """Project one cron wake schedule into the canonical drawer row + detail view."""
    paused = scheduler.is_paused(spec.automation_id)
    next_wake_ms = scheduler.next_wake_ms(spec.automation_id)
    due_label = spec.schedule.format_due(next_wake_ms) if next_wake_ms is not None else None

    if paused:
        status_kind, badge = StatusBadgeKind.PAUSED, "Paused"
    elif due_label is not None:
        status_kind, badge = StatusBadgeKind.DUE, due_label
    else:
        status_kind, badge = StatusBadgeKind.WATCHING, "Watching"

    target_summary = spec.target_summary or f"{spec.label} → {spec.action.target}"
    row = AutomationDrawerRow(
        id=spec.automation_id,
        label=spec.label,
        kind=AutomationKind.CRON,
        target_summary=target_summary,
        status_kind=status_kind,
        status_badge=badge,
        next_wake_ms=next_wake_ms,
    )
    history = tuple(
        HistoryEntryView(
            seq=idx,
            timestamp_ms=rec.observed_at_ms,
            kind="cron_wake",
            summary=f"Fired ({rec.coalesced_missed_count} coalesced)",
            disposition="fired",
            reason=rec.dedupe_key,
        )
        for idx, rec in enumerate(reversed(scheduler.history(spec.automation_id)), start=1)
    )
    controls = compute_controls(
        kind=AutomationKind.CRON,
        status_kind=status_kind,
        is_terminal=False,
        has_in_flight_work=False,
    )
    return AutomationDetailView(
        row=row,
        revision=1,
        spec_digest=sha256_digest(
            {
                "automation_id": spec.automation_id,
                "expression": spec.schedule.expression,
                "timezone": spec.schedule.timezone_name,
                "action": spec.action.to_dict(),
            }
        ),
        owner_role=spec.owner_role,
        triggers=(
            TriggerView(
                trigger_id=f"cron:{spec.automation_id}",
                kind="cron",
                summary=f"{spec.schedule.expression} ({spec.schedule.timezone_name})",
                next_wake_ms=next_wake_ms,
                next_wake_label=due_label,
                enabled=not paused,
            ),
        ),
        next_wake_ms=next_wake_ms,
        next_wake_label=due_label,
        history=history,
        recent_outputs=tuple(recent_outputs),
        linked_panels=spec.linked_panels,
        controls=controls,
    )


def project_dag_detail(
    runner: DagRunner,
    *,
    recent_outputs: Sequence[OutputRefView] = (),
) -> AutomationDetailView:
    """Project one DAG run into the canonical drawer row + detail view."""
    spec = runner.spec
    run_status = runner.status
    is_terminal = run_status in {DagRunStatus.SUCCEEDED, DagRunStatus.CANCELLED}
    has_in_flight = run_status is DagRunStatus.RUNNING

    if run_status in {DagRunStatus.FAILED, DagRunStatus.PARTIALLY_FAILED}:
        status_kind, badge = StatusBadgeKind.FAILED, "Failed"
    elif run_status in {DagRunStatus.PAUSED, DagRunStatus.CANCELLED}:
        status_kind, badge = StatusBadgeKind.PAUSED, "Paused"
    elif run_status is DagRunStatus.RUNNING:
        status_kind, badge = StatusBadgeKind.LIVE, "Live"
    else:
        status_kind, badge = StatusBadgeKind.WATCHING, "Watching"

    target_summary = spec.target_summary or f"{spec.label} ({len(spec.nodes)} nodes)"
    row = AutomationDrawerRow(
        id=spec.dag_id,
        label=spec.label,
        kind=AutomationKind.DAG,
        target_summary=target_summary,
        status_kind=status_kind,
        status_badge=badge,
        active_alert=status_kind is StatusBadgeKind.FAILED,
    )

    receipts = runner.all_receipts()
    history = tuple(
        HistoryEntryView(
            seq=idx,
            timestamp_ms=rec.finished_at_ms,
            kind="dag_node",
            summary=f"{rec.node_id} (attempt {rec.attempt})",
            disposition=rec.status.value,
            reason=rec.error_detail or rec.receipt_id,
        )
        for idx, rec in enumerate(reversed(receipts), start=1)
    )

    derived_outputs = list(recent_outputs)
    for rec in reversed(receipts):
        if rec.status is NodeStatus.SUCCEEDED and rec.outputs:
            derived_outputs.append(
                OutputRefView(
                    ref_id=rec.receipt_id,
                    kind="node_output",
                    label=rec.node_id,
                    summary=f"outputs={sorted(rec.outputs.keys())} sha256={rec.output_digest[:12]}",
                    timestamp_ms=rec.finished_at_ms,
                )
            )

    controls = compute_controls(
        kind=AutomationKind.DAG,
        status_kind=status_kind,
        is_terminal=is_terminal,
        has_in_flight_work=has_in_flight,
    )
    return AutomationDetailView(
        row=row,
        revision=1,
        spec_digest=sha256_digest(
            {
                "dag_id": spec.dag_id,
                "nodes": [n.node_id for n in spec.nodes],
                "edges": [(e.from_node, e.from_output, e.to_node, e.to_input) for e in spec.edges],
            }
        ),
        owner_role=spec.owner_role,
        dag_status=run_status,
        dag_node_statuses=runner.node_statuses,
        history=history,
        recent_outputs=tuple(derived_outputs),
        linked_panels=spec.linked_panels,
        controls=controls,
    )


def project_automation_drawer(
    details: Sequence[AutomationDetailView],
    *,
    observed_at_ms: int,
) -> AutomationDrawerProjection:
    """Assemble the single ordered drawer + detail projection shared by Desktop and TUI."""
    clean_ts = validate_timestamp_ms(observed_at_ms, "observed_at_ms")
    ordered = tuple(sorted(details, key=lambda d: (d.row.label.lower(), d.row.id)))
    rows = tuple(item.row for item in ordered)
    by_id: dict[str, AutomationDetailView] = {}
    for item in ordered:
        if item.row.id in by_id:
            raise TemperValidationError(
                "duplicate_automation_id",
                "projection",
                f"Duplicate automation id {item.row.id!r} in drawer projection.",
            )
        by_id[item.row.id] = item
    return AutomationDrawerProjection(
        observed_at_ms=clean_ts,
        rows=rows,
        details_by_id=by_id,
    )
