"""Plugins that live on this computer: installed packages, and folders still being written.

Both are read with the SDK's one manifest decoder. An installed package comes from the project's
package store; a folder with a `plugin.toml` that was never installed is listed as such and never
runs. Every list and page reads its packages here, so the terminal, the command line and the Mac
app cannot disagree.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, TypeAlias

from synth_code_plugins._sdk.contracts import Activation

from . import project_file
from .limits import LIMITS
from .plugin_config import ConfigDiagnostic, ResolvedConfig, resolve_layered_config
from .plugin_registry_types import (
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
from .plugin_runtime.package_graph import (
    BlockedPackage,
    InstalledPackage,
    PackageAvailability,
    admit,
    availability_of,
    service_spec,
)
from .plugin_runtime.services import ServicePluginSpec
from .plugin_sdk.bundle_models import InstalledPackageRecord, PackageError
from .plugin_sdk.contracts import PluginManifest
from .plugin_sdk.manifest import load_plugin_manifest
from .plugin_sdk.packaging import PackageManager

ConfigTables: TypeAlias = Mapping[str, Mapping[str, Any]]

__all__ = (
    "ACCESS_REVOKED",
    "AWAITS_OWNER",
    "NOT_APPROVED",
    "NOT_INSTALLED",
    "Layers",
    "block_record",
    "installed_records",
    "project_installed_package",
    "project_store",
    "project_switches",
    "read_packages",
    "source_folder_records",
)

NOT_INSTALLED = "plugin_not_installed"
NOT_APPROVED = "plugin_not_approved"
ACCESS_REVOKED = "plugin_access_revoked"
AWAITS_OWNER: Final = frozenset({NOT_APPROVED, ACCESS_REVOKED})
_AWAITED: Final[Mapping[PackageAvailability, str]] = MappingProxyType({
    PackageAvailability.UNAPPROVED: NOT_APPROVED,
    PackageAvailability.REVOKED: ACCESS_REVOKED,
})
_STORE_ROW: Final = "plugin-store"


@dataclass(frozen=True, slots=True)
class Layers:
    """The settings files as read once for one listing."""

    user: ConfigTables
    project: ConfigTables
    session: ConfigTables
    diagnostics: tuple[ConfigDiagnostic, ...] = ()
    files: tuple[str, ...] = ()

    def resolve(self, plugin_id: str, manifest: PluginManifest | None, scope: EffectiveScope) -> ResolvedConfig:
        network = manifest is not None and manifest.grants.network
        return resolve_layered_config(
            plugin_id,
            built_in={"enabled": False, "scope": scope.value, "network": network},
            user=self.user.get(plugin_id),
            project=self.project.get(plugin_id),
            session=self.session.get(plugin_id),
            policy_constraints={} if network else {"network": False},
            extra_errors=[d for d in self.diagnostics if d.key in (None, plugin_id)],
            config_files=self.files,
        )


_SWITCHES: Final = Path(".synth") / "plugins.toml"


def project_store(workspace: Path) -> Path:
    return workspace / ".synth" / "plugins"


def project_switches(workspace: Path) -> bytes | None:
    """What the project turned on, or None before it turned anything on.

    A refused file turns nothing on; the settings layer names the reason beside each package.
    """
    try:
        return project_file.read(workspace, _SWITCHES, limit=LIMITS.context_config_bytes)
    except project_file.ProjectFileRefused:
        return None


def read_packages(store: PackageManager, config: bytes | None) -> tuple[InstalledPackage, ...]:
    """What the store holds and what the project turned on, as the runtime resolves it."""
    tables = {} if config is None else tomllib.loads(config.decode("utf-8"))
    packages: list[InstalledPackage] = []
    for record in store.list_installed():
        enabled = tables.get(record.plugin_id, {}).get("enabled") is True
        availability = availability_of(record, enabled=enabled)
        spec: ServicePluginSpec | None = None
        try:
            manifest = load_plugin_manifest(Path(record.install_dir))
            spec = service_spec(manifest, revision=record.content_digest)
        except (OSError, ValueError):
            # The package page already shows the manifest error; here it provides nothing.
            availability = PackageAvailability.INVALID
        packages.append(InstalledPackage(record.plugin_id, availability, spec))
    return tuple(packages)


def installed_records(workspace: Path, layers: Layers) -> tuple[PluginRecord, ...]:
    """The project's installed packages, with what blocks each one."""
    store = PackageManager(project_store(workspace))
    try:
        blocked = admit(read_packages(store, project_switches(workspace))).blocked
    except (PackageError, project_file.ProjectFileRefused):
        return _refused_records(store, layers)
    records: list[PluginRecord] = []
    for installed in store.list_installed():
        record = project_installed_package(installed, layers)
        need = blocked.get(installed.plugin_id)
        records.append(record if need is None else block_record(record, need))
    records.extend(_refused_records(store, layers))
    return tuple(records)


def _refused_records(store: PackageManager, layers: Layers) -> tuple[PluginRecord, ...]:
    """What lies in the store and is not used: shown, so that a missing package has a reason."""
    rows: dict[str, PluginRecord] = {}
    for number, refusal in enumerate(store.refusals, 1):
        plugin_id = _STORE_ROW if number == 1 else f"{_STORE_ROW}-{number}"
        error = PluginError(refusal.code.value, "discover", refusal.subject, refusal.detail)
        rows[plugin_id] = _source_record(store.store_root, plugin_id, None, error, PluginOrigin.PROJECT, layers)
    return tuple(rows.values())


def source_folder_records(
    root: Path, origin: PluginOrigin, layers: Layers
) -> tuple[PluginRecord, ...]:
    """Plugin folders an author keeps under ``root``. Metadata is read; no code is imported."""
    if not root.is_dir() or root.is_symlink():
        return ()
    records: list[PluginRecord] = []
    for folder in sorted(root.iterdir()):
        if folder.is_symlink() or not folder.is_dir() or not (folder / "plugin.toml").is_file():
            continue
        manifest: PluginManifest | None = None
        error: PluginError | None = None
        try:
            manifest = load_plugin_manifest(folder)
        except (OSError, ValueError) as cause:
            error = PluginError("plugin_manifest_invalid", "discover", type(cause).__name__, str(cause))
        plugin_id = folder.name if manifest is None else manifest.id
        records.append(_source_record(folder, plugin_id, manifest, error, origin, layers))
    return tuple(records)


def _source_record(
    folder: Path,
    plugin_id: str,
    manifest: PluginManifest | None,
    error: PluginError | None,
    origin: PluginOrigin,
    layers: Layers,
) -> PluginRecord:
    contributed, dependencies, roles = _contributions(manifest)
    scope = EffectiveScope.USER if origin is PluginOrigin.USER else EffectiveScope.PROJECT
    config = layers.resolve(plugin_id, manifest, scope)
    if error is None:
        error = _config_error(config)
    return PluginRecord(
        identity=PackageIdentity(
            plugin_id, "unknown" if manifest is None else manifest.version, None, origin,
            PackagingKind.LOCAL_PLUGIN, EditionScope.PUBLIC, False,
        ),
        effective_scope=scope,
        capabilities=contributed,
        provider_capabilities=(),
        dependencies=dependencies,
        declared_activation=Activation.EXPLICIT,
        activation_preference=ActivationPreference.DISABLED,
        eligibility=EligibilityState.UNVERIFIED if manifest is None else EligibilityState.ELIGIBLE,
        readiness=ReadinessState.DISABLED if error is None else ReadinessState.REFUSED,
        runtime_activity=RuntimeActivityState.INACTIVE,
        enabled=False,
        ready=False,
        present=manifest is not None,
        can_disable=False,
        permissions=() if manifest is None else tuple(sorted(c.value for c in manifest.grants.capabilities)),
        roles=roles,
        refusal_reason=NOT_INSTALLED if error is None else error.code,
        last_error=error,
        effective_config=config,
        owner_metadata=MappingProxyType({"source_dir": str(folder)}),
    )


def _config_error(config: ResolvedConfig) -> PluginError | None:
    if config.valid:
        return None
    first = (config.unsupported_options + config.errors)[0]
    return PluginError(first.code.value, "config", first.key or "config", first.detail)


def _contributions(
    manifest: PluginManifest | None,
) -> tuple[tuple[CapabilityDescriptor, ...], tuple[PluginDependency, ...], tuple[str, ...]]:
    """What a manifest adds, what it needs and the roles it names. An unreadable one adds nothing."""
    caps: list[CapabilityDescriptor] = []
    deps: list[PluginDependency] = []
    roles: list[str] = ["owner"]
    if manifest is None:
        return (), (), tuple(roles)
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

    deps.extend(
        PluginDependency(
            target=need.interface,
            kind=DependencyKind.SERVICE,
            version_constraint=need.version_range,
            optional=need.optional,
            satisfied=None,
        )
        for need in manifest.requires
    )
    return tuple(caps), tuple(deps), tuple(roles)


def project_installed_package(
    installed: InstalledPackageRecord,
    layers: Layers,
    *,
    enabled_override: bool | None = None,
) -> PluginRecord:
    """Project a `PackageManager` installed package into the unified `PluginRecord` contract."""
    install_path = Path(installed.install_dir)
    manifest = None
    last_error: PluginError | None = None
    try:
        manifest = load_plugin_manifest(install_path)
    except (OSError, ValueError) as exc:
        last_error = PluginError("plugin_manifest_invalid", "discover", type(exc).__name__, str(exc))

    contributed, dependencies, roles = _contributions(manifest)
    resolved_cfg = layers.resolve(installed.plugin_id, manifest, EffectiveScope.PROJECT)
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
    if last_error is None:
        last_error = _config_error(resolved_cfg)
    refusal = None if last_error is None else last_error.code
    awaited = _AWAITED.get(availability_of(installed, enabled=enabled))
    if last_error is None and awaited is not None:
        # Nothing of it is served now. The switch reads off, so that turning it on is the review,
        # also when the project says "on". To wait for the owner is a state and no error.
        enabled = ready = False
        readiness, refusal = ReadinessState.AWAITING_APPROVAL, awaited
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
        capabilities=contributed,
        provider_capabilities=(),
        dependencies=dependencies,
        declared_activation=Activation.EXPLICIT,
        activation_preference=ActivationPreference.ENABLED if enabled else ActivationPreference.DISABLED,
        eligibility=EligibilityState.UNVERIFIED if manifest is None else EligibilityState.ELIGIBLE,
        readiness=readiness,
        runtime_activity=RuntimeActivityState.IDLE if ready else (
            RuntimeActivityState.ERROR if not valid else RuntimeActivityState.INACTIVE
        ),
        enabled=enabled,
        ready=ready,
        present=install_path.is_dir(),
        can_disable=True,
        permissions=tuple(sorted(c.value for c in installed.approved_grants)),
        roles=roles,
        refusal_reason=refusal,
        last_error=last_error,
        effective_config=resolved_cfg,
        owner_metadata=MappingProxyType(
            {
                "install_dir": installed.install_dir, "source_ref": installed.source_ref, "managed_package": True,
                "earlier_approval": installed.earlier_approval,
            }
        ),
    )


def block_record(record: PluginRecord, blocked: BlockedPackage) -> PluginRecord:
    """An enabled package that cannot run: every page shows the one reason the graph gave."""
    return replace(
        record,
        ready=False,
        readiness=ReadinessState.UNAVAILABLE,
        runtime_activity=RuntimeActivityState.INACTIVE,
        refusal_reason=blocked.code.value,
        last_error=PluginError(blocked.code.value, "services", blocked.needs, blocked.detail),
    )
