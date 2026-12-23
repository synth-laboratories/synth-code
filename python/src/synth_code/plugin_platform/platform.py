"""The composition root: one package store, permission check, service graph and page state."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Self

from ..channels import AccessBook
from ..plugin_registry_types import RegistryContext
from ..plugin_runtime.permissions import PermissionEnforcer
from ..plugin_runtime.services import ServiceLifecycleState, ServiceRegistry
from ..plugin_sdk.manifest import load_plugin_manifest
from ..plugin_sdk.packaging import PackageManager
from ..plugins_ui.controller import PluginsUIController
from ..plugins_ui.models import ActiveJob
from .roles import PackageRoles, RoleRoster
from .services import InstalledServices

__all__ = ("PluginPlatform",)


class PluginPlatform:
    """Built once per session. Every client surface reads and changes plugins through it."""

    def __init__(
        self,
        workspace: Path,
        context: Callable[[], RegistryContext],
        *,
        store_root: Path,
        permissions: PermissionEnforcer,
        active_jobs: Callable[[], Sequence[ActiveJob]] | None = None,
        access: AccessBook | None = None,
    ) -> None:
        self.workspace = workspace
        self.store = PackageManager(store_root)
        self.permissions = permissions
        self.registry = ServiceRegistry()
        self.services = InstalledServices(workspace, self.store, self.registry)
        self.services.reconcile()
        self.roles = RoleRoster(lambda: context().client, self._packages_with_roles)
        self.roles.reconcile()
        self.controller = PluginsUIController(
            context,
            service_registry=self.registry,
            services=self.services,
            roles=self.roles,
            permission_enforcer=permissions,
            package_manager=self.store,
            active_jobs_provider=active_jobs,
            access=access,
        )

    def _packages_with_roles(self) -> tuple[PackageRoles, ...]:
        found: list[PackageRoles] = []
        for record in self.store.list_installed():
            folder = Path(record.install_dir)
            try:
                manifest = load_plugin_manifest(folder)
            except (OSError, ValueError):
                # The package page shows the manifest error, and the package does not run.
                continue
            if manifest.agents:
                running = self.registry.find_state(record.plugin_id) is ServiceLifecycleState.ACTIVE
                found.append(PackageRoles(manifest, record.content_digest, folder, running))
        return tuple(found)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.registry.close()
