"""Snapshot restoration and durable event transition helpers for SessionStateReducer (SUB-619)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..agent_state import _policy_rows, _signal
from ..side_panel import profile_side_agents
from ..turn_phase import owner_steering
from ..turn_status import JournalConnection
from .state_types import (
    ActiveTurnRecord,
    DelegatedNodeState,
    ExecutionPhase,
    FreshnessStatus,
    MachineSnapshot,
    ObservedInputRecord,
    PendingApproval,
    RoleAutomationState,
    canonical_role,
    side_phase_to_execution,
)

if TYPE_CHECKING:
    from .reducer import SessionStateReducer

__all__ = [
    "dispatch_durable_event",
    "restore_automation_state",
    "restore_nodes_state",
    "restore_pending_effects_state",
    "restore_settings_state",
    "restore_side_activity_state",
]

_MAX_COMPLETED_TURNS = 256


def restore_settings_state(reducer: SessionStateReducer, state: Mapping[str, Any]) -> None:
    profile = state.get("profile")
    if isinstance(profile, Mapping):
        reducer._profile = dict(profile)
        for name in profile_side_agents(reducer._profile):
            role = canonical_role(name)
            if role:
                reducer._ensure_role(role)
        if reducer._profile.get("side"):
            reducer._ensure_role("advisor")
    if isinstance(state.get("profile_revision"), str):
        reducer._profile_revision = state["profile_revision"]
    for target in state.get("model_targets") or ():
        if not isinstance(target, Mapping):
            continue
        role = canonical_role(target.get("role"))
        provider = target.get("provider")
        if not role or not isinstance(provider, str):
            continue
        reducer._models[(role, provider)] = dict(target)
        model, tier = target.get("model"), target.get("service_tier")
        if isinstance(model, str) and isinstance(tier, str):
            reducer._service_tiers[(role, provider, model)] = tier
    for pause in state.get("provider_pauses") or ():
        if isinstance(pause, Mapping) and isinstance(pause.get("provider"), str):
            reducer._provider_pauses[pause["provider"]] = str(pause.get("reason") or "paused")


def restore_nodes_state(reducer: SessionStateReducer, state: Mapping[str, Any]) -> None:
    for row in state.get("nodes") or ():
        if not isinstance(row, Mapping):
            continue
        node_id = row.get("id")
        if not isinstance(node_id, str) or not node_id:
            continue
        reducer._nodes[node_id] = DelegatedNodeState(
            node_id=node_id,
            parent=str(row.get("parent") or "core"),
            state=str(row.get("state") or "unknown"),
            node_class=str(row.get("class") or "subagent"),
            assignment=str(row.get("assignment") or ""),
            result=row.get("result") if isinstance(row.get("result"), str) else None,
            last_seq=int(row["seq"]) if type(row.get("seq")) is int else 0,
        )


def restore_side_activity_state(reducer: SessionStateReducer, state: Mapping[str, Any]) -> None:
    for row in state.get("side_activity") or ():
        if not isinstance(row, Mapping):
            continue
        role = canonical_role(row.get("role"))
        turn_id = row.get("turn")
        if not role or not isinstance(turn_id, str) or not turn_id:
            continue
        phase = side_phase_to_execution(row.get("phase"))
        current_role = reducer._ensure_role(role)
        is_active = phase in {
            ExecutionPhase.RUNNING,
            ExecutionPhase.STOPPING,
            ExecutionPhase.AWAITING_APPROVAL,
        }
        if is_active:
            existing = reducer._active_turns.get(turn_id)
            reducer._active_turns[turn_id] = ActiveTurnRecord(
                turn_id=turn_id,
                role=role,
                phase=phase,
                provider=existing.provider if existing else None,
                model=row.get("model") or (existing.model if existing else None),
                effort=row.get("effort") or (existing.effort if existing else None),
                service_tier=existing.service_tier if existing else None,
                steerable=existing.steerable if existing else True,
                started_at=existing.started_at if existing else None,
                reserved_seq=existing.reserved_seq if existing else 0,
                trigger_kind=existing.trigger_kind if existing else None,
                cause_seq=existing.cause_seq if existing else None,
                open_tools=existing.open_tools if existing else (),
                owner_steering=existing.owner_steering if existing else None,
            )
        reducer._update_role(
            role,
            execution=replace(
                current_role.execution,
                phase=phase,
                active_turn_id=turn_id if is_active else None,
                model=row.get("model") or current_role.execution.model,
                effort=row.get("effort") or current_role.execution.effort,
                last_inference_at=row.get("inference_at") or current_role.execution.last_inference_at,
                last_inference_summary=(
                    row.get("inference_summary") or current_role.execution.last_inference_summary
                ),
            ),
        )


def restore_pending_effects_state(reducer: SessionStateReducer, state: Mapping[str, Any]) -> None:
    for effect in state.get("pending_effects") or ():
        if not isinstance(effect, Mapping):
            continue
        effect_id = effect.get("effect_id") or effect.get("id")
        if not isinstance(effect_id, str) or not effect_id:
            continue
        seq = effect.get("proposed_seq") if type(effect.get("proposed_seq")) is int else 0
        reducer._pending_approvals[effect_id] = PendingApproval(
            approval_id=effect_id,
            kind="effect",
            seq=seq,
            turn_id=effect.get("turn") if isinstance(effect.get("turn"), str) else None,
            role=canonical_role(effect.get("role")),
            digest=effect.get("digest") if isinstance(effect.get("digest"), str) else None,
            phase=str(effect.get("phase") or "pending"),
        )


def restore_automation_state(reducer: SessionStateReducer, state: Mapping[str, Any]) -> None:
    automation = state.get("automation")
    if not isinstance(automation, Mapping):
        return
    truncated = bool(automation.get("truncated"))
    signals_by_role: dict[str, list[str]] = {}
    deadlines_by_role: dict[str, int] = {}
    for wake in automation.get("wakes") or ():
        if not isinstance(wake, Mapping):
            continue
        role = canonical_role(wake.get("role"))
        if not role:
            continue
        sig = _signal(str(wake.get("key") or ""))
        role_signals = signals_by_role.setdefault(role, [])
        if sig not in role_signals:
            role_signals.append(sig)
        due = wake.get("due_ms")
        if type(due) is int and 0 < due < 253402300800000:
            deadlines_by_role[role] = min(deadlines_by_role.get(role, due), due)

    policies_by_role: dict[str, tuple[int | None, tuple[str, ...]]] = {}
    for policy in automation.get("policies") or ():
        if not isinstance(policy, Mapping):
            continue
        role = canonical_role(policy.get("role"))
        if not role:
            continue
        ver = policy.get("version") if type(policy.get("version")) is int else None
        policies_by_role[role] = (ver, tuple(_policy_rows(policy)))

    machines_by_role: dict[str, list[MachineSnapshot]] = {}
    for row in automation.get("machines") or ():
        if not isinstance(row, Mapping):
            continue
        name, m_state = str(row.get("name") or ""), str(row.get("state") or "")
        if not name or not m_state:
            continue
        role = canonical_role(row.get("role"))
        targets = [role] if role else [r for r in reducer._roles if r != "core"]
        count = row.get("count") if type(row.get("count")) is int else None
        limit = row.get("limit") if type(row.get("limit")) is int else None
        blocked = bool(count is not None and limit is not None and count >= limit)
        snap = MachineSnapshot(name=name, state=m_state, count=count, limit=limit, blocked=blocked)
        for target_role in targets:
            machines_by_role.setdefault(target_role, []).append(snap)

    touched = (
        set(reducer._roles)
        | set(signals_by_role)
        | set(deadlines_by_role)
        | set(policies_by_role)
        | set(machines_by_role)
    )
    for role in touched:
        reducer._ensure_role(role)
        p_ver, p_summary = policies_by_role.get(role, (None, ()))
        reducer._update_role(
            role,
            automation=RoleAutomationState(
                armed_signals=tuple(signals_by_role.get(role, ())),
                next_deadline_ms=deadlines_by_role.get(role),
                machines=tuple(machines_by_role.get(role, ())),
                policy_version=p_ver,
                policy_summary=p_summary,
                truncated=truncated,
            ),
        )


def dispatch_durable_event(
    reducer: SessionStateReducer,
    *,
    seq: int,
    kind: str,
    turn_id: object,
    payload: Mapping[str, Any],
    at: str | None,
) -> None:
    if kind == "turn.reserved":
        _turn_reserved(reducer, seq, turn_id, payload, at)
    elif kind == "turn.cancel_requested":
        _turn_cancel_requested(reducer, turn_id)
    elif kind == "turn.finished":
        _turn_finished(reducer, turn_id, payload)
    elif kind == "tool.started":
        _tool_started(reducer, turn_id, payload)
    elif kind == "tool.finished":
        _tool_finished(reducer, turn_id, payload)
    elif kind == "message.completed":
        if isinstance(turn_id, str) and isinstance(payload.get("message_id"), str):
            reducer._live_chunks.pop((turn_id, payload["message_id"]), None)
    elif kind == "reasoning.summary":
        if isinstance(turn_id, str) and isinstance(payload.get("item"), str):
            reducer._live_chunks.pop((turn_id, payload["item"]), None)
    elif kind in {"effect.proposed", "approval.requested", "tool.approval_pending"}:
        _approval_opened(reducer, seq, kind, turn_id, payload)
    elif kind in {
        "effect.approved", "effect.denied", "effect.deferred", "effect.superseded", "effect.succeeded", "effect.refused",
        "approval.resolved", "approval.closed", "approval.refused",
    }:
        _approval_closed(reducer, payload)
    elif kind in {"node.opened", "node.status", "node.closed"}:
        _node_event(reducer, seq, kind, payload)
    elif kind in {
        "input.received", "input.queued", "input.admitted", "input.steered",
        "input.withdrawn", "input.not_delivered", "input.quarantined", "turn.steer_refused",
    }:
        _input_event(reducer, seq, kind, turn_id, payload)
    elif kind == "agent_wakes.armed":
        _wakes_armed(reducer, payload)
    elif kind in {"wake.fired", "wake.skipped"}:
        role = canonical_role(payload.get("role"))
        if role and not str(payload.get("key") or "").startswith("signal:"):
            current = reducer._ensure_role(role)
            reducer._update_role(role, automation=replace(current.automation, next_deadline_ms=None))
    elif kind == "machine.transition":
        _machine_transition(reducer, seq, payload)
    elif kind == "panel.updated":
        _panel_updated(reducer, payload)
    elif kind in {"panel.stale", "panel.fresh"}:
        _panel_freshness(reducer, seq, payload, stale=(kind == "panel.stale"), at=at)
    elif kind == "provider.paused":
        reducer._provider_pauses[str(payload["provider"])] = str(payload["reason"])
    elif kind == "provider.resumed":
        reducer._provider_pauses.pop(str(payload["provider"]), None)
    elif kind in {"core.profile.active", "core.model.changed", "core.service_tier.changed", "config.changed"}:
        _config_event(reducer, kind, payload)
    elif kind == "core.turn.service_tier" and isinstance(turn_id, str) and turn_id in reducer._active_turns:
        reducer._active_turns[turn_id] = replace(
            reducer._active_turns[turn_id], service_tier=str(payload["service_tier"])
        )


def _turn_reserved(
    reducer: SessionStateReducer, seq: int, turn_id: object, payload: Mapping[str, Any], at: str | None
) -> None:
    if not isinstance(turn_id, str) or not turn_id:
        return
    role = canonical_role(payload.get("role")) or "core"
    trigger = payload.get("trigger") if isinstance(payload.get("trigger"), Mapping) else {}
    cause = trigger.get("cause") if isinstance(trigger.get("cause"), Mapping) else {}
    trigger_kind = cause.get("kind") if isinstance(cause.get("kind"), str) else None
    cause_seq = trigger.get("seq") if type(trigger.get("seq")) is int else None
    steerable = payload.get("steerable") if type(payload.get("steerable")) is bool else True
    record = ActiveTurnRecord(
        turn_id=turn_id, role=role, phase=ExecutionPhase.RUNNING,
        provider=payload.get("provider") if isinstance(payload.get("provider"), str) else None,
        model=payload.get("model") if isinstance(payload.get("model"), str) else None,
        effort=payload.get("effort") if isinstance(payload.get("effort"), str) else None,
        service_tier=payload.get("service_tier") if isinstance(payload.get("service_tier"), str) else None,
        steerable=steerable, started_at=at, reserved_seq=seq,
        trigger_kind=trigger_kind, cause_seq=cause_seq, owner_steering=owner_steering(payload),
    )
    reducer._active_turns[turn_id] = record
    current = reducer._ensure_role(role)
    reducer._update_role(
        role,
        execution=replace(
            current.execution, phase=ExecutionPhase.RUNNING, active_turn_id=turn_id,
            provider=record.provider, model=record.model, effort=record.effort,
            service_tier=record.service_tier, trigger_kind=trigger_kind,
            cause_seq=cause_seq, started_at=at,
        ),
    )


def _turn_cancel_requested(reducer: SessionStateReducer, turn_id: object) -> None:
    if not isinstance(turn_id, str) or turn_id not in reducer._active_turns:
        return
    record = replace(reducer._active_turns[turn_id], phase=ExecutionPhase.STOPPING)
    reducer._active_turns[turn_id] = record
    current = reducer._ensure_role(record.role)
    if current.execution.active_turn_id == turn_id:
        reducer._update_role(record.role, execution=replace(current.execution, phase=ExecutionPhase.STOPPING))


def _turn_finished(reducer: SessionStateReducer, turn_id: object, payload: Mapping[str, Any]) -> None:
    if not isinstance(turn_id, str) or not turn_id:
        return
    outcome_obj = payload.get("outcome") if isinstance(payload.get("outcome"), Mapping) else {}
    outcome_kind = str(outcome_obj.get("kind") or "completed")
    removed = reducer._active_turns.pop(turn_id, None)
    role = removed.role if removed is not None else (canonical_role(payload.get("role")) or "core")
    if len(reducer._completed_turns) >= _MAX_COMPLETED_TURNS:
        reducer._completed_turns.pop(next(iter(reducer._completed_turns)))
    reducer._completed_turns[turn_id] = (role, outcome_kind)
    for key in [k for k in reducer._live_chunks if k[0] == turn_id]:
        del reducer._live_chunks[key]
    current = reducer._ensure_role(role)
    if current.execution.active_turn_id == turn_id:
        other = next((t for t in reducer._active_turns.values() if t.role == role), None)
        reducer._update_role(
            role,
            execution=replace(
                current.execution,
                phase=other.phase if other is not None else ExecutionPhase.IDLE,
                active_turn_id=other.turn_id if other is not None else None,
                last_outcome=outcome_kind,
            ),
        )
    elif removed is not None and (
        current.execution.active_turn_id is None
        or current.execution.active_turn_id not in reducer._active_turns
    ):
        other = next((t for t in reducer._active_turns.values() if t.role == role), None)
        reducer._update_role(
            role,
            execution=replace(
                current.execution,
                phase=other.phase if other is not None else ExecutionPhase.IDLE,
                active_turn_id=other.turn_id if other is not None else None,
                last_outcome=outcome_kind,
            ),
        )


def _tool_started(reducer: SessionStateReducer, turn_id: object, payload: Mapping[str, Any]) -> None:
    if not isinstance(turn_id, str) or turn_id not in reducer._active_turns:
        return
    tool_id = payload.get("tool_id")
    if isinstance(tool_id, str) and tool_id and tool_id not in reducer._active_turns[turn_id].open_tools:
        current = reducer._active_turns[turn_id]
        reducer._active_turns[turn_id] = replace(current, open_tools=(*current.open_tools, tool_id))


def _tool_finished(reducer: SessionStateReducer, turn_id: object, payload: Mapping[str, Any]) -> None:
    tool_id = payload.get("tool_id")
    if isinstance(turn_id, str) and isinstance(tool_id, str):
        reducer._live_chunks.pop((turn_id, tool_id), None)
        if turn_id in reducer._active_turns:
            current = reducer._active_turns[turn_id]
            reducer._active_turns[turn_id] = replace(
                current, open_tools=tuple(t for t in current.open_tools if t != tool_id)
            )


def _approval_opened(
    reducer: SessionStateReducer, seq: int, kind: str, turn_id: object, payload: Mapping[str, Any]
) -> None:
    approval_id = payload.get("effect_id") or payload.get("effect") or payload.get("id")
    if not isinstance(approval_id, str) or not approval_id:
        return
    role = canonical_role(payload.get("role"))
    if role is None and isinstance(turn_id, str) and turn_id in reducer._active_turns:
        role = reducer._active_turns[turn_id].role
    reducer._pending_approvals[approval_id] = PendingApproval(
        approval_id=approval_id, kind=kind, seq=seq,
        turn_id=turn_id if isinstance(turn_id, str) else None,
        role=role, digest=payload.get("digest") if isinstance(payload.get("digest"), str) else None,
    )
    if isinstance(turn_id, str) and turn_id in reducer._active_turns:
        current = reducer._active_turns[turn_id]
        if current.phase is not ExecutionPhase.STOPPING:
            reducer._active_turns[turn_id] = replace(current, phase=ExecutionPhase.AWAITING_APPROVAL)
            role_state = reducer._ensure_role(current.role)
            reducer._update_role(
                current.role, execution=replace(role_state.execution, phase=ExecutionPhase.AWAITING_APPROVAL)
            )


def _approval_closed(reducer: SessionStateReducer, payload: Mapping[str, Any]) -> None:
    approval_id = payload.get("effect_id") or payload.get("effect") or payload.get("id")
    if not isinstance(approval_id, str) or not approval_id:
        return
    removed = reducer._pending_approvals.pop(approval_id, None)
    if removed is not None and removed.turn_id and removed.turn_id in reducer._active_turns:
        still_waiting = any(p.turn_id == removed.turn_id for p in reducer._pending_approvals.values())
        turn = reducer._active_turns[removed.turn_id]
        if not still_waiting and turn.phase is ExecutionPhase.AWAITING_APPROVAL:
            reducer._active_turns[removed.turn_id] = replace(turn, phase=ExecutionPhase.RUNNING)
            role_state = reducer._ensure_role(turn.role)
            if role_state.execution.active_turn_id == removed.turn_id:
                reducer._update_role(
                    turn.role, execution=replace(role_state.execution, phase=ExecutionPhase.RUNNING)
                )


def _node_event(reducer: SessionStateReducer, seq: int, kind: str, payload: Mapping[str, Any]) -> None:
    node_id = payload.get("node")
    if not isinstance(node_id, str) or not node_id:
        return
    existing = reducer._nodes.get(node_id)
    if kind == "node.opened":
        reducer._nodes[node_id] = DelegatedNodeState(
            node_id=node_id, parent=str(payload.get("parent") or "core"),
            state=str(payload.get("status") or "queued"),
            node_class=str(payload.get("class") or "subagent"),
            assignment=str(payload.get("goal") or payload.get("assignment") or ""),
            last_seq=seq,
        )
    else:
        reducer._nodes[node_id] = DelegatedNodeState(
            node_id=node_id,
            parent=existing.parent if existing else str(payload.get("parent") or "core"),
            state=str(payload.get("status") or ("closed" if kind == "node.closed" else "unknown")),
            node_class=existing.node_class if existing else "subagent",
            assignment=existing.assignment if existing else "",
            result=(
                payload.get("summary")
                if isinstance(payload.get("summary"), str)
                else (existing.result if existing else None)
            ),
            last_seq=seq,
        )


def _input_event(
    reducer: SessionStateReducer, seq: int, kind: str, turn_id: object, payload: Mapping[str, Any]
) -> None:
    operation = payload.get("id") or payload.get("operation")
    if not isinstance(operation, str) or not operation:
        return
    status_map = {
        "input.received": "received", "input.queued": "queued", "input.admitted": "running",
        "input.steered": "running", "input.withdrawn": "cancelled", "input.not_delivered": "refused",
        "input.quarantined": "refused", "turn.steer_refused": "steer_refused",
    }
    existing = reducer._inputs.get(operation)
    outcome = payload.get("outcome") or payload.get("code")
    reducer._inputs[operation] = ObservedInputRecord(
        operation=operation,
        recipient=canonical_role(payload.get("target")) or (existing.recipient if existing else None),
        status=status_map[kind],
        seq=seq,
        turn_id=turn_id if isinstance(turn_id, str) else (existing.turn_id if existing else None),
        outcome=str(outcome) if isinstance(outcome, str) else (existing.outcome if existing else None),
    )


def _wakes_armed(reducer: SessionStateReducer, payload: Mapping[str, Any]) -> None:
    signals_by_role: dict[str, list[str]] = {}
    deadlines_by_role: dict[str, int] = {}
    for wake in payload.get("wakes") or ():
        if not isinstance(wake, Mapping):
            continue
        role = canonical_role(wake.get("role"))
        if not role:
            continue
        sig = _signal(str(wake.get("key") or ""))
        items = signals_by_role.setdefault(role, [])
        if sig not in items:
            items.append(sig)
        due = wake.get("due_ms")
        if type(due) is int and 0 < due < 253402300800000:
            deadlines_by_role[role] = min(deadlines_by_role.get(role, due), due)
    for role in set(reducer._roles) | set(signals_by_role):
        current = reducer._ensure_role(role)
        reducer._update_role(
            role,
            automation=replace(
                current.automation,
                armed_signals=tuple(signals_by_role.get(role, ())),
                next_deadline_ms=deadlines_by_role.get(role),
                truncated=False,
            ),
        )


def _machine_transition(reducer: SessionStateReducer, seq: int, payload: Mapping[str, Any]) -> None:
    name, to_state = str(payload.get("machine") or ""), str(payload.get("to") or "")
    if not name or not to_state:
        return
    role = canonical_role(payload.get("role"))
    targets = [role] if role else [r for r in reducer._roles if r != "core"]
    blocked = payload.get("action") == "block"
    for target in targets:
        current = reducer._ensure_role(target)
        machines = [m for m in current.automation.machines if m.name != name]
        machines.append(MachineSnapshot(name=name, state=to_state, blocked=blocked, last_seq=seq))
        machines.sort(key=lambda m: m.name)
        reducer._update_role(target, automation=replace(current.automation, machines=tuple(machines)))


def _panel_updated(reducer: SessionStateReducer, payload: Mapping[str, Any]) -> None:
    panel_id = payload.get("panel_id")
    if not isinstance(panel_id, str) or not panel_id:
        return
    if payload.get("op") == "retired":
        owner = reducer._panel_owners.pop(panel_id, None)
        if owner and owner in reducer._roles:
            current = reducer._roles[owner]
            remaining = current.data_freshness.stale_panels - {panel_id}
            next_status = (
                FreshnessStatus.STALE
                if remaining
                else (
                    FreshnessStatus.LIVE
                    if reducer.connection is JournalConnection.LIVE
                    else current.data_freshness.status
                )
            )
            reducer._update_role(
                owner,
                data_freshness=replace(current.data_freshness, stale_panels=remaining, status=next_status),
            )
    else:
        role = canonical_role(payload.get("role")) or "visualizer"
        reducer._panel_owners[panel_id] = role
        reducer._ensure_role(role)


def _panel_freshness(
    reducer: SessionStateReducer, seq: int, payload: Mapping[str, Any], *, stale: bool, at: str | None
) -> None:
    panel_id = payload.get("panel_id")
    if not isinstance(panel_id, str) or not panel_id:
        return
    role = canonical_role(payload.get("role")) or reducer._panel_owners.get(panel_id, "visualizer")
    current = reducer._ensure_role(role)
    if stale:
        panels = current.data_freshness.stale_panels | {panel_id}
        reducer._update_role(
            role,
            data_freshness=replace(
                current.data_freshness,
                status=FreshnessStatus.STALE,
                stale_panels=panels,
                stale_reason=str(payload.get("badge") or "data_stalled"),
                observed_at=at or current.data_freshness.observed_at,
            ),
        )
    else:
        panels = current.data_freshness.stale_panels - {panel_id}
        next_status = (
            FreshnessStatus.STALE
            if panels
            else (
                FreshnessStatus.LIVE
                if reducer.connection is JournalConnection.LIVE
                else current.data_freshness.status
            )
        )
        reducer._update_role(
            role,
            data_freshness=replace(
                current.data_freshness,
                status=next_status,
                stale_panels=panels,
                stale_reason=current.data_freshness.stale_reason if panels else None,
                last_fresh_seq=seq,
                observed_at=at or current.data_freshness.observed_at,
            ),
        )


def _config_event(reducer: SessionStateReducer, kind: str, payload: Mapping[str, Any]) -> None:
    if kind == "core.profile.active":
        reducer._profile = dict(payload["config"])
        reducer._profile_revision = str(payload["revision"])
    elif kind == "core.model.changed":
        role = canonical_role(payload.get("role")) or str(payload["role"])
        reducer._models[(role, str(payload["provider"]))] = dict(payload)
    elif kind == "core.service_tier.changed":
        role = canonical_role(payload.get("role")) or str(payload["role"])
        reducer._service_tiers[(role, str(payload["provider"]), str(payload["model"]))] = str(
            payload["service_tier"]
        )
    elif kind == "config.changed":
        field = payload.get("field")
        scope = payload.get("scope") if isinstance(payload.get("scope"), Mapping) else {}
        value = payload.get("to")
        if field == "profile" and isinstance(value, Mapping):
            reducer._profile = dict(value["config"])
            reducer._profile_revision = str(value["revision"])
        elif field == "model" and isinstance(value, Mapping):
            role = canonical_role(scope.get("role")) or str(scope["role"])
            reducer._models[(role, str(scope["provider"]))] = dict(value)
        elif field == "service_tier":
            role = canonical_role(scope.get("role")) or str(scope["role"])
            reducer._service_tiers[(role, str(scope["provider"]), str(scope["model"]))] = str(value)
