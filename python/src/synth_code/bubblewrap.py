"""Bubblewrap on Linux: whether it can confine here, and what of the host a confined process sees.

A process that may read the whole disk also sees the sockets on it. Connecting needs no write
permission, and a program that answers there (the desktop session, Docker, this product's own
runtime) works outside the sandbox. :func:`host_view` therefore hides them.

Without a working Bubblewrap nothing runs: :func:`require` refuses, and no weaker mode exists.
"""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Final

from .credential_files import (
    DIRECTORY_FILES,
    PACKAGE_FOLDERS,
    CredentialHomes,
    credential_file,
    public_files,
)
from .credential_links import (
    USUAL_PLACES,
    CredentialScanLimit,
    other_names,
    placed_files,
    usual_place,
    walk,
)
from .limits import LIMITS
from .private_notes import is_store

__all__ = ("BWRAP", "CredentialScanLimit", "Hidden", "SandboxRefused", "SandboxUnavailable", "hidden", "host_view", "relisted", "require")

BWRAP: Final = Path("/usr/bin/bwrap")
SOCKET_TABLE: Final = Path("/proc/net/unix")
# Replaced by empty directories: every service socket of the system and the login session is here.
_PRIVATE: Final = (Path("/tmp"), Path("/run"))
_CLOSED: Final = "/dev/null"


class SandboxUnavailable(StrEnum):
    """Why this host cannot confine a process (a typed refusal code)."""

    PLATFORM = "script_sandbox_platform_unsupported"
    BWRAP_MISSING = "script_sandbox_bwrap_missing"
    # Installed, but the system does not let it make a sandbox (user namespaces are off).
    BWRAP_UNUSABLE = "script_sandbox_bwrap_unusable"
    SOCKETS_UNKNOWN = "script_sandbox_host_sockets_unknown"


class SandboxRefused(ValueError):
    """This host cannot confine the process, so it does not run."""

    def __init__(self, code: SandboxUnavailable) -> None:
        super().__init__(code.value)
        self.code = code


@lru_cache(maxsize=1)
def require(bwrap: Path = BWRAP) -> str:
    """The Bubblewrap program, after it made one empty sandbox here. Raises SandboxRefused."""
    if not bwrap.is_file():
        raise SandboxRefused(SandboxUnavailable.BWRAP_MISSING)
    # With the /dev and /proc of every real launch: a container may allow a sandbox and still refuse it a /proc.
    trial = [str(bwrap), "--unshare-all", "--cap-drop", "ALL", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
             "--", str(bwrap), "--version"]
    try:
        done = subprocess.run(trial, env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL, capture_output=True, check=False,
                              timeout=LIMITS.sandbox_trial_timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxRefused(SandboxUnavailable.BWRAP_UNUSABLE) from error
    if done.returncode:
        raise SandboxRefused(SandboxUnavailable.BWRAP_UNUSABLE)
    return str(bwrap)


def _host_sockets(table: Path) -> list[Path]:
    """The sockets that programs of this host opened by absolute path.

    The table keeps the name a program used, so one opened by a relative name cannot be located.
    """
    try:
        rows = table.read_text(encoding="utf-8", errors="surrogateescape").splitlines()[1:]
    except OSError as error:
        raise SandboxRefused(SandboxUnavailable.SOCKETS_UNKNOWN) from error
    names = [fields[-1] for row in rows if len(fields := row.split(None, 7)) == 8 and fields[-1].startswith("/")]
    found = []
    for path in map(Path, dict.fromkeys(names)):
        try:
            if stat.S_ISSOCK(path.lstat().st_mode):
                found.append(path.resolve())
        except OSError:
            # Removed since, or closed to this user and so to the command.
            continue
    return found


def host_view(visible: tuple[Path, ...], *, network: bool, table: Path | None = SOCKET_TABLE,
              reach: Sequence[str] = ()) -> list[str]:
    """The whole disk read-only, without the host's sockets and temporary files.

    VISIBLE are directories shown even when they lie in a hidden place, such as a temporary
    workspace. TABLE is None for a process that starts with the filter of ``bubblewrap_filter``: it opens no
    socket, so none needs closing by name. REACH are the mounts of a command that sees less of the disk: they
    show folders again, so the sockets are closed after them. Raises SandboxRefused when the host's sockets are
    not known.
    """
    disk = [*_disk(visible, network=network), *reach]
    return disk if table is None else [*disk, *_closed_sockets(visible, network=network, table=table)]


def relisted(argv: list[str], visible: tuple[Path, ...], reason: str, *, network: bool,
             table: Path = SOCKET_TABLE, reach: Sequence[str] = ()) -> list[str] | None:
    """ARGV, made with :func:`host_view` of the same VISIBLE, NETWORK and REACH, with the sockets that are open now.

    None when REASON, Bubblewrap's own words for not starting, names none of its sockets.
    Raises SandboxRefused when the host's sockets are not known.
    """
    disk = [*_disk(visible, network=network), *reach]
    first = next((at + len(disk) for at in range(len(argv)) if argv[at : at + len(disk)] == disk), None)
    if first is None:
        return None
    last = first
    # A bind of the job's own folder always comes before the next closed file, so this run is the sockets.
    while argv[last : last + 2] == ["--ro-bind", _CLOSED]:
        last += 3
    if not any(path in reason for path in argv[first + 2 : last : 3]):
        return None
    return [*argv[:first], *_closed_sockets(visible, network=network, table=table), *argv[last:]]


def _private() -> list[Path]:
    return [*_PRIVATE, *(place for place in (Path("/var/run"),) if place.is_dir() and not place.is_symlink())]


def _shown(visible: tuple[Path, ...], network: bool) -> list[Path]:
    resolver = Path("/etc/resolv.conf").resolve()
    return [*visible, *((resolver,) if network and resolver.is_file() else ())]


def _disk(visible: tuple[Path, ...], *, network: bool) -> list[str]:
    private = _private()
    argv = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for place in private:
        argv.extend(("--tmpfs", str(place)))
    for path in _shown(visible, network):
        if any(path.is_relative_to(place) for place in private):
            argv.extend(("--ro-bind", str(path), str(path)))
    return argv


def _closed_sockets(visible: tuple[Path, ...], *, network: bool, table: Path) -> list[str]:
    private, shown, argv = _private(), _shown(visible, network), []
    for socket in _host_sockets(table):
        if any(socket.is_relative_to(path) for path in shown) or not any(socket.is_relative_to(place) for place in private):
            argv.extend(("--ro-bind", _CLOSED, str(socket)))
    return argv


@dataclass(frozen=True, slots=True)
class Hidden:
    """What a confined process never reads: whole directories but for RESTORED, and single files."""

    directories: tuple[Path, ...]
    files: tuple[Path, ...]
    restored: tuple[Path, ...]
    # Notebook stores in the workspace. Commands and Advisor close them; a notebook's own server does not.
    stores: tuple[Path, ...] = ()

    def only(self, there: Callable[[Path], bool]) -> Hidden:
        """What of this is THERE for a command that sees less of the disk."""
        return Hidden(*(tuple(filter(there, paths)) for paths in (self.directories, self.files, self.restored, self.stores)))

    def masks(self) -> list[str]:
        """Empty the directories, then put their public files back."""
        argv = [part for path in self.directories for part in ("--tmpfs", str(path))]
        argv.extend(part for path in self.restored for part in ("--ro-bind", str(path), str(path)))
        return argv

    def closed_files(self, named: tuple[Path, ...] = ()) -> list[str]:
        """Close every file but the ones the card names."""
        return [part for path in self.files if path not in named for part in ("--ro-bind", _CLOSED, str(path))]


def hidden(home: Path, workspace: Path | None, homes: CredentialHomes, writes: tuple[Path, ...] = (),
           *extra: Path) -> Hidden:
    """The credential places of HOME and HOMES, and every credential file in WORKSPACE, in EXTRA (folders outside
    it that the person opened) and directly in HOME.

    Bubblewrap cannot match names, so a credential file elsewhere on the disk stays readable on
    Linux. Bubblewrap mounts on real paths only, so links are followed first. WRITES are the paths
    a card may change: packages installed there stay removable. Raises CredentialScanLimit when
    WORKSPACE or EXTRA has too many entries to check or too many files to hide.
    """
    places = [(home.joinpath(*directory).resolve(), directory) for directory in USUAL_PLACES if directory[0] != "library"]
    places.extend(homes.directories)
    files = [home.joinpath(*directory, name) for directory, name in DIRECTORY_FILES]
    files.extend(homes.files)
    if home.is_dir():
        files.extend(entry for entry in home.iterdir() if credential_file(str(entry), homes))
    stores: list[Path] = []
    searched = tuple(folder for folder in (workspace, *extra) if folder is not None)
    for folder in searched:
        for entry in walk(folder):
            if entry.is_dir(follow_symlinks=False):
                if is_store(entry.name):
                    stores.append(Path(entry.path))
                if (directory := usual_place(Path(entry.path))) is not None:
                    places.append((Path(entry.path), directory))
                continue
            target = os.path.realpath(entry.path) if entry.is_symlink() else entry.path
            if credential_file(entry.path, homes) or (target != entry.path and credential_file(target, homes)):
                files.append(Path(target))
    places = [(place, directory) for place, directory in dict.fromkeys(places) if place.is_dir()]
    directories = tuple(place for place, _ in places)
    closed = dict.fromkeys(path for file in files if (path := file.resolve()).is_file())
    for folder in searched:
        closed.update(dict.fromkeys(other_names(folder, {*closed, *placed_files(home, homes)})))
    shut = tuple(path for path in closed
                 if not any(path.is_relative_to(place) for place in directories) and not _installed(path, writes))
    if len(shut) + len(directories) + len(stores) > LIMITS.command_credential_hidden_max:
        raise CredentialScanLimit
    restored = (path for place, directory in places for path in public_files(place, directory) if path.exists())
    return Hidden(directories, shut, tuple(restored), tuple(stores))


def _installed(path: Path, writes: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(write) for write in writes) and any(part in PACKAGE_FOLDERS for part in path.parts)
