"""Run the program of a fresh trial on this computer, confined to its own folder.

The program gets the trial's folder as its first argument and as its working folder, and prints one
JSON line last: ``{"name": "mean_reward", "value": 0.71, "cost_usd": 1.2}``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from synth_code.bubblewrap import SandboxRefused
from synth_code.script_sandbox import (
    CommandConfinement,
    CommandPathRefused,
    command_confinement,
    command_run_argv,
    command_search_path,
    prepare_command_writes,
)

from .backend.synth_econ_project import EconError
from .backend.synth_econ_trial import Ending, Measure, ProgramResult

__all__ = ["LocalProgram", "local_program"]

_POLL_SECONDS, _LEAVE_SECONDS = 0.1, 3.0
_SAID_BYTES_MAX, _DETAIL_CHARS_MAX = 65_536, 400


@dataclass(frozen=True, slots=True)
class LocalProgram:
    """One program file, its limits, and the package it must not read."""

    path: Path
    sha256: str
    minutes: int
    network: bool
    names: tuple[str, ...]  # variables of this shell that the program gets
    hidden: tuple[Path, ...]

    @property
    def facts(self) -> Mapping[str, object]:
        return {
            "program": str(self.path), "program_sha256": self.sha256, "place": "this computer",
            "minutes": self.minutes, "network": self.network, "variables": list(self.names),
        }

    def _confined(self, sandbox: Path, work: Path) -> CommandConfinement:
        confinement = command_confinement(sandbox.parent, sandbox.name, [], work, Path.home(), self.network)
        return replace(confinement, private=(*confinement.private, *(path.resolve() for path in self.hidden)))

    def launch(self, sandbox: Path, stop: Callable[[], bool]) -> ProgramResult:
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != self.sha256:
            return ProgramResult(Ending.FAILED, detail="The program changed since it was approved")
        work = sandbox.parent / "work"
        work.mkdir(mode=0o700)
        try:
            confinement = self._confined(sandbox, work)
            prepare_command_writes(confinement, bind=sys.platform == "linux")
            argv = command_run_argv(confinement, [str(self.path), str(sandbox)])
        except (SandboxRefused, CommandPathRefused) as error:
            raise EconError(f"This computer cannot confine the program: {error}") from error
        given = {name: os.environ[name] for name in self.names}
        environment = given | {
            "PATH": os.pathsep.join(command_search_path()), "HOME": str(Path.home()), "TMPDIR": str(work), "LC_ALL": "C",
        }
        with (work / "said.txt").open("wb") as said, (work / "errors.txt").open("wb") as errors:
            program = subprocess.Popen(
                argv, cwd=sandbox, env=environment, stdin=subprocess.DEVNULL, stdout=said, stderr=errors,
                start_new_session=True,
            )
            ending = _wait(program, time.monotonic() + self.minutes * 60, stop)
        if ending is not Ending.FINISHED:
            return ProgramResult(ending)
        if program.returncode != 0:
            return ProgramResult(Ending.FAILED, detail=_tail(work / "errors.txt") or f"exit code {program.returncode}")
        return _result(_tail(work / "said.txt", _SAID_BYTES_MAX))


def _wait(program: subprocess.Popen[bytes], until: float, stop: Callable[[], bool]) -> Ending:
    """Wait for the end. A stop, Ctrl-C and the time limit end the program and all it started."""
    ending = Ending.STOPPED
    try:
        while program.poll() is None:
            if stop():
                break
            if time.monotonic() > until:
                ending = Ending.TIME_LIMIT
                break
            time.sleep(_POLL_SECONDS)
        else:
            return Ending.FINISHED
    except KeyboardInterrupt:
        pass
    for sent, seconds in ((signal.SIGTERM, _LEAVE_SECONDS), (signal.SIGKILL, None)):
        try:
            os.killpg(program.pid, sent)
            program.wait(seconds)
        except ProcessLookupError:
            break
        except subprocess.TimeoutExpired:
            continue
    program.wait()
    return ending


def _tail(path: Path, limit: int = _DETAIL_CHARS_MAX) -> str:
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - limit))
        return stream.read().decode("utf-8", "replace").strip()


def _result(said: str) -> ProgramResult:
    """The program's last line. A program that says no number finished without one."""
    try:
        raw = json.loads(said.splitlines()[-1]) if said else None
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return ProgramResult(Ending.FINISHED, detail="The program gave no number")
    cost = raw.pop("cost_usd", None)
    if cost is not None and (type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0):
        return ProgramResult(Ending.FAILED, detail="The program gave a cost that is not a number")
    try:
        return ProgramResult(Ending.FINISHED, Measure.decode(raw, "program"), None if cost is None else float(cost))
    except EconError as error:
        return ProgramResult(Ending.FINISHED, cost_usd=None if cost is None else float(cost), detail=str(error))


def local_program(
    path: Path, *, minutes: int, network: bool, names: tuple[str, ...], hidden: tuple[Path, ...]
) -> LocalProgram:
    """The program at PATH as it is now. Every refusal comes before a trial is planned."""
    program = path.resolve()
    if not program.is_file() or not os.access(program, os.X_OK):
        raise EconError(f"{path} is not a program")
    if not 1 <= minutes <= 1440:
        raise EconError("--minutes is from 1 to 1440")
    if missing := [name for name in names if name not in os.environ]:
        raise EconError(f"Not set in this shell: {', '.join(missing)}")
    digest = hashlib.sha256(program.read_bytes()).hexdigest()
    return LocalProgram(program, digest, minutes, network, tuple(sorted(set(names))), hidden)
