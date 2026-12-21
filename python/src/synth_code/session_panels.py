"""Local Rex window selection for the asynchronous owner panel refresh."""

import ctypes as ct
import json
import os
import plistlib
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path


def _rex_titles():
    """Only retain the visible Rex titles. No window images or title logging."""
    cg = ct.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ptr = ct.c_void_p
    cf.CFRelease.argtypes = [ptr]
    cf.CFRelease.restype = None
    cg.CGWindowListCopyWindowInfo.argtypes = [ct.c_uint, ct.c_uint]
    cg.CGWindowListCopyWindowInfo.restype = ptr
    cf.CFPropertyListCreateData.argtypes = [ptr, ptr, ct.c_long, ct.c_ulong, ptr]
    cf.CFPropertyListCreateData.restype = ptr
    cf.CFDataGetBytePtr.argtypes = [ptr]
    cf.CFDataGetBytePtr.restype = ptr
    cf.CFDataGetLength.argtypes = [ptr]
    cf.CFDataGetLength.restype = ct.c_long
    windows = cg.CGWindowListCopyWindowInfo(17, 0)
    if not windows:
        return []
    try:
        data = cf.CFPropertyListCreateData(None, windows, 200, 0, None)
        if not data:
            return []
        try:
            rows = plistlib.loads(
                ct.string_at(cf.CFDataGetBytePtr(data), cf.CFDataGetLength(data))
            )
            return [
                r["kCGWindowName"]
                for r in rows
                if r.get("kCGWindowOwnerName") == "Rex"
                and r.get("kCGWindowLayer") == 0
                and " - " in (r.get("kCGWindowName") or "")
            ]
        finally:
            cf.CFRelease(data)
    finally:
        cf.CFRelease(windows)


@lru_cache(maxsize=8)
def _session_id(block):
    from .rex_doctor import _discover_fallback_rex_path

    binary = _discover_fallback_rex_path() or shutil.which("rex")
    if not binary or not Path(binary).is_absolute():
        raise ValueError("local Rex unavailable")
    return binary, _read(binary, "block", "inspect", block)["session_id"]


def _read(binary, *args):
    return json.loads(
        subprocess.check_output(
            [binary, "--autostart=false", "--timeout", "1s", *args, "--json"],
            env={k: v for k, v in os.environ.items() if not k.startswith("REX_")},
            timeout=2,
            stderr=subprocess.DEVNULL,
        )
    )


def session_active(block=None):
    """An unavailable or ambiguous selection must never hide an owner's windows."""
    block = block or os.environ.get("REX_BLOCK")
    if sys.platform != "darwin" or not block or block.startswith("-"):
        return None
    try:
        binary, sid = _session_id(block)
        sessions = _read(binary, "session", "list")["sessions"]
        titles = _rex_titles()
        if not titles:
            return None
        matches = [
            row["session_id"]
            for row in sessions
            if row.get("label") and titles[0].endswith(" - " + row["label"])
        ]
        if len(matches) == 1 and any(row["session_id"] == sid for row in sessions):
            return matches[0] == sid
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    return None
