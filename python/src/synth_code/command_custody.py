"""The locks that say whether anything can still act for a command job.

The launcher takes ``worker.lease`` and hands it to the supervisor; the supervisor takes
``command.lease`` and hands it to the command, which may outlive a killed supervisor. The kernel
drops a lock when its last holder dies, so the runtime (src/command_custody.rs) can tell a dead
worker from a live one. A process id cannot: it may name another process later.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

__all__ = ("COMMAND_LEASE", "WORKER_LEASE", "lease")

WORKER_LEASE = "worker.lease"
COMMAND_LEASE = "command.lease"


@contextmanager
def lease(path: Path) -> Iterator[int]:
    """Take PATH's lock and yield its descriptor for a child started with ``pass_fds``.

    The child shares the lock and keeps it after this block closes the caller's copy.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield descriptor
    finally:
        os.close(descriptor)
