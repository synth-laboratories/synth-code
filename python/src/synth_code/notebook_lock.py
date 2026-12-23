"""How a notebook store lets go of its lock.

Closing the file is not enough. A program that another thread is starting has a copy of the open file until it runs, and
the lock lasts as long as any copy: the next writer would be told that the store is busy, although nobody writes.
"""

from __future__ import annotations

import fcntl
import os

__all__ = ["let_go"]


def let_go(descriptor: int) -> None:
    """Ends the lock on DESCRIPTOR for every copy of it, then closes it. A file without a lock is only closed."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)
