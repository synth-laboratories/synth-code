"""Metadata-only discovery helpers for the unified plugin registry (SUB-589).

Reads manifests, wheel records, local plugin directories, downloaded packs, MCP server configs,
companion descriptors, and journal activity strictly from metadata/data files — NEVER imports
inactive checkout or plugin code.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any

from synth_code_plugins._sdk import discovery
from synth_code_plugins._sdk.contracts import (
    Activation,
    ContractError,
    Manifest,
    Permission,
    SourceProducer,
)
from synth_code_plugins._sdk.manifest import load_manifest
from synth_code_plugins._sdk.release_gate import gate_manifest

from . import downloaded_extensions, downloaded_packs
from .plugin_config import (
    ConfigDiagnostic, ConfigLayer, ResolvedConfig, load_plugin_config_file, resolve_layered_config,
)
from .plugin_registry_types import (
    ActivationPreference, CapabilityDescriptor, CapabilityKind, DependencyKind, EditionScope,
    EffectiveScope, EligibilityState, ModelDiscoveryCapability, PackageIdentity, PackagingKind,
    PluginActivityEvent, PluginDependency, PluginError, PluginOrigin, PluginRecord,
    PluginRegistryError, ReadinessState, RegistryContext, RuntimeActivityState,
)
from .side_agents_preference import default_preference_state_dir

__all__ = [
    "LayerConfigBundle", "apply_config_gate", "capabilities_from_manifest", "companion_records",
    "discover_downloaded_packs", "discover_local_plugins", "discover_mcp_servers",
    "extract_activity", "hash_directory_metadata", "load_checkout_manifest", "load_layer_configs",
    "plugins_root", "provider_capabilities_for", "resolve_pack_config",
]

_LOCAL_MANIFEST_MAX_BYTES = 64 * 1024
_EVALUATOR_PACKS = frozenset({"dspy", "gepa-ai", "hillclimb", "tracepress"})

LayerConfigBundle = tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    list[ConfigDiagnostic],
    list[str],
]


def plugins_root() -> Path:
    """Locate `synth_code_plugins/` on disk without importing any plugin submodule."""
    return Path(discovery.__file__).resolve().parents[1]


def read_regular_text(path: Path, *, max_bytes: int = _LOCAL_MANIFEST_MAX_BYTES) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise PluginRegistryError("plugin_symlink_refused", "discover", "symlink_refused", path.name) from error
        raise PluginRegistryError("plugin_manifest_unreadable", "discover", type(error).__name__, path.name) from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PluginRegistryError("plugin_manifest_invalid", "discover", "not_regular_file", path.name)
        if info.st_size > max_bytes:
            raise PluginRegistryError("plugin_manifest_invalid", "discover", "exceeds_byte_limit", path.name)
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise PluginRegistryError("plugin_manifest_invalid", "discover", "exceeds_byte_limit", path.name)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PluginRegistryError("plugin_manifest_invalid", "discover", "invalid_utf8", path.name) from error


def hash_directory_metadata(plugin_dir: Path) -> str:
    """Compute a deterministic content digest over regular files without executing code."""
    digest = hashlib.sha256()
    for entry in sorted(plugin_dir.rglob("*")):
        if "__pycache__" in entry.parts or entry.suffix == ".pyc":
            continue
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise PluginRegistryError("plugin_symlink_refused", "discover", "symlink_in_plugin_dir", entry.name)
        if not stat.S_ISREG(info.st_mode):
            continue
        rel = entry.relative_to(plugin_dir).as_posix()
        with entry.open("rb") as stream:
            file_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        digest.update(rel.encode("utf-8") + b"\0" + file_hash.encode("ascii") + b"\0")
    return digest.hexdigest()


def load_checkout_manifest(pack_id: str, entry_value: str) -> tuple[Manifest | None, Path | None, PluginError | None]:
    module_path = entry_value.split(":", 1)[0]
    parts = module_path.split(".")
    if len(parts) < 2 or parts[0] != "synth_code_plugins":
        return None, None, PluginError("plugin_manifest_invalid", "discover", "unexpected_entry_target", entry_value)
    plugin_dir = plugins_root().joinpath(*parts[1:])
    manifest_path = plugin_dir / "plugin.toml"
    if not manifest_path.is_file():
        return None, plugin_dir, PluginError("plugin_manifest_missing", "discover", "manifest_absent", str(manifest_path))
    try:
        gated = gate_manifest(load_manifest(read_regular_text(manifest_path))).manifest
        return gated, plugin_dir, None
    except (ContractError, PluginRegistryError) as error:
        code = error.refusal.code.value if isinstance(error, ContractError) else error.code
        return None, plugin_dir, PluginError(code, "discover", "manifest_invalid", str(error))


def capabilities_from_manifest(
    pack_id: str,
    manifest: Manifest,
    *,
    plugin_dir: Path | None = None,
) -> tuple[tuple[CapabilityDescriptor, ...], tuple[PluginDependency, ...]]:
    caps: list[CapabilityDescriptor] = []
    deps: list[PluginDependency] = []
    seen_deps: set[str] = set()

    if manifest.tool is not None:
        caps.append(
            CapabilityDescriptor(
                id=manifest.tool.name,
                kind=CapabilityKind.TOOL,
                package_id=pack_id,
                version=manifest.version,
                details=MappingProxyType(
                    {
                        "verbs": [v.id for v in manifest.tool.verbs],
                        "approvals": {v.id: v.approval.value for v in manifest.tool.verbs},
                    }
                ),
            )
        )
    if manifest.entrypoints.skill is not None or (plugin_dir is not None and (plugin_dir / "SKILL.md").is_file()):
        caps.append(CapabilityDescriptor(id=f"{pack_id}:skill", kind=CapabilityKind.SKILL, package_id=pack_id, version=manifest.version))
    if plugin_dir is not None and (plugin_dir / "skills").is_dir():
        for skill_md in sorted((plugin_dir / "skills").glob("*/SKILL.md")):
            caps.append(
                CapabilityDescriptor(
                    id=f"{pack_id}:skill:{skill_md.parent.name}",
                    kind=CapabilityKind.SKILL,
                    package_id=pack_id,
                    version=manifest.version,
                )
            )
    for src in manifest.sources:
        caps.append(
            CapabilityDescriptor(
                id=src.id,
                kind=CapabilityKind.SOURCE,
                package_id=pack_id,
                version=str(src.dialect_version),
                details=MappingProxyType({"dialect": src.dialect, "transport": src.transport.value}),
            )
        )
        if src.producer is SourceProducer.GLYPH and pack_id != "glyph" and "glyph" not in seen_deps:
            seen_deps.add("glyph")
            deps.append(PluginDependency(target="glyph", kind=DependencyKind.PACKAGE))
    for panel in manifest.panels:
        caps.append(
            CapabilityDescriptor(
                id=panel.id,
                kind=CapabilityKind.PANEL,
                package_id=pack_id,
                version=manifest.version,
                details=MappingProxyType({"sources": list(panel.sources)}),
            )
        )
    for view in manifest.views:
        caps.append(
            CapabilityDescriptor(
                id=view.id,
                kind=CapabilityKind.VIEW,
                package_id=pack_id,
                version=manifest.version,
                details=MappingProxyType({"panel": view.panel, "density": view.density.value, "primitive": view.primitive.value}),
            )
        )
    if pack_id == "core":
        caps.append(CapabilityDescriptor(id="core:harness", kind=CapabilityKind.SERVICE, package_id=pack_id, version=manifest.version))
    elif pack_id == "subagents":
        caps.append(
            CapabilityDescriptor(
                id="subagents:side_agents",
                kind=CapabilityKind.ROLE,
                package_id=pack_id,
                version=manifest.version,
                details=MappingProxyType({"roles": ["advisor", "manager", "visualizer", "subagent"]}),
            )
        )
    elif pack_id == "jobs":
        caps.append(CapabilityDescriptor(id="jobs:scheduler", kind=CapabilityKind.SERVICE, package_id=pack_id, version=manifest.version))
    if pack_id in _EVALUATOR_PACKS:
        caps.append(CapabilityDescriptor(id=f"{pack_id}:evaluator", kind=CapabilityKind.EVALUATOR, package_id=pack_id, version=manifest.version))
    return tuple(caps), tuple(deps)


def provider_capabilities_for(pack_id: str) -> tuple[ModelDiscoveryCapability, ...]:
    if pack_id == "core":
        return (ModelDiscoveryCapability("synth", "v1", True, "core", models_eligible_implied=False),)
    if pack_id == "codex":
        return (ModelDiscoveryCapability("chatgpt-subscription", "v1", True, "codex", models_eligible_implied=False),)
    return ()


def load_layer_configs(context: RegistryContext) -> LayerConfigBundle:
    user_map: dict[str, dict[str, Any]] = {}
    project_map: dict[str, dict[str, Any]] = {}
    session_map: dict[str, dict[str, Any]] = {}
    global_diags: list[ConfigDiagnostic] = []
    config_files: list[str] = []

    user_root = Path(context.user_state_dir) if context.user_state_dir is not None else default_preference_state_dir()
    user_file = user_root / "plugins.toml"
    loaded_user, diags = load_plugin_config_file(user_file, ConfigLayer.USER)
    if loaded_user or diags:
        config_files.append(str(user_file))
    user_map.update(loaded_user)
    global_diags.extend(diags)

    for rel, section_required in (("synth-code.toml", True), (".synth/plugins.toml", False)):
        path = Path(context.workspace) / rel
        loaded_proj, p_diags = load_plugin_config_file(path, ConfigLayer.PROJECT, section_required=section_required)
        if loaded_proj or p_diags:
            config_files.append(str(path))
        for pid, table in loaded_proj.items():
            project_map.setdefault(pid, {}).update(table)
        global_diags.extend(p_diags)

    for src, target in ((context.user_config, user_map), (context.project_config, project_map), (context.session_config, session_map)):
        if src:
            for pid, table in src.items():
                target.setdefault(pid, {}).update(dict(table))
    return user_map, project_map, session_map, global_diags, config_files


def resolve_pack_config(
    pack_id: str,
    *,
    built_in_enabled: bool,
    default_scope: EffectiveScope,
    manifest: Manifest | None,
    declared_activation: Activation,
    user_cfg: Mapping[str, Any] | None,
    project_cfg: Mapping[str, Any] | None,
    session_cfg: Mapping[str, Any] | None,
    extra_diags: Sequence[ConfigDiagnostic],
    config_files: Sequence[str],
) -> ResolvedConfig:
    built_in: dict[str, Any] = {
        "enabled": built_in_enabled,
        "scope": default_scope.value,
        "network": bool(manifest and Permission.NETWORK in manifest.permissions),
    }
    policy: dict[str, Any] = {}
    if manifest is not None and Permission.NETWORK not in manifest.permissions:
        policy["network"] = False
    immutable = frozenset({"enabled"}) if declared_activation is Activation.ALWAYS else frozenset()
    return resolve_layered_config(
        pack_id,
        built_in=built_in,
        user=user_cfg,
        project=project_cfg,
        session=session_cfg,
        immutable_keys=immutable,
        policy_constraints=policy,
        extra_errors=extra_diags,
        config_files=config_files,
    )


def apply_config_gate(
    *,
    effective_config: ResolvedConfig,
    enabled: bool,
    ready: bool,
    readiness: ReadinessState,
    refusal_reason: str | None,
    last_error: PluginError | None,
    declared_activation: Activation,
) -> tuple[bool, bool, ReadinessState, str | None, PluginError | None]:
    if effective_config.valid:
        return enabled, ready, readiness, refusal_reason, last_error
    first = (effective_config.unsupported_options + effective_config.errors)[0]
    err = PluginError(first.code.value, "config", first.key or "config", first.detail)
    if declared_activation is Activation.ALWAYS:
        return enabled, False, ReadinessState.REFUSED, first.code.value, err
    return False, False, ReadinessState.REFUSED, first.code.value, err


def extract_activity(
    rows: Sequence[Mapping[str, Any]],
    plugin_id: str | None,
    *,
    limit: int = 50,
) -> tuple[tuple[PluginActivityEvent, ...], tuple[str, ...], PluginError | None, str | None, str | None]:
    target_name = f"synth-plugin-{plugin_id}.json" if plugin_id else None
    effect_to_plugin: dict[str, str] = {}
    entries: list[PluginActivityEvent] = []
    active_sources: set[str] = set()
    last_error: PluginError | None = None
    committed_setting: str | None = None
    pending_effect: str | None = None
    terminal_effects: set[str] = set()

    for row in rows:
        kind = str(row.get("kind", ""))
        seq = int(row.get("seq", 0))
        payload = row.get("payload") or {}
        if not isinstance(payload, Mapping):
            continue
        actor = row.get("actor_ref")
        actor_kind = actor.get("kind") if isinstance(actor, Mapping) else None
        effect = payload.get("effect") if isinstance(payload.get("effect"), str) else None
        target = payload.get("target") if isinstance(payload.get("target"), str) else None

        matched: str | None = None
        if target and target.startswith("synth-plugin-") and target.endswith(".json"):
            matched = target.removeprefix("synth-plugin-").removesuffix(".json")
            if effect:
                effect_to_plugin[effect] = matched
        elif effect and effect in effect_to_plugin:
            matched = effect_to_plugin[effect]
        elif isinstance(payload.get("plugin"), str):
            matched = payload["plugin"]

        if plugin_id is not None and matched != plugin_id:
            if target_name is None or target != target_name:
                continue
            matched = plugin_id
        if matched is None:
            continue

        refusal = payload.get("refusal") if isinstance(payload.get("refusal"), Mapping) else None
        refusal_code = str(refusal["code"]) if refusal and "code" in refusal else None
        phase = None
        if kind == "effect.proposed":
            phase = "proposed"
            if effect and effect.startswith("pack-setting-"):
                pending_effect = effect
        elif kind == "effect.approved":
            phase = "approved"
        elif kind == "effect.succeeded" or (kind == "effect.reconciled" and payload.get("result") == "succeeded"):
            phase = "succeeded"
            if effect:
                terminal_effects.add(effect)
                if effect.startswith("pack-setting-"):
                    committed_setting = effect
                    if pending_effect == effect:
                        pending_effect = None
        elif kind in ("effect.denied", "effect.superseded", "effect.refused") or (
            kind == "effect.reconciled" and payload.get("result") == "refused"
        ):
            phase = "refused" if "refused" in kind else "replaced" if kind == "effect.superseded" else "denied"
            if effect:
                terminal_effects.add(effect)
                if pending_effect == effect:
                    pending_effect = None
            if refusal:
                last_error = PluginError(
                    code=str(refusal.get("code", "effect_refused")),
                    stage=str(refusal.get("stage", "dispatch")),
                    cause=str(refusal.get("cause", "refused")),
                    detail=str(refusal["detail"]) if "detail" in refusal else None,
                )
        elif kind.startswith("source."):
            src_id = payload.get("source")
            if isinstance(src_id, str) and src_id:
                if kind == "source.health" and payload.get("state") in ("error", "unavailable"):
                    active_sources.discard(src_id)
                else:
                    active_sources.add(src_id)
            phase = kind.removeprefix("source.")

        entries.append(
            PluginActivityEvent(
                seq=seq,
                kind=kind,
                plugin_id=matched,
                effect_id=effect,
                actor_kind=str(actor_kind) if actor_kind is not None else None,
                phase=phase,
                refusal_code=refusal_code,
                summary=f"{kind} ({matched})",
            )
        )

    if pending_effect in terminal_effects:
        pending_effect = None
    bounded = tuple(entries[-max(1, limit) :]) if entries else ()
    return bounded, tuple(sorted(active_sources)), last_error, committed_setting, pending_effect


def committed_setting_for(
    context: RegistryContext,
    pack_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    if context.client is None:
        return None, {}, None
    from . import plugin_commands

    committed, _, candidates, _, terminal = plugin_commands._scan_setting_events(context.client, pack_id, rows=rows)
    pending_id = next((eff for _, _, eff, *_ in reversed(candidates) if eff not in terminal), None)
    if not committed:
        return None, {}, pending_id
    previous = plugin_commands._setting(context.client, pack_id, committed[-1])
    return previous, json.loads(previous["content"]), pending_id


def discover_local_plugins(
    context: RegistryContext,
    root: Path,
    origin: PluginOrigin,
    rows: Sequence[Mapping[str, Any]],
    layer_maps: LayerConfigBundle,
) -> list[PluginRecord]:
    """Discover local project/user plugins strictly from metadata files (NEVER imports `.py`)."""
    if not root.is_dir() or root.is_symlink():
        return []
    user_map, project_map, session_map, global_diags, config_files = layer_maps
    default_scope = EffectiveScope.PROJECT if origin is PluginOrigin.PROJECT else EffectiveScope.USER
    records: list[PluginRecord] = []

    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        manifest_path = child / "plugin.toml"
        if not manifest_path.exists() and not manifest_path.is_symlink():
            continue

        manifest: Manifest | None = None
        revision: str | None = None
        last_error: PluginError | None = None
        refusal_reason: str | None = None
        pack_id = child.name
        try:
            manifest = load_manifest(read_regular_text(manifest_path))
            pack_id = manifest.id
            revision = hash_directory_metadata(child)
        except (ContractError, PluginRegistryError) as error:
            code = error.refusal.code.value if isinstance(error, ContractError) else error.code
            last_error = PluginError(code, "discover", "manifest_invalid", str(error))
            refusal_reason = code

        caps, deps = capabilities_from_manifest(pack_id, manifest, plugin_dir=child) if manifest else ((), ())
        views_dir = child / "views"
        if views_dir.is_dir() and not views_dir.is_symlink():
            extra = [
                CapabilityDescriptor(
                    id=f"{pack_id}:view:{vt.stem}",
                    kind=CapabilityKind.VIEW,
                    package_id=pack_id,
                    version=manifest.version if manifest else "0.0.0",
                )
                for vt in sorted(views_dir.glob("*.toml"))
                if not vt.is_symlink() and vt.is_file()
            ]
            caps = (*caps, *extra)

        declared_activation = manifest.activation if manifest else Activation.EXPLICIT
        previous, setting, pending_id = committed_setting_for(context, pack_id, rows)
        enabled = False
        ready = False
        eligibility = EligibilityState.ELIGIBLE if manifest is not None else EligibilityState.UNVERIFIED
        readiness = ReadinessState.DISABLED if manifest is not None else ReadinessState.REFUSED
        activation_pref = ActivationPreference.DISABLED

        if manifest is not None and setting.get("enabled") is True:
            if setting == {"pack": pack_id, "enabled": True, "digest": revision}:
                enabled, ready = True, True
                activation_pref = ActivationPreference.ENABLED
                readiness = ReadinessState.READY
            else:
                activation_pref = ActivationPreference.APPROVAL_REQUIRED
                readiness = ReadinessState.AWAITING_APPROVAL
                refusal_reason = "approval_required"
        elif pending_id and manifest is not None:
            activation_pref = ActivationPreference.APPROVAL_REQUIRED
            readiness = ReadinessState.AWAITING_APPROVAL

        effective_session = dict(session_map.get(pack_id, {}))
        if previous is not None and "enabled" not in effective_session and isinstance(setting.get("enabled"), bool):
            effective_session["enabled"] = setting["enabled"]

        effective_config = resolve_pack_config(
            pack_id,
            built_in_enabled=False,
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

        _, active_sources, activity_err, committed_eff, _ = extract_activity(rows, pack_id, limit=16)
        if last_error is None and activity_err is not None:
            last_error = activity_err
        runtime_activity = (
            RuntimeActivityState.ACTIVE
            if enabled and active_sources
            else (RuntimeActivityState.IDLE if enabled else RuntimeActivityState.INACTIVE)
        )

        records.append(
            PluginRecord(
                identity=PackageIdentity(pack_id, manifest.version if manifest else "0.0.0", revision, origin, PackagingKind.LOCAL_PLUGIN, EditionScope.PUBLIC, False),
                effective_scope=EffectiveScope(effective_config.values.get("scope", default_scope.value)),
                capabilities=caps, provider_capabilities=(), dependencies=deps,
                declared_activation=declared_activation, activation_preference=activation_pref,
                eligibility=eligibility, readiness=readiness, runtime_activity=runtime_activity,
                enabled=enabled, ready=ready, present=manifest is not None, can_disable=True,
                permissions=tuple(sorted(p.value for p in manifest.permissions)) if manifest else (),
                roles=("owner",), refusal_reason=refusal_reason, last_error=last_error,
                effective_config=effective_config,
                owner_metadata=MappingProxyType({"manifest_path": str(manifest_path), "committed_effect_id": committed_eff, "pending_effect_id": pending_id}),
            )
        )
    return records


def discover_downloaded_packs(context: RegistryContext, layer_maps: LayerConfigBundle) -> list[PluginRecord]:
    try:
        names = downloaded_packs.installed()
    except OSError:
        return []
    user_map, project_map, session_map, global_diags, config_files = layer_maps
    records: list[PluginRecord] = []
    for name in names:
        manifest: Manifest | None = None
        revision: str | None = None
        last_error: PluginError | None = None
        try:
            raw = downloaded_extensions.read("pack", name)
            artifact = json.loads(raw)
            manifest = load_manifest(artifact["manifest"])
            revision = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        except (OSError, ValueError, KeyError, ContractError) as error:
            code = error.refusal.code.value if isinstance(error, ContractError) else "pack_manifest_invalid"
            last_error = PluginError(code, "discover", type(error).__name__, str(error))
        caps, deps = capabilities_from_manifest(name, manifest) if manifest else ((), ())
        activation = manifest.activation if manifest else Activation.EXPLICIT
        effective_config = resolve_pack_config(
            name, built_in_enabled=False, default_scope=EffectiveScope.USER, manifest=manifest,
            declared_activation=activation, user_cfg=user_map.get(name), project_cfg=project_map.get(name),
            session_cfg=session_map.get(name), extra_diags=[d for d in global_diags if d.key in (None, name)],
            config_files=config_files,
        )
        ok = manifest is not None and effective_config.valid
        refusal = last_error.code if last_error else (None if effective_config.valid else "plugin_config_invalid")
        records.append(
            PluginRecord(
                identity=PackageIdentity(name, manifest.version if manifest else "0.0.0", revision, PluginOrigin.COMMUNITY, PackagingKind.DOWNLOADED_PACK, EditionScope.PUBLIC, False),
                effective_scope=EffectiveScope.USER, capabilities=caps, provider_capabilities=(), dependencies=deps,
                declared_activation=activation, activation_preference=ActivationPreference.DISABLED,
                eligibility=EligibilityState.ELIGIBLE if manifest else EligibilityState.UNVERIFIED,
                readiness=ReadinessState.DISABLED if ok else ReadinessState.REFUSED,
                runtime_activity=RuntimeActivityState.INACTIVE if ok else RuntimeActivityState.ERROR,
                enabled=False, ready=False, present=manifest is not None, can_disable=True,
                permissions=tuple(sorted(p.value for p in manifest.permissions)) if manifest else (),
                roles=("owner",), refusal_reason=refusal, last_error=last_error,
                effective_config=effective_config, owner_metadata=MappingProxyType({"source": "downloaded_pack"}),
            )
        )
    return records


def discover_mcp_servers(context: RegistryContext, layer_maps: LayerConfigBundle) -> list[PluginRecord]:
    from .mcp_host.registry import default_mcp_home

    mcp_root = Path(context.mcp_home) if context.mcp_home is not None else default_mcp_home()
    servers_dir = mcp_root / "servers"
    if not servers_dir.is_dir() or servers_dir.is_symlink():
        return []
    user_map, project_map, session_map, global_diags, config_files = layer_maps
    records: list[PluginRecord] = []
    for path in sorted(servers_dir.glob("*.toml")):
        if path.is_symlink() or not path.is_file():
            continue
        server_id, pkg_id = path.stem, f"mcp:{path.stem}"
        raw: dict[str, Any] | None = None
        revision: str | None = None
        last_error: PluginError | None = None
        try:
            text = read_regular_text(path)
            raw = tomllib.loads(text)
            revision = hashlib.sha256(text.encode("utf-8")).hexdigest()
        except (PluginRegistryError, tomllib.TOMLDecodeError) as error:
            code = error.code if isinstance(error, PluginRegistryError) else "mcp_config_invalid"
            last_error = PluginError(code, "discover", type(error).__name__, str(error))
        transport = str((raw or {}).get("transport", "streamable_http"))
        effective_config = resolve_layered_config(
            pkg_id, built_in={"enabled": raw is not None, "scope": EffectiveScope.USER.value, "network": transport != "stdio"},
            user=user_map.get(pkg_id), project=project_map.get(pkg_id), session=session_map.get(pkg_id),
            extra_errors=[d for d in global_diags if d.key in (None, pkg_id)], config_files=config_files,
        )
        ok = raw is not None and effective_config.valid
        refusal = last_error.code if last_error else (None if effective_config.valid else "plugin_config_invalid")
        records.append(
            PluginRecord(
                identity=PackageIdentity(pkg_id, "1", revision, PluginOrigin.USER, PackagingKind.MCP_SERVER, EditionScope.PUBLIC, False),
                effective_scope=EffectiveScope.USER,
                capabilities=(CapabilityDescriptor(server_id, CapabilityKind.MCP_SERVER, pkg_id, "1", details=MappingProxyType({"transport": transport})),),
                provider_capabilities=(), dependencies=(), declared_activation=Activation.EXPLICIT,
                activation_preference=ActivationPreference.ENABLED if ok else ActivationPreference.DISABLED,
                eligibility=EligibilityState.ELIGIBLE if raw is not None else EligibilityState.UNVERIFIED,
                readiness=ReadinessState.READY if ok else ReadinessState.REFUSED,
                runtime_activity=RuntimeActivityState.IDLE if ok else RuntimeActivityState.ERROR,
                enabled=ok, ready=ok, present=raw is not None, can_disable=True,
                permissions=("network",) if transport != "stdio" else ("subprocess",), roles=("owner", "core"),
                refusal_reason=refusal, last_error=last_error, effective_config=effective_config,
                owner_metadata=MappingProxyType({"server_config": str(path), "transport": transport}),
            )
        )
    return records


def _local_index_digest() -> str | None:
    """Hash `synth_code_plugins/hillclimb/local_index.py` on disk without importing `hillclimb`."""
    path = plugins_root() / "hillclimb" / "local_index.py"
    if not path.is_file() or path.is_symlink():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def companion_records(context: RegistryContext, layer_maps: LayerConfigBundle) -> list[PluginRecord]:
    if not context.include_companion:
        return []
    user_map, project_map, session_map, global_diags, config_files = layer_maps
    records: list[PluginRecord] = []

    codex_present = False
    codex_status = "absent"
    if context.local is not None and hasattr(context.local, "get"):
        from .companion.registration import registration as read_registration

        try:
            read_registration(context.local)
            codex_present = True
        except (OSError, ValueError):
            codex_present = False
    if context.client is not None and hasattr(context.client, "companion"):
        try:
            raw_status = context.client.companion("status").get("status", "unbound")
            codex_status = raw_status if codex_present else "absent"
        except (OSError, ValueError, RuntimeError):
            codex_status = "unbound" if codex_present else "absent"
    codex_enabled = codex_present and codex_status == "active"
    codex_config = resolve_layered_config(
        "codex",
        built_in={"enabled": codex_enabled, "scope": EffectiveScope.THREAD.value},
        user=user_map.get("codex"),
        project=project_map.get("codex"),
        session=session_map.get("codex"),
        extra_errors=[d for d in global_diags if d.key in (None, "codex")],
        config_files=config_files,
    )
    records.append(
        PluginRecord(
            identity=PackageIdentity("codex", "1", None, PluginOrigin.USER, PackagingKind.REMOVABLE_REGISTRATION, EditionScope.PUBLIC, False),
            effective_scope=EffectiveScope.THREAD,
            capabilities=(
                CapabilityDescriptor("codex:advisor_bridge", CapabilityKind.MCP_SERVER, "codex", "1", details=MappingProxyType({"transport": "stdio"})),
                CapabilityDescriptor("codex:advisor", CapabilityKind.ROLE, "codex", "1"),
            ),
            provider_capabilities=provider_capabilities_for("codex"), dependencies=(),
            declared_activation=Activation.EXPLICIT,
            activation_preference=ActivationPreference.ENABLED if codex_enabled else ActivationPreference.DISABLED,
            eligibility=EligibilityState.ELIGIBLE if codex_present else EligibilityState.UNAVAILABLE,
            readiness=ReadinessState.READY if (codex_enabled and codex_config.valid) else (ReadinessState.DISABLED if codex_present else ReadinessState.UNAVAILABLE),
            runtime_activity=RuntimeActivityState.ACTIVE if codex_enabled else RuntimeActivityState.INACTIVE,
            enabled=codex_enabled and codex_config.valid, ready=codex_enabled and codex_config.valid,
            present=codex_present, can_disable=True, permissions=("checkpoints", "inbox", "scoped_readback"),
            roles=("advisor",), refusal_reason=None if codex_present else "registration_absent",
            last_error=None, effective_config=codex_config,
            owner_metadata=MappingProxyType({"companion_status": codex_status, "cost": "bound_review", "destination": "stdio"}),
        )
    )

    idx_digest = _local_index_digest()
    grant: Mapping[str, Any] | None = None
    if context.local is not None and hasattr(context.local, "get") and idx_digest is not None:
        raw_grant = context.local.get("index")
        role_check = "codex" if context.is_agent_facing else context.actor_role
        if isinstance(raw_grant, Mapping) and raw_grant.get("active") is True and raw_grant.get("digest") == idx_digest and role_check in raw_grant.get("roles", ()):
            grant = raw_grant
    idx_enabled = grant is not None
    idx_roles = tuple(grant["roles"]) if grant is not None else ()
    idx_ops = ("search", "open") if idx_enabled else ()
    idx_config = resolve_layered_config(
        "local-index", built_in={"enabled": idx_enabled, "scope": EffectiveScope.PROJECT.value, "read_only": True, "network": False},
        user=user_map.get("local-index"), project=project_map.get("local-index"), session=session_map.get("local-index"),
        policy_constraints={"network": False, "read_only": True},
        extra_errors=[d for d in global_diags if d.key in (None, "local-index")], config_files=config_files,
    )
    records.append(
        PluginRecord(
            identity=PackageIdentity("local-index", "1", idx_digest, PluginOrigin.BUILT_IN, PackagingKind.LOCAL_INDEX, EditionScope.PUBLIC, True),
            effective_scope=EffectiveScope.PROJECT,
            capabilities=(
                CapabilityDescriptor("local-index:search", CapabilityKind.TOOL, "local-index", "1", approval="read"),
                CapabilityDescriptor("local-index:open", CapabilityKind.TOOL, "local-index", "1", approval="read"),
            ),
            provider_capabilities=(), dependencies=(), declared_activation=Activation.EXPLICIT,
            activation_preference=ActivationPreference.ENABLED if idx_enabled else ActivationPreference.DISABLED,
            eligibility=EligibilityState.ELIGIBLE if idx_digest else EligibilityState.UNAVAILABLE,
            readiness=ReadinessState.READY if (idx_enabled and idx_config.valid) else ReadinessState.DISABLED,
            runtime_activity=RuntimeActivityState.ACTIVE if idx_enabled else RuntimeActivityState.INACTIVE,
            enabled=idx_enabled and idx_config.valid, ready=idx_enabled and idx_config.valid,
            present=idx_digest is not None, can_disable=True, permissions=("read",), roles=idx_roles,
            refusal_reason=None if idx_config.valid else "plugin_config_invalid", last_error=None,
            effective_config=idx_config,
            owner_metadata=MappingProxyType({"operations": list(idx_ops), "cost": "offline", "destination": "local"}),
        )
    )
    return records
