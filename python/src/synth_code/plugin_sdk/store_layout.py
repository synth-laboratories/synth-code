"""Where a project's package store keeps things, computed and never read.

Actor: a folder that was opened, with a store that somebody else may have written. Operation: write
or remove a folder of the store. Resource: everything this person can write. Authority: the store may
change itself only.

So a path never comes from a file of the store. The three names that make up a path are checked
against their patterns, the path is built from them, and no part of it below the project may be a link.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from .bundle_models import InstalledPackageRecord, PackageError, PackageErrorCode

__all__ = ("STATE_FILE", "StoreLayout")

STATE_FILE: Final = "state.json"
_NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")
_DIGEST_CHARS: Final = 12


def _unsafe(subject: str, detail: str) -> PackageError:
    return PackageError(PackageErrorCode.UNSAFE_PATH, subject, detail)


def _name(value: str, what: str) -> str:
    if _NAME.fullmatch(value) is None:
        raise _unsafe(repr(value[:96]), f"the plugin store holds an invalid {what}")
    return value


class StoreLayout:
    def __init__(self, root: Path) -> None:
        # The project may name its store folder, but not make it another folder.
        self.link = next((folder for folder in (root, root.parent) if folder.is_symlink()), None)
        self.root = root.resolve()
        self.state = self.root / STATE_FILE
        self.journals = self.root / "journal"

    def require_own(self) -> None:
        if self.link is not None:
            raise _unsafe(self.link.name, "the plugin store is a link to another folder")

    def version(self, plugin_id: str, version: str, digest: str) -> Path:
        if _DIGEST.fullmatch(digest) is None:
            raise _unsafe(plugin_id[:96], "the plugin store holds an invalid digest")
        return self.versions(plugin_id) / f"{_name(version, 'version')}-{digest[:_DIGEST_CHARS]}"

    def versions(self, plugin_id: str) -> Path:
        return self.root / "versions" / _name(plugin_id, "package name")

    def user_data(self, plugin_id: str) -> Path:
        return self.root / "user_data" / _name(plugin_id, "package name")

    def stage(self, tx_id: str) -> Path:
        return self.root / "staging" / _name(tx_id, "update name")

    def journal(self, tx_id: str) -> Path:
        return self.journals / f"{_name(tx_id, 'update name')}.json"

    def record(self, name: str, raw: Mapping[str, Any]) -> InstalledPackageRecord:
        """The record filed under NAME. A folder it names itself is only compared, never used."""
        try:
            record = InstalledPackageRecord.from_dict(raw)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise PackageError(
                PackageErrorCode.STORE_INVALID, repr(name[:96]), "the plugin store holds an unreadable record"
            ) from error
        folder = self.version(record.plugin_id, record.version, record.content_digest)
        if record.plugin_id != name:
            raise _unsafe(repr(name[:96]), "the plugin store files a package under another name")
        own = folder.relative_to(self.root).parts
        if Path(record.install_dir).parts[-len(own):] != own:
            raise _unsafe(name, "the plugin store names a folder that is not its own")
        return replace(record, install_dir=str(folder))

    def confined(self, path: Path) -> Path:
        """PATH, which this class built, when nothing on the way to it is a link."""
        self.require_own()
        for folder in (path, *path.parents):
            if folder == self.root:
                return path
            if folder.is_symlink():
                raise _unsafe(folder.name, "a folder of the plugin store is a link")
        raise _unsafe(path.name, "the folder is not in the plugin store")

    def remove(self, path: Path) -> bool:
        """Remove one folder of the store. False when there is none."""
        if not self.confined(path).exists():
            return False
        shutil.rmtree(path)
        return True
