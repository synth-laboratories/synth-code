"""Private, process-bound visibility of independent local notebook operations.

A lock belongs to the dispatching process and is never a permission or a resume
token. A crash drops the lock, even if the marker file survives. Durable outcome
and cancellation remain with the cell, TeX and Lean journals.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .limits import LIMITS
from .notebook_lock import let_go

__all__ = ("INDEPENDENT", "active", "record")

INDEPENDENT = {
    "experiment/cell_run": "Python cell",
    "experiment/dag_run_stale": "Python cells",
    "theory/check": "Lean check",
    "paper/build": "TeX build",
    "views/action_start": "View action",
}
_LIMIT = LIMITS.notebook_jobs_limit


def _folder(owner: Path) -> Path:
    folder = owner / "independent-jobs"
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe_job_storage")
    return folder


@contextmanager
def record(owner: Path, project_id: str, action: str):
    import fcntl

    folder = _folder(owner)
    payload = {"project_id": project_id, "kind": INDEPENDENT[action], "state": "in_progress"}
    # Publish only after taking the lock and flushing the complete record.
    fd, raw_path = tempfile.mkstemp(dir=folder, prefix=".starting-")
    path = Path(raw_path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe_job_storage")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = json.dumps(payload).encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        path = path.rename(folder / ("job-" + path.name.removeprefix(".starting-")))
        yield
    finally:
        path.unlink(missing_ok=True)
        let_go(fd)


def active(owner: Path, project_id: str | None) -> tuple[list[dict], bool]:
    """Report active dispatches in this owner profile without opening another project."""
    import fcntl

    result = []
    incomplete = False
    with os.scandir(_folder(owner)) as entries:
        for count, entry in enumerate(entries):
            if count >= _LIMIT:
                return result, True
            if not entry.name.startswith("job-"):
                continue
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
                fd = os.open(entry.path, flags)
                try:
                    info = os.fstat(fd)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.getuid()
                        or info.st_nlink != 1
                        or info.st_mode & 0o077
                        or info.st_size > 2048
                    ):
                        incomplete = True
                        continue
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        chunks: list[bytes] = []
                        remaining = 2049
                        while remaining > 0:
                            chunk = os.read(fd, remaining)
                            if not chunk:
                                break
                            chunks.append(chunk)
                            remaining -= len(chunk)
                        item = json.loads(b"".join(chunks))
                        if (
                            not isinstance(item, dict)
                            or set(item) != {"project_id", "kind", "state"}
                            or item["kind"] not in INDEPENDENT.values()
                            or item["state"] != "in_progress"
                            or not isinstance(item["project_id"], str)
                        ):
                            incomplete = True
                        elif project_id is None or item["project_id"] == project_id:
                            result.append(item)
                    else:
                        # Only a dead process can leave a published, unlocked marker.
                        Path(entry.path).unlink(missing_ok=True)
                finally:
                    let_go(fd)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError):
                incomplete = True
    return result, incomplete
