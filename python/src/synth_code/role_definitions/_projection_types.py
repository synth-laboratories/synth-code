"""Immutable projection records, enums, and strict F2/F3 DrawerSnapshot (SUB-596)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .runtime import RoleHealthState, SkillStatus, SourceStatus
from .schema import DrawerGroup, DrawerPlacement, RoleDefinitionError, RoleErrorCode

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
    "SkillUsageRecord",
    "StateTransitionRecord",
    "WakeReasonRecord",
)


class RoleLiveState(StrEnum):
    """Authoritative runtime lifecycle state for any role."""

    READY = "ready"
    RUNNING = "running"
    WAITING_DECISION = "waiting_decision"
    AWAITING_APPROVAL = "awaiting_approval"
    STOPPING = "stopping"
    DEGRADED = "degraded"
    REFUSED = "refused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    CLOSED = "closed"


class RoleAction(StrEnum):
    """Data-driven UI/client actions allowed for a role in its current state."""

    MESSAGE = "message"
    OPEN_SESSION = "open_session"
    CANCEL = "cancel"
    RESUME = "resume"


class CoreHandoffDisposition(StrEnum):
    """Distinguishes handoff delivery from whether Core actually used or deferred the result."""

    UNACKNOWLEDGED = "unacknowledged"
    USED = "used"
    DEFERRED = "deferred"


@dataclass(frozen=True, slots=True)
class StateTransitionRecord:
    seq: int
    from_state: RoleLiveState
    to_state: RoleLiveState
    reason: str
    at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "from_state": self.from_state.value,
            "to_state": self.to_state.value,
            "reason": self.reason,
            "at": self.at,
        }


@dataclass(frozen=True, slots=True)
class WakeReasonRecord:
    trigger: str
    kind: str
    key: str
    accepted: bool
    reason: str
    seq: int
    at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger,
            "kind": self.kind,
            "key": self.key,
            "accepted": self.accepted,
            "reason": self.reason,
            "seq": self.seq,
            "at": self.at,
        }


@dataclass(frozen=True, slots=True)
class ContextProvenanceRecord:
    source_id: str
    status: SourceStatus
    cursor: str | None = None
    revision: str | None = None
    tokens_used: int | None = None
    reason: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "status": self.status.value,
            "cursor": self.cursor,
            "revision": self.revision,
            "tokens_used": self.tokens_used,
            "reason": self.reason,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class SkillUsageRecord:
    skill_id: str
    status: SkillStatus
    turn_id: str | None = None
    used_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "status": self.status.value,
            "turn_id": self.turn_id,
            "used_at": self.used_at,
        }


@dataclass(frozen=True, slots=True)
class RoleGrantSummary:
    grant_id: str
    package_id: str
    package_revision: str
    action: str
    tools: tuple[str, ...]
    message_recipients: tuple[str, ...]
    workspace_write: bool
    compute_enabled: bool
    revoked: bool = False
    revocation_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "package_id": self.package_id,
            "package_revision": self.package_revision,
            "action": self.action,
            "tools": list(self.tools),
            "message_recipients": list(self.message_recipients),
            "workspace_write": self.workspace_write,
            "compute_enabled": self.compute_enabled,
            "revoked": self.revoked,
            "revocation_reason": self.revocation_reason,
        }


@dataclass(frozen=True, slots=True)
class EffectiveRoleSettings:
    provider: str | None
    model: str | None
    effort: str | None
    service_tier: str
    harness: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "service_tier": self.service_tier,
            "harness": self.harness,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class RoleFailureRecord:
    code: str
    message: str
    receipt_id: str | None = None
    seq: int = 0
    at: str | None = None
    recoverable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "receipt_id": self.receipt_id,
            "seq": self.seq,
            "at": self.at,
            "recoverable": self.recoverable,
        }


@dataclass(frozen=True, slots=True)
class RoleHistoryEntry:
    seq: int
    kind: str
    label: str
    at: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "label": self.label,
            "at": self.at,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ChildOwnershipRecord:
    child_id: str
    child_role_id: str
    parent_role_id: str
    drawer_group: DrawerGroup
    live_state: RoleLiveState
    assignment: str
    opened_at: str | None = None
    closed_at: str | None = None
    result_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "child_id": self.child_id,
            "child_role_id": self.child_role_id,
            "parent_role_id": self.parent_role_id,
            "drawer_group": self.drawer_group.value,
            "live_state": self.live_state.value,
            "assignment": self.assignment,
            "opened_at": self.opened_at,
            "closed_at": self.closed_at,
            "result_summary": self.result_summary,
        }


@dataclass(frozen=True, slots=True)
class DirectReplyRecord:
    reply_id: str
    sender_role_id: str
    recipient_role_id: str
    summary: str
    seq: int
    at: str | None = None
    delivered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply_id": self.reply_id,
            "sender_role_id": self.sender_role_id,
            "recipient_role_id": self.recipient_role_id,
            "summary": self.summary,
            "seq": self.seq,
            "at": self.at,
            "delivered": self.delivered,
        }


@dataclass(frozen=True, slots=True)
class HandoffRecord:
    handoff_id: str
    from_role_id: str
    to_role_id: str
    summary: str
    seq: int
    sent_at: str | None = None
    delivered_to_core: bool = False
    delivered_seq: int | None = None
    core_turn_id: str | None = None
    core_disposition: CoreHandoffDisposition = CoreHandoffDisposition.UNACKNOWLEDGED
    disposition_note: str | None = None
    disposition_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.handoff_id,
            "from_role_id": self.from_role_id,
            "to_role_id": self.to_role_id,
            "summary": self.summary,
            "seq": self.seq,
            "sent_at": self.sent_at,
            "delivered_to_core": self.delivered_to_core,
            "delivered_seq": self.delivered_seq,
            "core_turn_id": self.core_turn_id,
            "core_disposition": self.core_disposition.value,
            "disposition_note": self.disposition_note,
            "disposition_at": self.disposition_at,
        }


@dataclass(frozen=True, slots=True)
class RoleDetailProjection:
    """Generic data-driven detail projection rendered identically by Swift, TUI, Rex, and pill."""

    role_id: str
    display_name: str
    drawer_group: DrawerGroup
    drawer_placement: DrawerPlacement
    drawer_shortcut: str | None
    purpose: str
    definition_digest: str
    live_state: RoleLiveState
    health_state: RoleHealthState
    degraded_reasons: tuple[str, ...]
    transitions: tuple[StateTransitionRecord, ...]
    wake_reason: WakeReasonRecord | None
    armed_wakes: tuple[str, ...]
    context_budget_tokens: int
    context_provenance: tuple[ContextProvenanceRecord, ...]
    declared_skills: tuple[str, ...]
    skills_used: tuple[SkillUsageRecord, ...]
    missing_skills: tuple[str, ...]
    active_grants: tuple[RoleGrantSummary, ...]
    effective_settings: EffectiveRoleSettings
    failures: tuple[RoleFailureRecord, ...]
    history: tuple[RoleHistoryEntry, ...]
    valid_actions: tuple[RoleAction, ...]
    parent_role_id: str | None
    owned_children: tuple[ChildOwnershipRecord, ...]
    direct_replies: tuple[DirectReplyRecord, ...]
    handoffs_to_core: tuple[HandoffRecord, ...]
    has_active_turn: bool
    active_turn_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "display_name": self.display_name,
            "drawer_group": self.drawer_group.value,
            "drawer_placement": self.drawer_placement.value,
            "drawer_shortcut": self.drawer_shortcut,
            "purpose": self.purpose,
            "definition_digest": self.definition_digest,
            "live_state": self.live_state.value,
            "health_state": self.health_state.value,
            "degraded_reasons": list(self.degraded_reasons),
            "transitions": [t.to_dict() for t in self.transitions],
            "wake_reason": self.wake_reason.to_dict() if self.wake_reason is not None else None,
            "armed_wakes": list(self.armed_wakes),
            "context_budget_tokens": self.context_budget_tokens,
            "context_provenance": [c.to_dict() for c in self.context_provenance],
            "declared_skills": list(self.declared_skills),
            "skills_used": [s.to_dict() for s in self.skills_used],
            "missing_skills": list(self.missing_skills),
            "active_grants": [g.to_dict() for g in self.active_grants],
            "effective_settings": self.effective_settings.to_dict(),
            "failures": [f.to_dict() for f in self.failures],
            "history": [h.to_dict() for h in self.history],
            "valid_actions": [a.value for a in self.valid_actions],
            "parent_role_id": self.parent_role_id,
            "owned_children": [c.to_dict() for c in self.owned_children],
            "direct_replies": [r.to_dict() for r in self.direct_replies],
            "handoffs_to_core": [h.to_dict() for h in self.handoffs_to_core],
            "has_active_turn": self.has_active_turn,
            "active_turn_id": self.active_turn_id,
        }


@dataclass(frozen=True, slots=True)
class DrawerSnapshot:
    """Strictly partitioned drawer view: F2/right for side agents, F3/left for subagents."""

    primary: tuple[RoleDetailProjection, ...]
    right_drawer_f2: tuple[RoleDetailProjection, ...]
    left_drawer_f3: tuple[RoleDetailProjection, ...]

    def __post_init__(self) -> None:
        for role in self.primary:
            if role.drawer_group is not DrawerGroup.PRIMARY:
                raise RoleDefinitionError(
                    RoleErrorCode.INVALID_FIELD,
                    f"primary slot cannot contain drawer_group={role.drawer_group.value}",
                    role_id=role.role_id,
                )
        for role in self.right_drawer_f2:
            if role.drawer_group is not DrawerGroup.SIDE_AGENT:
                raise RoleDefinitionError(
                    RoleErrorCode.INVALID_FIELD,
                    f"F2 right drawer strictly holds side_agent roles, got {role.drawer_group.value}",
                    role_id=role.role_id,
                )
        for role in self.left_drawer_f3:
            if role.drawer_group is not DrawerGroup.SUBAGENT:
                raise RoleDefinitionError(
                    RoleErrorCode.INVALID_FIELD,
                    f"F3 left drawer strictly holds subagent roles, got {role.drawer_group.value}",
                    role_id=role.role_id,
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary": [r.to_dict() for r in self.primary],
            "right_drawer_f2": [r.to_dict() for r in self.right_drawer_f2],
            "left_drawer_f3": [r.to_dict() for r in self.left_drawer_f3],
        }
