"""Why a notebook cell stopped, when the cause is its packages and not its code (SUB-878).

The bootstrap leaves short notes in the run's scratch directory. The cell can write
there too, so a note is decoded strictly and only ever describes that same cell.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS

__all__ = ("BOOTSTRAP", "CellFailure", "FailureCode", "missing_package", "stopped_while_importing")

_NOTE_BYTES_MAX = LIMITS.notebook_cell_failure_note_bytes_max
_NAME_CHARACTERS_MAX = LIMITS.notebook_cell_failure_name_characters_max
_MISSING, _STACK = "missing-package", "stack"
_FRAME = re.compile(r'  File "(?P<file>[^"]*)", line (?:\d+|\?+) in .+')
_THREAD = "(most recent call first):"
_IMPORT_MACHINERY = "<frozen importlib._bootstrap>"

BOOTSTRAP = f"""
import faulthandler, importlib.util, os, resource, runpy, sys, time
cpu_seconds, file_bytes, stop_at = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])
notes, target = sys.argv[4], sys.argv[5]
resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes, file_bytes))
sys.path.extend(sys.argv[6:])
sys.argv = [target]
# A native library holds the interpreter lock while it loads. This watchdog needs no lock.
stack = open(os.path.join(notes, {_STACK!r}), "w")
remaining = stop_at - time.clock_gettime(time.CLOCK_UPTIME_RAW)
if remaining > 0:
    faulthandler.dump_traceback_later(remaining, file=stack)
try:
    runpy.run_path(target, run_name="__main__")
except ImportError as error:
    cause = error
    while cause is not None and not isinstance(cause, ModuleNotFoundError):
        cause = cause.__cause__
    name = (cause.name or "").partition(".")[0] if cause is not None else ""
    if name and name not in sys.modules and importlib.util.find_spec(name) is None:
        with open(os.path.join(notes, {_MISSING!r}), "w") as note:
            note.write(name)
    raise
"""


class FailureCode(StrEnum):
    MISSING_PACKAGE = "missing_package"
    STOPPED_WHILE_IMPORTING = "stopped_while_importing"


@dataclass(frozen=True, slots=True)
class CellFailure:
    code: FailureCode
    # Absent when the import had not reached a package file yet.
    package: str | None


def _note(notes: Path, name: str) -> str | None:
    """Return ``None`` when the bootstrap left no usable note."""
    try:
        descriptor = os.open(notes / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        # The cell may have put a directory here, which Python refuses to open as a stream.
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        # The main thread stands last, so a note that is cut would blame another one.
        raw = os.read(descriptor, _NOTE_BYTES_MAX + 1)
        return raw.decode("utf-8", errors="replace") if len(raw) <= _NOTE_BYTES_MAX else None
    finally:
        os.close(descriptor)


def _package_name(text: str) -> str | None:
    return text if text.isidentifier() and len(text) <= _NAME_CHARACTERS_MAX else None


def missing_package(notes: Path) -> CellFailure | None:
    """The top-level package a failed cell imported and its environment does not have."""
    note = _note(notes, _MISSING)
    package = None if note is None else _package_name(note)
    return None if package is None else CellFailure(FailureCode.MISSING_PACKAGE, package)


def stopped_while_importing(notes: Path, packages: Path | None) -> CellFailure | None:
    """Whether the main thread was inside an import just before the time limit."""
    note = _note(notes, _STACK)
    if note is None or _THREAD not in note:
        return None
    # Threads are listed newest first, so the main thread is last.
    main = note.rpartition(_THREAD)[2]
    files = [match["file"] for line in main.splitlines() if (match := _FRAME.fullmatch(line))]
    if _IMPORT_MACHINERY not in files:
        return None
    inside = [Path(file) for file in files if packages is not None and Path(file).is_relative_to(packages)]
    # The outermost package file belongs to what the cell itself imported.
    top = None if not inside else inside[-1].relative_to(packages).parts[0].removesuffix(".py")
    return CellFailure(
        FailureCode.STOPPED_WHILE_IMPORTING, None if top is None else _package_name(top)
    )
