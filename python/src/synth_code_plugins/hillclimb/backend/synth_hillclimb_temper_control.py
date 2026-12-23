"""Let the owner pause, resume or stop a Temper swarm while it runs.

A swarm runs in one foreground process and Hillclimb 0.3.0 opens no command socket for it,
so a request is a small file in the run's private directory. The running process answers in
a second file. No answer means no process is listening, and the caller hears that.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from contextlib import ExitStack
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Thread

__all__ = ["CONTROL_VERBS", "OwnerControls", "is_temper_run", "steer"]

_REQUEST = "owner_control.json"
_APPLIED = "owner_control_applied.json"
_LAUNCHED = ".temper-launch"
# Locked by the running swarm. The system drops the lock when that process ends, however it ends.
_ALIVE = "owner_control.alive"
_BYTES_MAX = 4096
_POLL_SECONDS = 0.1
_ANSWER_SECONDS = 5
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Control(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"


CONTROL_VERBS = frozenset(Control)
_STATUS = {Control.PAUSE: "pausing", Control.RESUME: "running", Control.CANCEL: "stopping"}


def _refuse(code: str, cause: str) -> ValueError:
    # Flat companion module: it resolves only in the sealed worker environment.
    from synth_hillclimb_ar import ArAdmissionRefusal

    return ArAdmissionRefusal(code, cause)


def _open_run(stack: ExitStack, state: Path, run_id: str) -> int:
    directory = os.open(state, _DIR_FLAGS)
    stack.callback(os.close, directory)
    for name in ("runs", run_id):
        directory = os.open(name, _DIR_FLAGS, dir_fd=directory)
        stack.callback(os.close, directory)
    return directory


def _read(directory: int, name: str) -> dict | None:
    try:
        stream = os.fdopen(os.open(name, _FILE_FLAGS, dir_fd=directory), "rb")
    except FileNotFoundError:
        return None
    with stream:
        meta = os.fstat(stream.fileno())
        data = stream.read(_BYTES_MAX + 1)
    # No link left means the other side replaced it after this open; these bytes are still whole.
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink > 1 or len(data) > _BYTES_MAX:
        raise _refuse("hillclimb_control_invalid", f"{name} is not a small private file")
    try:
        value = json.loads(data)
    except ValueError as error:
        raise _refuse("hillclimb_control_invalid", f"{name} is not JSON") from error
    if not isinstance(value, dict):
        raise _refuse("hillclimb_control_invalid", f"{name} is not an object")
    return value


def _write(directory: Path, name: str, value: dict) -> None:
    with NamedTemporaryFile("w", dir=directory, prefix=f".{name}.", delete=False) as staged:
        json.dump(value, staged)
        staged.flush()
        os.fsync(staged.fileno())
    os.replace(staged.name, directory / name)


def is_temper_run(state: Path, run_id: str) -> bool:
    """A run this backend launched in the foreground, so it has no daemon to ask."""
    try:
        with ExitStack() as stack:
            os.stat(_LAUNCHED, dir_fd=_open_run(stack, state, run_id), follow_symlinks=False)
            return True
    except OSError:
        return False


def steer(state: Path, run_id: str, verb: str, operation: str) -> dict:
    """Ask the running swarm to pause, resume or stop, and wait for its own answer."""
    control = Control(verb)
    with ExitStack() as stack:
        directory = _open_run(stack, state, run_id)
        try:
            os.stat("receipt.json", dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise _refuse("hillclimb_run_settled", "The run already ended.")
        applied = _read(directory, _APPLIED)
        if applied is None:
            raise _refuse(
                "hillclimb_control_unavailable", "This run started without owner controls."
            )
        if applied.get("control") == Control.CANCEL and control is not Control.CANCEL:
            raise _refuse("hillclimb_run_stopping", "The run is already stopping.")
        path = state / "runs" / run_id
        _write(path, _REQUEST, {"run_id": run_id, "control": control, "operation": operation})
        deadline = time.monotonic() + _ANSWER_SECONDS
        while time.monotonic() < deadline:
            answer = _read(directory, _APPLIED)
            if answer is not None and answer.get("operation") == operation:
                return {"run_id": run_id, "status": _STATUS[control]}
            time.sleep(_POLL_SECONDS)
    raise _refuse(
        "hillclimb_run_not_responding",
        "The run did not answer. Its process may have ended without a receipt.",
    )


class OwnerControls:
    """The running swarm's side: turn each request into Hillclimb's stop and pause events."""

    def __init__(self, directory: Path, run_id: str) -> None:
        self.stop, self.pause = Event(), Event()
        self._directory, self._run_id = directory, run_id
        self._done = Event()
        self._applied = 0
        self._operation: str | None = None
        self._thread = Thread(target=self._watch, daemon=True, name="temper-owner-controls")

    def __enter__(self) -> OwnerControls:
        self._alive = NamedTemporaryFile(dir=self._directory, prefix=f".{_ALIVE}.", delete=False)
        fcntl.flock(self._alive, fcntl.LOCK_EX)
        # Named only once locked, so a reader never finds it free while the run lives.
        os.replace(self._alive.name, self._directory / _ALIVE)
        self._answer(None, None)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._thread.join()
        self._alive.close()

    def _answer(self, control: Control | None, operation: str | None) -> None:
        self._operation = operation
        _write(self._directory, _APPLIED, {
            "run_id": self._run_id, "seq": self._applied, "control": control, "operation": operation,
        })
        self._applied += 1

    def _watch(self) -> None:
        directory = os.open(self._directory, _DIR_FLAGS)
        try:
            while not self._done.wait(_POLL_SECONDS):
                request = _read(directory, _REQUEST)
                if request is None or request.get("operation") == self._operation:
                    continue
                if request.get("run_id") != self._run_id:
                    raise _refuse("hillclimb_control_invalid", "The request names another run")
                control = Control(request["control"])
                if control is Control.CANCEL:
                    self.stop.set()
                elif control is Control.PAUSE:
                    self.pause.set()
                else:
                    self.pause.clear()
                self._answer(control, request["operation"])
        finally:
            os.close(directory)
