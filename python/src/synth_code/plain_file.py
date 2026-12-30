"""Read a small JSON file of the owner with the standard library alone.

The sandbox launchers use it, and on Linux they start where no other package is installed.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

__all__ = ("canonical", "decode", "read")


def _invalid_number(_):
    raise ValueError("nonfinite_number")


def _unique(items):
    result = {}
    for k, v in items:
        if k in result:
            raise ValueError("duplicate_field")
        result[k] = v
    return result


def decode(data: str | bytes) -> dict:
    try:
        result = json.loads(data, parse_constant=_invalid_number, object_pairs_hook=_unique)
    except (UnicodeError, RecursionError, json.JSONDecodeError) as error:
        raise ValueError("invalid_json") from error
    if not isinstance(result, dict):
        raise ValueError("object_required")  # noqa: TRY004 - invalid wire document
    return result


def canonical(data) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


class _Changed(ValueError):
    """The file was replaced or written while it was read."""


def read(path: Path, limit: int = 262144) -> bytes | None:
    """The whole file, or None when there is none. One that changes meanwhile is read once more. Raises OSError, ValueError."""
    try:
        return _read(path, limit)
    except _Changed:
        if (data := _read(path, limit)) is None:  # It was there, so this does not say that there is none.
            raise
        return data


def _read(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except (FileNotFoundError, NotADirectoryError):
        return None
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(fd)
        if st.st_nlink == 0:  # Replaced since it was opened.
            raise _Changed("file_changed")
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
            raise ValueError("invalid_local_file")
        data = handle.read(limit + 1)
        now = path.lstat()
        if (len(data) != st.st_size or (now.st_dev, now.st_ino, now.st_mtime_ns, now.st_ctime_ns)
                != (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)):
            raise _Changed("file_changed")
        return data
