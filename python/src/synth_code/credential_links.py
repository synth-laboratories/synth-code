"""Other names of a credential file: a hard link opens the same content under an ordinary name."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Final

from .credential_files import (
    CREDENTIAL_DIRECTORIES,
    DIRECTORY_FILES,
    CredentialHomes,
    credential_file,
)
from .limits import LIMITS

__all__ = ("USUAL_PLACES", "CredentialScanLimit", "linked_names", "other_names", "placed_files", "usual_place", "walk", "with_links")

USUAL_PLACES: Final = ((".ssh",), *CREDENTIAL_DIRECTORIES)


class CredentialScanLimit(ValueError):
    """The credential files of the workspace could not all be found and hidden, so nothing runs."""

    def __init__(self) -> None:
        super().__init__("command_credential_scan_limit")


def usual_place(path: Path) -> tuple[str, ...] | None:
    parts = tuple(part.lower() for part in path.parts)
    return next((directory for directory in USUAL_PLACES if parts[-len(directory) :] == directory), None)


def walk(workspace: Path) -> Iterator[os.DirEntry[str]]:
    """Every entry of WORKSPACE but the contents of its credential directories. Follows no link."""
    entries, pending = 0, [str(workspace)]
    while pending:
        try:
            with os.scandir(pending.pop()) as listing:
                for entry in listing:
                    entries += 1
                    if entries > LIMITS.command_credential_scan_entries_max:
                        raise CredentialScanLimit
                    if entry.is_dir(follow_symlinks=False) and usual_place(Path(entry.path)) is None:
                        pending.append(entry.path)
                    yield entry
        except (PermissionError, FileNotFoundError):
            # Closed to this user and so to the command, or removed since it was listed.
            continue
        except OSError as error:
            raise CredentialScanLimit from error


def other_names(workspace: Path, closed: Iterable[Path]) -> list[Path]:
    """Hard links in WORKSPACE to a CLOSED file: another name opens the same content."""
    try:
        linked = {(facts.st_dev, facts.st_ino) for facts in map(os.stat, closed) if facts.st_nlink > 1}
    except OSError as error:
        raise CredentialScanLimit from error
    inodes = {inode for _, inode in linked}
    if not linked:
        return []
    return [Path(entry.path) for entry in walk(workspace)
            if entry.inode() in inodes and entry.is_file(follow_symlinks=False)
            and ((facts := entry.stat(follow_symlinks=False)).st_dev, facts.st_ino) in linked]


def placed_files(home: Path, homes: CredentialHomes, *folders: Path) -> list[Path]:
    """The credential files directly in HOME, in its credential places, in moved places and in FOLDERS."""
    files = [*homes.files, *(home.joinpath(*directory, name) for directory, name in DIRECTORY_FILES)]
    for folder in (home, *(home.joinpath(*directory) for directory in USUAL_PLACES),
                   *(place for place, _ in homes.directories), *folders):
        try:
            files.extend(path for path in folder.iterdir() if credential_file(str(path), homes))
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            # Absent, or closed to this user and so to the command.
            continue
    return list({path.resolve(): None for path in files if os.path.isfile(path)})


def linked_names(home: Path, workspace: Path, homes: CredentialHomes) -> list[Path]:
    """Hard links in WORKSPACE to a credential file of HOME, or of WORKSPACE's own top folder.

    The macOS sandbox matches names, so it needs these. WORKSPACE is searched only when one of those
    files has a second name. A linked credential file in a deeper folder is not found. Raises
    CredentialScanLimit when WORKSPACE has too many entries to check.
    """
    found = other_names(workspace, placed_files(home, homes, workspace))
    return [path for path in found if credential_file(str(path), homes) is None]


def with_links(homes: CredentialHomes, home: Path, workspace: Path) -> CredentialHomes:
    """HOMES and the :func:`linked_names`, for the macOS rules. Raises CredentialScanLimit."""
    return replace(homes, files=(*homes.files, *linked_names(home, workspace, homes)))
