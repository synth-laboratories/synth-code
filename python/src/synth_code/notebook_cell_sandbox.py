"""The confined process that runs a notebook cell or prepares its environment (SUB-866).

The process reads its own folder, one interpreter and that interpreter's packages.
It writes two private directories. It inherits no variables, descriptors or network.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from synth_code.notebook_python_env import PythonEnvironment
from synth_code.seatbelt import HOMEBREW_LIBRARIES

__all__ = ("CellInterpreter", "ConfinedProgram", "RunFolder", "available", "overlaps", "start")

_SANDBOX = Path("/usr/bin/sandbox-exec")
_PROFILE = """
(version 1)
(deny default)
(allow process-exec
  (literal (param "executable"))
  (literal (param "framework_executable")))
(allow sysctl-read)
(allow file-read-metadata)
(allow file-read*
  (subpath "/System") (subpath "/usr/lib")
  (subpath (param "runtime")) (subpath (param "inputs"))
  (subpath (param "outputs")) (subpath (param "scratch"))
  (literal "/") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-write*
  (literal "/dev/null") (subpath (param "outputs")) (subpath (param "scratch")))
(if (param "packages") (allow file-read* (subpath (param "packages"))))
(if (param "bytecode") (allow file-read* (subpath (param "bytecode"))))
(if (param "workers") (allow process-fork))
; The two directories themselves cannot be removed or replaced by a link.
(deny file-write-unlink (literal (param "outputs")) (literal (param "scratch")))
"""
# The trusted supervisor owns the process group even if the dispatch caller dies.
# Its child is always sandbox-exec with a literal profile and reviewed inputs.
_GUARDIAN = """
import json, os, shutil, signal, subprocess, sys, time
parent = int(sys.argv[1])
deadline = time.monotonic() + int(sys.argv[2]) + 2
staged = sys.argv[3]
environment = json.loads(sys.argv[4])
def expired():
    return os.getppid() != parent or time.monotonic() >= deadline
if expired():
    shutil.rmtree(staged)
    sys.exit(125)
child = subprocess.Popen(sys.argv[5:], close_fds=True, env=environment)
while child.poll() is None:
    if expired():
        child.kill()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgrp(), signal.SIGKILL)
        if os.getppid() != parent:
            shutil.rmtree(staged)
        sys.exit(125)
    time.sleep(0.05)
if os.getppid() != parent:
    shutil.rmtree(staged)
sys.exit(child.returncode if child.returncode >= 0 else 128 - child.returncode)
"""


@dataclass(frozen=True, slots=True)
class CellInterpreter:
    """Trusted files a confined process may read to run Python, beyond its own inputs."""

    executable: Path
    runtime: Path
    packages: Path | None

    @classmethod
    def select(cls, environment: PythonEnvironment | None) -> CellInterpreter:
        if environment is None:
            return cls(
                Path(sys.executable).resolve(strict=True), Path(sys.base_prefix).resolve(strict=True), None
            )
        return cls(environment.interpreter, environment.base_prefix, environment.site_packages)


@dataclass(frozen=True, slots=True)
class RunFolder:
    """Private directories of one run. Only ``outputs`` and ``scratch`` are writable."""

    root: Path
    inputs: Path
    outputs: Path
    scratch: Path

    @classmethod
    def create(cls, root: Path) -> RunFolder:
        folder = cls(root, root / "inputs", root / "outputs", root / "scratch")
        for path in (folder.inputs, folder.outputs, folder.scratch):
            path.mkdir(mode=0o700)
        for name in ("tmp", "home", "matplotlib", "notes"):
            (folder.scratch / name).mkdir(mode=0o700)
        return folder

    @property
    def matplotlib(self) -> Path:
        return self.scratch / "matplotlib"

    @property
    def notes(self) -> Path:
        return self.scratch / "notes"

    def environment(self) -> dict[str, str]:
        """The complete environment of a cell. Nothing is inherited."""
        return {
            "SYNTH_OUTPUT_DIR": str(self.outputs),
            "TMPDIR": str(self.scratch / "tmp"),
            "HOME": str(self.scratch / "home"),
            "MPLCONFIGDIR": str(self.matplotlib),
            "MPLBACKEND": "Agg",
            # Host time zone files are outside the sandbox; use the environment's tzdata.
            "PYTHONTZPATH": "",
        }


@dataclass(frozen=True, slots=True)
class ConfinedProgram:
    """One reviewed script. ``bytecode`` is where the interpreter looks for compiled modules."""

    script: str
    arguments: Sequence[str]
    working_directory: Path
    seconds: int
    bytecode: Path | None = None
    workers: bool = False


def available() -> bool:
    return sys.platform == "darwin" and _SANDBOX.is_file()


def overlaps(interpreter: CellInterpreter, *, project_root: Path, owner: Path) -> bool:
    """Whether reading the interpreter would also open private state to the process."""
    runtime = interpreter.runtime
    return (
        not interpreter.executable.is_relative_to(runtime)
        or runtime.is_relative_to(project_root)
        or project_root.is_relative_to(runtime)
        or owner.is_relative_to(runtime)
    )


def _framework_executable(runtime: Path, executable: Path) -> Path:
    candidate = runtime / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    try:
        resolved = candidate.resolve(strict=True)
        if stat.S_ISREG(os.lstat(resolved).st_mode) and resolved.is_relative_to(runtime):
            return resolved
    except OSError:
        pass
    return executable


def start(
    interpreter: CellInterpreter, folder: RunFolder, program: ConfinedProgram
) -> subprocess.Popen[bytes]:
    """Start the program in its own process group. Raises ``OSError`` when it cannot."""
    parameters = {
        "runtime": interpreter.runtime,
        "executable": interpreter.executable,
        "framework_executable": _framework_executable(interpreter.runtime, interpreter.executable),
        "inputs": folder.inputs,
        "outputs": folder.outputs,
        "scratch": folder.scratch,
        **({} if interpreter.packages is None else {"packages": interpreter.packages}),
        **({} if program.bytecode is None else {"bytecode": program.bytecode}),
        **({"workers": "allowed"} if program.workers else {}),
    }
    command = [
        str(_SANDBOX),
        *(part for name, value in parameters.items() for part in ("-D", f"{name}={value}")),
        "-p", _PROFILE + HOMEBREW_LIBRARIES,
        str(interpreter.executable), "-I", "-S", "-B", "-u",
        *(() if program.bytecode is None else ("-X", f"pycache_prefix={program.bytecode}")),
        "-c", program.script, *program.arguments,
    ]
    # The supervisor always runs on the bundled interpreter, outside the sandbox.
    supervisor = Path(sys.executable).resolve(strict=True)
    return subprocess.Popen(
        [
            str(supervisor), "-I", "-S", "-B", "-c", _GUARDIAN,
            str(os.getpid()), str(program.seconds), str(folder.root),
            json.dumps(folder.environment()), *command,
        ],
        cwd=program.working_directory, env={}, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, close_fds=True, start_new_session=True,
    )
