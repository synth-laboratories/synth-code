"""Owner-only JSON files for the preference stores: strict reads, atomic writes, one writer at a time."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import stat
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from uuid import uuid4

from .limits import LIMITS
from .preference_vocabulary import PreferenceRefusal, PreferenceStorageError

__all__ = ["exclusive_writer", "parse_json_object", "read_bytes", "read_json_object", "write_json_object"]

_MAX_STORE_BYTES = LIMITS.preference_store_bytes


def _reject_constant(token: str) -> object:
    raise ValueError(f"disallowed JSON constant {token!r}")


def _unique_fields(items: Sequence[tuple[str, object]]) -> dict[str, object]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate field")
    return fields


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _own_directory(directory: Path) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = os.lstat(directory)
    except OSError as error:
        raise PreferenceStorageError(PreferenceRefusal.STORE_UNREADABLE, f"{directory}: {error}") from error
    if not stat.S_ISDIR(info.st_mode):
        raise PreferenceStorageError(PreferenceRefusal.STORE_PATH_INVALID, f"{directory}: not a real directory")
    return directory


def read_bytes(path: Path) -> bytes | None:
    """The file's bytes; None when it does not exist."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise PreferenceStorageError(PreferenceRefusal.STORE_SYMLINK, f"{path}: is a symlink") from error
        raise PreferenceStorageError(PreferenceRefusal.STORE_UNREADABLE, f"{path}: {error}") from error
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PreferenceStorageError(PreferenceRefusal.STORE_NOT_REGULAR, f"{path}: not a regular file")
        raw = stream.read(_MAX_STORE_BYTES + 1)
    if len(raw) > _MAX_STORE_BYTES:
        raise PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, f"{path}: larger than {_MAX_STORE_BYTES} bytes")
    return raw


def parse_json_object(raw: bytes, path: Path) -> dict[str, object]:
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as error:
        raise PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, f"{path}: invalid JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise PreferenceStorageError(PreferenceRefusal.STORE_CORRUPT, f"{path}: root must be a JSON object")
    return parsed


def read_json_object(path: Path) -> dict[str, object] | None:
    raw = read_bytes(path)
    return None if raw is None else parse_json_object(raw, path)


def write_json_object(path: Path, payload: Mapping[str, object]) -> None:
    parent = _own_directory(path.parent)
    read_bytes(path)  # Refuses a symlink or special file before replacing it.
    encoded = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    pending = parent / f".{path.name}.{uuid4().hex}.tmp"
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        _sync_directory(parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(pending)


@contextlib.contextmanager
def exclusive_writer(path: Path, *, lock_name: str | None = None) -> Iterator[None]:
    """Hold the store's writer lock: every client is its own process.

    ``lock_name`` is for a file whose own writers already share a lock of another name.
    """
    lock = _own_directory(path.parent) / (lock_name or f".{path.name}.lock")
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as error:
        raise PreferenceStorageError(PreferenceRefusal.STORE_UNREADABLE, f"{lock}: {error}") from error
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
