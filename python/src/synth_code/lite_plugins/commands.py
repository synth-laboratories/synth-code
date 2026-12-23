"""`synth-code lite`: install a Lite plugin and turn it on in a workspace."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import assert_never

from .discovery import LITE_PLUGINS, inspect_prefix, plugins_on
from .following import follow, go_back
from .installer import (
    InstallCode,
    LiteInstallRefused,
    PluginState,
    install,
    remove,
    states,
    target_prefix,
)
from .package import BUNDLED

__all__ = ["LiteAction", "parsers", "run"]


class LiteAction(StrEnum):
    LIST = "list"
    INSTALL = "install"
    REMOVE = "remove"
    ENABLE = "enable"
    DISABLE = "disable"
    BACK = "back"


HELP: Mapping[LiteAction, str] = {
    LiteAction.LIST: "List the Lite plugins and check their files",
    LiteAction.INSTALL: "Install plugins from this package",
    LiteAction.REMOVE: "Remove plugins and keep their records",
    LiteAction.ENABLE: "Turn plugins on in this workspace",
    LiteAction.DISABLE: "Turn plugins off in this workspace",
    LiteAction.BACK: "Go back to the version before the last update",
}


def parsers(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="lite_action", required=True)
    for action in LiteAction:
        command = actions.add_parser(action, help=HELP[action])
        if action not in (LiteAction.LIST, LiteAction.BACK):
            command.add_argument("lite_plugins", metavar="plugin", nargs="+", choices=LITE_PLUGINS, help=", ".join(LITE_PLUGINS))
        command.add_argument("--json", dest="as_json", action="store_true", help="Print JSON")


def _set_enabled(plugins: frozenset[str], workspace: Path, prefix: Path, enabled: bool) -> None:
    from ..research_lite import ResearchLiteClient, ResearchLiteError

    found = states(prefix)
    for plugin in sorted(plugins):
        if found[plugin] is PluginState.NOT_INSTALLED:
            raise LiteInstallRefused(InstallCode.NOT_INSTALLED, f"{plugin} is not installed. Run `synth-code lite install {plugin}`.")
        if found[plugin] is PluginState.CHANGED:
            raise LiteInstallRefused(
                InstallCode.INSTALL_CHANGED, f"Installed files of {plugin} were changed. Run `synth-code lite install {plugin}`.",
            )
    client = ResearchLiteClient(workspace)
    try:
        for plugin in sorted(plugins):
            client.set_enabled(plugin, enabled)
    except ResearchLiteError as error:
        raise LiteRunFailed(str(error.code), str(error)) from error


class LiteRunFailed(ValueError):
    """The installed plugin refused, with its own code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def _named(args: Mapping[str, object]) -> frozenset[str]:
    plugins = args["lite_plugins"]
    assert isinstance(plugins, list), "the parser collects one or more plugins"
    return frozenset(plugins)


def run(args: Mapping[str, object], *, workspace: Path) -> str:
    action, prefix, kept = LiteAction(args["lite_action"]), target_prefix(os.environ), None
    # An install names what its owner approves, so it is decided before anything moves by itself.
    update = follow(prefix) if action is not LiteAction.INSTALL else None
    match action:
        case LiteAction.LIST:
            pass
        case LiteAction.BACK:
            go_back(prefix)
        case LiteAction.INSTALL:
            kept = install(_named(args), prefix)
        case LiteAction.REMOVE:
            remove(_named(args), prefix)
        case LiteAction.ENABLE | LiteAction.DISABLE:
            _set_enabled(_named(args), workspace, prefix, action is LiteAction.ENABLE)
        case _:
            assert_never(action)
    if update is None or action is LiteAction.BACK:
        update = follow(prefix)
    found = states(prefix)
    installed = inspect_prefix(prefix)
    on = plugins_on(workspace, installed) if installed is not None else frozenset()
    if args["as_json"]:
        rows = {name: {"state": state, "on": name in on, "digest": BUNDLED.digest(name), "update": update.waits.get(name)} for name, state in found.items()}
        body = {"schema": "synth.lite-list.v1", "folder": str(prefix), "workspace": str(workspace), "plugins": rows}
        return json.dumps(body | {"old_program": str(kept) if kept is not None else None})
    lines = [
        f"{name:<7} {state.replace('_', ' ')}"
        + ("" if state is PluginState.NOT_INSTALLED else f" · {'on' if name in on else 'off'}")
        + (f" · {update.waits[name]} · synth-code lite install {update.names}" if name in update.waits else "")
        for name, state in found.items()
    ]
    return "\n".join([*lines, *([f"Old program · {kept}"] if kept is not None else [])])
