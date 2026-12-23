"""Swap two folders in one step, so that each name always leads to a whole folder."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from collections.abc import Callable
from pathlib import Path

__all__ = ["Exchange", "NotInOneStep", "exchange"]

Exchange = Callable[[Path, Path], bool]

RENAME_SWAP = 2  # macOS, sys/stdio.h
RENAME_EXCHANGE = 2  # Linux, linux/fs.h
AT_FDCWD = -100  # Linux, fcntl.h
CANNOT = frozenset({errno.ENOTSUP, errno.EINVAL, errno.ENOSYS})


class NotInOneStep(Exception):
    """This file system cannot swap two folders in one step. Nothing was changed."""


def exchange(one: Path, other: Path) -> bool:
    """Swap ONE and OTHER. False, with nothing changed, when this system or file system cannot."""
    libc = ctypes.CDLL(None, use_errno=True)
    names = os.fsencode(one), os.fsencode(other)
    if sys.platform == "darwin":
        status = libc.renamex_np(*names, ctypes.c_uint(RENAME_SWAP))
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        status = libc.renameat2(AT_FDCWD, names[0], AT_FDCWD, names[1], ctypes.c_uint(RENAME_EXCHANGE))
    else:
        return False
    if status == 0:
        return True
    code = ctypes.get_errno()
    if code in CANNOT:
        return False
    raise OSError(code, os.strerror(code), str(one), None, str(other))
