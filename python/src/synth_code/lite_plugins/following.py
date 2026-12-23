"""Bring installed plugins to the version of this Synth Code, or say why they stay as they are.

A plugin moves by itself only when all of this holds for its folder: each file is the released
one, the version is one this package replaces, no plugin in it needs access its owner has not
approved, and the owner did not go back from this version. An unknown version belongs to a newer
Synth Code on the same machine and is left alone, so two clients do not undo each other's work.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from .discovery import LITE_PLUGINS, ResearchInstall, discover_install
from .earlier import EarlierInstall
from .exchange import Exchange, NotInOneStep, exchange
from .installer import (
    InstallCode,
    LiteInstallRefused,
    Receipt,
    access_added,
    changed_files,
    declined_path,
    launcher_runs,
    locked,
    naming_write_failures,
    previous_path,
    read_folder,
    refuse_other_files,
    replace_folder,
    swap,
)
from .package import BUNDLED, Package, digest_of, folders

__all__ = ["Standing", "Update", "follow", "followed_install", "go_back"]

DIGEST_CHARS = 64


class Standing(StrEnum):
    """Where the installed plugins stand against this package."""

    ABSENT = "absent"
    CURRENT = "current"
    FOLLOWS = "follows"
    HELD = "held"
    # Another Synth Code is changing the folder now.
    BUSY = "busy"
    FAILED = "failed"
    # From a newer Synth Code, from before the rename, or not from this command.
    NOT_KNOWN = "not_known"


@dataclass(frozen=True, slots=True)
class Update:
    """The version in this package, and why it waits: one short reason for each plugin that holds it."""

    standing: Standing
    waits: Mapping[str, str] = field(default_factory=dict)

    @property
    def names(self) -> str:
        """The plugins to name in the one command that installs the update."""
        return " ".join(name for name in LITE_PLUGINS if name in self.waits)


def _changed(prefix: Path, found: Receipt) -> dict[str, str]:
    said = "Update waits, files changed"
    try:
        refuse_other_files(prefix, found)
    except LiteInstallRefused:
        return dict.fromkeys(found.plugins, "Update waits, files added")
    changed = changed_files(prefix, found)
    return {
        plugin: said for plugin in found.plugins
        if digest_of(found.files, plugin) != found.plugins[plugin] or any(name.startswith((*folders(plugin), "bin/")) for name in changed)
    }


def _went_back(prefix: Path, package: Package) -> bool:
    try:
        with declined_path(prefix).open("rb") as stream:
            return stream.read(DIGEST_CHARS + 1) == package.version.encode()
    except FileNotFoundError:
        return False


def _standing(prefix: Path, found: Receipt | EarlierInstall | None, package: Package) -> Update:
    if found is None:
        return Update(Standing.ABSENT)
    if isinstance(found, EarlierInstall):
        return Update(Standing.NOT_KNOWN)
    behind = {plugin for plugin, digest in found.plugins.items() if digest != package.digest(plugin)}
    if any(found.plugins[plugin] not in package.superseded for plugin in behind):
        return Update(Standing.NOT_KNOWN)
    if not behind and launcher_runs(prefix):
        return Update(Standing.CURRENT)
    if waits := _changed(prefix, found):
        return Update(Standing.HELD, waits) if behind else Update(Standing.CURRENT)
    if waits := access_added(prefix, found, behind, package):
        return Update(Standing.HELD, {plugin: f"Update needs {what}" for plugin, what in waits.items()})
    if behind and _went_back(prefix, package):
        return Update(Standing.HELD, dict.fromkeys(sorted(behind), "Update ready"))
    return Update(Standing.FOLLOWS)


def follow(prefix: Path, *, package: Package = BUNDLED, read_only: bool = False, by: Exchange = exchange) -> Update:
    """Move the plugins to this package's version when they may, and say where they stand after it."""
    prefix = prefix.absolute()
    found: Receipt | EarlierInstall | None = None
    try:
        found = read_folder(prefix)
        update = _standing(prefix, found, package)
        if read_only or update.standing is not Standing.FOLLOWS:
            return update
        with locked(prefix):
            found = read_folder(prefix)
            update = _standing(prefix, found, package)
            if update.standing is Standing.FOLLOWS:
                assert isinstance(found, Receipt), "only a folder with a receipt follows"
                replace_folder(prefix, frozenset(found.plugins), found, package, by=by, in_one_step=True)
                return Update(Standing.CURRENT)
            return update
    except NotInOneStep:
        return Update(Standing.HELD, _for_each(found, "Update ready"))
    except LiteInstallRefused as refused:
        match refused.code:
            case InstallCode.IN_USE:
                return Update(Standing.BUSY)
            case InstallCode.PACKAGE_CHANGED:
                return Update(Standing.FAILED, _for_each(found, "Update failed"))
            case _:
                return Update(Standing.NOT_KNOWN)
    except OSError:
        # The old folder is whole. The command on the plugin's row tries again and names the cause.
        return Update(Standing.FAILED, _for_each(found, "Update failed"))


def _for_each(found: Receipt | EarlierInstall | None, said: str) -> dict[str, str]:
    return dict.fromkeys(sorted(found.plugins), said) if found is not None else {}


def followed_install(environ: Mapping[str, str], *, read_only: bool = False) -> tuple[ResearchInstall, Update]:
    """The plugins to use, after they followed this Synth Code. A read-only client moves nothing."""
    found = discover_install(environ)
    if found.prefix is None:
        return found, Update(Standing.ABSENT)
    update = follow(found.prefix, read_only=read_only)
    return discover_install(environ), update


def go_back(prefix: Path, *, package: Package = BUNDLED) -> None:
    """Swap the plugins with the version they had before. They stay there until this package has another version."""
    prefix = prefix.absolute()
    previous = previous_path(prefix)
    with naming_write_failures(prefix), locked(prefix):
        now, before = read_folder(prefix), read_folder(previous)
        if not isinstance(now, Receipt) or not isinstance(before, Receipt):
            raise LiteInstallRefused(InstallCode.NO_EARLIER_VERSION, "There is no earlier version of the plugins here")
        refuse_other_files(prefix, now)
        known = all(digest in package.superseded or digest == package.digest(plugin) for plugin, digest in before.plugins.items())
        if not known or _changed(previous, before):
            raise LiteInstallRefused(InstallCode.INSTALL_CHANGED, f"The earlier version in {previous} was changed")
        if not launcher_runs(previous):
            raise LiteInstallRefused(InstallCode.NO_EARLIER_VERSION, "The Python of the earlier version is no longer there")
        _decline(prefix, package)
        aside = Path(tempfile.mkdtemp(prefix=f".{prefix.name}-", dir=prefix.parent))
        old = swap(previous, prefix, aside / "old")
        if old != previous:
            old.rename(previous)
        aside.rmdir()


def _decline(prefix: Path, package: Package) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{prefix.name}-", dir=prefix.parent)
    with os.fdopen(descriptor, "w", encoding="ascii") as stream:
        stream.write(package.version)
    Path(name).replace(declined_path(prefix))
