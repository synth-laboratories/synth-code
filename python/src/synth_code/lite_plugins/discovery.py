"""Which Lite plugins are installed, and which of them are on in a workspace."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..edition import Edition, SubagentsPack, command_available

__all__ = [
    "COMMAND", "COMMAND_BEFORE_RENAME", "LITE_COMMANDS", "LITE_PLUGINS", "ResearchInstall",
    "command_offered", "default_prefix", "discover_install", "inspect_prefix", "plugins_on",
]

LITE_PLUGINS: tuple[str, ...] = ("forge", "rhodes", "index")
LITE_COMMANDS = frozenset({"research", *LITE_PLUGINS})
COMMAND = "synth-research"
# The Synth platform's own command has this name, so the plugins gave it up in 0.0.7.
COMMAND_BEFORE_RENAME = "synth"
GRANTS_BUSY_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class ResearchInstall:
    prefix: Path | None
    cli_path: Path | None
    installed: tuple[str, ...]
    manifests: Mapping[str, Mapping[str, Any]]
    # The folder only has the command under its old name, so nothing in it is used.
    before_rename: bool = False

    def has_plugin(self, plugin: str) -> bool:
        return plugin in self.installed


NOTHING_INSTALLED = ResearchInstall(None, None, (), {})


def default_prefix(home: Path) -> Path:
    return home / ".local" / "share" / "synth-research"


def _manifest(prefix: Path, plugin: str) -> Mapping[str, Any] | None:
    manifest = prefix / "plugins" / f"{plugin}-lite" / "plugin.json"
    module = prefix / "packages" / f"{plugin}-lite" / f"{plugin}_lite.py"
    if not manifest.is_file() or not module.is_file():
        return None
    try:
        decoded = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) and decoded.get("id") == f"{plugin}-lite" else None


def inspect_prefix(prefix: Path) -> ResearchInstall | None:
    if not prefix.is_absolute() or not prefix.is_dir():
        return None
    resolved = prefix.resolve()
    command = resolved / "bin" / COMMAND
    if not command.is_file() or not os.access(command, os.X_OK):
        renamed = (resolved / "bin" / COMMAND_BEFORE_RENAME).is_file() and (resolved / "plugins").is_dir()
        return ResearchInstall(resolved, None, (), {}, before_rename=renamed)
    found = {name: manifest for name in LITE_PLUGINS if (manifest := _manifest(resolved, name)) is not None}
    return ResearchInstall(resolved, command, tuple(found), found)


def discover_install(environ: Mapping[str, str] | None = None) -> ResearchInstall:
    """Find the plugins under SYNTH_RESEARCH_HOME, or in the usual folders of this user."""
    env = os.environ if environ is None else environ
    if named := env.get("SYNTH_RESEARCH_HOME", "").strip():
        return inspect_prefix(Path(named)) or NOTHING_INSTALLED
    candidates: list[Path] = []
    home = Path(env.get("HOME", "").strip())
    if home.is_absolute():
        candidates += [default_prefix(home), home / ".synth-code" / "research"]
    on_path = shutil.which(COMMAND, path=env.get("PATH", "").strip() or os.devnull)
    if on_path is not None and Path(on_path).is_absolute():
        candidates.append(Path(on_path).resolve().parent.parent)
    inspected = [found for candidate in dict.fromkeys(candidates) if (found := inspect_prefix(candidate)) is not None]
    usable = next((found for found in inspected if found.installed), None)
    return usable or next((found for found in inspected if found.before_rename), NOTHING_INSTALLED)


def plugins_on(workspace: Path | None, install: ResearchInstall) -> frozenset[str]:
    """The installed plugins this workspace turned on. A store that cannot be read turns on none."""
    if workspace is None or not install.installed:
        return frozenset()
    root = workspace.resolve()
    store = root / ".synth" / "research" / "local.sqlite"
    if store.resolve() != store or not store.is_file():
        return frozenset()
    try:
        with closing(sqlite3.connect(f"{store.as_uri()}?mode=ro", uri=True, timeout=GRANTS_BUSY_SECONDS)) as db:
            # A copied or moved store belongs to the folder that made it.
            if db.execute("SELECT root FROM identity").fetchall() != [(str(root),)]:
                return frozenset()
            granted = {plugin for (plugin,) in db.execute("SELECT plugin FROM grants")}
    except sqlite3.Error:
        return frozenset()
    return frozenset(granted.intersection(install.installed))


def command_offered(name: str, edition: Edition, pack: SubagentsPack, workspace: Path | None = None) -> bool:
    """Whether to list and run a slash command.

    A Lite command needs its plugin installed and on in this workspace. `/research` lists the
    three and turns them on, so it is always there.
    """
    if not command_available(name, edition, pack):
        return False
    return name not in LITE_PLUGINS or name in plugins_on(workspace, discover_install())
