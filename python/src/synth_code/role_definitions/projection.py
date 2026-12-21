"""Generic data-driven RoleProjectionEngine with zero per-role branching (SUB-596)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace

from ._projection_types import (
    ChildOwnershipRecord,
    ContextProvenanceRecord,
    CoreHandoffDisposition,
    DirectReplyRecord,
    DrawerSnapshot,
    EffectiveRoleSettings,
    HandoffRecord,
    RoleAction,
    RoleDetailProjection,
    RoleFailureRecord,
    RoleGrantSummary,
    RoleHistoryEntry,
    RoleLiveState,
    SkillUsageRecord,
    StateTransitionRecord,
    WakeReasonRecord,
)
from .loader import RoleRegistry
from .runtime import (
    ReconnectReport,
    RoleActionReceipt,
    RoleHealthState,
    RoleRuntimeEnforcer,
    SkillStatus,
    SourceStatus,
)
from .schema import (
    DrawerGroup,
    RoleDefinition,
    RoleDefinitionError,
    RoleErrorCode,
    drawer_placement_for_group,
    drawer_shortcut_for_group,
)

__all__ = (
    "ChildOwnershipRecord",
    "ContextProvenanceRecord",
    "CoreHandoffDisposition",
    "DirectReplyRecord",
    "DrawerSnapshot",
    "EffectiveRoleSettings",
    "HandoffRecord",
    "RoleAction",
    "RoleDetailProjection",
    "RoleFailureRecord",
    "RoleGrantSummary",
    "RoleHistoryEntry",
    "RoleLiveState",
    "RoleProjectionEngine",
    "SkillUsageRecord",
    "StateTransitionRecord",
    "WakeReasonRecord",
)

_CORE_DISPOSITION_RE = re.compile(r"\[(used|deferred):([a-zA-Z0-9_.:-]+)\]")
_MAX_HISTORY_ENTRIES = 64
_TERMINAL_OR_IDLE_STATES: frozenset[RoleLiveState] = frozenset(
    {
        RoleLiveState.READY,
        RoleLiveState.COMPLETED,
        RoleLiveState.CANCELLED,
        RoleLiveState.FAILED,
        RoleLiveState.CLOSED,
        RoleLiveState.REFUSED,
    }
)


@dataclass(slots=True)
class _RoleMutableState:
    live_state: RoleLiveState = RoleLiveState.READY
    health_state: RoleHealthState = RoleHealthState.HEALTHY
    degraded_reasons: list[str] = field(default_factory=list)
    transitions: list[StateTransitionRecord] = field(default_factory=list)
    wake_reason: WakeReasonRecord | None = None
    armed_wakes: list[str] = field(default_factory=list)
    context_provenance: dict[str, ContextProvenanceRecord] = field(default_factory=dict)
    skills_used: list[SkillUsageRecord] = field(default_factory=list)
    missing_skills: list[str] = field(default_factory=list)
    active_turn_id: str | None = None
    turn_settings: EffectiveRoleSettings | None = None
    failures: list[RoleFailureRecord] = field(default_factory=list)
    history: list[RoleHistoryEntry] = field(default_factory=list)
    parent_role_id: str | None = None
    direct_replies: list[DirectReplyRecord] = field(default_factory=list)
    handoffs_to_core: list[HandoffRecord] = field(default_factory=list)


def _compute_valid_actions(
    role: RoleDefinition, live_state: RoleLiveState, *, has_active_turn: bool
) -> tuple[RoleAction, ...]:
    """Compute valid actions strictly from RoleDefinition capabilities and live state."""
    actions: list[RoleAction] = [RoleAction.OPEN_SESSION]
    if role.allow_direct_message and live_state not in {RoleLiveState.CLOSED, RoleLiveState.REFUSED}:
        actions.append(RoleAction.MESSAGE)
    active_states = {RoleLiveState.RUNNING, RoleLiveState.STOPPING, RoleLiveState.AWAITING_APPROVAL}
    if role.allow_cancel and has_active_turn and live_state in active_states:
        actions.append(RoleAction.CANCEL)
    resumable_states = {
        RoleLiveState.CANCELLED,
        RoleLiveState.FAILED,
        RoleLiveState.DEGRADED,
        RoleLiveState.CLOSED,
    }
    if role.allow_resume and not has_active_turn and live_state in resumable_states:
        actions.append(RoleAction.RESUME)
    return tuple(actions)


class RoleProjectionEngine:
    """Data-driven projection engine for all roles with zero per-role branching."""

    def __init__(self, registry: RoleRegistry) -> None:
        self._registry = registry
        self._states: dict[str, _RoleMutableState] = {}
        self._children: dict[str, ChildOwnershipRecord] = {}
        self._handoff_index: dict[str, tuple[str, int]] = {}

    def _state(self, role_id: str) -> tuple[RoleDefinition, _RoleMutableState]:
        role = self._registry.get(role_id)
        state = self._states.get(role.role_id)
        if state is None:
            state = _RoleMutableState(
                armed_wakes=[wake.trigger for wake in role.wake_conditions],
                context_provenance={
                    src: ContextProvenanceRecord(source_id=src, status=SourceStatus.ACTIVE)
                    for src in role.context_sources
                },
            )
            self._states[role.role_id] = state
        return role, state

    def _append_history(
        self,
        state: _RoleMutableState,
        *,
        seq: int,
        kind: str,
        label: str,
        at: str | None = None,
        detail: str | None = None,
    ) -> None:
        state.history.append(
            RoleHistoryEntry(seq=seq, kind=kind, label=label, at=at, detail=detail)
        )
        if len(state.history) > _MAX_HISTORY_ENTRIES:
            del state.history[: len(state.history) - _MAX_HISTORY_ENTRIES]

    def record_transition(
        self,
        role_id: str,
        to_state: RoleLiveState,
        *,
        reason: str,
        seq: int,
        at: str | None = None,
        active_turn_id: str | None = None,
        clear_active_turn: bool = False,
    ) -> StateTransitionRecord:
        _role, state = self._state(role_id)
        record = StateTransitionRecord(
            seq=seq, from_state=state.live_state, to_state=to_state, reason=reason, at=at
        )
        state.live_state = to_state
        state.transitions.append(record)
        if active_turn_id is not None:
            state.active_turn_id = active_turn_id
        elif clear_active_turn or to_state in _TERMINAL_OR_IDLE_STATES:
            state.active_turn_id = None
        self._append_history(
            state,
            seq=seq,
            kind="state.transition",
            label=f"{record.from_state.value} -> {record.to_state.value}",
            at=at,
            detail=reason,
        )
        return record

    def record_wake(
        self,
        role_id: str,
        *,
        trigger: str,
        kind: str,
        key: str,
        accepted: bool,
        reason: str,
        seq: int,
        at: str | None = None,
    ) -> WakeReasonRecord:
        _role, state = self._state(role_id)
        wake = WakeReasonRecord(
            trigger=trigger, kind=kind, key=key, accepted=accepted, reason=reason, seq=seq, at=at
        )
        state.wake_reason = wake
        self._append_history(
            state,
            seq=seq,
            kind="wake.accepted" if accepted else "wake.skipped",
            label=f"Wake {'accepted' if accepted else 'skipped'}: {trigger}",
            at=at,
            detail=reason,
        )
        return wake

    def set_armed_wakes(self, role_id: str, wakes: Sequence[str]) -> None:
        _role, state = self._state(role_id)
        state.armed_wakes = list(wakes)

    def record_context_provenance(
        self,
        role_id: str,
        *,
        source_id: str,
        status: SourceStatus,
        cursor: str | None = None,
        revision: str | None = None,
        tokens_used: int | None = None,
        reason: str | None = None,
        updated_at: str | None = None,
    ) -> ContextProvenanceRecord:
        role, state = self._state(role_id)
        if source_id not in role.context_sources:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Source {source_id!r} is not declared in context_sources for role {role.role_id!r}",
                role_id=role.role_id,
                field_name="context_sources",
            )
        if tokens_used is not None and (type(tokens_used) is not int or tokens_used < 0):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "tokens_used must be a non-negative integer or None",
                role_id=role.role_id,
                field_name="tokens_used",
            )
        record = ContextProvenanceRecord(
            source_id=source_id,
            status=status,
            cursor=cursor,
            revision=revision,
            tokens_used=tokens_used,
            reason=reason,
            updated_at=updated_at,
        )
        state.context_provenance[source_id] = record
        return record

    def record_skill_used(
        self,
        role_id: str,
        skill_id: str,
        *,
        turn_id: str | None = None,
        used_at: str | None = None,
        seq: int = 0,
    ) -> SkillUsageRecord:
        role, state = self._state(role_id)
        if skill_id not in role.skills:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Skill {skill_id!r} is not declared on role {role.role_id!r}",
                role_id=role.role_id,
                field_name="skills",
            )
        status = SkillStatus.MISSING if skill_id in state.missing_skills else SkillStatus.AVAILABLE
        record = SkillUsageRecord(skill_id=skill_id, status=status, turn_id=turn_id, used_at=used_at)
        state.skills_used.append(record)
        self._append_history(
            state, seq=seq, kind="skill.used", label=f"Skill used: {skill_id}", at=used_at, detail=turn_id
        )
        return record

    def record_turn_settings(
        self,
        role_id: str,
        *,
        turn_id: str,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
        harness: str | None = None,
        active: bool = True,
    ) -> EffectiveRoleSettings:
        role, state = self._state(role_id)
        defaults = role.model_settings
        settings = EffectiveRoleSettings(
            provider=provider if provider is not None else defaults.provider,
            model=model if model is not None else defaults.model,
            effort=effort if effort is not None else defaults.effort,
            service_tier=service_tier if service_tier is not None else defaults.service_tier,
            harness=harness if harness is not None else defaults.harness,
            source="active_turn" if active else "last_recorded_turn",
        )
        state.turn_settings = settings
        if active:
            state.active_turn_id = turn_id
        return settings

    def record_failure(
        self,
        role_id: str,
        *,
        code: str,
        message: str,
        receipt_id: str | None = None,
        seq: int = 0,
        at: str | None = None,
        recoverable: bool = True,
    ) -> RoleFailureRecord:
        _role, state = self._state(role_id)
        failure = RoleFailureRecord(
            code=code,
            message=message,
            receipt_id=receipt_id,
            seq=seq,
            at=at,
            recoverable=recoverable,
        )
        state.failures.append(failure)
        self._append_history(
            state, seq=seq, kind="role.failure", label=f"Failure: {code}", at=at, detail=message
        )
        return failure

    def record_action_receipt(
        self, receipt: RoleActionReceipt, *, seq: int = 0, at: str | None = None
    ) -> None:
        _role, state = self._state(receipt.role_id)
        if not receipt.allowed:
            self.record_failure(
                receipt.role_id,
                code=receipt.code.value,
                message=receipt.detail,
                receipt_id=receipt.receipt_id,
                seq=seq,
                at=at,
                recoverable=True,
            )
            return
        self._append_history(
            state,
            seq=seq,
            kind=receipt.action,
            label=f"Allowed {receipt.action}: {receipt.target}",
            at=at,
            detail=receipt.receipt_id,
        )

    def register_child(
        self,
        parent_role_id: str,
        child_id: str,
        child_role_id: str,
        *,
        assignment: str,
        opened_at: str | None = None,
        seq: int = 0,
    ) -> ChildOwnershipRecord:
        parent_role, parent_state = self._state(parent_role_id)
        child_role, child_state = self._state(child_role_id)
        if child_role.drawer_group is not DrawerGroup.SUBAGENT:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Delegated child {child_role_id!r} must have drawer_group='subagent'",
                role_id=child_role_id,
                field_name="drawer_group",
            )
        child_state.parent_role_id = parent_role.role_id
        record = ChildOwnershipRecord(
            child_id=child_id,
            child_role_id=child_role.role_id,
            parent_role_id=parent_role.role_id,
            drawer_group=child_role.drawer_group,
            live_state=child_state.live_state,
            assignment=assignment,
            opened_at=opened_at,
        )
        self._children[child_id] = record
        self._append_history(
            parent_state,
            seq=seq,
            kind="child.opened",
            label=f"Delegated {child_role.display_name} ({child_id})",
            at=opened_at,
            detail=assignment,
        )
        self._append_history(
            child_state,
            seq=seq,
            kind="child.assigned",
            label=f"Assigned by {parent_role.display_name}",
            at=opened_at,
            detail=assignment,
        )
        return record

    def update_child_state(
        self,
        child_id: str,
        *,
        live_state: RoleLiveState,
        closed_at: str | None = None,
        result_summary: str | None = None,
        seq: int = 0,
    ) -> ChildOwnershipRecord:
        existing = self._children.get(child_id)
        if existing is None:
            raise RoleDefinitionError(
                RoleErrorCode.ROLE_NOT_FOUND,
                f"Delegated child {child_id!r} is not registered",
                field_name="child_id",
            )
        updated = replace(
            existing,
            live_state=live_state,
            closed_at=closed_at if closed_at is not None else existing.closed_at,
            result_summary=result_summary if result_summary is not None else existing.result_summary,
        )
        self._children[child_id] = updated
        self.record_transition(
            existing.child_role_id,
            live_state,
            reason=result_summary or f"child_state:{live_state.value}",
            seq=seq,
            at=closed_at,
        )
        return updated

    def record_direct_reply(
        self,
        sender_role_id: str,
        recipient_role_id: str,
        *,
        summary: str,
        seq: int,
        reply_id: str | None = None,
        at: str | None = None,
        delivered: bool = True,
    ) -> DirectReplyRecord:
        _role, state = self._state(sender_role_id)
        record = DirectReplyRecord(
            reply_id=reply_id or f"reply-{uuid.uuid4().hex[:10]}",
            sender_role_id=sender_role_id,
            recipient_role_id=recipient_role_id,
            summary=summary,
            seq=seq,
            at=at,
            delivered=delivered,
        )
        state.direct_replies.append(record)
        self._append_history(
            state, seq=seq, kind="direct.reply", label=f"Replied to {recipient_role_id}", at=at, detail=summary
        )
        return record

    def record_handoff_to_core(
        self,
        from_role_id: str,
        *,
        summary: str,
        seq: int,
        handoff_id: str | None = None,
        sent_at: str | None = None,
    ) -> HandoffRecord:
        role, state = self._state(from_role_id)
        hid = handoff_id or f"ho-{uuid.uuid4().hex[:10]}"
        record = HandoffRecord(
            handoff_id=hid,
            from_role_id=role.role_id,
            to_role_id="core",
            summary=summary,
            seq=seq,
            sent_at=sent_at,
            delivered_to_core=False,
            core_disposition=CoreHandoffDisposition.UNACKNOWLEDGED,
        )
        idx = len(state.handoffs_to_core)
        state.handoffs_to_core.append(record)
        self._handoff_index[hid] = (role.role_id, idx)
        self._append_history(
            state, seq=seq, kind="handoff.queued", label="Handoff queued for Core", at=sent_at, detail=summary
        )
        return record

    def _handoff_slot(self, handoff_id: str) -> tuple[_RoleMutableState, int]:
        loc = self._handoff_index.get(handoff_id)
        if loc is None:
            raise RoleDefinitionError(
                RoleErrorCode.ROLE_NOT_FOUND,
                f"Unknown handoff_id {handoff_id!r}",
                field_name="handoff_id",
            )
        role_id, idx = loc
        _role, state = self._state(role_id)
        return state, idx

    def mark_handoff_delivered(
        self,
        handoff_id: str,
        *,
        delivered_seq: int,
        core_turn_id: str | None = None,
        at: str | None = None,
    ) -> HandoffRecord:
        state, idx = self._handoff_slot(handoff_id)
        updated = replace(
            state.handoffs_to_core[idx],
            delivered_to_core=True,
            delivered_seq=delivered_seq,
            core_turn_id=core_turn_id,
        )
        state.handoffs_to_core[idx] = updated
        self._append_history(
            state,
            seq=delivered_seq,
            kind="handoff.delivered",
            label="Delivered to Core",
            at=at,
            detail=handoff_id,
        )
        return updated

    def resolve_core_handoff_disposition(
        self,
        handoff_id: str,
        disposition: CoreHandoffDisposition,
        *,
        note: str | None = None,
        at: str | None = None,
        seq: int = 0,
    ) -> HandoffRecord:
        if not isinstance(disposition, CoreHandoffDisposition):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Expected CoreHandoffDisposition, got {disposition!r}",
                field_name="core_disposition",
            )
        state, idx = self._handoff_slot(handoff_id)
        updated = replace(
            state.handoffs_to_core[idx],
            delivered_to_core=True,
            core_disposition=disposition,
            disposition_note=note,
            disposition_at=at,
        )
        state.handoffs_to_core[idx] = updated
        self._append_history(
            state,
            seq=seq,
            kind="handoff.disposition",
            label=f"Core disposition: {disposition.value}",
            at=at,
            detail=note or handoff_id,
        )
        return updated

    def observe_core_message_dispositions(
        self, text: str, *, at: str | None = None, seq: int = 0
    ) -> tuple[HandoffRecord, ...]:
        """Parse ``[used:<id>]`` and ``[deferred:<id>]`` markers in Core's final response."""
        updated_records: list[HandoffRecord] = []
        for raw_decision, token in _CORE_DISPOSITION_RE.findall(text):
            disposition = (
                CoreHandoffDisposition.USED
                if raw_decision == "used"
                else CoreHandoffDisposition.DEFERRED
            )
            target_id = token if token in self._handoff_index else None
            if target_id is None:
                state = self._states.get(token)
                if state is not None and state.handoffs_to_core:
                    target_id = state.handoffs_to_core[-1].handoff_id
            if target_id is not None:
                updated_records.append(
                    self.resolve_core_handoff_disposition(
                        target_id, disposition, note=f"core_marker:{raw_decision}", at=at, seq=seq
                    )
                )
        return tuple(updated_records)

    def apply_missing_skills(
        self,
        role_id: str,
        missing_skills: Sequence[str],
        *,
        seq: int = 0,
        at: str | None = None,
    ) -> None:
        role, state = self._state(role_id)
        missing = [s for s in missing_skills if s in role.skills]
        state.missing_skills = missing
        if missing:
            state.health_state = RoleHealthState.DEGRADED_MISSING_SKILL
            state.degraded_reasons = [f"missing_skill:{s}" for s in missing]
            self.record_transition(
                role.role_id,
                RoleLiveState.DEGRADED,
                reason=f"missing_skills:{','.join(missing)}",
                seq=seq,
                at=at,
            )
            self.record_failure(
                role.role_id,
                code="missing_skill",
                message=f"Required skill(s) unavailable for {role.display_name}: {', '.join(missing)}",
                seq=seq,
                at=at,
                recoverable=True,
            )

    def apply_reconnect_report(
        self, report: ReconnectReport, *, seq: int = 0, at: str | None = None
    ) -> None:
        """Apply a reconnect reconciliation report without losing role identity or history."""
        role, state = self._state(report.role_id)
        state.health_state = report.current_health
        state.missing_skills = list(report.missing_skills)
        state.degraded_reasons = list(report.degraded_reasons)
        updates = (
            (report.revoked_sources, SourceStatus.REVOKED, "source_revoked_on_reconnect", True),
            (report.stale_sources, SourceStatus.STALE, "source_stale_on_reconnect", False),
            (report.restored_sources, SourceStatus.ACTIVE, None, False),
        )
        for sources, status, reason, clear_tokens in updates:
            for src in sources:
                prior = state.context_provenance.get(src)
                state.context_provenance[src] = ContextProvenanceRecord(
                    source_id=src,
                    status=status,
                    cursor=prior.cursor if prior is not None else None,
                    revision=prior.revision if prior is not None else None,
                    tokens_used=None if clear_tokens or prior is None else prior.tokens_used,
                    reason=reason,
                    updated_at=at,
                )
        if report.current_health is not RoleHealthState.HEALTHY:
            self.record_transition(
                role.role_id,
                RoleLiveState.DEGRADED,
                reason="; ".join(report.degraded_reasons) or report.current_health.value,
                seq=seq,
                at=at,
            )
            for src in report.revoked_sources:
                self.record_failure(
                    role.role_id,
                    code="revoked_source_on_reconnect",
                    message=f"Context source {src!r} revoked on reconnect for {role.display_name}",
                    seq=seq,
                    at=at,
                    recoverable=True,
                )
        elif state.live_state is RoleLiveState.DEGRADED:
            self.record_transition(
                role.role_id, RoleLiveState.READY, reason="reconnect_recovered", seq=seq, at=at
            )

    def _summarize_grants(
        self, role: RoleDefinition, enforcer: RoleRuntimeEnforcer | None
    ) -> tuple[RoleGrantSummary, ...]:
        if enforcer is None:
            return ()
        bundle = enforcer.grant_bundle(role.role_id)
        if bundle is None:
            return ()
        summaries: list[RoleGrantSummary] = []
        for grant in (bundle.tool_grant, bundle.message_grant, bundle.context_grant):
            eff = enforcer.permission_enforcer.effective_scope(grant.grant_id)
            summaries.append(
                RoleGrantSummary(
                    grant_id=grant.grant_id,
                    package_id=grant.binding.package_id,
                    package_revision=grant.binding.package_revision,
                    action=grant.binding.action,
                    tools=tuple(sorted(eff.tools)),
                    message_recipients=tuple(sorted(eff.message_recipients)),
                    workspace_write=bool(eff.write_roots),
                    compute_enabled=eff.compute.enabled,
                )
            )
        return tuple(summaries)

    def _merge_enforcer_health(
        self, role: RoleDefinition, state: _RoleMutableState, enforcer: RoleRuntimeEnforcer | None
    ) -> tuple[RoleHealthState, tuple[str, ...], tuple[str, ...], tuple[ContextProvenanceRecord, ...]]:
        health = state.health_state
        degraded = list(state.degraded_reasons)
        missing = list(state.missing_skills)
        if enforcer is not None:
            enf_health = enforcer.health_state(role.role_id)
            if enf_health is not RoleHealthState.HEALTHY:
                health = enf_health
            degraded.extend(r for r in enforcer.degraded_reasons(role.role_id) if r not in degraded)
            missing.extend(ms for ms in enforcer.missing_skills(role.role_id) if ms not in missing)
        enf_sources = enforcer.source_statuses(role.role_id) if enforcer is not None else {}
        provenance: list[ContextProvenanceRecord] = []
        for src in role.context_sources:
            existing = state.context_provenance.get(src)
            if existing is None:
                provenance.append(
                    ContextProvenanceRecord(source_id=src, status=enf_sources.get(src, SourceStatus.ACTIVE))
                )
            elif enf_sources.get(src) is SourceStatus.REVOKED:
                provenance.append(replace(existing, status=SourceStatus.REVOKED, tokens_used=None))
            else:
                provenance.append(existing)
        return health, tuple(degraded), tuple(missing), tuple(provenance)

    def project_role(
        self, role_id: str, *, enforcer: RoleRuntimeEnforcer | None = None
    ) -> RoleDetailProjection:
        """Build one generic ``RoleDetailProjection`` purely from RoleDefinition + runtime state."""
        role, state = self._state(role_id)
        health, degraded, missing, provenance = self._merge_enforcer_health(role, state, enforcer)
        ms = role.model_settings
        effective_settings = state.turn_settings or EffectiveRoleSettings(
            provider=ms.provider,
            model=ms.model,
            effort=ms.effort,
            service_tier=ms.service_tier,
            harness=ms.harness,
            source="role_definition",
        )
        has_active_turn = state.active_turn_id is not None
        owned = tuple(c for c in self._children.values() if c.parent_role_id == role.role_id)
        return RoleDetailProjection(
            role_id=role.role_id,
            display_name=role.display_name,
            drawer_group=role.drawer_group,
            drawer_placement=drawer_placement_for_group(role.drawer_group),
            drawer_shortcut=drawer_shortcut_for_group(role.drawer_group),
            purpose=role.purpose,
            definition_digest=role.content_digest(),
            live_state=state.live_state,
            health_state=health,
            degraded_reasons=degraded,
            transitions=tuple(state.transitions),
            wake_reason=state.wake_reason,
            armed_wakes=tuple(state.armed_wakes),
            context_budget_tokens=role.context_budget_tokens,
            context_provenance=provenance,
            declared_skills=role.skills,
            skills_used=tuple(state.skills_used),
            missing_skills=missing,
            active_grants=self._summarize_grants(role, enforcer),
            effective_settings=effective_settings,
            failures=tuple(state.failures),
            history=tuple(state.history),
            valid_actions=_compute_valid_actions(role, state.live_state, has_active_turn=has_active_turn),
            parent_role_id=state.parent_role_id,
            owned_children=owned,
            direct_replies=tuple(state.direct_replies),
            handoffs_to_core=tuple(state.handoffs_to_core),
            has_active_turn=has_active_turn,
            active_turn_id=state.active_turn_id,
        )

    def project_drawers(
        self, *, enforcer: RoleRuntimeEnforcer | None = None, role_ids: Iterable[str] | None = None
    ) -> DrawerSnapshot:
        """Partition all projected roles strictly into primary, F2 right, and F3 left drawers."""
        ids = tuple(role.role_id for role in self._registry.all_roles()) if role_ids is None else tuple(role_ids)
        buckets: dict[DrawerGroup, list[RoleDetailProjection]] = {
            DrawerGroup.PRIMARY: [],
            DrawerGroup.SIDE_AGENT: [],
            DrawerGroup.SUBAGENT: [],
        }
        for rid in ids:
            proj = self.project_role(rid, enforcer=enforcer)
            buckets[proj.drawer_group].append(proj)
        return DrawerSnapshot(
            primary=tuple(buckets[DrawerGroup.PRIMARY]),
            right_drawer_f2=tuple(buckets[DrawerGroup.SIDE_AGENT]),
            left_drawer_f3=tuple(buckets[DrawerGroup.SUBAGENT]),
        )
