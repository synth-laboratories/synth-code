"""Confined execution of one program of a Lean installation, and the identity of its Lean."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_lean_lexer import TheoryError

__all__ = (
    "SANDBOX",
    "Bounds",
    "LeanExit",
    "LeanStopped",
    "StopReason",
    "run_confined",
    "run_lean",
    "runtime_digest",
)

SANDBOX = Path("/usr/bin/sandbox-exec")
_MAX_OUTPUT = LIMITS.notebook_lean_worker_max_output
_PROFILE = """
(version 1)
(deny default)
(allow process-exec (literal (param "executable")))
(allow sysctl-read)
(allow file-read-metadata)
(allow file-read* (subpath "/System") (subpath "/usr/lib")
  (subpath (param "runtime")) (subpath (param "inputs"))
  (literal "/") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-write* (subpath (param "inputs")) (literal "/dev/null"))
"""


class StopReason(StrEnum):
    CANCELLED = "lean_check_cancelled"
    TIME_LIMIT = "lean_time_limit"
    OUTPUT_LIMIT = "lean_output_limit"
    KILLED = "lean_killed"
    DID_NOT_RUN = "lean_did_not_run"
    OUT_OF_MEMORY = "lean_out_of_memory"


@dataclass(frozen=True, slots=True)
class LeanExit:
    """Lean ran to its own end: 0 without an error, 1 with one."""

    code: int
    output: str


@dataclass(frozen=True, slots=True)
class LeanStopped:
    """Lean did not reach its own end, so it reports nothing about the source."""

    reason: StopReason
    detail: str


@dataclass(frozen=True, slots=True)
class Bounds:
    """What one process may use. Memory is the footprint that macOS charges to it, not mapped files."""

    seconds: int
    file_bytes: int = 64 * 1024**2
    memory_bytes: int | None = None


# Keep custody of the sandbox child if the caller disappears. The child receives only the
# environment that is named here. macOS enforces no memory limit, so the guardian reads the footprint.
_LEAN_GUARDIAN = """
import ctypes, json, os, resource, shutil, signal, subprocess, sys, time
parent = int(sys.argv[1])
timeout = int(sys.argv[2])
staged = sys.argv[3]
limits = json.loads(sys.argv[4])
memory = limits["memory"]
deadline = time.monotonic() + timeout + 1
# 123, 124 and 125 are the guardian's own endings. Lean ends with 0 or 1.
# Lean elaborates on several threads. The wall clock is the limit; this is the backstop.
resource.setrlimit(resource.RLIMIT_CPU, ((timeout + 1) * 4, (timeout + 1) * 4))
resource.setrlimit(resource.RLIMIT_FSIZE, (limits["file"], limits["file"]))
if os.getppid() != parent:
    shutil.rmtree(staged)
    sys.exit(125)
def footprint(pid):
    # rusage_info_v0: a 16 byte identity, then counters of 8 bytes. The eighth is the footprint.
    usage = (ctypes.c_uint64 * 64)()
    return usage[9] if system.proc_pid_rusage(pid, 0, usage) == 0 else 0
system = ctypes.CDLL("/usr/lib/libSystem.B.dylib") if memory else None
try:
    printed = open(limits["stdout"], "xb") if limits["stdout"] else None
    child = subprocess.Popen(sys.argv[5:], close_fds=True, env=limits["environment"], stdout=printed)
except OSError:
    sys.exit(124)
while child.poll() is None:
    if memory and footprint(child.pid) > memory:
        child.kill()
        child.wait()
        sys.exit(123)
    if os.getppid() != parent or time.monotonic() >= deadline:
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


_STOP_DETAIL = {
    StopReason.CANCELLED: "Check cancelled",
    StopReason.TIME_LIMIT: "Lean time limit",
    StopReason.OUTPUT_LIMIT: "Lean output limit",
    StopReason.OUT_OF_MEMORY: "Lean ran out of memory",
}
_SIGNAL_REASONS = {
    signal.SIGXCPU: StopReason.TIME_LIMIT,
    signal.SIGXFSZ: StopReason.OUTPUT_LIMIT,
}
# Lean's allocator ends the process with 1, the code of an ordinary error.
_OUT_OF_MEMORY = re.compile(r"(?m)^(?:INTERNAL PANIC: )?out of memory$")


def _stopped(reason: StopReason) -> LeanStopped:
    return LeanStopped(reason, _STOP_DETAIL[reason])


def _ending(code: int, output: str, own_codes: frozenset[int] = frozenset({0, 1})) -> LeanExit | LeanStopped:
    """Whether Lean ended by itself. ``code`` is negative when the guardian was killed."""
    if code < 0 or code > 128:
        number = -code if code < 0 else code - 128
        if number in _SIGNAL_REASONS:
            return _stopped(_SIGNAL_REASONS[signal.Signals(number)])
        return LeanStopped(StopReason.KILLED, f"Lean was ended by signal {number}")
    if code == 125:
        return _stopped(StopReason.TIME_LIMIT)
    if code == 123:
        return _stopped(StopReason.OUT_OF_MEMORY)
    if code not in own_codes:
        return LeanStopped(StopReason.DID_NOT_RUN, f"Lean did not run: exit {code}\n{output}")
    if code == 1 and _OUT_OF_MEMORY.search(output):
        return _stopped(StopReason.OUT_OF_MEMORY)
    return LeanExit(code, output)


def runtime_digest(binary: Path) -> str:
    """Content digest of the executable and the whole installed library."""
    # Lean loads kernel code and imported objects from the installation's lib
    # directory. Hash the installed library tree, not just the tiny executable.
    library = binary.parent.parent / "lib" / "lean"
    if not library.is_dir():
        raise TheoryError("Lean runtime library missing")
    identity = hashlib.sha256()
    total = 0
    count = 0
    for directory, folders, files in os.walk(library, followlinks=False):
        folders.sort()
        for folder in folders:
            if (Path(directory) / folder).is_symlink():
                raise TheoryError("Lean runtime library contains linked directory")
        for filename in sorted(files):
            path = Path(directory) / filename
            info = path.lstat()
            count += 1
            total += info.st_size
            if count > 32768 or total > 8 * 1024**3:
                raise TheoryError("Lean runtime identity exceeds supported bounds")
            if not stat.S_ISREG(info.st_mode):
                raise TheoryError("Lean runtime library contains linked or special file")
            identity.update(
                json.dumps(
                    [str(path.relative_to(library)), info.st_size], separators=(",", ":")
                ).encode()
            )
            with path.open("rb") as stream:
                identity.update(hashlib.file_digest(stream, "sha256").digest())
    if count == 0:
        raise TheoryError("Lean runtime library empty")
    with binary.open("rb") as stream:
        identity.update(hashlib.file_digest(stream, "sha256").digest())
    return identity.hexdigest()


def _sandbox_command(
    binary: Path, staged: Path, compiled_roots: Sequence[Path], arguments: Sequence[str]
) -> list[str]:
    parameters = {"runtime": binary.parent.parent, "inputs": staged, "executable": binary}
    profile = _PROFILE
    for index, root in enumerate(compiled_roots):
        parameters[f"compiled{index}"] = root
        profile += f'(allow file-read* (subpath (param "compiled{index}")))\n'
    definitions = [part for key, value in parameters.items() for part in ("-D", f"{key}={value}")]
    return [str(SANDBOX), *definitions, "-p", profile, str(binary), *arguments]


def run_lean(
    binary: Path,
    staged: Path,
    arguments: Sequence[str],
    timeout: int,
    *,
    cancel: Path | None = None,
    module_folder: Path | None = None,
    compiled_roots: Sequence[Path] = (),
    memory_bytes: int | None = None,
) -> LeanExit | LeanStopped:
    """Run Lean with writes confined to ``staged``.

    Modules resolve in ``module_folder`` first, then in ``compiled_roots``, which are the only
    folders outside the installation and ``staged`` that Lean can read.
    """
    search_path = [*((module_folder,) if module_folder else ()), *compiled_roots]
    return run_confined(
        binary,
        staged,
        arguments,
        Bounds(timeout, memory_bytes=memory_bytes),
        cancel=cancel,
        environment={"LEAN_PATH": os.pathsep.join(map(str, search_path))} if search_path else {},
        compiled_roots=compiled_roots,
    )


def run_confined(
    binary: Path,
    staged: Path,
    arguments: Sequence[str],
    bounds: Bounds,
    *,
    cancel: Path | None = None,
    environment: Mapping[str, str],
    compiled_roots: Sequence[Path] = (),
    stdout: Path | None = None,
    own_codes: frozenset[int] = frozenset({0, 1}),
) -> LeanExit | LeanStopped:
    """Run one program beside Lean. It may start no other, and writes only below ``staged``.

    With ``stdout``, a new file there takes what it prints and only its errors are returned.
    ``own_codes`` are the exit codes it ends with by itself.
    """
    timeout = bounds.seconds
    if cancel is not None and cancel.exists():
        return _stopped(StopReason.CANCELLED)
    if timeout <= 0:
        return _stopped(StopReason.TIME_LIMIT)
    limits = {
        "environment": dict(environment),
        "file": bounds.file_bytes,
        "memory": bounds.memory_bytes,
        "stdout": str(stdout) if stdout is not None else None,
    }
    # The guardian kills the process group and removes staging after caller death.
    with tempfile.TemporaryFile(dir=staged) as output:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                _LEAN_GUARDIAN,
                str(os.getpid()),
                str(timeout),
                str(staged),
                json.dumps(limits),
                *_sandbox_command(binary, staged, compiled_roots, arguments),
            ],
            cwd=staged,
            env={},
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if cancel is not None and cancel.exists():
                    return _stopped(StopReason.CANCELLED)
                if time.monotonic() >= deadline:
                    return _stopped(StopReason.TIME_LIMIT)
                if os.fstat(output.fileno()).st_size > _MAX_OUTPUT:
                    return _stopped(StopReason.OUTPUT_LIMIT)
                time.sleep(0.03)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=LIMITS.notebook_child_stop_seconds)
        output.seek(0)
        data = output.read(_MAX_OUTPUT + 1)
        if len(data) > _MAX_OUTPUT:
            return _stopped(StopReason.OUTPUT_LIMIT)
        text = data.decode("utf-8", errors="replace").replace(str(staged) + "/", "")
        return _ending(process.returncode, text, own_codes)
