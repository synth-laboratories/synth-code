"""Pure projection and persistence helpers for the Plugins UI controller (SUB-595)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any

from synth_code_plugins._sdk.contracts import Activation

from ..plugin_config import ConfigLayer, resolve_layered_config
from ..plugin_registry_types import (
    ActivationPreference,
    CapabilityDescriptor,
    CapabilityKind,
    DependencyKind,
    EditionScope,
    EffectiveScope,
    EligibilityState,
    PackageIdentity,
    PackagingKind,
    PluginDependency,
    PluginError,
    PluginOrigin,
    PluginRecord,
    ReadinessState,
    RuntimeActivityState,
)
from ..plugin_runtime.permissions import DecisionCode, PermissionEnforcer, RuntimeGrant
from ..plugin_runtime.services import ServiceLifecycleState, ServiceRegistry
from ..plugin_sdk.bundle_models import InstalledPackageRecord
from ..plugin_sdk.manifest import load_plugin_manifest
from .models import (
    PluginListItem,
    PluginSourceFilter,
    PluginStatusBadge,
    RecoverableError,
    RoleAccessView,
    ToolAvailability,
)

__all__ = (
    "atomic_write_toml_table",
    "build_list_item",
    "canonical_digest",
    "collect_recoverable_errors",
    "compute_role_access",
    "compute_tool_availability",
    "derive_status_badge",
    "project_installed_package",
    "remove_toml_table",
    "source_buckets_for",
)

_BUNDLED_PACKAGINGS = frozenset({
    PackagingKind.BUNDLED_CORE,
    PackagingKind.BUNDLED_BACKEND,
    PackagingKind.BUNDLED_INLINE,
    PackagingKind.BUNDLED_IN_PROCESS,
    PackagingKind.LOCAL_INDEX,
    PackagingKind.REMOVABLE_REGISTRATION,
})

_RECOVERABLE_SUGGESTIONS: Mapping[str, tuple[bool, str | None]] = MappingProxyType({
    "approval_required": (True, "approve"),
    "awaiting_environment": (True, "enable"),
    "plugin_environment_stale": (True, "enable"),
    "plugin_config_invalid": (True, "configure"),
    "unsupported_option": (True, "configure"),
    "invalid_option_type": (True, "configure"),
    "invalid_option_value": (True, "configure"),
    "policy_conflict": (True, "configure"),
    "denied_no_grant": (True, "grant"),
    "denied_grant_revoked": (True, "grant"),
    "denied_revision_mismatch": (True, "grant"),
    "startup_failed": (True, "retry"),
    "startup_timeout": (True, "reconcile"),
    "process_crash": (True, "reconcile"),
    "interrupted_upgrade": (True, "reconcile"),
    "edition_unavailable": (False, None),
    "plugin_symlink_refused": (False, None),
    "plugin_not_bundled": (False, None),
})


def canonical_digest(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def source_buckets_for(record: PluginRecord) -> tuple[PluginSourceFilter, ...]:
    """Classify one plugin record into all matching canonical UI source filter buckets."""
    buckets: list[PluginSourceFilter] = []
    if record.identity.origin is PluginOrigin.BUILT_IN and record.identity.packaging in _BUNDLED_PACKAGINGS:
        buckets.append(PluginSourceFilter.BUNDLED)
    if record.identity.packaging is PackagingKind.LOCAL_PLUGIN or record.identity.origin in (
        PluginOrigin.USER,
        PluginOrigin.PROJECT,
    ):
        buckets.append(PluginSourceFilter.LOCAL)
    if record.identity.origin is PluginOrigin.USER:
        buckets.append(PluginSourceFilter.USER)
    if record.identity.origin is PluginOrigin.PROJECT:
        buckets.append(PluginSourceFilter.PROJECT)
    if record.identity.origin is PluginOrigin.COMMUNITY:
        buckets.append(PluginSourceFilter.COMMUNITY)
    if record.identity.packaging is PackagingKind.MCP_SERVER or any(
        cap.kind is CapabilityKind.MCP_SERVER for cap in record.capabilities
    ):
        buckets.append(PluginSourceFilter.MCP)
    if not buckets:
        buckets.append(PluginSourceFilter.LOCAL)
    return tuple(dict.fromkeys(buckets))


def derive_status_badge(
    record: PluginRecord,
    *,
    service_state: ServiceLifecycleState | None = None,
    revoked: bool = False,
) -> PluginStatusBadge:
    """Derive a concise UI status badge strictly from authoritative lifecycle fields."""
    if revoked:
        return PluginStatusBadge.REVOKED
    if service_state in (
        ServiceLifecycleState.FAILED,
        ServiceLifecycleState.CRASHED,
        ServiceLifecycleState.TIMED_OUT,
    ):
        return PluginStatusBadge.ERROR
    if service_state in (ServiceLifecycleState.SUSPENDED, ServiceLifecycleState.IN_DOUBT):
        return PluginStatusBadge.DEGRADED
    if record.eligibility is EligibilityState.EDITION_UNAVAILABLE or (
        record.readiness is ReadinessState.UNAVAILABLE
    ):
        return PluginStatusBadge.UNAVAILABLE
    if record.readiness is ReadinessState.REFUSED or record.runtime_activity is RuntimeActivityState.ERROR:
        return PluginStatusBadge.ERROR
    if record.readiness is ReadinessState.DEGRADED:
        return PluginStatusBadge.DEGRADED
    if record.readiness is ReadinessState.AWAITING_APPROVAL:
        return PluginStatusBadge.AWAITING_APPROVAL
    if record.readiness is ReadinessState.AWAITING_ENVIRONMENT:
        return PluginStatusBadge.AWAITING_ENV
    if not record.enabled or record.readiness is ReadinessState.DISABLED:
        return PluginStatusBadge.DISABLED
    if record.runtime_activity is RuntimeActivityState.ACTIVE:
        return PluginStatusBadge.ACTIVE
    if record.ready:
        return PluginStatusBadge.READY
    return PluginStatusBadge.IDLE


def build_list_item(
    record: PluginRecord,
    *,
    service_state: ServiceLifecycleState | None = None,
    can_remove: bool = False,
    extra_error_count: int = 0,
    revoked: bool = False,
) -> PluginListItem:
    counts: dict[str, int] = {}
    tools: list[str] = []
    for cap in record.capabilities:
        key = cap.kind.value
        counts[key] = counts.get(key, 0) + 1
        if cap.kind is CapabilityKind.TOOL:
            tools.append(cap.id)
    error_count = (
        (1 if record.last_error is not None else 0)
        + len(record.effective_config.errors)
        + len(record.effective_config.unsupported_options)
        + extra_error_count
    )
    return PluginListItem(
        id=record.id,
        version=record.identity.version,
        origin=record.identity.origin,
        source_buckets=source_buckets_for(record),
        packaging=record.identity.packaging.value,
        effective_scope=record.effective_scope,
        status_badge=derive_status_badge(record, service_state=service_state, revoked=revoked),
        eligibility=record.eligibility,
        readiness=record.readiness,
        runtime_activity=record.runtime_activity,
        enabled=record.enabled,
        ready=record.ready,
        can_disable=record.can_disable,
        can_remove=can_remove,
        experimental=record.identity.experimental,
        roles=record.roles,
        capability_counts=MappingProxyType(counts),
        tool_names=tuple(sorted(tools)),
        error_count=error_count,
        refusal_reason=record.refusal_reason,
        revision=record.identity.revision,
    )


def _grants_for_plugin(
    enforcer: PermissionEnforcer | None,
    plugin_id: str,
) -> tuple[list[RuntimeGrant], list[RuntimeGrant]]:
    """Return `(active_grants, revoked_grants)` registered in `enforcer` for `plugin_id`."""
    if enforcer is None:
        return [], []
    active: list[RuntimeGrant] = []
    revoked: list[RuntimeGrant] = []
    for grant_id, grant in enforcer._grants.items():  # noqa: SLF001 - runtime inspection
        if grant.binding.package_id != plugin_id:
            continue
        if grant_id in enforcer._revoked_grants:  # noqa: SLF001
            revoked.append(grant)
        else:
            active.append(grant)
    return active, revoked


def compute_role_access(
    record: PluginRecord,
    *,
    enforcer: PermissionEnforcer | None = None,
) -> tuple[RoleAccessView, ...]:
    active_grants, revoked_grants = _grants_for_plugin(enforcer, record.id)
    role_names = list(dict.fromkeys([*record.roles, *(g.binding.role for g in active_grants), *(g.binding.role for g in revoked_grants)]))
    views: list[RoleAccessView] = []
    for role in role_names:
        role_active = [g for g in active_grants if g.binding.role == role]
        role_revoked = [g for g in revoked_grants if g.binding.role == role]
        in_declared = role in record.roles
        if role_active:
            perms: set[str] = set()
            for grant in role_active:
                if grant.scope.read_roots:
                    perms.add("workspace_read")
                if grant.scope.write_roots:
                    perms.add("workspace_write")
                if grant.scope.network.enabled:
                    perms.add("network")
                if grant.scope.compute.enabled:
                    perms.add("compute")
                for tool in grant.scope.tools:
                    perms.add(f"tool:{tool}")
            views.append(
                RoleAccessView(
                    role=role,
                    allowed=record.enabled and record.ready,
                    active_grant_ids=tuple(g.grant_id for g in role_active),
                    effective_permissions=tuple(sorted(perms)),
                    refusal_reason=None if (record.enabled and record.ready) else (record.refusal_reason or "plugin_disabled"),
                )
            )
        elif role_revoked:
            views.append(
                RoleAccessView(
                    role=role,
                    allowed=False,
                    active_grant_ids=(),
                    effective_permissions=(),
                    refusal_reason=DecisionCode.DENIED_GRANT_REVOKED.value,
                )
            )
        else:
            allowed = in_declared and record.enabled and record.ready
            reason = None if allowed else (
                "role_not_permitted" if not in_declared else (record.refusal_reason or "plugin_disabled")
            )
            views.append(
                RoleAccessView(
                    role=role,
                    allowed=allowed,
                    active_grant_ids=(),
                    effective_permissions=record.permissions if allowed else (),
                    refusal_reason=reason,
                )
            )
    return tuple(views)


def compute_tool_availability(
    record: PluginRecord,
    *,
    role: str = "owner",
    enforcer: PermissionEnforcer | None = None,
    service_registry: ServiceRegistry | None = None,
) -> tuple[ToolAvailability, ...]:
    """Explain exact availability or refusal reason for every tool contributed by `record`."""
    tool_caps = [cap for cap in record.capabilities if cap.kind is CapabilityKind.TOOL]
    if not tool_caps:
        return ()

    active_grants, revoked_grants = _grants_for_plugin(enforcer, record.id)
    role_active = [g for g in active_grants if g.binding.role == role]
    role_revoked = [g for g in revoked_grants if g.binding.role == role]
    unsatisfied_deps = [
        dep.target for dep in record.dependencies if not dep.optional and dep.satisfied is False
    ]

    svc_state: ServiceLifecycleState | None = None
    if service_registry is not None:
        try:
            svc_state = service_registry.state(record.id)
        except Exception:  # noqa: BLE001 - plugin may not be registered as a service
            svc_state = None

    results: list[ToolAvailability] = []
    for cap in tool_caps:
        raw_tiers = cap.details.get("approvals") if isinstance(cap.details, Mapping) else None
        tiers = MappingProxyType(
            {str(k): str(v) for k, v in raw_tiers.items()} if isinstance(raw_tiers, Mapping) else {}
        )
        reason_code: str | None = None
        reason_detail: str | None = None

        if record.eligibility is EligibilityState.EDITION_UNAVAILABLE:
            reason_code = "edition_unavailable"
            reason_detail = f"{record.id} requires {record.identity.edition_scope.value} edition"
        elif not record.present:
            reason_code = record.refusal_reason or "plugin_not_present"
            reason_detail = f"{record.id} package bytes are absent"
        elif not record.effective_config.valid:
            first = (record.effective_config.unsupported_options + record.effective_config.errors)[0]
            reason_code = first.code.value
            reason_detail = first.detail
        elif unsatisfied_deps:
            reason_code = "dependency_missing"
            reason_detail = f"unsatisfied required dependencies: {', '.join(unsatisfied_deps)}"
        elif svc_state in (
            ServiceLifecycleState.FAILED,
            ServiceLifecycleState.CRASHED,
            ServiceLifecycleState.TIMED_OUT,
            ServiceLifecycleState.SUSPENDED,
            ServiceLifecycleState.UNLOADED,
        ):
            reason_code = f"service_{svc_state.value}"
            reason_detail = f"service lifecycle state is {svc_state.value}"
        elif record.readiness is ReadinessState.AWAITING_APPROVAL:
            reason_code = "awaiting_approval"
            reason_detail = "owner approval required for current package revision"
        elif record.readiness is ReadinessState.AWAITING_ENVIRONMENT:
            reason_code = record.refusal_reason or "awaiting_environment"
            reason_detail = "plugin environment not yet verified"
        elif not record.enabled or record.readiness is ReadinessState.DISABLED:
            reason_code = "plugin_disabled"
            reason_detail = f"{record.id} is disabled"
        elif record.readiness is ReadinessState.REFUSED:
            reason_code = record.refusal_reason or "plugin_refused"
            reason_detail = record.last_error.detail if record.last_error and record.last_error.detail else reason_code
        elif role not in record.roles and not role_active:
            reason_code = DecisionCode.DENIED_ROLE_MISMATCH.value
            reason_detail = f"role {role!r} is not permitted for {record.id}"
        elif enforcer is not None and (active_grants or revoked_grants):
            if not role_active and role_revoked:
                reason_code = DecisionCode.DENIED_GRANT_REVOKED.value
                reason_detail = f"grant revoked for role {role!r}"
            elif role_active:
                rev_mismatch = all(
                    record.identity.revision is not None
                    and g.binding.package_revision != record.identity.revision
                    for g in role_active
                )
                if rev_mismatch:
                    reason_code = DecisionCode.DENIED_REVISION_MISMATCH.value
                    reason_detail = "active grant bound to stale package revision"
                elif not any(not g.scope.tools or cap.id in g.scope.tools for g in role_active):
                    reason_code = DecisionCode.DENIED_TOOL_FORBIDDEN.value
                    reason_detail = f"tool {cap.id!r} excluded from role {role!r} grant"

        results.append(
            ToolAvailability(
                tool_id=cap.id,
                available=reason_code is None,
                reason_code=reason_code,
                reason_detail=reason_detail,
                approval_tiers=tiers,
            )
        )
    return tuple(results)


def collect_recoverable_errors(
    record: PluginRecord,
    *,
    service_registry: ServiceRegistry | None = None,
    enforcer: PermissionEnforcer | None = None,
) -> tuple[RecoverableError, ...]:
    errors: list[RecoverableError] = []
    if record.last_error is not None:
        rec, action = _RECOVERABLE_SUGGESTIONS.get(record.last_error.code, (True, "inspect"))
        errors.append(
            RecoverableError(
                code=record.last_error.code,
                stage=record.last_error.stage,
                cause=record.last_error.cause,
                detail=record.last_error.detail or record.last_error.cause,
                recoverable=rec,
                suggested_action=action,
            )
        )
    for diag in record.effective_config.unsupported_options + record.effective_config.errors:
        rec, action = _RECOVERABLE_SUGGESTIONS.get(diag.code.value, (True, "configure"))
        errors.append(
            RecoverableError(
                code=diag.code.value,
                stage="config",
                cause=diag.key or "config",
                detail=diag.detail,
                recoverable=rec,
                suggested_action=action,
            )
        )
    if service_registry is not None:
        for fault in service_registry.faults:
            if fault.plugin_id == record.id:
                rec, action = _RECOVERABLE_SUGGESTIONS.get(fault.kind.value, (True, "reconcile"))
                errors.append(
                    RecoverableError(
                        code=fault.kind.value,
                        stage="service",
                        cause=fault.receipt_id or fault.kind.value,
                        detail=fault.detail,
                        recoverable=rec,
                        suggested_action=action,
                    )
                )
    if enforcer is not None:
        for receipt in enforcer.receipts[-16:]:
            if receipt.package_id == record.id and not receipt.allowed:
                rec, action = _RECOVERABLE_SUGGESTIONS.get(receipt.code.value, (True, "grant"))
                errors.append(
                    RecoverableError(
                        code=receipt.code.value,
                        stage="permission",
                        cause=receipt.action,
                        detail=receipt.detail,
                        recoverable=rec,
                        suggested_action=action,
                    )
                )
    return tuple(errors)


def project_installed_package(
    installed: InstalledPackageRecord,
    *,
    user_cfg: Mapping[str, Any] | None = None,
    project_cfg: Mapping[str, Any] | None = None,
    session_cfg: Mapping[str, Any] | None = None,
    enabled_override: bool | None = None,
) -> PluginRecord:
    """Project a `PackageManager` installed package into the unified `PluginRecord` contract."""
    install_path = Path(installed.install_dir)
    manifest = None
    last_error: PluginError | None = None
    caps: list[CapabilityDescriptor] = []
    deps: list[PluginDependency] = []
    roles: list[str] = ["owner"]
    try:
        manifest = load_plugin_manifest(install_path)
    except Exception as exc:  # noqa: BLE001 - capture manifest load/validation failure cleanly
        last_error = PluginError("plugin_manifest_invalid", "discover", type(exc).__name__, str(exc))

    if manifest is not None:
        for tool in manifest.tools:
            caps.append(
                CapabilityDescriptor(
                    id=tool.id,
                    kind=CapabilityKind.TOOL,
                    package_id=manifest.id,
                    version=manifest.version,
                    approval=tool.approval.value,
                    details=MappingProxyType({"approvals": {tool.id: tool.approval.value}}),
                )
            )
        for skill in manifest.skills:
            caps.append(CapabilityDescriptor(id=skill.id, kind=CapabilityKind.SKILL, package_id=manifest.id, version=manifest.version))
        for svc in manifest.services:
            caps.append(CapabilityDescriptor(id=svc.id, kind=CapabilityKind.SERVICE, package_id=manifest.id, version=str(svc.version)))
        for view in manifest.views:
            caps.append(CapabilityDescriptor(id=view.id, kind=CapabilityKind.VIEW, package_id=manifest.id, version=manifest.version))
        for src in manifest.data_sources:
            caps.append(CapabilityDescriptor(id=src.id, kind=CapabilityKind.SOURCE, package_id=manifest.id, version=manifest.version))
        for role_spec in manifest.agents:
            caps.append(CapabilityDescriptor(id=role_spec.id, kind=CapabilityKind.ROLE, package_id=manifest.id, version=manifest.version))
            if role_spec.id not in roles:
                roles.append(role_spec.id)
        for ev in manifest.evaluators:
            caps.append(CapabilityDescriptor(id=ev.id, kind=CapabilityKind.EVALUATOR, package_id=manifest.id, version=manifest.version))
        for dep in manifest.dependencies:
            deps.append(
                PluginDependency(
                    target=dep.package_id,
                    kind=DependencyKind.PACKAGE,
                    version_constraint=dep.version_range,
                    optional=dep.optional,
                    satisfied=None,
                )
            )

    resolved_cfg = resolve_layered_config(
        installed.plugin_id,
        built_in={"enabled": False, "scope": EffectiveScope.PROJECT.value},
        user=user_cfg,
        project=project_cfg,
        session=session_cfg,
    )
    enabled = (
        bool(enabled_override)
        if enabled_override is not None
        else bool(resolved_cfg.values.get("enabled", False))
    )
    valid = last_error is None and resolved_cfg.valid
    ready = enabled and valid
    readiness = (
        ReadinessState.REFUSED
        if not valid
        else (ReadinessState.READY if ready else ReadinessState.DISABLED)
    )
    refusal = last_error.code if last_error is not None else (
        None if resolved_cfg.valid else (resolved_cfg.unsupported_options + resolved_cfg.errors)[0].code.value
    )
    origin = PluginOrigin.COMMUNITY if installed.source_ref.startswith("registry://") else PluginOrigin.PROJECT
    return PluginRecord(
        identity=PackageIdentity(
            id=installed.plugin_id,
            version=installed.version,
            revision=installed.content_digest,
            origin=origin,
            packaging=PackagingKind.LOCAL_PLUGIN,
            edition_scope=EditionScope.PUBLIC,
            experimental=False,
        ),
        effective_scope=EffectiveScope(resolved_cfg.values.get("scope", EffectiveScope.PROJECT.value)),
        capabilities=tuple(caps),
        provider_capabilities=(),
        dependencies=tuple(deps),
        declared_activation=Activation.EXPLICIT,
        activation_preference=ActivationPreference.ENABLED if enabled else ActivationPreference.DISABLED,
        eligibility=EligibilityState.ELIGIBLE if last_error is None else EligibilityState.UNVERIFIED,
        readiness=readiness,
        runtime_activity=RuntimeActivityState.IDLE if ready else (
            RuntimeActivityState.ERROR if not valid else RuntimeActivityState.INACTIVE
        ),
        enabled=enabled,
        ready=ready,
        present=install_path.is_dir(),
        can_disable=True,
        permissions=tuple(sorted(c.value for c in installed.approved_grants)),
        roles=tuple(roles),
        refusal_reason=refusal,
        last_error=last_error,
        effective_config=resolved_cfg,
        owner_metadata=MappingProxyType(
            {"install_dir": installed.install_dir, "source_ref": installed.source_ref, "managed_package": True}
        ),
    )


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_toml_value(v) for v in value) + "]"
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


def atomic_write_toml_table(path: Path, plugin_id: str, updates: Mapping[str, Any]) -> None:
    """Atomically merge `updates` into `[plugin_id]` inside a TOML plugin config file."""
    existing: dict[str, dict[str, Any]] = {}
    if path.exists():
        loaded = tomllib.loads(path.read_text(encoding="utf-8"))
        for key, value in loaded.items():
            if isinstance(value, dict):
                existing[str(key)] = dict(value)
    table = existing.setdefault(plugin_id, {})
    table.update(dict(updates))

    lines: list[str] = []
    for section in sorted(existing):
        lines.append(f"[{json.dumps(section)}]")
        for key in sorted(existing[section]):
            lines.append(f"{key} = {_format_toml_value(existing[section][key])}")
        lines.append("")
    payload = ("\n".join(lines).rstrip() + "\n").encode("utf-8")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_plugins_")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def remove_toml_table(path: Path, plugin_id: str) -> bool:
    """Atomically remove `[plugin_id]` from a TOML plugin config file if present."""
    if not path.is_file():
        return False
    loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    existing: dict[str, dict[str, Any]] = {
        str(key): dict(value)
        for key, value in loaded.items()
        if isinstance(value, dict)
    }
    if plugin_id not in existing:
        return False
    existing.pop(plugin_id, None)
    if not existing:
        path.unlink(missing_ok=True)
        return True
    lines: list[str] = []
    for section in sorted(existing):
        lines.append(f"[{json.dumps(section)}]")
        for key in sorted(existing[section]):
            lines.append(f"{key} = {_format_toml_value(existing[section][key])}")
        lines.append("")
    payload = ("\n".join(lines).rstrip() + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_plugins_")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return True
