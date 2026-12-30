"""Run one harness and end everything it started, also when Synth Code itself is gone.

A swarm starts this file as a script with the standard library only, one for each worker. Its standard
input is a pipe that the swarm holds open and never writes to. The pipe closes when the swarm lets go of
the worker and also when the swarm crashes; the time limit holds without the swarm too.

A harness puts its tools into sessions of their own, so a signal to one group misses them. The guard
follows the family instead: children of a known process, and members of a group that a known process
leads. A process is known by its number and its start time. Nothing else ever gets a signal, because a
number alone may belong to another program by now.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = ["CONFIRM_SECONDS", "STOPPED_STATUS", "TERM_SECONDS", "Family", "Process", "main", "process_table",
           "started_at", "sweep"]

STOPPED_STATUS = 75
TERM_SECONDS = 2.0  # What a harness gets to end by itself.
CONFIRM_SECONDS = 8.0  # How long the guard keeps killing before it says that something is left.
_CHECK_SECONDS = 0.1
_ZOMBIE = 5
_SUBREAPER = 36  # PR_SET_CHILD_SUBREAPER of prctl
_BSD_INFO = 3  # PROC_PIDTBSDINFO of libproc
_BSD_INFO_BYTES = 136


@dataclass(frozen=True, slots=True)
class Process:
    pid: int
    parent: int
    group: int
    started: int  # microseconds, on Linux ticks since the start of the computer; with the number, its identity

    @property
    def identity(self) -> tuple[int, int]:
        return self.pid, self.started


def _mac_table() -> dict[int, Process]:
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    room = library.proc_listallpids(None, 0) + 256
    numbers = (ctypes.c_int * room)()
    count = library.proc_listallpids(numbers, ctypes.sizeof(numbers))
    if count <= 0:
        raise OSError(ctypes.get_errno(), "macOS did not list the processes")
    own, table = os.getuid(), {}
    info = (ctypes.c_uint8 * _BSD_INFO_BYTES)()
    for pid in numbers[:count]:
        if library.proc_pidinfo(pid, _BSD_INFO, ctypes.c_uint64(0), info, _BSD_INFO_BYTES) != _BSD_INFO_BYTES:
            continue  # It ended, or it belongs to another user.
        words = memoryview(info).cast("B")
        fields, seconds = words[:120].cast("I"), words[120:136].cast("Q")
        if fields[1] != _ZOMBIE and fields[5] == own:
            table[pid] = Process(pid, fields[4], fields[25], seconds[0] * 1_000_000 + seconds[1])
    return table


def _linux_table() -> dict[int, Process]:
    table, own = {}, os.getuid()
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            if folder.stat().st_uid != own:
                continue
            fields = (folder / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
        except OSError:
            continue  # It ended meanwhile.
        if fields[0] != "Z":
            table[int(folder.name)] = Process(int(folder.name), int(fields[1]), int(fields[2]), int(fields[19]))
    return table


def process_table() -> dict[int, Process]:
    """This user's living processes by number."""
    return _mac_table() if sys.platform == "darwin" else _linux_table()


def started_at(process: Process) -> float:
    """When PROCESS started, in seconds of the calendar. Linux counts in ticks: this is the end of the first one."""
    if sys.platform == "darwin":
        return process.started / 1_000_000
    return time.time() - time.clock_gettime(time.CLOCK_BOOTTIME) + (process.started + 1) / os.sysconf("SC_CLK_TCK")


def _adopt_orphans() -> int | None:
    """On Linux a process whose parent ended comes to this one, so none is lost between two looks.

    Returns the number that every orphan then has as its parent. A Mac tells of each fork instead.
    """
    if sys.platform != "linux":
        return None
    library = ctypes.CDLL(None, use_errno=True)
    if library.prctl(_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Linux did not let the guard keep its processes")
    return os.getpid()


class Family:
    """The processes that one harness started, however far they moved away from it."""

    def __init__(self, known: Iterable[tuple[int, int]] = (), *, guard: int | None = None) -> None:
        """GUARD is a process that has no children but members."""
        self.known: set[tuple[int, int]] = set(known)
        self._parents = frozenset(() if guard is None else (guard,))

    def living(self, table: Mapping[int, Process] | None = None) -> tuple[Process, ...]:
        """Every member that runs now. New members become known here."""
        table = process_table() if table is None else table
        members = {found.pid: found for found in table.values() if found.identity in self.known}
        led = {pid for pid, _ in self.known if pid not in table or pid in members}
        grew = True
        while grew:
            grew = False
            for found in table.values():
                if found.pid not in members and (
                    found.parent in members or found.parent in self._parents or found.group in led
                ):
                    members[found.pid] = found
                    led.add(found.pid)
                    self.known.add(found.identity)
                    grew = True
        return tuple(members.values())

    def signal(self, number: signal.Signals) -> int:
        """Send NUMBER to every living member. Each one's identity is read again right before."""
        living = self.living()
        for found in living:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(found.pid, number)
        return len(living)

    def end(self, *, term_seconds: float = TERM_SECONDS, confirm_seconds: float = CONFIRM_SECONDS) -> int:
        """Ask, wait, kill, look again. Returns how many are left, which must be 0."""
        now = time.monotonic()
        asked_until, until = now + term_seconds, now + term_seconds + confirm_seconds
        if self.signal(signal.SIGTERM):
            while time.monotonic() < asked_until and self.living():
                time.sleep(0.05)
        empty = 0
        while time.monotonic() < until:
            empty = 0 if self.signal(signal.SIGKILL) else empty + 1
            if empty == 2:  # Twice: a member may have started another between two looks.
                return 0
            time.sleep(0.02)
        return len(self.living())


def _record(path: Path, family: Family, left: int | None) -> None:
    """Who belongs to this worker, for the swarm in case this guard is killed. LEFT is None while it runs."""
    part = path.with_suffix(".part")
    descriptor = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump({"known": sorted(family.known), "left": left}, stream)
    os.replace(part, path)


def sweep(path: Path) -> int:
    """End what a killed guard wrote down in PATH. Returns how many are left."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    return Family((int(pid), int(started)) for pid, started in record["known"]).end(term_seconds=0.0)


class _Forks:
    """Wakes the guard the moment a known process starts another, so a short-lived parent is still seen."""

    def __init__(self) -> None:
        self._queue = select.kqueue() if hasattr(select, "kqueue") else None
        self._watched: set[tuple[int, int]] = set()

    def watch(self, living: Iterable[Process]) -> None:
        for found in living:
            if self._queue is None or found.identity in self._watched:
                continue
            self._watched.add(found.identity)
            with contextlib.suppress(OSError):  # It ended already.
                self._queue.control(
                    [
                        select.kevent(
                            found.pid,
                            select.KQ_FILTER_PROC,
                            select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            select.KQ_NOTE_FORK | select.KQ_NOTE_EXIT,
                        )
                    ],
                    0,
                )

    def wait(self, lifeline: int, seconds: float) -> bool:
        """Whether the swarm let go. Returns early when a process forked or ended."""
        sources = [lifeline] if self._queue is None else [lifeline, self._queue.fileno()]
        ready = select.select(sources, [], [], seconds)[0]
        if self._queue is not None and self._queue.fileno() in ready:
            self._queue.control([], 64, 0)
        return lifeline in ready


def main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prompt", type=Path, required=True)
    parser.add_argument("--tree", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--seconds", type=float, required=True)
    parser.add_argument("command", nargs="+")
    options = parser.parse_args(arguments)
    held = os.open(options.lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(held, fcntl.LOCK_SH)  # Free again only when this guard has ended.
    until, keeper = time.monotonic() + options.seconds, _adopt_orphans()
    with options.prompt.open("rb") as prompt:
        child = subprocess.Popen(options.command, stdin=prompt, start_new_session=True)
    # Only the pipe and the clock stop a guard: a signal must not end it before its family. The harness
    # started before this, so it keeps the usual answer to signals.
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    # The guard's copies of the pipes would keep the swarm waiting for output.
    for descriptor in (1, 2):
        os.dup2(os.open(os.devnull, os.O_WRONLY), descriptor)
    first = process_table().get(child.pid)
    family = Family(() if first is None else (first.identity,), guard=keeper)
    stopped, unwritten = True, None
    try:
        stopped = _watch(child, family, options.tree, until)
        family.living()
        _record(options.tree, family, None)
    except OSError as cause:  # A full disk or a removed folder must not keep the family alive.
        unwritten = cause
    left = family.end(term_seconds=TERM_SECONDS if stopped else 0.0)
    if unwritten is None:
        _record(options.tree, family, left)
    status = child.poll()
    if stopped or status is None:
        return STOPPED_STATUS
    return status if status >= 0 else 128 - status


def _watch(child: subprocess.Popen[bytes], family: Family, tree: Path, until: float) -> bool:
    """Follow the family until the harness ends. True when the swarm let go or the time is over."""
    forks, written = _Forks(), -1
    while child.poll() is None:
        forks.watch(family.living())
        if len(family.known) != written:
            _record(tree, family, None)
            written = len(family.known)
        if forks.wait(0, _CHECK_SECONDS) or time.monotonic() >= until:
            return True
    return False


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
