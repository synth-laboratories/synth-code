"""Each allowed write begins once (SUB-1527).

A claim is made after every check and right before the first byte leaves. The file system lets one process make it,
so a second one, also after a crash, never sends. No claim means that nothing left.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from .limits import LIMITS
from .outside_write import NotKnown

__all__ = ("claim", "first_time", "over", "withdraw")


def claim(folder: Path, mark: str) -> None:
    """Raises NotKnown when this write began before, and OSError when it cannot be noted."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        made = os.open(folder / mark, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        raise NotKnown("It began before") from None
    with os.fdopen(made, "wb") as file:
        os.fsync(file.fileno())
    held = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(held)
    finally:
        os.close(held)


def first_time(folder: Path, mark: str) -> None:
    """Raises NotKnown when this write began before."""
    if (folder / mark).exists():
        raise NotKnown("It began before")


def withdraw(folder: Path, mark: str) -> bool:
    """Whether nothing of this write left. Then nothing will: the claim is taken, also from a process that still runs."""
    try:
        claim(folder, mark)
    except NotKnown:
        return False
    return True


def over(folder: Path, mark: str) -> bool:
    """Whether the process that made the claim has ended by now, so that what is not there will not come."""
    return time.time() - (folder / mark).stat().st_mtime > LIMITS.outside_write_over_seconds
