"""A folder the plugins' own `install.py` made, before their command was renamed.

Its files are compared with every revision that had that script. Nothing in it is run.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from .discovery import COMMAND_BEFORE_RENAME, LITE_PLUGINS
from .earlier_pins import EARLIER_PINS

__all__ = ["CONTROLLER", "EarlierInstall", "NoReleaseHadThis", "read_earlier"]

# The controller program the owner gave to Rhodes. No release has it, so it has no digest.
CONTROLLER = "bin/orchestra-cli"
LINK = f"bin/{COMMAND_BEFORE_RENAME}"
LINK_TARGET = f"../cli/{COMMAND_BEFORE_RENAME}"
SCRIPT = f"cli/{COMMAND_BEFORE_RENAME}"
FILE_BYTES_MAX = 65_536


@dataclass(frozen=True, slots=True)
class EarlierInstall:
    plugins: frozenset[str]


class NoReleaseHadThis(ValueError):
    """A file in the folder is not one that any release installed."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


def _released(path: Path, name: str) -> bool:
    if name not in EARLIER_PINS or path.stat().st_size > FILE_BYTES_MAX:
        return False
    data = path.read_bytes()
    if name == SCRIPT:
        first, _, data = data.partition(b"\n")
        if not (first.startswith(b"#!/") and first.endswith(b" -I")):
            return False
    return hashlib.sha256(data).hexdigest() in EARLIER_PINS[name]


def read_earlier(prefix: Path) -> EarlierInstall | None:
    """The plugins in this folder, or None when `install.py` did not make it."""
    link = prefix / LINK
    if not link.is_symlink() or os.readlink(link) != LINK_TARGET:
        return None
    for path in sorted(prefix.rglob("*")):
        name = path.relative_to(prefix).as_posix()
        if name == LINK or "__pycache__" in name.split("/") or (path.is_dir() and not path.is_symlink()):
            continue
        if path.is_symlink() or not path.is_file() or (name != CONTROLLER and not _released(path, name)):
            raise NoReleaseHadThis(name)
    return EarlierInstall(frozenset(
        plugin for plugin in LITE_PLUGINS
        if (prefix / f"plugins/{plugin}-lite/plugin.json").is_file() and (prefix / f"packages/{plugin}-lite/{plugin}_lite.py").is_file()
    ))
