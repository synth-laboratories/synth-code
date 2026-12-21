"""Runtime enforcement for declarative roles integrated with PermissionEnforcer (SUB-596)."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Collection, Mapping
from typing import TypeVar

from ..plugin_runtime.permissions import (
    ComputeExposure,
    DecisionReceipt,
    DispatchChannel,
    DispatchRequest,
    PermissionEnforcer,
)
from ._runtime_contracts import (
    ACTION_CONTEXT_READ,
    ACTION_MESSAGE,
    ACTION_TOOL,
    ReconnectReport,
    RoleActionReceipt,
    RoleDecisionCode,
    RoleDelegationReceipt,
    RoleDispatchResult,
    RoleGrantBundle,
    RoleHealthState,
    SkillStatus,
    SourceStatus,
    build_role_narrowing_policy,
    build_role_permission_scope,
    provision_role_grant,
)
from .loader import RoleRegistry
from .schema import COMPUTE_SUBMIT_TOOLS, POLICY_EDIT_TOOLS, RoleDefinition

__all__ = (
    "ReconnectReport",
    "RoleActionReceipt",
    "RoleDecisionCode",
    "RoleDelegationReceipt",
    "RoleDispatchResult",
    "RoleGrantBundle",
    "RoleHealthState",
    "RoleRuntimeEnforcer",
    "SkillStatus",
    "SourceStatus",
    "build_role_narrowing_policy",
    "build_role_permission_scope",
    "provision_role_grant",
)

T = TypeVar("T")


class RoleRuntimeEnforcer:
    """Enforces ``RoleDefinition`` boundaries + ``PermissionEnforcer`` grants + health state."""

    def __init__(
        self,
        registry: RoleRegistry,
        permission_enforcer: PermissionEnforcer,
        *,
        package_id: str,
        package_revision: str,
        project_root: str,
        session_id: str,
    ) -> None:
        self._registry = registry
        self._permissions = permission_enforcer
        self._package_id = package_id
        self._package_revision = package_revision
        self._project_root = project_root
        self._session_id = session_id
        self._bundles: dict[str, RoleGrantBundle] = {}
        self._health: dict[str, RoleHealthState] = {}
        self._skill_status: dict[str, dict[str, SkillStatus]] = {}
        self._source_status: dict[str, dict[str, SourceStatus]] = {}
        self._source_reasons: dict[str, dict[str, str]] = {}
        self._receipts: list[RoleActionReceipt] = []

    @property
    def registry(self) -> RoleRegistry:
        return self._registry

    @property
    def permission_enforcer(self) -> PermissionEnforcer:
        return self._permissions

    @property
    def receipts(self) -> tuple[RoleActionReceipt, ...]:
        return tuple(self._receipts)

    def provision_role(
        self,
        role_id: str,
        *,
        approved_by: str,
        available_skills: Collection[str] | None = None,
        active_sources: Collection[str] | None = None,
        max_spend_usd_micros: int = 0,
        max_calls: int | None = None,
        max_tokens: int | None = None,
    ) -> RoleGrantBundle:
        """Provision runtime grants and initialize skill/source health for one registered role."""
        role = self._registry.get(role_id)
        bundle = provision_role_grant(
            self._permissions,
            role,
            package_id=self._package_id,
            package_revision=self._package_revision,
            project_root=self._project_root,
            session_id=self._session_id,
            approved_by=approved_by,
            max_spend_usd_micros=max_spend_usd_micros,
            max_calls=max_calls,
            max_tokens=max_tokens,
        )
        self._bundles[role.role_id] = bundle
        self._init_role_health(role, available_skills=available_skills, active_sources=active_sources)
        return bundle

    def _init_role_health(
        self,
        role: RoleDefinition,
        *,
        available_skills: Collection[str] | None,
        active_sources: Collection[str] | None,
    ) -> None:
        avail_skills = set(role.skills) if available_skills is None else set(available_skills)
        avail_sources = (
            set(role.context_sources) if active_sources is None else set(active_sources)
        )
        self._skill_status[role.role_id] = {
            skill: (SkillStatus.AVAILABLE if skill in avail_skills else SkillStatus.MISSING)
            for skill in role.skills
        }
        self._source_status[role.role_id] = {
            src: (SourceStatus.ACTIVE if src in avail_sources else SourceStatus.MISSING)
            for src in role.context_sources
        }
        self._source_reasons[role.role_id] = {}
        self._recompute_health(role.role_id)

    def _recompute_health(self, role_id: str) -> RoleHealthState:
        sources = self._source_status.get(role_id, {})
        skills = self._skill_status.get(role_id, {})
        if any(status is SourceStatus.REVOKED for status in sources.values()):
            health = RoleHealthState.DEGRADED_REVOKED_SOURCE
        elif any(status is SkillStatus.MISSING for status in skills.values()):
            health = RoleHealthState.DEGRADED_MISSING_SKILL
        else:
            health = RoleHealthState.HEALTHY
        self._health[role_id] = health
        return health

    def health_state(self, role_id: str) -> RoleHealthState:
        role = self._registry.get(role_id)
        return self._health.get(role.role_id, RoleHealthState.HEALTHY)

    def missing_skills(self, role_id: str) -> tuple[str, ...]:
        role = self._registry.get(role_id)
        statuses = self._skill_status.get(role.role_id, {})
        return tuple(s for s in role.skills if statuses.get(s) is SkillStatus.MISSING)

    def source_statuses(self, role_id: str) -> dict[str, SourceStatus]:
        role = self._registry.get(role_id)
        existing = self._source_status.get(role.role_id)
        if existing is None:
            return {src: SourceStatus.ACTIVE for src in role.context_sources}
        return dict(existing)

    def degraded_reasons(self, role_id: str) -> tuple[str, ...]:
        role = self._registry.get(role_id)
        reasons: list[str] = [f"missing_skill:{s}" for s in self.missing_skills(role.role_id)]
        statuses = self._source_status.get(role.role_id, {})
        src_reasons = self._source_reasons.get(role.role_id, {})
        for src in role.context_sources:
            if statuses.get(src) is SourceStatus.REVOKED:
                extra = src_reasons.get(src)
                reasons.append(f"revoked_source:{src}" + (f" ({extra})" if extra else ""))
        return tuple(reasons)

    def verify_skills(
        self, role_id: str, available_skills: Collection[str]
    ) -> tuple[RoleHealthState, tuple[str, ...]]:
        """Verify all declared skills for ``role_id``; missing skills degrade explicitly."""
        role = self._registry.get(role_id)
        available = set(available_skills)
        self._skill_status[role.role_id] = {
            skill: (SkillStatus.AVAILABLE if skill in available else SkillStatus.MISSING)
            for skill in role.skills
        }
        health = self._recompute_health(role.role_id)
        return health, self.missing_skills(role.role_id)

    def reconcile_on_reconnect(
        self,
        role_id: str,
        *,
        available_skills: Collection[str] | None = None,
        active_sources: Collection[str] | None = None,
        revoked_sources: Collection[str] = (),
        stale_sources: Collection[str] = (),
        reason_by_source: Mapping[str, str] | None = None,
    ) -> ReconnectReport:
        """Reconcile skill and context-source availability on reconnect without losing identity."""
        role = self._registry.get(role_id)
        previous_health = self.health_state(role.role_id)
        if available_skills is not None:
            avail_set = set(available_skills)
            self._skill_status[role.role_id] = {
                skill: (SkillStatus.AVAILABLE if skill in avail_set else SkillStatus.MISSING)
                for skill in role.skills
            }
        prev_sources = dict(self._source_status.get(role.role_id, {}))
        revoked_set = set(revoked_sources)
        stale_set = set(stale_sources)
        active_set = (
            set(role.context_sources) - revoked_set - stale_set
            if active_sources is None
            else set(active_sources)
        )
        updated_sources: dict[str, SourceStatus] = {}
        reasons = dict(self._source_reasons.get(role.role_id, {}))
        restored: list[str] = []
        for src in role.context_sources:
            if src in revoked_set:
                updated_sources[src] = SourceStatus.REVOKED
                reasons[src] = (
                    reason_by_source[src]
                    if reason_by_source and src in reason_by_source
                    else reasons.get(src, "source_revoked_on_reconnect")
                )
            elif src in stale_set:
                updated_sources[src] = SourceStatus.STALE
                reasons.pop(src, None)
            elif src in active_set:
                if prev_sources.get(src) in {SourceStatus.REVOKED, SourceStatus.STALE, SourceStatus.MISSING}:
                    restored.append(src)
                updated_sources[src] = SourceStatus.ACTIVE
                reasons.pop(src, None)
            else:
                updated_sources[src] = SourceStatus.MISSING
                reasons[src] = (
                    reason_by_source[src]
                    if reason_by_source and src in reason_by_source
                    else "source_unavailable_on_reconnect"
                )
        self._source_status[role.role_id] = updated_sources
        self._source_reasons[role.role_id] = reasons
        current_health = self._recompute_health(role.role_id)
        return ReconnectReport(
            role_id=role.role_id,
            display_name=role.display_name,
            definition_digest=role.content_digest(),
            previous_health=previous_health,
            current_health=current_health,
            missing_skills=self.missing_skills(role.role_id),
            revoked_sources=tuple(
                s for s in role.context_sources if updated_sources.get(s) is SourceStatus.REVOKED
            ),
            stale_sources=tuple(
                s for s in role.context_sources if updated_sources.get(s) is SourceStatus.STALE
            ),
            restored_sources=tuple(restored),
            degraded_reasons=self.degraded_reasons(role.role_id),
            identity_preserved=True,
        )

    def _deny(
        self,
        *,
        dispatch_id: str,
        role_id: str,
        action: str,
        target: str,
        code: RoleDecisionCode,
        detail: str,
        now_s: float | None,
        permission_receipt: DecisionReceipt | None = None,
    ) -> RoleActionReceipt:
        receipt = RoleActionReceipt(
            receipt_id=f"rdec-{uuid.uuid4().hex[:12]}",
            dispatch_id=dispatch_id,
            role_id=role_id,
            action=action,
            target=target,
            allowed=False,
            code=code,
            detail=detail,
            external_effect_executed=False,
            charged_usd_micros=0,
            timestamp_s=time.time() if now_s is None else now_s,
            permission_receipt=permission_receipt,
        )
        self._receipts.append(receipt)
        return receipt

    def _finish_permission_dispatch(
        self,
        *,
        request: DispatchRequest,
        effect: Callable[[], T],
        target: str,
        allow_detail: str,
        now_s: float | None,
    ) -> RoleDispatchResult[T]:
        perm_result = self._permissions.dispatch(request, effect, now_s=now_s)
        if not perm_result.receipt.allowed:
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=request.dispatch_id,
                    role_id=request.role,
                    action=request.action,
                    target=target,
                    code=RoleDecisionCode.DENIED_PERMISSION_ENFORCER,
                    detail=perm_result.receipt.detail,
                    now_s=now_s,
                    permission_receipt=perm_result.receipt,
                )
            )
        receipt = RoleActionReceipt(
            receipt_id=f"rdec-{uuid.uuid4().hex[:12]}",
            dispatch_id=request.dispatch_id,
            role_id=request.role,
            action=request.action,
            target=target,
            allowed=True,
            code=RoleDecisionCode.ALLOWED,
            detail=allow_detail,
            external_effect_executed=perm_result.receipt.external_effect_executed,
            charged_usd_micros=perm_result.receipt.charged_usd_micros,
            timestamp_s=perm_result.receipt.timestamp_s,
            permission_receipt=perm_result.receipt,
        )
        self._receipts.append(receipt)
        return RoleDispatchResult(receipt=receipt, value=perm_result.value)

    def dispatch_tool(
        self,
        role_id: str,
        tool_name: str,
        effect: Callable[[], T],
        *,
        dispatch_id: str | None = None,
        read_paths: tuple[str, ...] = (),
        write_paths: tuple[str, ...] = (),
        requested_compute: ComputeExposure | None = None,
        required_skill: str | None = None,
        channel: DispatchChannel = DispatchChannel.TOOL_CALL,
        estimated_spend_usd_micros: int = 0,
        estimated_tokens: int = 0,
        now_s: float | None = None,
    ) -> RoleDispatchResult[T]:
        """Enforce role tool/edit/compute/skill boundaries and PermissionEnforcer grants."""
        role = self._registry.get(role_id)
        did = dispatch_id or f"disp-{uuid.uuid4().hex[:12]}"
        if required_skill is not None:
            skill_map = self._skill_status.get(role.role_id, {})
            if required_skill not in role.skills or skill_map.get(required_skill) is SkillStatus.MISSING:
                return RoleDispatchResult(
                    receipt=self._deny(
                        dispatch_id=did,
                        role_id=role.role_id,
                        action=ACTION_TOOL,
                        target=tool_name,
                        code=RoleDecisionCode.DENIED_MISSING_SKILL,
                        detail=f"Required skill {required_skill!r} is missing for role {role.role_id!r}",
                        now_s=now_s,
                    )
                )
        if not role.lifecycle.allow_policy_edit and (tool_name in POLICY_EDIT_TOOLS or write_paths):
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=did,
                    role_id=role.role_id,
                    action=ACTION_TOOL,
                    target=tool_name,
                    code=RoleDecisionCode.DENIED_POLICY_EDIT_FORBIDDEN,
                    detail=f"Role {role.role_id!r} cannot perform policy/file edit via {tool_name!r}",
                    now_s=now_s,
                )
            )
        if not role.lifecycle.allow_compute_submit and (
            tool_name in COMPUTE_SUBMIT_TOOLS
            or (requested_compute is not None and requested_compute.enabled)
        ):
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=did,
                    role_id=role.role_id,
                    action=ACTION_TOOL,
                    target=tool_name,
                    code=RoleDecisionCode.DENIED_COMPUTE_FORBIDDEN,
                    detail=f"Role {role.role_id!r} cannot submit compute/jobs via {tool_name!r}",
                    now_s=now_s,
                )
            )
        if tool_name in role.denied_tools:
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=did,
                    role_id=role.role_id,
                    action=ACTION_TOOL,
                    target=tool_name,
                    code=RoleDecisionCode.DENIED_TOOL_EXPLICITLY_DENIED,
                    detail=f"Tool {tool_name!r} is explicitly denied for role {role.role_id!r}",
                    now_s=now_s,
                )
            )
        if tool_name not in role.allowed_tools:
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=did,
                    role_id=role.role_id,
                    action=ACTION_TOOL,
                    target=tool_name,
                    code=RoleDecisionCode.DENIED_TOOL_NOT_ALLOWED,
                    detail=f"Tool {tool_name!r} is not in allowed_tools for role {role.role_id!r}",
                    now_s=now_s,
                )
            )
        bundle = self._bundles.get(role.role_id)
        request = DispatchRequest(
            dispatch_id=did,
            channel=channel,
            package_id=self._package_id,
            package_revision=self._package_revision,
            project_root=self._project_root,
            role=role.role_id,
            session_id=self._session_id,
            action=ACTION_TOOL,
            grant_id=bundle.tool_grant.grant_id if bundle is not None else None,
            read_paths=read_paths,
            write_paths=write_paths,
            tool_name=tool_name,
            requested_compute=requested_compute,
            estimated_spend_usd_micros=estimated_spend_usd_micros,
            estimated_tokens=estimated_tokens,
        )
        return self._finish_permission_dispatch(
            request=request,
            effect=effect,
            target=tool_name,
            allow_detail=f"Allowed tool {tool_name!r} for role {role.role_id!r}",
            now_s=now_s,
        )

    def dispatch_message(
        self,
        role_id: str,
        recipient: str,
        effect: Callable[[], T],
        *,
        dispatch_id: str | None = None,
        channel: DispatchChannel = DispatchChannel.DIRECT,
        now_s: float | None = None,
    ) -> RoleDispatchResult[T]:
        """Enforce declared ``message_targets`` and PermissionEnforcer recipient grants."""
        role = self._registry.get(role_id)
        did = dispatch_id or f"msg-{uuid.uuid4().hex[:12]}"
        normalized_recipient = recipient.strip().lower()
        if normalized_recipient not in role.message_targets:
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=did,
                    role_id=role.role_id,
                    action=ACTION_MESSAGE,
                    target=normalized_recipient,
                    code=RoleDecisionCode.DENIED_MESSAGE_TARGET_FORBIDDEN,
                    detail=(
                        f"Role {role.role_id!r} cannot message {normalized_recipient!r}; "
                        f"allowed targets={list(role.message_targets)}"
                    ),
                    now_s=now_s,
                )
            )
        bundle = self._bundles.get(role.role_id)
        request = DispatchRequest(
            dispatch_id=did,
            channel=channel,
            package_id=self._package_id,
            package_revision=self._package_revision,
            project_root=self._project_root,
            role=role.role_id,
            session_id=self._session_id,
            action=ACTION_MESSAGE,
            grant_id=bundle.message_grant.grant_id if bundle is not None else None,
            message_recipient=normalized_recipient,
        )
        return self._finish_permission_dispatch(
            request=request,
            effect=effect,
            target=normalized_recipient,
            allow_detail=f"Allowed message from {role.role_id!r} to {normalized_recipient!r}",
            now_s=now_s,
        )

    def dispatch_context_read(
        self,
        role_id: str,
        source_id: str,
        effect: Callable[[], T],
        *,
        dispatch_id: str | None = None,
        read_paths: tuple[str, ...] = (),
        channel: DispatchChannel = DispatchChannel.DIRECT,
        now_s: float | None = None,
    ) -> RoleDispatchResult[T]:
        """Enforce declared ``context_sources``, revocation checks, and PermissionEnforcer grants."""
        role = self._registry.get(role_id)
        did = dispatch_id or f"ctx-{uuid.uuid4().hex[:12]}"
        if source_id not in role.context_sources:
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=did,
                    role_id=role.role_id,
                    action=ACTION_CONTEXT_READ,
                    target=source_id,
                    code=RoleDecisionCode.DENIED_SOURCE_NOT_DECLARED,
                    detail=f"Context source {source_id!r} is not declared for role {role.role_id!r}",
                    now_s=now_s,
                )
            )
        status = self._source_status.get(role.role_id, {}).get(source_id, SourceStatus.ACTIVE)
        if status is SourceStatus.REVOKED:
            reason = self._source_reasons.get(role.role_id, {}).get(source_id, "revoked")
            return RoleDispatchResult(
                receipt=self._deny(
                    dispatch_id=did,
                    role_id=role.role_id,
                    action=ACTION_CONTEXT_READ,
                    target=source_id,
                    code=RoleDecisionCode.DENIED_SOURCE_REVOKED,
                    detail=f"Context source {source_id!r} was revoked for role {role.role_id!r} ({reason})",
                    now_s=now_s,
                )
            )
        bundle = self._bundles.get(role.role_id)
        request = DispatchRequest(
            dispatch_id=did,
            channel=channel,
            package_id=self._package_id,
            package_revision=self._package_revision,
            project_root=self._project_root,
            role=role.role_id,
            session_id=self._session_id,
            action=ACTION_CONTEXT_READ,
            grant_id=bundle.context_grant.grant_id if bundle is not None else None,
            read_paths=read_paths,
        )
        return self._finish_permission_dispatch(
            request=request,
            effect=effect,
            target=source_id,
            allow_detail=f"Allowed context read of {source_id!r} for role {role.role_id!r}",
            now_s=now_s,
        )

    def validate_delegation(
        self,
        parent_role_id: str,
        child_role_id: str,
        *,
        current_depth: int,
        active_children_count: int,
        total_children_count: int,
    ) -> RoleDelegationReceipt:
        """Check delegation bounds declared on ``parent_role_id``."""
        parent = self._registry.get(parent_role_id)
        limits = parent.delegation_limits

        def _res(allowed: bool, code: RoleDecisionCode, detail: str) -> RoleDelegationReceipt:
            return RoleDelegationReceipt(
                parent_role_id=parent.role_id,
                child_role_id=child_role_id,
                allowed=allowed,
                code=code,
                detail=detail,
                current_depth=current_depth,
                active_children_count=active_children_count,
                total_children_count=total_children_count,
            )

        if not limits.can_delegate:
            return _res(
                False,
                RoleDecisionCode.DENIED_DELEGATION_FORBIDDEN,
                f"Role {parent.role_id!r} has can_delegate=False",
            )
        if current_depth + 1 > limits.max_depth:
            return _res(
                False,
                RoleDecisionCode.DENIED_DELEGATION_DEPTH_EXCEEDED,
                f"Depth {current_depth + 1} exceeds max_depth={limits.max_depth}",
            )
        if active_children_count + 1 > limits.max_concurrent_children:
            return _res(
                False,
                RoleDecisionCode.DENIED_DELEGATION_LIMIT_EXCEEDED,
                f"Active children {active_children_count + 1} exceeds max_concurrent_children={limits.max_concurrent_children}",
            )
        if total_children_count + 1 > limits.max_children:
            return _res(
                False,
                RoleDecisionCode.DENIED_DELEGATION_LIMIT_EXCEEDED,
                f"Total children {total_children_count + 1} exceeds max_children={limits.max_children}",
            )
        if limits.allowed_child_roles and child_role_id not in limits.allowed_child_roles:
            return _res(
                False,
                RoleDecisionCode.DENIED_CHILD_ROLE_FORBIDDEN,
                f"Child role {child_role_id!r} not in allowed_child_roles",
            )
        return _res(
            True,
            RoleDecisionCode.ALLOWED,
            f"Allowed delegation from {parent.role_id!r} to {child_role_id!r}",
        )

    def grant_bundle(self, role_id: str) -> RoleGrantBundle | None:
        role = self._registry.get(role_id)
        return self._bundles.get(role.role_id)
