"""Where a dispatched research operation keeps its files, and the receipt that ends its launch.

Apart from :mod:`synth_code.research_actions`, whose imports take 0.4 s: a command's launcher needs only this.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from .limits import LIMITS

__all__ = ("has_operations", "operation_root", "read_receipt", "save_receipt")

_OPERATION = re.compile(r"[a-f0-9]{64}")


def has_operations(state: Path) -> bool:
    """An empty state has no research observers to restore on terminal attach."""
    return (state / "research-effects").is_dir()


def operation_root(state: Path, operation: str) -> Path:
    if not _OPERATION.fullmatch(operation):
        raise ValueError("Invalid research effect operation")
    return state / "research-effects" / operation


def save_receipt(root: Path, result: dict) -> None:
    """Publish RESULT as ROOT's receipt, whole and on disk, or not at all."""
    data = json.dumps(result, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > LIMITS.research_actions_receipt_bytes_max:
        raise ValueError("Research effect receipt exceeds its byte limit")
    with (root / "result.partial").open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    (root / "result.partial").replace(root / "result.json")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_receipt(path: Path) -> dict:
    """Read a bounded launch record without following a linked directory or file."""
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.parent.parent, directory)
    try:
        root = os.open(path.parent.name, directory, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=root)
    finally:
        os.close(root)
    limit = LIMITS.research_actions_receipt_bytes_max
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("Unsafe research receipt")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("Research receipt changed")
    try:
        result = json.loads(data)
    except RecursionError as exc:
        raise ValueError("Invalid research receipt") from exc
    if not isinstance(result, dict) or not result:
        raise ValueError("Expected a nonempty research receipt object")
    return result
