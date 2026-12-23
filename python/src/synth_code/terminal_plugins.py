"""The `/plugins` panel as an exclusive mode of the owner terminal: it has the keys while open."""

from __future__ import annotations

import curses
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import monotonic
from types import MappingProxyType
from typing import TYPE_CHECKING

from .client import Client, bound_workspace
from .commands import Command, Overlay
from .labels import capital, refusal_words
from .limits import LIMITS
from .render_types import Row

if TYPE_CHECKING:
    # Lazy: keeps the registry off startup.
    from .plugins_ui.tui_view import PluginsTuiPanel

__all__ = ("OpenPlugins", "Plugins", "owner_session", "plugins_handler")

_WIDTH_MIN = 20
_HEIGHT_MIN = 8
_KEYS: Mapping[int, str] = MappingProxyType({
    curses.KEY_UP: "Up",
    curses.KEY_DOWN: "Down",
    curses.KEY_LEFT: "Left",
    curses.KEY_RIGHT: "Right",
    curses.KEY_BTAB: "Shift+Tab",
    9: "Tab",
    10: "Enter",
    13: "Enter",
    8: "Backspace",
    127: "Backspace",
    curses.KEY_BACKSPACE: "Backspace",
})


@dataclass(frozen=True, slots=True)
class OpenPlugins(Overlay):
    """`/plugins` opened its panel. A client without a key loop shows ``text``."""

    panel: PluginsTuiPanel


class Plugins:
    """One open panel. Rows are painted again only after a key, a change or a resize.

    Another process may change the plugins, so an open panel looks once a second.
    """

    def __init__(self, panel: PluginsTuiPanel) -> None:
        self.panel = panel
        self._presses = 0
        self._painted: tuple[tuple[int, int, int, str], list[Row]] | None = None
        self._looked = monotonic()

    @property
    def at_list(self) -> bool:
        return self.panel.at_list

    @property
    def outcome(self) -> str:
        return self.panel.last_change or "Viewed plugins"

    def rows(self, width: int, height: int) -> list[Row]:
        width, height = max(_WIDTH_MIN, width), max(_HEIGHT_MIN, height)
        if (now := monotonic()) - self._looked >= LIMITS.journal_poll_seconds:
            self._looked = now
            self.panel.look_again()
        changes = f"{len(self.panel.events_received)} {self.panel.status_label}"
        frame = (width, height, self._presses, changes)
        if self._painted is None or self._painted[0] != frame:
            self._painted = (frame, self._paint(width, height))
        return self._painted[1]

    def press(self, key: int | str) -> bool:
        """Give the panel one decoded terminal key. False once the panel closed."""
        name = key if isinstance(key, str) else _KEYS.get(key)
        if name is None:
            return True
        self._presses += 1
        if self.panel.handle_key(name).closed:
            self.panel.disconnect()
        return not self.panel.closed

    def back(self) -> bool:
        """Esc: one level out. False once the panel closed."""
        return self.press("Esc")

    def close(self) -> None:
        """Ctrl+C: leave from any level. A preview still on screen is declined."""
        while self.back():
            pass

    def _paint(self, width: int, height: int) -> list[Row]:
        return [
            Row("brand" if index == 0 else "selection" if line.startswith("› ") else "detail", line)
            for index, line in enumerate(self.panel.render(width=width, height=height).lines)
        ]


def owner_session(client: Client) -> None:
    """Refuse a viewer, and a session whose runtime cannot do this, each with its own reason."""
    code = "owner_required" if client.viewer is not None else "side_angel_unavailable"
    if client.viewer is not None or "side_angel_v1" not in client.capabilities:
        raise ValueError(capital(refusal_words(code)))


def plugins_handler(command: Command, client: Client) -> Overlay | OpenPlugins:
    """`/plugins`, `/experimental` and `/keys`, over the one package platform of this session."""
    owner_session(client)
    from .channels import AccessBook
    from .channels_core import reader_for
    from .companion.storage import Local
    from .plugin_platform.platform import PluginPlatform
    from .plugin_registry_types import RegistryContext
    from .plugin_runtime.permissions import PermissionEnforcer
    from .plugins_ui import PluginsUIController
    from .plugins_ui.models import PluginsUiError
    from .plugins_ui.pending_reads import pending_plugin_reads
    from .plugins_ui.slash_handler import handle_plugins_slash

    controller = getattr(client, "plugins_ui_controller", None)
    if not isinstance(controller, PluginsUIController):
        workspace = bound_workspace(client)
        raw_store = getattr(client, "plugins_store_root", None)
        store_root = Path(raw_store) if isinstance(raw_store, (str, Path)) else (workspace / ".synth" / "plugins")
        enforcer = getattr(client, "permission_enforcer", None)
        if not isinstance(enforcer, PermissionEnforcer):
            enforcer = PermissionEnforcer()
        controller = PluginPlatform(
            workspace,
            lambda: RegistryContext(workspace=workspace, client=client, local=Local(client, workspace)),
            store_root=store_root, permissions=enforcer,
            active_jobs=partial(pending_plugin_reads, client), access=AccessBook(reader_for(client)),
        ).controller
        for attr, value in (
            ("plugins_ui_controller", controller),
            ("plugins_store_root", store_root),
            ("permission_enforcer", enforcer),
        ):
            try:
                setattr(client, attr, value)
            except (AttributeError, TypeError):
                pass
    command_text = f"/{command.name} {command.rest}".strip()
    try:
        response = handle_plugins_slash(controller, command_text, client_id="tui")
    except PluginsUiError as error:
        raise ValueError(error.detail) from error
    if response.panel is None:
        return Overlay(response.rendered)
    return OpenPlugins(response.rendered, response.panel)
