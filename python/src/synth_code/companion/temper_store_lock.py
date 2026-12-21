"""Cross-process fencing for the shared native Temper automation store."""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .bridge_stream import BridgeProtocolError

__all__ = ["store_write_lock"]


@contextmanager
def store_write_lock(path: Path) -> Iterator[None]:
    """Acquire exactly one nonblocking lock on the store's named sibling."""
    path = path.absolute()
    if path.parent.resolve() != path.parent or path.is_symlink():
        raise BridgeProtocolError("temper_store_path_invalid", "Temper store path uses a symlink.")
    path.parent.mkdir(parents=True, exist_ok=True)
    guard = path.with_name(path.name + ".lock")
    try:
        fd = os.open(guard, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as error:
        raise BridgeProtocolError("temper_store_lock_unavailable", "Temper lock could not open.") from error
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid() or opened.st_nlink != 1:
            raise BridgeProtocolError("temper_store_lock_invalid", "Unexpected Temper lock identity.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BridgeProtocolError("temper_store_busy", "Another owner is writing Temper state.") from error
        if path.is_symlink() or path.parent.resolve() != path.parent:
            raise BridgeProtocolError("temper_store_path_invalid", "Temper store path changed.")
        yield
    finally:
        os.close(fd)
