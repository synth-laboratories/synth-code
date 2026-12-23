"""Typed, immutable UI models for Synth Code plugin management and inspection (SUB-595)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ..channels import AccessState, Channel
from ..plugin_config import ResolvedConfig
from ..plugin_registry_types import (
    ActivationPreference,
    CapabilityDescriptor,
    EffectiveScope,
    EligibilityState,
    ModelDiscoveryCapability,
    PluginActivityEvent,
    PluginDependency,
    PluginError,
    PluginOrigin,
    PluginPermissionsResult,
    PluginRecord,
    ReadinessState,
    RuntimeActivityState,
)
from ..plugin_test_report import PluginTestReport
from .package_review import PackageReview

__all__ = (
    "ActiveJob",
    "ActiveJobImpact",
    "BlastRadiusPreview",
    "ClientPreservedState",
    "DependentImpact",
    "MutationCommitResult",
    "PluginDetailView",
    "PluginListItem",
    "PluginMutationAction",
    "PluginSourceFilter",
    "PluginStatusBadge",
    "PluginsChangedEvent",
    "PluginsSnapshot",
    "PluginsUiError",
    "RecoverableError",
    "RoleAccessView",
    "RoleImpact",
    "ToolAvailability",
)


class PluginSourceFilter(StrEnum):
    """Canonical source filter tabs shared across App and TUI."""

    ALL = "all"
    BUNDLED = "bundled"
    LOCAL = "local"
    USER = "user"
    PROJECT = "project"
    COMMUNITY = "community"
    MCP = "mcp"


class PluginMutationAction(StrEnum):
    """Owner mutation actions guarded by blast-radius preview before commit."""

    INSTALL_LOCAL = "install_local"
    ENABLE = "enable"
    CONFIGURE = "configure"
    GRANT_PERMISSION = "grant_permission"
    REVOKE_PERMISSION = "revoke_permission"
    DISABLE = "disable"
    REMOVE = "remove"
    UNDO = "undo"


class PluginStatusBadge(StrEnum):
    """Concise UI status badge derived strictly from authoritative lifecycle fields."""

    ACTIVE = "active"
    READY = "ready"
    IDLE = "idle"
    DISABLED = "disabled"
    # The owner revoked the access it was approved for; granting it again needs a review (10B).
    REVOKED = "revoked"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_ENV = "awaiting_env"
    UNAVAILABLE = "unavailable"
    ERROR = "error"
    DEGRADED = "degraded"


class PluginsUiError(RuntimeError):
    """Typed boundary failure for Plugins UI controller and RPC operations."""

    def __init__(self, code: str, stage: str, detail: str) -> None:
        self.code = code
        self.stage = stage
        self.detail = detail
        super().__init__(f"{code} ({stage}): {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "stage": self.stage, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class ActiveJob:
    """In-flight job or effect tied to a plugin, surfaced in blast-radius previews."""

    job_id: str
    plugin_id: str
    operation: str
    role: str = "owner"
    state: str = "running"
    # What it acts on, for the preview (`invoices.csv` for a pending read; qsb43).
    subject: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "plugin_id": self.plugin_id,
            "operation": self.operation,
            "role": self.role,
            "state": self.state,
            **({"subject": self.subject} if self.subject else {}),
        }


# An effect that waits for the owner's approval; a revoke refuses it (qsb43).
PENDING_APPROVAL = "pending_approval"


@dataclass(frozen=True, slots=True)
class ToolAvailability:
    """Exact availability verdict and refusal reason for one plugin tool."""

    tool_id: str
    available: bool
    reason_code: str | None = None
    reason_detail: str | None = None
    approval_tiers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "available": self.available,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "approval_tiers": dict(self.approval_tiers),
        }


@dataclass(frozen=True, slots=True)
class RecoverableError:
    """Structured error entry distinguishing recoverable operator actions from hard blocks."""

    code: str
    stage: str
    cause: str
    detail: str
    recoverable: bool
    suggested_action: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "stage": self.stage,
            "cause": self.cause,
            "detail": self.detail,
            "recoverable": self.recoverable,
            "suggested_action": self.suggested_action,
        }


@dataclass(frozen=True, slots=True)
class RoleAccessView:
    """Per-role access projection combining manifest roles and runtime grants."""

    role: str
    allowed: bool
    active_grant_ids: tuple[str, ...] = ()
    effective_permissions: tuple[str, ...] = ()
    refusal_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "allowed": self.allowed,
            "active_grant_ids": list(self.active_grant_ids),
            "effective_permissions": list(self.effective_permissions),
            "refusal_reason": self.refusal_reason,
        }


@dataclass(frozen=True, slots=True)
class PluginListItem:
    """Compact plugin row shared by TUI `/plugins` list and Mac App Plugins table."""

    id: str
    version: str
    origin: PluginOrigin
    source_buckets: tuple[PluginSourceFilter, ...]
    packaging: str
    effective_scope: EffectiveScope
    status_badge: PluginStatusBadge
    eligibility: EligibilityState
    readiness: ReadinessState
    runtime_activity: RuntimeActivityState
    enabled: bool
    ready: bool
    can_disable: bool
    can_remove: bool
    experimental: bool
    roles: tuple[str, ...]
    capability_counts: Mapping[str, int]
    tool_names: tuple[str, ...]
    error_count: int
    refusal_reason: str | None = None
    revision: str | None = None
    channel: Channel = Channel.STANDARD
    access: AccessState = AccessState.OPEN
    # Why a plugin that is on cannot run yet, in the words of its refusal, and where its cure is.
    waits_for: str | None = None
    waits_address: str | None = None

    @property
    def locked(self) -> bool:
        """Closed to this organization now. The access state then stands in for the plugin's own."""
        return self.access not in (AccessState.OPEN, AccessState.APPROVED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel.value,
            "access": self.access.value,
            "access_label": self.access.label,
            "locked": self.locked,
            "id": self.id,
            "version": self.version,
            "origin": self.origin.value,
            "source_buckets": [bucket.value for bucket in self.source_buckets],
            "packaging": self.packaging,
            "effective_scope": self.effective_scope.value,
            "status_badge": self.status_badge.value,
            "eligibility": self.eligibility.value,
            "readiness": self.readiness.value,
            "runtime_activity": self.runtime_activity.value,
            "enabled": self.enabled,
            "ready": self.ready,
            "can_disable": self.can_disable,
            "can_remove": self.can_remove,
            "experimental": self.experimental,
            "roles": list(self.roles),
            "capability_counts": dict(self.capability_counts),
            "tool_names": list(self.tool_names),
            "error_count": self.error_count,
            "refusal_reason": self.refusal_reason,
            "revision": self.revision,
            "waits_for": self.waits_for,
            "waits_address": self.waits_address,
        }


@dataclass(frozen=True, slots=True)
class PluginDetailView:
    """Full per-plugin inspection model for App detail inspector and TUI inspect/permissions/activity."""

    item: PluginListItem
    record: PluginRecord
    contributions: Mapping[str, tuple[CapabilityDescriptor, ...]]
    provider_capabilities: tuple[ModelDiscoveryCapability, ...]
    dependencies: tuple[PluginDependency, ...]
    dependents: tuple[str, ...]
    role_access: tuple[RoleAccessView, ...]
    permissions: PluginPermissionsResult
    effective_config: ResolvedConfig
    declared_activation: str
    activation_preference: ActivationPreference
    recent_attempts: tuple[PluginActivityEvent, ...]
    decision_receipts: tuple[dict[str, Any], ...]
    active_sources: tuple[str, ...]
    recoverable_errors: tuple[RecoverableError, ...]
    tool_availability: tuple[ToolAvailability, ...]
    active_jobs: tuple[ActiveJob, ...]
    test_report: PluginTestReport | None
    last_error: PluginError | None = None
    undo_version: str | None = None  # the version that undoing the last update restores
    approval_note: str | None = None  # an approval that was given elsewhere and does not count here

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        return {
            "item": self.item.to_dict(),
            "plugin": self.record.to_dict(agent_facing=agent_facing),
            "contributions": {
                kind: [cap.to_dict(agent_facing=agent_facing) for cap in caps]
                for kind, caps in sorted(self.contributions.items())
            },
            "provider_capabilities": [prov.to_dict() for prov in self.provider_capabilities],
            "dependencies": [dep.to_dict() for dep in self.dependencies],
            "dependents": list(self.dependents),
            "role_access": [role.to_dict() for role in self.role_access],
            "permissions": self.permissions.to_dict(agent_facing=agent_facing),
            "effective_config": self.effective_config.to_dict(agent_facing=agent_facing),
            "declared_activation": self.declared_activation,
            "activation_preference": self.activation_preference.value,
            "recent_attempts": [
                entry.to_dict(agent_facing=agent_facing) for entry in self.recent_attempts
            ],
            "decision_receipts": list(self.decision_receipts),
            "active_sources": list(self.active_sources),
            "recoverable_errors": [err.to_dict() for err in self.recoverable_errors],
            "tool_availability": [tool.to_dict() for tool in self.tool_availability],
            "active_jobs": [job.to_dict() for job in self.active_jobs],
            "test_report": None if self.test_report is None else self.test_report.to_dict(),
            "undo_version": self.undo_version,
            "approval_note": self.approval_note,
            "last_error": (
                self.last_error.to_dict(agent_facing=agent_facing)
                if self.last_error is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class RoleImpact:
    """Effect of a proposed plugin mutation on one agent or owner role."""

    role: str
    impact: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"role": self.role, "impact": self.impact, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class DependentImpact:
    """Effect of a proposed plugin mutation on one dependent plugin."""

    plugin_id: str
    required: bool
    impact: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "required": self.required,
            "impact": self.impact,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ActiveJobImpact:
    """Effect of a proposed plugin mutation on one currently active job or effect."""

    job_id: str
    plugin_id: str
    operation: str
    state: str
    impact: str
    subject: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "plugin_id": self.plugin_id,
            "operation": self.operation,
            "state": self.state,
            "impact": self.impact,
            **({"subject": self.subject} if self.subject else {}),
        }


@dataclass(frozen=True, slots=True)
class BlastRadiusPreview:
    """Revision- and state-bound pre-commit blast-radius preview for any plugin mutation."""

    preview_id: str
    confirmation_digest: str
    action: PluginMutationAction
    plugin_id: str
    current_revision: str | None
    candidate_revision: str | None
    affected_roles: tuple[RoleImpact, ...]
    dependent_plugins: tuple[DependentImpact, ...]
    active_jobs: tuple[ActiveJobImpact, ...]
    permission_changes: tuple[str, ...]
    config_changes: tuple[str, ...]
    blocked: bool = False
    blocker_reason: str | None = None
    requires_confirmation: bool = True
    consent_digest: str | None = None
    summary_label: str = ""
    review: PackageReview | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "review": None if self.review is None else self.review.to_dict(),
            "preview_id": self.preview_id,
            "confirmation_digest": self.confirmation_digest,
            "action": self.action.value,
            "plugin_id": self.plugin_id,
            "current_revision": self.current_revision,
            "candidate_revision": self.candidate_revision,
            "affected_roles": [item.to_dict() for item in self.affected_roles],
            "dependent_plugins": [item.to_dict() for item in self.dependent_plugins],
            "active_jobs": [item.to_dict() for item in self.active_jobs],
            "permission_changes": list(self.permission_changes),
            "config_changes": list(self.config_changes),
            "blocked": self.blocked,
            "blocker_reason": self.blocker_reason,
            "requires_confirmation": self.requires_confirmation,
            "consent_digest": self.consent_digest,
            "summary_label": self.summary_label,
        }


@dataclass(frozen=True, slots=True)
class PluginsSnapshot:
    """Authoritative filtered/full list snapshot at a monotonic controller revision."""

    revision: int
    edition: str
    actor_role: str
    items: tuple[PluginListItem, ...]
    counts_by_source: Mapping[str, int]
    total_count: int
    source_filter: PluginSourceFilter = PluginSourceFilter.ALL
    query: str = ""

    def by_id(self) -> dict[str, PluginListItem]:
        return {item.id: item for item in self.items}

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "edition": self.edition,
            "actor_role": self.actor_role,
            "items": [item.to_dict() for item in self.items],
            "counts_by_source": dict(self.counts_by_source),
            "total_count": self.total_count,
            "source_filter": self.source_filter.value,
            "query": self.query,
        }


@dataclass(frozen=True, slots=True)
class PluginsChangedEvent:
    """Cross-client push event emitted on every committed plugin mutation."""

    revision: int
    plugin_id: str
    action: PluginMutationAction
    snapshot: PluginsSnapshot
    timestamp_s: float
    source_client: str = "owner"
    event: str = "plugins.changed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "revision": self.revision,
            "plugin_id": self.plugin_id,
            "action": self.action.value,
            "snapshot": self.snapshot.to_dict(),
            "timestamp_s": self.timestamp_s,
            "source_client": self.source_client,
        }


@dataclass(frozen=True, slots=True)
class MutationCommitResult:
    """Receipt returned after a blast-radius-confirmed mutation commits."""

    revision: int
    action: PluginMutationAction
    plugin_id: str
    status: str
    enabled: bool
    event: PluginsChangedEvent
    effect_id: str | None = None
    receipt: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "action": self.action.value,
            "plugin_id": self.plugin_id,
            "status": self.status,
            "enabled": self.enabled,
            "effect_id": self.effect_id,
            "receipt": dict(self.receipt),
            "event": self.event.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ClientPreservedState:
    """Per-client UI state preserved across live `plugins.changed` updates and reconnects."""

    client_id: str
    draft_text: str = ""
    draft_recipient: str = "core"
    focused_panel: str = "chat"
    focused_plugin_id: str | None = None
    pinned_threads: tuple[str, ...] = ()
    search_query: str = ""
    source_filter: PluginSourceFilter = PluginSourceFilter.ALL
    last_revision: int = 0
    scroll_offset: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "draft_text": self.draft_text,
            "draft_recipient": self.draft_recipient,
            "focused_panel": self.focused_panel,
            "focused_plugin_id": self.focused_plugin_id,
            "pinned_threads": list(self.pinned_threads),
            "search_query": self.search_query,
            "source_filter": self.source_filter.value,
            "last_revision": self.last_revision,
            "scroll_offset": self.scroll_offset,
        }
