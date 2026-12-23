"""`synth-code plugins install|enable|disable|undo|remove` for a project's own packages.

It opens the same platform `/plugins` and the Mac app use. A change is first shown with its digest;
repeating the command with that digest makes it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synth_code_plugins._sdk.backend_process import BackendRefused

from .client import Client
from .plugin_packages import Layers, project_store, source_folder_records
from .plugin_platform.platform import PluginPlatform
from .plugin_registry_types import PluginNotFoundError, PluginOrigin, RegistryContext
from .plugin_runtime.permissions import PermissionEnforcer
from .plugin_sdk.packaging import PackageManager
from .plugins_ui.models import PluginMutationAction, PluginsUiError

__all__ = ("change_package", "is_package")


def is_package(workspace: Path, plugin_id: str) -> bool:
    """Whether the name is a package or plugin folder here, rather than a pack that ships with the product."""
    store = PackageManager(project_store(workspace))
    if store.get_installed(plugin_id) is not None:
        return True
    folders = source_folder_records(project_store(workspace), PluginOrigin.PROJECT, Layers({}, {}, {}))
    return any(folder.id == plugin_id for folder in folders)


def change_package(
    client: Client, workspace: Path, action: PluginMutationAction, target: str, *, digest: str | None
) -> dict[str, Any]:
    if client.viewer is not None:
        raise BackendRefused("plugin_not_allowed", "dispatch", "owner_required")
    client.send("start")
    context = RegistryContext(workspace=workspace, client=client)
    params = {"source": target} if action is PluginMutationAction.INSTALL_LOCAL else None
    with PluginPlatform(
        workspace, lambda: context, store_root=project_store(workspace), permissions=PermissionEnforcer()
    ) as platform:
        try:
            preview = platform.controller.preview_mutation(action, target, params=params)
            if digest is None:
                return {"status": "blocked" if preview.blocked else "preview", **preview.to_dict()}
            return platform.controller.commit_mutation(
                preview.preview_id, confirmation_digest=digest, source_client="cli"
            ).to_dict()
        except (PluginsUiError, PluginNotFoundError) as error:
            raise BackendRefused(error.code, error.stage, error.detail) from error
