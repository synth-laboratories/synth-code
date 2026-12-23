"""Authoritative, read-only unified plugin registry projection and management API (SUB-589).

Single source of truth shared by CLI (`plugin_commands.py`), companion (`companion/catalog.py`),
TUI, desktop, pill, and agent-facing callers. Discovery reads metadata only and NEVER imports
inactive checkout or plugin code.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import MappingProxyType
from typing import Any

from synth_code_plugins._sdk import backend_environment, discovery
from synth_code_plugins._sdk.backend_environment import (
    DEFAULT_ON_PACKS as BACKEND_DEFAULT_ON_PACKS,
)
from synth_code_plugins._sdk.backend_environment import (
    INLINE_APPROVAL_PACKS,
    PUBLIC_PACKS,
)
from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins._sdk.contracts import (
    PERMISSION_DISCLOSURES,
    Activation,
    Permission,
)
from synth_code_plugins._sdk.manifest import load_manifest

from . import default_pack_seals
from . import edition as edition_mod
from .edition import Edition
from .history import events as journal_events
from .hosted_packs import WITHOUT_DATA, HostedPack, data_refusal
from .plugin_config import (
    DEFAULT_PLUGIN_CONFIG_SCHEMA, LAYER_PRECEDENCE, ConfigConflict, ConfigDiagnostic,
    ConfigDiagnosticCode, ConfigLayer, ConfigOptionSpec, ConfigSchema, ConfigValueType,
    PluginConfigError, ResolvedConfig, load_plugin_config_file, resolve_layered_config,
)
from .plugin_discovery import (
    LayerConfigBundle, apply_config_gate, capabilities_from_manifest, committed_setting_for,
    companion_records, discover_downloaded_packs, discover_mcp_servers,
    extract_activity, hash_directory_metadata, load_checkout_manifest, load_layer_configs,
    provider_capabilities_for, resolve_pack_config,
)
from .plugin_envs import plugins_root
from .plugin_packages import Layers, installed_records, project_store, source_folder_records
from .plugin_registry_types import (
    DEVELOPMENT_ONLY_PACKS, EXPERIMENTAL_PLUGINS, OP_ACTIVITY, OP_DISABLE, OP_ENABLE,
    OP_INSPECT, OP_LIST, OP_PERMISSIONS, PUBLIC_BUNDLED_PACKS, ActivationPreference,
    CapabilityDescriptor, CapabilityKind, DependencyKind, EditionScope, EffectiveScope,
    EligibilityState, ModelDiscoveryCapability, PackageIdentity, PackagingKind,
    PluginAccessDeniedError, PluginActivityEvent, PluginActivityResult, PluginDependency,
    PluginEditionUnavailableError, PluginError, PluginImmutableError, PluginInspectResult,
    PluginListResult, PluginMutationResult, PluginNotFoundError, PluginOrigin,
    PluginPermissionsResult, PluginRecord, PluginRegistryError, ReadinessState,
    RegistryContext, RuntimeActivityState,
)
from .plugin_runtime.core_tools import core_access
from .plugin_test_report import PluginTestReport, last_report
from .side_agents_preference import (
    SideAgentsPreferenceError, default_manifest_activation, preference_state_dir_for,
    resolve_pack_activation,
)

__all__ = [
    "DEFAULT_PLUGIN_CONFIG_SCHEMA", "DEVELOPMENT_ONLY_PACKS", "EXPERIMENTAL_PLUGINS",
    "LAYER_PRECEDENCE", "OP_ACTIVITY", "OP_DISABLE", "OP_ENABLE", "OP_INSPECT", "OP_LIST",
    "OP_PERMISSIONS", "PUBLIC_BUNDLED_PACKS", "ActivationPreference", "CapabilityDescriptor",
    "CapabilityKind", "ConfigConflict", "ConfigDiagnostic", "ConfigDiagnosticCode",
    "ConfigLayer", "ConfigOptionSpec", "ConfigSchema", "ConfigValueType", "DependencyKind",
    "EditionScope", "EffectiveScope", "EligibilityState", "ModelDiscoveryCapability",
    "PackageIdentity", "PackagingKind", "PluginAccessDeniedError", "PluginActivityEvent",
    "PluginActivityResult", "PluginConfigError", "PluginDependency",
    "PluginEditionUnavailableError", "PluginError", "PluginImmutableError",
    "PluginInspectResult", "PluginListResult", "PluginMutationResult", "PluginNotFoundError",
    "PluginOrigin", "PluginPermissionsResult", "PluginRecord", "PluginRegistryError",
    "ReadinessState", "RegistryContext", "ResolvedConfig", "RuntimeActivityState",
    "disable_plugin", "enable_plugin", "inspect_plugin", "list_plugins",
    "load_plugin_config_file", "plugin_activity", "plugin_permissions",
    "resolve_layered_config",
]


def _effective_edition(context: RegistryContext) -> Edition:
    return edition_mod.BUILD_EDITION if context.edition is None else context.edition


def _effective_state_dir(context: RegistryContext) -> Path | None:
    if context.state_dir is not None:
        return Path(context.state_dir)
    if context.client is not None and getattr(context.client, "state", None) is not None:
        return Path(context.client.state)
    return None


def _effective_envs_root(context: RegistryContext) -> Path:
    return backend_environment.plugin_envs_root(context.envs_root)


def _effective_pref_dir(context: RegistryContext) -> Path:
    if context.user_state_dir is not None:
        return Path(context.user_state_dir)
    return preference_state_dir_for(_effective_state_dir(context))


def _project_bundled_pack(
    context: RegistryContext,
    pack_id: str,
    entry_value: str,
    rows: Sequence[Mapping[str, Any]],
    layer_maps: LayerConfigBundle,
) -> PluginRecord:
    from . import plugin_commands

    user_map, project_map, session_map, global_diags, config_files = layer_maps
    edition = _effective_edition(context)
    state_dir = _effective_state_dir(context)
    envs_root = _effective_envs_root(context)

    manifest, plugin_dir, manifest_error = load_checkout_manifest(pack_id, entry_value)
    declared_activation = (
        manifest.activation if manifest is not None else default_manifest_activation(pack_id)
    )
    edition_scope = (
        EditionScope.DEVELOPMENT if pack_id in DEVELOPMENT_ONLY_PACKS else EditionScope.PUBLIC
    )
    is_public_eligible = edition is Edition.BETA or pack_id in PUBLIC_BUNDLED_PACKS

    if pack_id == "core":
        packaging, default_scope = PackagingKind.BUNDLED_CORE, EffectiveScope.BUILT_IN
    elif pack_id in PUBLIC_PACKS:
        packaging, default_scope = PackagingKind.BUNDLED_BACKEND, EffectiveScope.RUN
    elif pack_id in INLINE_APPROVAL_PACKS:
        packaging, default_scope = PackagingKind.BUNDLED_INLINE, EffectiveScope.RUN
    else:
        packaging = PackagingKind.BUNDLED_IN_PROCESS
        default_scope = EffectiveScope.SESSION if pack_id == "subagents" else EffectiveScope.RUN

    caps, deps = capabilities_from_manifest(pack_id, manifest, plugin_dir=plugin_dir) if manifest else ((), ())
    permissions = tuple(sorted(p.value for p in manifest.permissions)) if manifest else ()
    roles = ("owner", "core") if pack_id == "hillclimb" else ("owner",)

    previous: dict[str, Any] | None = None
    setting: dict[str, Any] = {}
    pending_id: str | None = None
    last_error = manifest_error
    refusal_reason: str | None = manifest_error.code if manifest_error else None
    revision: str | None = None
    present = manifest is not None
    enabled = False
    ready = False
    eligibility = EligibilityState.ELIGIBLE if is_public_eligible else EligibilityState.EDITION_UNAVAILABLE
    readiness = ReadinessState.DISABLED
    activation_pref = ActivationPreference.DISABLED
    owner_meta: dict[str, Any] = {
        "destination": "local + separate model grant" if pack_id == "hillclimb" else "local",
        "cost": "separate_approval" if pack_id == "hillclimb" else "no_inference_for_display",
    }
    if plugin_dir is not None:
        owner_meta["manifest_path"] = str(plugin_dir / "plugin.toml")

    _, active_sources, activity_err, committed_eff, act_pending = extract_activity(rows, pack_id, limit=16)
    if committed_eff:
        owner_meta["committed_effect_id"] = committed_eff
    if act_pending:
        owner_meta["pending_effect_id"] = act_pending

    try:
        previous, setting, pending_id = committed_setting_for(context, pack_id, rows)
    except (BackendRefused, ValueError, KeyError) as error:
        code = getattr(error, "code", "plugin_approval_invalid")
        last_error = PluginError(code, "activate", getattr(error, "cause", "invalid_setting"), str(error))
        refusal_reason = code

    if not is_public_eligible:
        eligibility, readiness, refusal_reason = (
            EligibilityState.EDITION_UNAVAILABLE,
            ReadinessState.UNAVAILABLE,
            "edition_unavailable",
        )
        last_error = PluginError(
            "edition_unavailable",
            "eligibility",
            f"{pack_id}_development_only",
            f"{pack_id} is available in development (beta) edition only",
        )
    elif pack_id in WITHOUT_DATA:
        eligibility, readiness = EligibilityState.UNAVAILABLE, ReadinessState.UNAVAILABLE
        refusal_reason = data_refusal(HostedPack(pack_id)).code
    elif pack_id == "core":
        activation_pref = ActivationPreference.ALWAYS_ON
        enabled, ready = True, manifest is not None
        readiness = ReadinessState.READY if ready else ReadinessState.UNAVAILABLE
        if plugin_dir is not None and plugin_dir.is_dir():
            revision = hash_directory_metadata(plugin_dir)
    elif pack_id in INLINE_APPROVAL_PACKS:
        try:
            installed = backend_environment.inline_pack(pack_id)
            installed.require_current()
            revision = installed.digest
            manifest = load_manifest(installed.manifest.read_text(encoding="utf-8"))
            if manifest.id != pack_id:
                raise BackendRefused("plugin_manifest_invalid", "discover", "manifest_mismatch")
            caps, deps = capabilities_from_manifest(pack_id, manifest, plugin_dir=plugin_dir)
            permissions = tuple(sorted(p.value for p in manifest.permissions))
            present = True
            owner_meta["environment_digest"] = revision
            if setting.get("enabled") is True:
                if (
                    setting != {"pack": pack_id, "enabled": True, "digest": revision}
                    or (previous or {}).get("action") == "enable_pack"
                ):
                    activation_pref = ActivationPreference.APPROVAL_REQUIRED
                    readiness, refusal_reason = ReadinessState.AWAITING_APPROVAL, "approval_required"
                else:
                    activation_pref = ActivationPreference.ENABLED
                    enabled, ready, readiness = True, True, ReadinessState.READY
            else:
                activation_pref = ActivationPreference.APPROVAL_REQUIRED if pending_id else ActivationPreference.DISABLED
                readiness = ReadinessState.AWAITING_APPROVAL if pending_id else ReadinessState.DISABLED
        except (OSError, ImportError, PackageNotFoundError, KeyError, ValueError, BackendRefused) as error:
            code = getattr(error, "code", "unverified")
            present = False
            eligibility = EligibilityState.UNAVAILABLE if code == "plugin_not_bundled" else EligibilityState.UNVERIFIED
            readiness = ReadinessState.UNAVAILABLE if code == "plugin_not_bundled" else ReadinessState.REFUSED
            refusal_reason = code
            last_error = PluginError(code, getattr(error, "stage", "discover"), getattr(error, "cause", type(error).__name__), str(error))
    elif pack_id in PUBLIC_PACKS:
        try:
            resolved_enabled = resolve_pack_activation(
                pack_id,
                declared_activation,
                state_dir=_effective_pref_dir(context),
                committed_enabled=setting.get("enabled") if previous else None,
            )
        except SideAgentsPreferenceError as error:
            eligibility, readiness, refusal_reason = EligibilityState.UNVERIFIED, ReadinessState.REFUSED, error.code
            last_error = PluginError(error.code, "activate", error.detail)
        else:
            if previous is not None:
                activation_pref = ActivationPreference.ENABLED if resolved_enabled else ActivationPreference.DISABLED
            elif declared_activation is Activation.DEFAULT_ON:
                activation_pref = ActivationPreference.DEFAULT_ON if resolved_enabled else ActivationPreference.DISABLED
            else:
                activation_pref = ActivationPreference.APPROVAL_REQUIRED if pending_id else ActivationPreference.DISABLED

            if not resolved_enabled:
                readiness = ReadinessState.AWAITING_APPROVAL if pending_id else ReadinessState.DISABLED
                try:
                    backend = plugin_commands.bundled_backend(pack_id)
                    revision = backend.digest
                    owner_meta["environment_digest"] = revision
                except PackageNotFoundError:
                    pass
                except BackendRefused as error:
                    present = False
                    eligibility, readiness, refusal_reason = EligibilityState.UNVERIFIED, ReadinessState.REFUSED, error.code
                    last_error = PluginError(error.code, error.stage, error.cause, error.detail)
            elif previous is None and declared_activation is Activation.DEFAULT_ON:
                enabled = True
                seal_entry = (
                    default_pack_seals.read_default_on_seal(state_dir, pack_id)
                    if state_dir is not None and pack_id in BACKEND_DEFAULT_ON_PACKS
                    else None
                )
                if seal_entry is None:
                    readiness, refusal_reason = ReadinessState.AWAITING_ENVIRONMENT, "awaiting_environment"
                elif seal_entry["status"] == "failed":
                    readiness, refusal_reason = ReadinessState.AWAITING_ENVIRONMENT, seal_entry["code"]
                    last_error = PluginError(seal_entry["code"], seal_entry["stage"], seal_entry["cause"], seal_entry.get("detail"))
                    owner_meta["seal_error"] = {k: v for k, v in seal_entry.items() if k != "status"}
                else:
                    try:
                        backend = plugin_commands.bundled_backend(pack_id)
                        revision = backend.digest
                        owner_meta["environment_digest"] = revision
                        if seal_entry["digest"] != backend.digest:
                            readiness, refusal_reason = ReadinessState.AWAITING_ENVIRONMENT, "plugin_environment_stale"
                            last_error = PluginError("plugin_environment_stale", "activate", "backend_digest_mismatch")
                            owner_meta["seal_error"] = {"code": "plugin_environment_stale", "stage": "activate", "cause": "backend_digest_mismatch"}
                        elif plugin_commands.verified_environment(backend, envs_root):
                            ready, readiness = True, ReadinessState.READY
                        else:
                            readiness, refusal_reason = ReadinessState.AWAITING_ENVIRONMENT, "awaiting_environment"
                    except (PackageNotFoundError, BackendRefused, OSError) as error:
                        code = getattr(error, "code", "plugin_backend_absent")
                        readiness, refusal_reason = ReadinessState.AWAITING_ENVIRONMENT, code
                        last_error = PluginError(code, getattr(error, "stage", "discover"), getattr(error, "cause", type(error).__name__))
            else:
                try:
                    backend = plugin_commands.bundled_backend(pack_id)
                    revision = backend.digest
                    owner_meta["environment_digest"] = revision
                    if setting.get("digest") != backend.digest:
                        activation_pref = ActivationPreference.APPROVAL_REQUIRED
                        readiness, refusal_reason = ReadinessState.AWAITING_APPROVAL, "approval_required"
                    else:
                        is_verified = bool(plugin_commands.verified_environment(backend, envs_root))
                        enabled, ready = True, is_verified
                        readiness = ReadinessState.READY if is_verified else ReadinessState.AWAITING_ENVIRONMENT
                        if not is_verified:
                            missing = backend_environment.builder_missing()
                            refusal_reason = "awaiting_environment" if missing is None else missing.code
                            if missing is not None:
                                last_error = PluginError(missing.code, missing.stage, missing.cause)
                except (PackageNotFoundError, BackendRefused, OSError) as error:
                    code = getattr(error, "code", "unverified")
                    present = False if isinstance(error, PackageNotFoundError) else present
                    eligibility, readiness, refusal_reason = EligibilityState.UNVERIFIED, ReadinessState.REFUSED, code
                    last_error = PluginError(code, getattr(error, "stage", "discover"), getattr(error, "cause", type(error).__name__))
    else:
        if plugin_dir is not None and plugin_dir.is_dir():
            revision = hash_directory_metadata(plugin_dir)
        try:
            enabled = resolve_pack_activation(
                pack_id,
                declared_activation,
                state_dir=_effective_pref_dir(context),
                committed_enabled=setting.get("enabled") if previous else None,
            )
            if previous is not None:
                activation_pref = ActivationPreference.ENABLED if enabled else ActivationPreference.DISABLED
            elif declared_activation is Activation.DEFAULT_ON:
                activation_pref = ActivationPreference.DEFAULT_ON if enabled else ActivationPreference.DISABLED
            ready = enabled and present
            readiness = ReadinessState.READY if ready else ReadinessState.DISABLED
        except SideAgentsPreferenceError as error:
            eligibility, readiness, refusal_reason = EligibilityState.UNVERIFIED, ReadinessState.REFUSED, error.code
            last_error = PluginError(error.code, "activate", error.detail)

    effective_session = dict(session_map.get(pack_id, {}))
    if previous is not None and "enabled" not in effective_session and isinstance(setting.get("enabled"), bool):
        effective_session["enabled"] = setting["enabled"]

    effective_config = resolve_pack_config(
        pack_id,
        built_in_enabled=(declared_activation in (Activation.ALWAYS, Activation.DEFAULT_ON)),
        default_scope=default_scope,
        manifest=manifest,
        declared_activation=declared_activation,
        user_cfg=user_map.get(pack_id),
        project_cfg=project_map.get(pack_id),
        session_cfg=effective_session or None,
        extra_diags=[d for d in global_diags if d.key in (None, pack_id)],
        config_files=config_files,
    )
    enabled, ready, readiness, refusal_reason, last_error = apply_config_gate(
        effective_config=effective_config,
        enabled=enabled,
        ready=ready,
        readiness=readiness,
        refusal_reason=refusal_reason,
        last_error=last_error,
        declared_activation=declared_activation,
    )
    if last_error is None and activity_err is not None:
        last_error = activity_err
    if not enabled:
        runtime_activity = (
            RuntimeActivityState.ERROR
            if last_error and readiness is ReadinessState.REFUSED
            else RuntimeActivityState.INACTIVE
        )
    elif active_sources or pack_id == "core":
        runtime_activity = RuntimeActivityState.ACTIVE
    else:
        runtime_activity = RuntimeActivityState.IDLE

    return PluginRecord(
        identity=PackageIdentity(
            id=pack_id,
            version=manifest.version if manifest else "0.0.0",
            revision=revision,
            origin=PluginOrigin.BUILT_IN,
            packaging=packaging,
            edition_scope=edition_scope,
            experimental=pack_id in EXPERIMENTAL_PLUGINS,
        ),
        effective_scope=EffectiveScope(effective_config.values.get("scope", default_scope.value)),
        capabilities=caps,
        provider_capabilities=provider_capabilities_for(pack_id),
        dependencies=deps,
        declared_activation=declared_activation,
        activation_preference=activation_pref,
        eligibility=eligibility,
        readiness=readiness,
        runtime_activity=runtime_activity,
        enabled=enabled,
        ready=ready,
        present=present,
        can_disable=declared_activation is not Activation.ALWAYS,
        permissions=permissions,
        roles=roles,
        refusal_reason=refusal_reason,
        last_error=last_error,
        effective_config=effective_config,
        owner_metadata=MappingProxyType(owner_meta),
    )


def _annotate_dependencies(records: list[PluginRecord]) -> tuple[PluginRecord, ...]:
    by_id = {record.id: record for record in records}
    resolved: list[PluginRecord] = []
    for record in records:
        if not record.dependencies:
            resolved.append(record)
            continue
        updated_deps = tuple(
            PluginDependency(
                target=dep.target,
                kind=dep.kind,
                version_constraint=dep.version_constraint,
                optional=dep.optional,
                satisfied=(
                    dep.target in by_id
                    and by_id[dep.target].eligibility is EligibilityState.ELIGIBLE
                    and by_id[dep.target].present
                ),
            )
            for dep in record.dependencies
        )
        resolved.append(
            PluginRecord(
                identity=record.identity,
                effective_scope=record.effective_scope,
                capabilities=record.capabilities,
                provider_capabilities=record.provider_capabilities,
                dependencies=updated_deps,
                declared_activation=record.declared_activation,
                activation_preference=record.activation_preference,
                eligibility=record.eligibility,
                readiness=record.readiness,
                runtime_activity=record.runtime_activity,
                enabled=record.enabled,
                ready=record.ready,
                present=record.present,
                can_disable=record.can_disable,
                permissions=record.permissions,
                roles=record.roles,
                refusal_reason=record.refusal_reason,
                last_error=record.last_error,
                effective_config=record.effective_config,
                owner_metadata=record.owner_metadata,
            )
        )
    return tuple(sorted(resolved, key=lambda rec: rec.id))


def _build_all_records(
    context: RegistryContext,
    *,
    only_id: str | None = None,
) -> tuple[tuple[PluginRecord, ...], list[dict[str, Any]]]:
    rows = list(journal_events(context.client)) if context.client is not None else []
    layer_maps = load_layer_configs(context)
    records: list[PluginRecord] = []
    seen: set[str] = set()

    for entry in discovery.bundled_entries("synth_code.bundled_packs"):
        if only_id is not None and entry.name != only_id:
            continue
        rec = _project_bundled_pack(context, entry.name, entry.value, rows, layer_maps)
        records.append(rec)
        seen.add(rec.id)

    if only_id is not None and only_id in seen:
        # Resolve direct dependency targets if needed without probing unrelated packs.
        dep_targets = {dep.target for dep in records[0].dependencies if dep.target not in seen}
        if dep_targets:
            for entry in discovery.bundled_entries("synth_code.bundled_packs"):
                if entry.name in dep_targets:
                    rec = _project_bundled_pack(context, entry.name, entry.value, rows, layer_maps)
                    records.append(rec)
                    seen.add(rec.id)
        return _annotate_dependencies(records), rows

    user_plugins_root = (
        Path(context.user_plugins_dir)
        if context.user_plugins_dir is not None
        else plugins_root() / "user"
    )
    layers = Layers(*layer_maps[:3], diagnostics=tuple(layer_maps[3]), files=tuple(layer_maps[4]))
    # The first record of an id wins, so an installed package hides the folder it came from.
    extra_batches = (
        installed_records(Path(context.workspace), layers),
        discover_downloaded_packs(context, layer_maps),
        source_folder_records(user_plugins_root, PluginOrigin.USER, layers),
        source_folder_records(project_store(Path(context.workspace)), PluginOrigin.PROJECT, layers),
        discover_mcp_servers(context, layer_maps),
        companion_records(context, layer_maps),
    )
    for batch in extra_batches:
        for rec in batch:
            if rec.id not in seen:
                records.append(rec)
                seen.add(rec.id)
    return _annotate_dependencies(records), rows


def _build_permissions(record: PluginRecord, *, agent_facing: bool) -> PluginPermissionsResult:
    declared = record.permissions
    effective = declared if (record.enabled and record.ready) else ()
    disclosures: dict[str, str] = {}
    for perm_name in declared:
        try:
            perm = Permission(perm_name)
        except ValueError:
            continue
        if perm in PERMISSION_DISCLOSURES:
            disclosures[perm_name] = PERMISSION_DISCLOSURES[perm]
    verb_approvals: dict[str, str] = {}
    for cap in record.capabilities:
        if cap.kind is CapabilityKind.TOOL:
            raw_approvals = cap.details.get("approvals")
            if isinstance(raw_approvals, Mapping):
                for verb_id, tier in raw_approvals.items():
                    verb_approvals[str(verb_id)] = str(tier)
    requires_approval = (
        record.declared_activation is Activation.EXPLICIT
        or record.readiness is ReadinessState.AWAITING_APPROVAL
    )
    return PluginPermissionsResult(
        plugin_id=record.id,
        declared_permissions=declared,
        effective_permissions=effective,
        disclosures=MappingProxyType(disclosures),
        roles=record.roles,
        verb_approvals=MappingProxyType(verb_approvals),
        requires_owner_approval=requires_approval,
        revision_bound=record.identity.revision if record.enabled else None,
        agent_facing=agent_facing,
    )


def _permissions_here(context: RegistryContext, record: PluginRecord, *, agent_facing: bool) -> PluginPermissionsResult:
    """The record's permissions, with Core among its roles while the tool host serves it the package's tools."""
    found = _build_permissions(record, agent_facing=agent_facing)
    if "core" in found.roles or not record.owner_metadata.get("managed_package"):
        return found
    served = core_access(Path(context.workspace), record.id, _effective_edition(context))
    return replace(found, roles=(*found.roles, "core")) if served else found


def list_plugins(
    context: RegistryContext,
    *,
    origin: PluginOrigin | None = None,
    edition_scope: EditionScope | None = None,
    capability: CapabilityKind | None = None,
    experimental: bool | None = None,
    include_unavailable: bool = True,
    agent_facing: bool | None = None,
) -> PluginListResult:
    """`plugins.list`: read-only unified projection across all plugin origins."""
    strip = context.is_agent_facing if agent_facing is None else agent_facing
    records, _ = _build_all_records(context)
    filtered = tuple(
        rec
        for rec in records
        if (origin is None or rec.identity.origin is origin)
        and (edition_scope is None or rec.identity.edition_scope is edition_scope)
        and (experimental is None or rec.identity.experimental is experimental)
        and (include_unavailable or rec.eligibility is EligibilityState.ELIGIBLE)
        and (capability is None or any(c.kind is capability for c in rec.capabilities))
    )
    return PluginListResult(
        edition=_effective_edition(context),
        actor_role=context.actor_role,
        agent_facing=strip,
        plugins=filtered,
        capabilities=tuple(cap for rec in filtered for cap in rec.capabilities),
        provider_capabilities=tuple(prov for rec in filtered for prov in rec.provider_capabilities),
    )


def inspect_plugin(
    context: RegistryContext,
    plugin_id: str,
    *,
    agent_facing: bool | None = None,
) -> PluginInspectResult:
    """`plugins.inspect`: detailed read-only projection, permissions, and activity for one package."""
    strip = context.is_agent_facing if agent_facing is None else agent_facing
    records, rows = _build_all_records(context, only_id=plugin_id)
    record = next((rec for rec in records if rec.id == plugin_id), None)
    if record is None:
        raise PluginNotFoundError(plugin_id)
    entries, sources, act_err, committed_eff, pending_eff = extract_activity(rows, plugin_id)
    return PluginInspectResult(
        plugin=record,
        permissions=_permissions_here(context, record, agent_facing=strip),
        activity=PluginActivityResult(
            plugin_id=plugin_id,
            runtime_activity=record.runtime_activity,
            entries=entries,
            active_sources=sources,
            last_error=record.last_error or act_err,
            committed_setting_effect=committed_eff,
            pending_effect_id=pending_eff,
            agent_facing=strip,
        ),
        agent_facing=strip,
        test_report=_test_report(context, record),
    )


def _test_report(context: RegistryContext, record: PluginRecord) -> PluginTestReport | None:
    state = _effective_state_dir(context)
    if state is None or record.identity.packaging is not PackagingKind.LOCAL_PLUGIN:
        return None
    source = record.owner_metadata.get("source_dir")
    return last_report(
        state, record.id, digest=record.identity.revision, source=Path(source) if isinstance(source, str) else None
    )


def plugin_permissions(
    context: RegistryContext,
    plugin_id: str,
    *,
    agent_facing: bool | None = None,
) -> PluginPermissionsResult:
    """`plugins.permissions`: inspect declared vs effective permissions and approval bindings."""
    strip = context.is_agent_facing if agent_facing is None else agent_facing
    records, _ = _build_all_records(context, only_id=plugin_id)
    record = next((rec for rec in records if rec.id == plugin_id), None)
    if record is None:
        raise PluginNotFoundError(plugin_id)
    return _permissions_here(context, record, agent_facing=strip)


def plugin_activity(
    context: RegistryContext,
    plugin_id: str | None = None,
    *,
    limit: int = 50,
    agent_facing: bool | None = None,
) -> PluginActivityResult:
    """`plugins.activity`: inspect actual runtime and approval journal history."""
    strip = context.is_agent_facing if agent_facing is None else agent_facing
    records, rows = _build_all_records(context, only_id=plugin_id)
    record = next((rec for rec in records if rec.id == plugin_id), None) if plugin_id is not None else None
    if plugin_id is not None and record is None:
        raise PluginNotFoundError(plugin_id)
    entries, sources, act_err, committed_eff, pending_eff = extract_activity(rows, plugin_id, limit=limit)
    if record is not None:
        runtime_state, last_err = record.runtime_activity, record.last_error or act_err
    else:
        runtime_state = (
            RuntimeActivityState.ACTIVE
            if any(r.runtime_activity is RuntimeActivityState.ACTIVE for r in records)
            else RuntimeActivityState.IDLE
        )
        last_err = act_err
    return PluginActivityResult(
        plugin_id=plugin_id,
        runtime_activity=runtime_state,
        entries=entries,
        active_sources=sources,
        last_error=last_err,
        committed_setting_effect=committed_eff,
        pending_effect_id=pending_eff,
        agent_facing=strip,
    )


def enable_plugin(context: RegistryContext, plugin_id: str) -> PluginMutationResult:
    """`plugins.enable`: owner-only activation reusing the versioned approval path."""
    if context.is_agent_facing:
        raise PluginAccessDeniedError(plugin_id, "owner_required")
    record = inspect_plugin(context, plugin_id, agent_facing=False).plugin
    if record.eligibility is EligibilityState.EDITION_UNAVAILABLE:
        raise PluginEditionUnavailableError(plugin_id, _effective_edition(context))
    if plugin_id in WITHOUT_DATA:
        refused = data_refusal(HostedPack(plugin_id))
        raise PluginRegistryError(refused.code, refused.stage, refused.cause, refused.detail)
    if not record.effective_config.valid:
        diags = record.effective_config.unsupported_options + record.effective_config.errors
        raise PluginConfigError("plugin_config_invalid", plugin_id, diags)
    if record.declared_activation is Activation.ALWAYS:
        return PluginMutationResult(
            OP_ENABLE, plugin_id, "active", True,
            revision=record.identity.revision,
            receipt=MappingProxyType({"pack": plugin_id, "enabled": True, "activation": "always"}),
        )
    if context.client is None:
        raise PluginRegistryError("client_required", "mutate", "missing_runtime_client")

    from . import plugin_commands

    if plugin_id in PUBLIC_PACKS or plugin_id in INLINE_APPROVAL_PACKS:
        raw = plugin_commands.run(context.client, context.workspace, plugin_action="enable", pack=plugin_id)
        return PluginMutationResult(
            OP_ENABLE, plugin_id,
            status=str(raw.get("status", "active" if raw.get("enabled") else "approval_required")),
            enabled=bool(raw.get("enabled", False)),
            effect_id=raw.get("effect"),
            digest=raw.get("digest"),
            revision=raw.get("environment") or raw.get("digest") or record.identity.revision,
            receipt=MappingProxyType(raw),
        )
    if record.identity.packaging is PackagingKind.LOCAL_PLUGIN:
        raise PluginRegistryError(
            record.refusal_reason or "plugin_package_change_required", "activate", "package_changes_use_the_store"
        )
    if record.identity.packaging is PackagingKind.BUNDLED_IN_PROCESS:
        if record.eligibility is not EligibilityState.ELIGIBLE or record.identity.revision is None:
            raise PluginRegistryError(record.refusal_reason or "plugin_unavailable", "activate", "unverified_package")
        if record.enabled and record.ready:
            return PluginMutationResult(
                OP_ENABLE, plugin_id, "active", True,
                revision=record.identity.revision,
                receipt=MappingProxyType({"pack": plugin_id, "enabled": True, "digest": record.identity.revision}),
            )
        context.client.send("start")
        previous = plugin_commands._latest(context.client, plugin_id)
        raw = plugin_commands._propose(
            context.client,
            f"synth-plugin-{plugin_id}.json",
            {"pack": plugin_id, "enabled": True, "digest": record.identity.revision},
            previous,
        )
        return PluginMutationResult(
            OP_ENABLE, plugin_id,
            status=str(raw.get("status", "approval_required")),
            enabled=False,
            effect_id=raw.get("effect"),
            digest=raw.get("digest"),
            revision=record.identity.revision,
            receipt=MappingProxyType(raw),
        )
    raise PluginRegistryError(
        "plugin_not_enableable",
        "mutate",
        f"packaging_{record.identity.packaging.value}",
        f"{plugin_id} uses its dedicated registration or grant lifecycle",
    )


def disable_plugin(context: RegistryContext, plugin_id: str) -> PluginMutationResult:
    """`plugins.disable`: owner-only revocation reusing the versioned approval path."""
    if context.is_agent_facing:
        raise PluginAccessDeniedError(plugin_id, "owner_required")
    record = inspect_plugin(context, plugin_id, agent_facing=False).plugin
    if not record.can_disable:
        raise PluginImmutableError(plugin_id)
    if record.identity.packaging is PackagingKind.LOCAL_INDEX:
        if context.local is None:
            raise PluginRegistryError("local_context_required", "mutate", "missing_local_store")
        from .companion.catalog import disable_index

        raw = disable_index(context.local)
        return PluginMutationResult(OP_DISABLE, plugin_id, "disabled", False, receipt=MappingProxyType(raw))
    if context.client is None:
        raise PluginRegistryError("client_required", "mutate", "missing_runtime_client")

    from . import plugin_commands

    if plugin_id in PUBLIC_PACKS or plugin_id in INLINE_APPROVAL_PACKS:
        raw = plugin_commands.run(context.client, context.workspace, plugin_action="disable", pack=plugin_id)
        return PluginMutationResult(
            OP_DISABLE, plugin_id,
            status=str(raw.get("status", "disabled")),
            enabled=bool(raw.get("enabled", False)),
            effect_id=raw.get("effect"),
            digest=raw.get("digest"),
            revision=record.identity.revision,
            receipt=MappingProxyType(raw),
        )
    if record.identity.packaging in (PackagingKind.LOCAL_PLUGIN, PackagingKind.BUNDLED_IN_PROCESS):
        context.client.send("start")
        previous = plugin_commands._latest(context.client, plugin_id)
        if previous is not None and json.loads(previous["content"]).get("enabled") is True:
            raw = plugin_commands._propose(
                context.client,
                f"synth-plugin-{plugin_id}.json",
                {"pack": plugin_id, "enabled": False},
                previous,
            )
            return PluginMutationResult(
                OP_DISABLE, plugin_id,
                status=str(raw.get("status", "approval_required")),
                enabled=False,
                effect_id=raw.get("effect"),
                digest=raw.get("digest"),
                revision=record.identity.revision,
                receipt=MappingProxyType(raw),
            )
        return PluginMutationResult(
            OP_DISABLE, plugin_id, "disabled", False,
            revision=record.identity.revision,
            receipt=MappingProxyType({"pack": plugin_id, "enabled": False}),
        )
    raise PluginRegistryError("plugin_not_disableable", "mutate", f"packaging_{record.identity.packaging.value}")
