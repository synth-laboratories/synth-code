"""One file per projection. State and cursor change in one rename, so a crash repeats no event."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from ..limits_python import LIMITS
from .contracts import ProjectionState

__all__ = ("load_state", "one_writer", "save_state")

_VERSION = 1
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _valid_name(name: str, label: str) -> str:
    if not name or "/" in name or "\\" in name or "\x00" in name or name in {".", ".."}:
        raise ValueError(f"invalid projection {label} name")
    return name


@contextmanager
def _folder(workspace: Path, package: str) -> Iterator[int]:
    """Walk from an open workspace and never re-resolve a parent for a state operation."""
    _valid_name(package, "package")
    base = workspace.resolve(strict=True)
    flags = os.O_RDONLY | _DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
    with ExitStack() as stack:
        fd = os.open(base, flags)
        stack.callback(os.close, fd)
        current = base
        for part in (".synth", "plugin-events", package):
            current /= part
            with suppress(FileExistsError):
                os.mkdir(part, mode=0o700, dir_fd=fd)
            try:
                fd = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("the projection folder is a link or not a directory") from exc
                raise
            stack.callback(os.close, fd)
            if current.resolve() != current or not os.path.samestat(current.lstat(), os.fstat(fd)):
                raise ValueError("the projection folder is a link or changed")
        yield fd


@contextmanager
def one_writer(workspace: Path, package: str, projection: str) -> Iterator[None]:
    """Two clients reading one projection serialize disk state loads and commits."""
    _valid_name(projection, "projection")
    with _folder(workspace, package) as folder:
        lock = os.open(
            f"{projection}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | _CLOEXEC,
            0o600, dir_fd=folder,
        )
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise ValueError("the projection lock is not a regular file")
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        os.close(lock)


def load_state(workspace: Path, package: str, revision: str, projection: str, source: str) -> ProjectionState:
    """The saved state, or the start: another version of the package or another session begins again."""
    _valid_name(projection, "projection")
    start = ProjectionState(package, revision, projection, source, 0, None)
    try:
        with _folder(workspace, package) as folder:
            fd = os.open(f"{projection}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC, dir_fd=folder)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("the saved projection is not a private regular file")
            body = file.read(LIMITS.plugin_projection_bytes_max + 1)
        if len(body) > LIMITS.plugin_projection_bytes_max:
            raise ValueError("the saved projection is too large")
        raw = json.loads(body.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("the saved projection is too deep") from exc
    except FileNotFoundError:
        return start
    if not isinstance(raw, dict) or set(raw) != {"version", "revision", "source", "cursor", "state"} or raw["version"] != _VERSION:
        raise ValueError("the saved projection has another shape")
    if (raw["revision"], raw["source"]) != (revision, source):
        return start
    if type(raw["cursor"]) is not int or not isinstance(raw["state"], (dict, type(None))):
        raise ValueError("the saved projection has a field of another type")
    return ProjectionState(package, revision, projection, source, raw["cursor"], raw["state"])


def save_state(workspace: Path, state: ProjectionState) -> None:
    _valid_name(state.projection, "projection")
    target = f"{state.projection}.json"
    body = json.dumps({
        "version": _VERSION, "revision": state.revision, "source": state.source,
        "cursor": state.cursor, "state": state.state,
    }, allow_nan=False)
    if len(body) > LIMITS.plugin_projection_bytes_max:
        raise ValueError("the saved projection is too large")
    draft = f".{state.projection}.{os.getpid()}.{uuid4().hex}.tmp"
    with _folder(workspace, state.package) as folder:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | _CLOEXEC
        handle = os.open(draft, flags, 0o600, dir_fd=folder)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(body)
                file.flush()
                os.fsync(file.fileno())
            os.replace(draft, target, src_dir_fd=folder, dst_dir_fd=folder)
            os.fsync(folder)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(draft, dir_fd=folder)
            raise
