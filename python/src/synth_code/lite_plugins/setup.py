"""What `/research` and the app show for each Lite plugin, and what turning one on does."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..edition import Edition, SubagentsPack, command_available
from .discovery import LITE_PLUGINS, ResearchInstall, discover_install, plugins_on
from .following import Standing, Update
from .installer import install, target_prefix

__all__ = ["LITE_TITLES", "PickerAction", "PickerRow", "PickerState", "install_for", "off_line", "picker"]

LITE_TITLES: Mapping[str, str] = {"forge": "Forge", "rhodes": "Rhodes", "index": "Index"}


class PickerState(StrEnum):
    ENABLED = "enabled"
    DISABLED = "disabled"
    NOT_INSTALLED = "not_installed"
    EARLIER_VERSION = "earlier_version"

    @property
    def label(self) -> str:
        return self.value.replace("_", " ").capitalize()


class PickerAction(StrEnum):
    ENABLE = "enable"
    DISABLE = "disable"


@dataclass(frozen=True, slots=True)
class PickerRow:
    id: str
    title: str
    state: PickerState
    # Why the version in this Synth Code waits, and the command that installs it. Said for a plugin that is on.
    update: str | None = None
    update_command: str | None = None

    @property
    def action(self) -> PickerAction:
        return PickerAction.DISABLE if self.state is PickerState.ENABLED else PickerAction.ENABLE

    @property
    def command(self) -> str:
        return f"/research {self.action} {self.id}"

    @property
    def line(self) -> str:
        """The plugin's row in `/research`, with the command that turns it on."""
        if self.update is not None:
            return f"{self.title} · {self.state.label} · {self.update} · {self.update_command}"
        return f"{self.title} · {self.state.label}" + ("" if self.state is PickerState.ENABLED else f" · {self.command}")

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id, "title": self.title, "state": self.state.label, "action": self.action,
            "installed": self.state in (PickerState.ENABLED, PickerState.DISABLED), "enabled": self.state is PickerState.ENABLED,
            "update": self.update,
        }


def picker(found: ResearchInstall, on: frozenset[str], update: Update) -> tuple[PickerRow, ...]:
    """All three plugins, whether or not they are installed."""

    def state(plugin: str) -> PickerState:
        if found.before_rename:
            return PickerState.EARLIER_VERSION
        if not found.has_plugin(plugin):
            return PickerState.NOT_INSTALLED
        return PickerState.ENABLED if plugin in on else PickerState.DISABLED

    def row(plugin: str) -> PickerRow:
        shown = state(plugin)
        if shown is not PickerState.ENABLED or plugin not in update.waits:
            return PickerRow(plugin, LITE_TITLES[plugin], shown)
        return PickerRow(plugin, LITE_TITLES[plugin], shown, update.waits[plugin], f"/research update {update.names}")

    return tuple(row(plugin) for plugin in LITE_PLUGINS)


def off_line(command: str, edition: Edition, pack: SubagentsPack, workspace: Path | None) -> str | None:
    """The row of a plugin that is off in WORKSPACE or not installed, for its refused COMMAND. None for any other command."""
    if command not in LITE_PLUGINS or workspace is None or not command_available(command, edition, pack):
        return None
    found = discover_install()
    on = plugins_on(workspace, found)
    if command in on:
        return None
    return next(row.line for row in picker(found, on, Update(Standing.CURRENT)) if row.id == command)


def install_for(plugins: frozenset[str], found: ResearchInstall, environ: Mapping[str, str]) -> Path | None:
    """Install PLUGINS where the others are, in this package's version; return a kept old program."""
    return install(plugins, found.prefix or target_prefix(environ))
