"""Immutable contract types for the unified Synth Code plugin registry and management API."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from synth_code_plugins._sdk.contracts import Activation

from .edition import Edition
from .plugin_config import ResolvedConfig
from .plugin_test_report import PluginTestReport

__all__ = [
    "DEVELOPMENT_ONLY_PACKS",
    "EXPERIMENTAL_PLUGINS",
    "LOCAL_EXPERIMENTS",
    "OP_ACTIVITY",
    "OP_DISABLE",
    "OP_ENABLE",
    "OP_INSPECT",
    "OP_LIST",
    "OP_PERMISSIONS",
    "PUBLIC_BUNDLED_PACKS",
    "ActivationPreference",
    "CapabilityDescriptor",
    "CapabilityKind",
    "DependencyKind",
    "EditionScope",
    "EffectiveScope",
    "EligibilityState",
    "ModelDiscoveryCapability",
    "PackageIdentity",
    "PackagingKind",
    "PluginAccessDeniedError",
    "PluginActivityEvent",
    "PluginActivityResult",
    "PluginDependency",
    "PluginEditionUnavailableError",
    "PluginError",
    "PluginImmutableError",
    "PluginInspectResult",
    "PluginListResult",
    "PluginMutationResult",
    "PluginNotFoundError",
    "PluginOrigin",
    "PluginPermissionsResult",
    "PluginRecord",
    "PluginRegistryError",
    "ReadinessState",
    "RegistryContext",
    "RuntimeActivityState",
]

OP_LIST = "plugins.list"
OP_INSPECT = "plugins.inspect"
OP_ENABLE = "plugins.enable"
OP_DISABLE = "plugins.disable"
OP_PERMISSIONS = "plugins.permissions"
OP_ACTIVITY = "plugins.activity"

# Mirrors `src/edition.rs::PUBLIC_BUNDLED_PACKS` (16 packs; excludes dev-only `docker`).
PUBLIC_BUNDLED_PACKS: frozenset[str] = frozenset(
    {
        "containers",
        "core",
        "dspy",
        "econ",
        "gepa-ai",
        "glyph",
        "harbor",
        "hillclimb",
        "jobs",
        "pressure",  # release:memory
        "subagents",  # release:subagents
        "tanha",  # release:memory
        "tracepress",
    }
)
DEVELOPMENT_ONLY_PACKS: frozenset[str] = frozenset({"docker"})
EXPERIMENTAL_PLUGINS: frozenset[str] = frozenset({"hillclimb", "local-index", "docker"})
# What `/experimental` offers, and the plugin behind each. Docker is for development only.
LOCAL_EXPERIMENTS: Mapping[str, str] = {"hillclimb-gepa": "hillclimb", "local-index": "local-index"}


class PluginOrigin(StrEnum):
    BUILT_IN = "built_in"
    USER = "user"
    PROJECT = "project"
    SESSION = "session"
    COMMUNITY = "community"


class PackagingKind(StrEnum):
    BUNDLED_CORE = "bundled_core"
    BUNDLED_BACKEND = "bundled_backend"
    BUNDLED_INLINE = "bundled_inline"
    BUNDLED_IN_PROCESS = "bundled_in_process"
    DOWNLOADED_PACK = "downloaded_pack"
    LOCAL_PLUGIN = "local_plugin"
    REMOVABLE_REGISTRATION = "removable_registration"
    LOCAL_INDEX = "local_index"
    MCP_SERVER = "mcp_server"


class EditionScope(StrEnum):
    PUBLIC = "public"
    DEVELOPMENT = "development"


class EffectiveScope(StrEnum):
    BUILT_IN = "built_in"
    USER = "user"
    PROJECT = "project"
    RUN = "run"
    SESSION = "session"
    THREAD = "thread"


class CapabilityKind(StrEnum):
    TOOL = "tool"
    SKILL = "skill"
    SERVICE = "service"
    VIEW = "view"
    SOURCE = "source"
    PANEL = "panel"
    MCP_SERVER = "mcp_server"
    ROLE = "role"
    EVALUATOR = "evaluator"
    MODEL_PROVIDER = "model_provider"


class DependencyKind(StrEnum):
    PACKAGE = "package"
    SERVICE = "service"
    CAPABILITY = "capability"


class ActivationPreference(StrEnum):
    ALWAYS_ON = "always_on"
    DEFAULT_ON = "default_on"
    ENABLED = "enabled"
    DISABLED = "disabled"
    APPROVAL_REQUIRED = "approval_required"


class EligibilityState(StrEnum):
    ELIGIBLE = "eligible"
    EDITION_UNAVAILABLE = "edition_unavailable"
    ACTOR_DENIED = "actor_denied"
    UNVERIFIED = "unverified"
    UNAVAILABLE = "unavailable"


class ReadinessState(StrEnum):
    READY = "ready"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_ENVIRONMENT = "awaiting_environment"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    REFUSED = "refused"
    DEGRADED = "degraded"


class RuntimeActivityState(StrEnum):
    ACTIVE = "active"
    IDLE = "idle"
    INACTIVE = "inactive"
    ERROR = "error"


class PluginRegistryError(RuntimeError):
    """Typed failure from a plugin registry or management API operation."""

    def __init__(
        self,
        code: str,
        stage: str,
        cause: str,
        detail: str | None = None,
    ) -> None:
        self.code = code
        self.stage = stage
        self.cause = cause
        self.detail = detail
        suffix = f": {detail}" if detail else ""
        super().__init__(f"{code} (stage={stage}, cause={cause}){suffix}")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "stage": self.stage,
            "cause": self.cause,
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload


class PluginNotFoundError(PluginRegistryError):
    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id
        super().__init__("plugin_not_found", "lookup", plugin_id, f"unknown plugin {plugin_id!r}")


class PluginAccessDeniedError(PluginRegistryError):
    def __init__(self, plugin_id: str, cause: str = "owner_required") -> None:
        self.plugin_id = plugin_id
        super().__init__("plugin_not_allowed", "authorize", cause, f"access denied for {plugin_id!r}")


class PluginEditionUnavailableError(PluginRegistryError):
    def __init__(self, plugin_id: str, edition: Edition) -> None:
        self.plugin_id = plugin_id
        self.edition = edition
        super().__init__(
            "edition_unavailable",
            "eligibility",
            f"{plugin_id}_not_in_{edition.value}",
            f"plugin {plugin_id!r} is not available in {edition.value} edition",
        )


class PluginImmutableError(PluginRegistryError):
    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id
        super().__init__(
            "plugin_cannot_disable",
            "mutate",
            "activation_always",
            f"plugin {plugin_id!r} has always-on activation and cannot be disabled",
        )


@dataclass(frozen=True, slots=True)
class PackageIdentity:
    """Identity and provenance of a plugin package, kept distinct from capabilities it provides."""

    id: str
    version: str
    revision: str | None
    origin: PluginOrigin
    packaging: PackagingKind
    edition_scope: EditionScope
    experimental: bool = False

    def __post_init__(self) -> None:
        if not self.id or not self.id.strip():
            raise ValueError("package_id_required")
        if not self.version or not self.version.strip():
            raise ValueError(f"package_version_required: {self.id}")

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "version": self.version,
            "origin": self.origin.value,
            "packaging": self.packaging.value,
            "edition_scope": self.edition_scope.value,
            "experimental": self.experimental,
        }
        if not agent_facing:
            payload["revision"] = self.revision
        return payload


@dataclass(frozen=True, slots=True)
class CapabilityDescriptor:
    """One capability provided by a package (tool, skill, service, view, MCP server, role, evaluator)."""

    id: str
    kind: CapabilityKind
    package_id: str
    version: str = "1"
    approval: str | None = None
    details: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind.value,
            "package_id": self.package_id,
            "version": self.version,
        }
        if self.approval is not None:
            payload["approval"] = self.approval
        if self.details:
            if agent_facing:
                safe = {
                    k: v
                    for k, v in self.details.items()
                    if k not in {"path", "endpoint", "argv", "env_map", "command"}
                }
                if safe:
                    payload["details"] = safe
            else:
                payload["details"] = dict(self.details)
        return payload


@dataclass(frozen=True, slots=True)
class ModelDiscoveryCapability:
    """Provider identity and versioned model discovery capability, separate from package activation.

    Invariant: listing a package NEVER implies its models are eligible (SUB-589 / SUB-611).
    """

    provider_id: str
    discovery_version: str
    supports_live_discovery: bool
    package_id: str
    models_eligible_implied: bool = False
    eligibility_note: str = "model_eligibility_requires_separate_account_check"

    def __post_init__(self) -> None:
        if not self.provider_id or not self.discovery_version:
            raise ValueError("model_discovery_identity_required")
        if self.models_eligible_implied is not False:
            raise ValueError("listing_package_must_never_imply_model_eligibility")

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "discovery_version": self.discovery_version,
            "supports_live_discovery": self.supports_live_discovery,
            "package_id": self.package_id,
            "models_eligible_implied": False,
            "eligibility_note": self.eligibility_note,
        }


@dataclass(frozen=True, slots=True)
class PluginDependency:
    """Declared dependency of a package on another package, service, or capability."""

    target: str
    kind: DependencyKind = DependencyKind.PACKAGE
    version_constraint: str | None = None
    optional: bool = False
    satisfied: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "kind": self.kind.value,
            "version_constraint": self.version_constraint,
            "optional": self.optional,
            "satisfied": self.satisfied,
        }


@dataclass(frozen=True, slots=True)
class PluginError:
    """Structured last-observed refusal or failure without swallowing cause."""

    code: str
    stage: str
    cause: str
    detail: str | None = None

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "stage": self.stage,
            "cause": self.cause,
        }
        if not agent_facing and self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass(frozen=True, slots=True)
class PluginActivityEvent:
    """One observed runtime or lifecycle journal event for a plugin."""

    seq: int
    kind: str
    plugin_id: str
    effect_id: str | None = None
    actor_kind: str | None = None
    phase: str | None = None
    refusal_code: str | None = None
    summary: str = ""

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "seq": self.seq,
            "kind": self.kind,
            "plugin_id": self.plugin_id,
            "phase": self.phase,
            "refusal_code": self.refusal_code,
        }
        if not agent_facing:
            payload["effect_id"] = self.effect_id
            payload["actor_kind"] = self.actor_kind
            payload["summary"] = self.summary
        return payload


@dataclass(frozen=True, slots=True)
class PluginRecord:
    """Authoritative, read-only unified projection for one plugin package."""

    identity: PackageIdentity
    effective_scope: EffectiveScope
    capabilities: tuple[CapabilityDescriptor, ...]
    provider_capabilities: tuple[ModelDiscoveryCapability, ...]
    dependencies: tuple[PluginDependency, ...]
    declared_activation: Activation
    activation_preference: ActivationPreference
    eligibility: EligibilityState
    readiness: ReadinessState
    runtime_activity: RuntimeActivityState
    enabled: bool
    ready: bool
    present: bool
    can_disable: bool
    permissions: tuple[str, ...]
    roles: tuple[str, ...]
    refusal_reason: str | None
    last_error: PluginError | None
    effective_config: ResolvedConfig
    owner_metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def id(self) -> str:
        return self.identity.id

    def capabilities_of(self, kind: CapabilityKind) -> tuple[CapabilityDescriptor, ...]:
        return tuple(cap for cap in self.capabilities if cap.kind is kind)

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.identity.id,
            "package": self.identity.to_dict(agent_facing=agent_facing),
            "version": self.identity.version,
            "origin": self.identity.origin.value,
            "packaging": self.identity.packaging.value,
            "edition_scope": self.identity.edition_scope.value,
            "experimental": self.identity.experimental,
            "effective_scope": self.effective_scope.value,
            "capabilities": [cap.to_dict(agent_facing=agent_facing) for cap in self.capabilities],
            "provider_capabilities": [prov.to_dict() for prov in self.provider_capabilities],
            "dependencies": [dep.to_dict() for dep in self.dependencies],
            "declared_activation": self.declared_activation.value,
            "activation_preference": self.activation_preference.value,
            "eligibility": self.eligibility.value,
            "readiness": self.readiness.value,
            "runtime_activity": self.runtime_activity.value,
            "enabled": self.enabled,
            "ready": self.ready,
            "present": self.present,
            "can_disable": self.can_disable,
            "permissions": list(self.permissions),
            "roles": list(self.roles),
            "refusal_reason": self.refusal_reason,
            "last_error": self.last_error.to_dict(agent_facing=agent_facing) if self.last_error else None,
            "effective_config": self.effective_config.to_dict(agent_facing=agent_facing),
        }
        if not agent_facing:
            payload["revision"] = self.identity.revision
            payload["owner_metadata"] = dict(self.owner_metadata)
        return payload


@dataclass(frozen=True, slots=True)
class PluginPermissionsResult:
    """Typed result of `plugins.permissions`."""

    plugin_id: str
    declared_permissions: tuple[str, ...]
    effective_permissions: tuple[str, ...]
    disclosures: Mapping[str, str]
    roles: tuple[str, ...]
    verb_approvals: Mapping[str, str]
    requires_owner_approval: bool
    revision_bound: str | None
    agent_facing: bool = False
    operation: str = OP_PERMISSIONS

    def to_dict(self, *, agent_facing: bool | None = None) -> dict[str, Any]:
        strip = self.agent_facing if agent_facing is None else agent_facing
        payload: dict[str, Any] = {
            "operation": self.operation,
            "plugin_id": self.plugin_id,
            "declared_permissions": list(self.declared_permissions),
            "effective_permissions": list(self.effective_permissions),
            "disclosures": dict(self.disclosures),
            "roles": list(self.roles),
            "verb_approvals": dict(self.verb_approvals),
            "requires_owner_approval": self.requires_owner_approval,
        }
        if not strip:
            payload["revision_bound"] = self.revision_bound
        return payload


@dataclass(frozen=True, slots=True)
class PluginActivityResult:
    """Typed result of `plugins.activity`."""

    plugin_id: str | None
    runtime_activity: RuntimeActivityState
    entries: tuple[PluginActivityEvent, ...]
    active_sources: tuple[str, ...]
    last_error: PluginError | None
    committed_setting_effect: str | None = None
    pending_effect_id: str | None = None
    agent_facing: bool = False
    operation: str = OP_ACTIVITY

    def to_dict(self, *, agent_facing: bool | None = None) -> dict[str, Any]:
        strip = self.agent_facing if agent_facing is None else agent_facing
        payload: dict[str, Any] = {
            "operation": self.operation,
            "plugin_id": self.plugin_id,
            "runtime_activity": self.runtime_activity.value,
            "entries": [entry.to_dict(agent_facing=strip) for entry in self.entries],
            "active_sources": list(self.active_sources),
            "last_error": self.last_error.to_dict(agent_facing=strip) if self.last_error else None,
        }
        if not strip:
            payload["committed_setting_effect"] = self.committed_setting_effect
            payload["pending_effect_id"] = self.pending_effect_id
        return payload


@dataclass(frozen=True, slots=True)
class PluginListResult:
    """Typed result of `plugins.list`."""

    edition: Edition
    actor_role: str
    agent_facing: bool
    plugins: tuple[PluginRecord, ...]
    capabilities: tuple[CapabilityDescriptor, ...]
    provider_capabilities: tuple[ModelDiscoveryCapability, ...]
    operation: str = OP_LIST

    def by_id(self) -> dict[str, PluginRecord]:
        return {record.id: record for record in self.plugins}

    def to_dict(self, *, agent_facing: bool | None = None) -> dict[str, Any]:
        strip = self.agent_facing if agent_facing is None else agent_facing
        return {
            "operation": self.operation,
            "edition": self.edition.value,
            "actor_role": self.actor_role,
            "agent_facing": strip,
            "plugins": [record.to_dict(agent_facing=strip) for record in self.plugins],
            "capabilities": [cap.to_dict(agent_facing=strip) for cap in self.capabilities],
            "provider_capabilities": [prov.to_dict() for prov in self.provider_capabilities],
        }


@dataclass(frozen=True, slots=True)
class PluginInspectResult:
    """Typed result of `plugins.inspect`."""

    plugin: PluginRecord
    permissions: PluginPermissionsResult
    activity: PluginActivityResult
    agent_facing: bool
    test_report: PluginTestReport | None = None
    """`None` for a plugin that ships with the product: its tests are the product's."""
    operation: str = OP_INSPECT

    def to_dict(self, *, agent_facing: bool | None = None) -> dict[str, Any]:
        strip = self.agent_facing if agent_facing is None else agent_facing
        return {
            "operation": self.operation,
            "plugin": self.plugin.to_dict(agent_facing=strip),
            "permissions": self.permissions.to_dict(agent_facing=strip),
            "activity": self.activity.to_dict(agent_facing=strip),
            "test_report": None if self.test_report is None else self.test_report.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class PluginMutationResult:
    """Typed result of `plugins.enable` or `plugins.disable`."""

    operation: str
    plugin_id: str
    status: str
    enabled: bool
    effect_id: str | None = None
    digest: str | None = None
    revision: str | None = None
    receipt: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": self.operation,
            "plugin_id": self.plugin_id,
            "status": self.status,
            "enabled": self.enabled,
            "receipt": dict(self.receipt),
        }
        if self.effect_id is not None:
            payload["effect_id"] = self.effect_id
        if self.digest is not None:
            payload["digest"] = self.digest
        if self.revision is not None:
            payload["revision"] = self.revision
        return payload


@dataclass(frozen=True, slots=True)
class RegistryContext:
    """Explicit execution scope for unified registry queries and management mutations."""

    workspace: Path
    client: Any | None = None
    state_dir: Path | None = None
    user_state_dir: Path | None = None
    envs_root: Path | None = None
    edition: Edition | None = None
    actor_role: str = "owner"
    session_config: Mapping[str, Mapping[str, Any]] | None = None
    user_config: Mapping[str, Mapping[str, Any]] | None = None
    project_config: Mapping[str, Mapping[str, Any]] | None = None
    include_companion: bool = True
    local: Any | None = None
    user_plugins_dir: Path | None = None
    mcp_home: Path | None = None

    @property
    def is_agent_facing(self) -> bool:
        return self.actor_role != "owner" or (
            self.client is not None and getattr(self.client, "viewer", None) is not None
        )
