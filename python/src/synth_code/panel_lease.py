"""Which panel servers are running now.

An outside agent's panels live as long as the server that made them. The server holds a lock on a file of
its own, and the system frees that lock when the server ends, also when it is killed. A reader asks for the
lock, so it never depends on a process number or on a last message.
"""
from __future__ import annotations

import fcntl
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NewType

__all__ = ("Lease", "ServerId", "hold", "is_held")

ServerId = NewType("ServerId", str)

_FOLDER: Final = "panel-servers"
_NAME: Final = re.compile(r"[0-9a-f]{16}")


@dataclass(slots=True)
class Lease:
    """One running server. `release` ends it early, for a server that stops in good order."""

    server: ServerId
    _descriptor: int | None

    def release(self) -> None:
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None


def _path(run_dir: Path, server: str) -> Path:
    return run_dir / _FOLDER / server


def hold(run_dir: Path) -> Lease:
    server = ServerId(secrets.token_hex(8))
    folder = run_dir / _FOLDER
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(_path(run_dir, server), os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return Lease(server, descriptor)


def is_held(run_dir: Path, server: str | None) -> bool:
    """Whether the server of that name still runs. A record without a server belongs to nobody."""
    if server is None or _NAME.fullmatch(server) is None:
        return False
    try:
        descriptor = os.open(_path(run_dir, server), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False
