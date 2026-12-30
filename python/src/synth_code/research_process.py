"""Run the installed `synth` command, and stop a long one with every process it started."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, Thread

from . import research_lifeline
from .process_group import signal_group

__all__ = ["RESEARCH_STOP_SECONDS", "CallStopped", "CallTimedOut", "Finished", "StopUnconfirmed", "StoppableCall", "run_call"]

# The lifeline process cancels, then kills, then answers. This leaves it time to be scheduled.
RESEARCH_STOP_SECONDS = 15.0
_CHECK_SECONDS = 0.25


class CallTimedOut(Exception):
    """The command passed its time limit and was ended."""


class CallStopped(Exception):
    """The person stopped the command, and nothing it started is left."""


class StopUnconfirmed(Exception):
    """The command was told to end, but its processes may still be running."""


@dataclass(frozen=True, slots=True)
class Finished:
    status: int
    stdout: str


def run_call(command: Sequence[str], payload: str, environ: Mapping[str, str], seconds: float) -> Finished:
    """Run a quick command to its end, with `payload` on its standard input."""
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environ,
        start_new_session=True, encoding="utf-8",
    )
    try:
        stdout, _ = process.communicate(payload, timeout=seconds)
    except subprocess.TimeoutExpired as error:
        signal_group(process.pid, signal.SIGKILL)
        process.communicate()
        raise CallTimedOut from error
    return Finished(process.returncode, stdout)


def _feed(pipe: int, payload: str) -> None:
    """Write `payload` and close the pipe. A command that ends first leaves the rest unread."""
    with contextlib.suppress(BrokenPipeError), open(pipe, "wb") as writer:
        writer.write(payload.encode())


class StoppableCall:
    """One command that any thread can stop. It also ends when this process does."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._lifeline: int | None = None
        self._deadline = 0.0
        self._stopped = False

    def stop(self) -> None:
        """Tell the command to end and return at once; `run` raises `CallStopped` when it has."""
        with self._lock:
            self._stopped = True
            self._let_go()

    def _let_go(self) -> None:
        if self._lifeline is not None:
            os.close(self._lifeline)
            self._lifeline, self._deadline = None, time.monotonic() + RESEARCH_STOP_SECONDS

    def _start(self, command: Sequence[str], payload: str, environ: Mapping[str, str], seconds: float) -> subprocess.Popen[str]:
        with self._lock:
            if self._stopped:
                raise CallStopped
            held, self._lifeline = os.pipe()
            unread, unsent = os.pipe()
            self._deadline = time.monotonic() + seconds
            try:
                process = subprocess.Popen(
                    [sys.executable, "-I", "-B", str(Path(research_lifeline.__file__)), str(held), *command],
                    stdin=unread, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environ, pass_fds=(held,),
                    start_new_session=True, encoding="utf-8",
                )
            except OSError:
                self._let_go()
                os.close(unsent)
                raise
            finally:
                os.close(held)
                os.close(unread)
        # A payload can be larger than a pipe holds, and the time limit must run while it is read.
        Thread(target=_feed, args=(unsent, payload), daemon=True).start()
        return process

    def run(self, command: Sequence[str], payload: str, environ: Mapping[str, str], seconds: float) -> Finished:
        process = self._start(command, payload, environ, seconds)
        timed_out = False
        while True:
            try:
                stdout, _ = process.communicate(timeout=_CHECK_SECONDS)
                break
            except subprocess.TimeoutExpired:
                with self._lock:
                    if time.monotonic() < self._deadline:
                        continue
                    if self._lifeline is None:
                        # Killing the lifeline process would only orphan what it has yet to end.
                        raise StopUnconfirmed from None
                    timed_out = True
                    self._let_go()
        with self._lock:
            self._let_go()
        if process.returncode == research_lifeline.STOP_FAILED_STATUS:
            raise StopUnconfirmed
        if process.returncode == research_lifeline.STOPPED_STATUS:
            raise CallTimedOut if timed_out else CallStopped
        return Finished(process.returncode, stdout)
