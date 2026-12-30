"""Compare and replace the local workspace bookmark under a stable sibling lock."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from pathlib import Path
from string import hexdigits
from tempfile import NamedTemporaryFile

from .limits_python import LIMITS as PY_LIMITS

Pin = tuple[str, int, str]
_MAX_BYTES = PY_LIMITS.terminal_pin_bytes


def read_pin(path: Path) -> Pin | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Invalid pin file")
        data = source.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("Oversize pin")
    record = json.loads(data)
    if not isinstance(record, dict) or set(record) != {"trial", "rollout", "digest"}:
        raise ValueError("Invalid pin")
    trial, number, digest = record.get("trial"), record.get("rollout"), record.get("digest")
    if not isinstance(trial, str) or not trial or type(number) is not int or number < 1:
        raise ValueError("Invalid rollout identity")
    if not isinstance(digest, str) or len(digest) != 64 or not set(digest) <= set(hexdigits):
        raise ValueError("Invalid pin digest")
    return trial, number, digest


def update_pin(path: Path, *, expected: Pin | None, new: Pin | None) -> tuple[Pin | None, str]:
    """A competing view can change the bookmark while this view is inspecting a trial."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ValueError("Invalid pin folder")
    descriptor = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        observed = read_pin(path)
        if observed != expected:
            return observed, "Pin changed in another view"
        if new is None:
            path.unlink()
            return None, ""
        data = json.dumps({"trial": new[0], "rollout": new[1], "digest": new[2]}).encode()
        if len(data) > _MAX_BYTES:
            raise ValueError("Oversize pin")
        with NamedTemporaryFile(dir=path.parent, delete=False) as target:
            temporary = Path(target.name)
            try:
                target.write(data)
                target.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return new, ""
