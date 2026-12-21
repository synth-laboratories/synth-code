"""Runtime decision receipts, health enums, and PermissionEnforcer grant provisioning (SUB-596)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Generic, TypeVar

from ..plugin_runtime.permissions import (
    BudgetLimit,
    ComputeExposure,
    ConsentPreview,
    DecisionReceipt,
    DispatchRequest,
    GrantBinding,
    NetworkPolicy,
    PermissionEnforcer,
    PermissionScope,
    PolicyExtension,
    RuntimeGrant,
    build_consent_preview,
)
from .schema import (
    COMPUTE_SUBMIT_TOOLS,
    POLICY_EDIT_TOOLS,
    RoleDefinition,
    RoleDefinitionError,
    RoleErrorCode,
)

__all__ = (
    "ACTION_CONTEXT_READ",
    "ACTION_MESSAGE",
    "ACTION_TOOL",
    "ReconnectReport",
    "RoleActionReceipt",
    "RoleDecisionCode",
    "RoleDelegationReceipt",
    "RoleDispatchResult",
    "RoleGrantBundle",
    "RoleHealthState",
    "SkillStatus",
    "SourceStatus",
    "build_role_narrowing_policy",
    "build_role_permission_scope",
    "provision_role_grant",
)

T = TypeVar("T")

ACTION_TOOL = "role.tool_call"
ACTION_MESSAGE = "role.message"
ACTION_CONTEXT_READ = "role.context_read"


class RoleDecisionCode(StrEnum):
    """Typed enforcement decision codes for role boundary checks."""

    ALLOWED = "allowed"
    DENIED_TOOL_EXPLICITLY_DENIED = "denied_tool_explicitly_denied"
    DENIED_TOOL_NOT_ALLOWED = "denied_tool_not_allowed"
    DENIED_POLICY_EDIT_FORBIDDEN = "denied_policy_edit_forbidden"
    DENIED_COMPUTE_FORBIDDEN = "denied_compute_forbidden"
    DENIED_MESSAGE_TARGET_FORBIDDEN = "denied_message_target_forbidden"
    DENIED_SOURCE_NOT_DECLARED = "denied_source_not_declared"
    DENIED_SOURCE_REVOKED = "denied_source_revoked"
    DENIED_MISSING_SKILL = "denied_missing_skill"
    DENIED_PERMISSION_ENFORCER = "denied_permission_enforcer"
    DENIED_DELEGATION_FORBIDDEN = "denied_delegation_forbidden"
    DENIED_DELEGATION_LIMIT_EXCEEDED = "denied_delegation_limit_exceeded"
    DENIED_DELEGATION_DEPTH_EXCEEDED = "denied_delegation_depth_exceeded"
    DENIED_CHILD_ROLE_FORBIDDEN = "denied_child_role_forbidden"


class RoleHealthState(StrEnum):
    """Explicit runtime health state for a role; never masks missing skills or revoked sources."""

    HEALTHY = "healthy"
    DEGRADED_MISSING_SKILL = "degraded_missing_skill"
    DEGRADED_REVOKED_SOURCE = "degraded_revoked_source"
    REFUSED = "refused"


class SkillStatus(StrEnum):
    """Observed status of a skill declared by a role."""

    AVAILABLE = "available"
    MISSING = "missing"
    UNVERIFIED = "unverified"


class SourceStatus(StrEnum):
    """Observed status of a context source declared by a role."""

    ACTIVE = "active"
    STALE = "stale"
    REVOKED = "revoked"
    MISSING = "missing"


@dataclass(frozen=True, slots=True)
class RoleActionReceipt:
    """Immutable decision receipt for a role boundary check (tool, message, context read)."""

    receipt_id: str
    dispatch_id: str
    role_id: str
    action: str
    target: str
    allowed: bool
    code: RoleDecisionCode
    detail: str
    external_effect_executed: bool
    charged_usd_micros: int
    timestamp_s: float
    permission_receipt: DecisionReceipt | None = None

    def __post_init__(self) -> None:
        if not self.allowed and (self.external_effect_executed or self.charged_usd_micros != 0):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "Denied RoleActionReceipt cannot record an executed external effect or charge",
                role_id=self.role_id,
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "receipt_id": self.receipt_id,
            "dispatch_id": self.dispatch_id,
            "role_id": self.role_id,
            "action": self.action,
            "target": self.target,
            "allowed": self.allowed,
            "code": self.code.value,
            "detail": self.detail,
            "external_effect_executed": self.external_effect_executed,
            "charged_usd_micros": self.charged_usd_micros,
            "timestamp_s": self.timestamp_s,
            "permission_code": (
                self.permission_receipt.code.value if self.permission_receipt is not None else None
            ),
            "permission_receipt_id": (
                self.permission_receipt.receipt_id if self.permission_receipt is not None else None
            ),
        }


@dataclass(frozen=True, slots=True)
class RoleDispatchResult(Generic[T]):
    """Outcome of one role-enforced dispatch."""

    receipt: RoleActionReceipt
    value: T | None = None


@dataclass(frozen=True, slots=True)
class RoleDelegationReceipt:
    """Typed boundary receipt for checking delegation limits from parent role to child role."""

    parent_role_id: str
    child_role_id: str
    allowed: bool
    code: RoleDecisionCode
    detail: str
    current_depth: int
    active_children_count: int
    total_children_count: int


@dataclass(frozen=True, slots=True)
class RoleGrantBundle:
    """Grants provisioned on ``PermissionEnforcer`` for a role's declared actions."""

    role_id: str
    package_id: str
    package_revision: str
    project_root: str
    session_id: str
    tool_grant: RuntimeGrant
    message_grant: RuntimeGrant
    context_grant: RuntimeGrant
    previews: Mapping[str, ConsentPreview]


@dataclass(frozen=True, slots=True)
class ReconnectReport:
    """Explicit state reconciliation receipt when a client or session reconnects."""

    role_id: str
    display_name: str
    definition_digest: str
    previous_health: RoleHealthState
    current_health: RoleHealthState
    missing_skills: tuple[str, ...]
    revoked_sources: tuple[str, ...]
    stale_sources: tuple[str, ...]
    restored_sources: tuple[str, ...]
    degraded_reasons: tuple[str, ...]
    identity_preserved: bool = True


def build_role_permission_scope(
    role: RoleDefinition,
    *,
    project_root: str,
    max_spend_usd_micros: int = 0,
    max_calls: int | None = None,
    max_tokens: int | None = None,
    compute_override: ComputeExposure | None = None,
) -> PermissionScope:
    """Derive the exact narrow ``PermissionScope`` authorized by a ``RoleDefinition``."""
    effective_tools = frozenset(t for t in role.allowed_tools if t not in role.denied_tools)
    write_roots = frozenset({project_root}) if role.lifecycle.workspace_write else frozenset()
    if role.lifecycle.allow_compute_submit:
        compute = compute_override or ComputeExposure(
            enabled=True,
            allow_subprocess=True,
            max_concurrent_jobs=2,
            max_seeds=12,
            max_steps=1200,
        )
    else:
        compute = ComputeExposure(enabled=False)
    return PermissionScope(
        read_roots=frozenset({project_root}),
        write_roots=write_roots,
        network=NetworkPolicy(enabled=False),
        secret_refs=frozenset(),
        tools=effective_tools,
        message_recipients=frozenset(role.message_targets),
        compute=compute,
        budget=BudgetLimit(
            max_spend_usd_micros=max_spend_usd_micros,
            max_calls=max_calls,
            max_tokens=max_tokens,
        ),
    )


def build_role_narrowing_policy(role: RoleDefinition) -> PolicyExtension:
    """Create a narrow-only ``PolicyExtension`` enforcing ``RoleDefinition`` ceilings."""
    allowed_tools = frozenset(t for t in role.allowed_tools if t not in role.denied_tools)
    allowed_recipients = frozenset(role.message_targets)

    def _narrow(grant: RuntimeGrant, _request: DispatchRequest | None) -> PermissionScope:
        if grant.binding.role != role.role_id:
            return grant.scope
        narrowed_tools = grant.scope.tools & allowed_tools
        if not role.lifecycle.allow_policy_edit:
            narrowed_tools = narrowed_tools - POLICY_EDIT_TOOLS
        if not role.lifecycle.allow_compute_submit:
            narrowed_tools = narrowed_tools - COMPUTE_SUBMIT_TOOLS
        narrowed_writes = (
            grant.scope.write_roots if role.lifecycle.workspace_write else frozenset()
        )
        narrowed_compute = (
            grant.scope.compute
            if role.lifecycle.allow_compute_submit
            else ComputeExposure(enabled=False)
        )
        narrowed_recipients = grant.scope.message_recipients & allowed_recipients
        return PermissionScope(
            read_roots=grant.scope.read_roots,
            write_roots=narrowed_writes,
            network=grant.scope.network,
            secret_refs=grant.scope.secret_refs,
            tools=narrowed_tools,
            message_recipients=narrowed_recipients,
            compute=narrowed_compute,
            budget=grant.scope.budget,
        )

    return PolicyExtension(policy_id=f"role-policy:{role.role_id}", narrow=_narrow)


def provision_role_grant(
    enforcer: PermissionEnforcer,
    role: RoleDefinition,
    *,
    package_id: str,
    package_revision: str,
    project_root: str,
    session_id: str,
    approved_by: str,
    max_spend_usd_micros: int = 0,
    max_calls: int | None = None,
    max_tokens: int | None = None,
) -> RoleGrantBundle:
    """Register consent-bound tool, message, and context-read grants for ``role``."""
    scope = build_role_permission_scope(
        role,
        project_root=project_root,
        max_spend_usd_micros=max_spend_usd_micros,
        max_calls=max_calls,
        max_tokens=max_tokens,
    )
    enforcer.register_policy_extension(build_role_narrowing_policy(role))
    enforcer.set_active_package_revision(package_id, package_revision)

    grants: dict[str, RuntimeGrant] = {}
    previews: dict[str, ConsentPreview] = {}
    for action in (ACTION_TOOL, ACTION_MESSAGE, ACTION_CONTEXT_READ):
        binding = GrantBinding(
            package_id=package_id,
            package_revision=package_revision,
            project_root=project_root,
            role=role.role_id,
            session_id=session_id,
            action=action,
        )
        preview = build_consent_preview(binding, scope)
        grant = RuntimeGrant(
            grant_id=f"grant-{role.role_id}-{action.split('.')[-1]}-{uuid.uuid4().hex[:8]}",
            binding=binding,
            scope=scope,
            consent_digest=preview.preview_digest,
            approved_by=approved_by,
        )
        enforcer.register_grant(grant, preview=preview)
        grants[action] = grant
        previews[action] = preview

    return RoleGrantBundle(
        role_id=role.role_id,
        package_id=package_id,
        package_revision=package_revision,
        project_root=project_root,
        session_id=session_id,
        tool_grant=grants[ACTION_TOOL],
        message_grant=grants[ACTION_MESSAGE],
        context_grant=grants[ACTION_CONTEXT_READ],
        previews=previews,
    )
