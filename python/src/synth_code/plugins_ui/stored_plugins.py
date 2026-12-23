"""What the plugin list was read from, so a change made by another process shows here too.

Terminal, command line and Mac app are separate processes over the same files and the same run.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from ..default_pack_seals import SEALS_FILENAME
from ..downloaded_packs import installed as downloaded_packs
from ..history import events
from ..mcp_host.registry import default_mcp_home
from ..plugin_commands import SETTING_PREFIX
from ..plugin_discovery import load_layer_configs
from ..plugin_envs import plugins_root
from ..plugin_packages import project_store
from ..plugin_registry_types import RegistryContext
from ..side_agents_preference import (
    PREFERENCE_FILENAME,
    default_preference_state_dir,
    preference_state_dir_for,
)
from .models import PluginListItem, PluginMutationAction

__all__ = (
    "OTHER_PROCESS",
    "Listed",
    "PluginChange",
    "Stamp",
    "StoredPlugins",
    "changes_between",
    "stored_settings",
)

FileStamp: TypeAlias = tuple[str, int, int, int]
_MANIFEST = "plugin.toml"
# `source_client` of a change that no client of this process made.
OTHER_PROCESS = "other_process"


@dataclass(frozen=True, slots=True)
class Stamp:
    """Differs when a file behind the list was replaced or a pack setting was decided in the run."""

    files: tuple[FileStamp, ...]
    downloaded: tuple[str, ...]
    setting_seq: int


@dataclass(frozen=True, slots=True)
class PluginChange:
    plugin_id: str
    action: PluginMutationAction


@dataclass(frozen=True, slots=True)
class Listed:
    """The list as the clients were last told it, with the settings that no row shows."""

    stamp: Stamp
    items: Mapping[str, PluginListItem]
    settings: Mapping[str, tuple[object, ...]]


def changes_between(before: Listed, after: Listed) -> tuple[PluginChange, ...]:
    """What happened to each plugin, named as this product names its own changes."""
    found: list[PluginChange] = []
    for plugin_id in sorted({*before.items, *after.items}):
        action = _action(before.items.get(plugin_id), after.items.get(plugin_id))
        if action is None and before.settings.get(plugin_id) != after.settings.get(plugin_id):
            action = PluginMutationAction.CONFIGURE
        if action is not None:
            found.append(PluginChange(plugin_id, action))
    return tuple(found)


def stored_settings(context: RegistryContext) -> dict[str, tuple[object, ...]]:
    """Each plugin's own tables in the user, project and session settings."""
    user, project, session, *_ = load_layer_configs(context)
    return {name: (user.get(name), project.get(name), session.get(name)) for name in {*user, *project, *session}}


def _action(before: PluginListItem | None, after: PluginListItem | None) -> PluginMutationAction | None:
    if after is None:
        return PluginMutationAction.REMOVE
    if before is None or (before.version, before.revision) != (after.version, after.revision):
        return PluginMutationAction.INSTALL_LOCAL
    if before.enabled != after.enabled:
        return PluginMutationAction.ENABLE if after.enabled else PluginMutationAction.DISABLE
    if (before.status_badge, before.refusal_reason) != (after.status_badge, after.refusal_reason):
        return PluginMutationAction.CONFIGURE
    return None


class StoredPlugins:
    """Stats the files and reads only the run's new events, so a look costs little when nothing changed."""

    def __init__(self, context: Callable[[], RegistryContext], store_root: Path | None) -> None:
        self._context = context
        self._store_root = store_root
        self._read_through = 0
        self._setting_seq = 0

    def stamp(self) -> Stamp:
        context = self._context()
        return Stamp(
            tuple(found for path in self._paths(context) if (found := _file_stamp(path)) is not None),
            downloaded_packs(),
            self._last_setting(context),
        )

    def _paths(self, context: RegistryContext) -> Iterator[Path]:
        workspace = Path(context.workspace)
        state = context.state_dir if context.state_dir is not None else getattr(context.client, "state", None)
        session = None if state is None else Path(state)
        own = None if context.user_state_dir is None else Path(context.user_state_dir)
        yield workspace / "synth-code.toml"
        yield workspace / ".synth" / "plugins.toml"
        yield (default_preference_state_dir() if own is None else own) / "plugins.toml"
        yield (preference_state_dir_for(session) if own is None else own) / PREFERENCE_FILENAME
        if session is not None:
            yield session / SEALS_FILENAME
        store = project_store(workspace) if self._store_root is None else self._store_root
        yield store / "state.json"
        folders = (
            plugins_root() / "user"
            if context.user_plugins_dir is None else Path(context.user_plugins_dir)
        )
        for root in dict.fromkeys((store, project_store(workspace), folders)):
            yield from sorted(root.glob(f"*/{_MANIFEST}"))
        servers = (default_mcp_home() if context.mcp_home is None else Path(context.mcp_home)) / "servers"
        yield from sorted(servers.glob("*.toml"))

    def _last_setting(self, context: RegistryContext) -> int:
        """A shipped pack is turned on by an approved effect of the run, not by a file."""
        if context.client is not None:
            for row in events(context.client, after=self._read_through):
                self._read_through = row["seq"]
                effect = row["payload"].get("effect")
                if isinstance(effect, str) and effect.startswith(SETTING_PREFIX):
                    self._setting_seq = row["seq"]
        return self._setting_seq


def _file_stamp(path: Path) -> FileStamp | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return str(path), info.st_ino, info.st_mtime_ns, info.st_size
