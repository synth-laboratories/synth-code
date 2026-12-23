"""Resident-memory sampling for fixture callback workers on Linux and macOS."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

MAX_WORKER_RESIDENT_BYTES = 256 * 1024 * 1024

# <sys/proc_info.h> struct proc_taskinfo: six uint64_t and twelve int32_t fields.
_PROC_PIDTASKINFO = 4


class _ProcTaskInfo(ctypes.Structure):
    _fields_ = [
        ("virtual_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("task_totals", ctypes.c_uint64 * 4),
        ("task_counters", ctypes.c_int32 * 12),
    ]


if sys.platform == "darwin":
    _proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    _proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    _proc_pidinfo.restype = ctypes.c_int


def resident_bytes(pid: int) -> int | None:
    if sys.platform == "darwin":
        info = _ProcTaskInfo()
        size = ctypes.sizeof(info)
        returned = _proc_pidinfo(pid, _PROC_PIDTASKINFO, 0, ctypes.byref(info), size)
        return info.resident_size if returned == size else None
    if sys.platform == "linux":
        try:
            statm = Path(f"/proc/{pid}/statm").read_text(encoding="ascii").split()
        except FileNotFoundError:
            return None
        return int(statm[1]) * os.sysconf("SC_PAGE_SIZE")
    raise OSError(f"unsupported worker memory accounting on {sys.platform}")
