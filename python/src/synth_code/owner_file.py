"""Replace a small file of the owner in one step, with one writer at a time. The standard library alone.

`companion.storage` keeps the settings of a session with it. The notebook's helper has no other packages, so what it
also needs is here.
"""

from __future__ import annotations

import fcntl
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from .plain_file import read

__all__ = ("directory", "discard_abandoned", "discard_unnamed", "exclusive", "pending", "replace", "sync")


def directory(path: Path) -> Path:
    # The first companion lock may precede daemon startup. Path.mkdir(parents=True)
    # would create the runtime state ancestor with the process defaults.
    missing = []
    for parent in path.parents:
        if parent.exists():
            break
        missing.append(parent)
    for folder in [*reversed(missing), path]:
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != os.getuid():
            raise ValueError("unsafe_settings_directory")
    return path


def sync(directory: Path) -> None:
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def pending(path: Path, value: bytes, mode: int):
    """VALUE in a finished file beside PATH, removed again unless the caller renames it."""
    if len(value) > 262144:
        raise ValueError("settings_limit")
    with NamedTemporaryFile(dir=path.parent, prefix=f".pending-{path.name}-", delete=False) as handle:
        made = Path(handle.name)
        try:
            handle.write(value)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
            yield made
        finally:
            made.unlink(missing_ok=True)


def discard_abandoned(path: Path) -> None:
    """Remove the copies that killed writers of PATH left. The caller holds the lock of PATH, so
    no live writer owns one."""
    for copy in path.parent.glob(f".pending-{path.name}-*"):
        copy.unlink()


def discard_unnamed(directory: Path) -> None:
    """Remove the copies that killed 0.0.6 clients left. Those names do not say which store they
    hold, so an erase removes all of them. Another erase may remove one first."""
    for copy in directory.glob(".pending-????????"):
        copy.unlink(missing_ok=True)


def replace(path: Path, expected: bytes | None, value: bytes | None) -> None:
    directory(path.parent)
    if read(path) != expected:
        raise ValueError("concurrent_edit")
    if value == expected:
        return
    if value is None:
        path.unlink()
    else:
        mode = path.lstat().st_mode & 0o777 if expected is not None else 0o600
        with pending(path, value, mode) as finished:
            if read(path) != expected:
                raise ValueError("concurrent_edit")
            os.replace(finished, path)
    sync(path.parent)


@contextmanager
def exclusive(root: Path, name: str):
    lock = directory(root) / (name + ".lock")
    fd = os.open(lock, os.O_CLOEXEC | os.O_NOFOLLOW | os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid_local_lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
