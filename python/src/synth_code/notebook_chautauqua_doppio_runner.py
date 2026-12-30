"""Run a sealed checker with no inherited environment and bounded diagnostics."""

from __future__ import annotations

import os
import secrets
import selectors
import shutil
import subprocess
import time
from pathlib import Path

from .limits import LIMITS
from .notebook_lean_worker import Bounds, LeanExit, LeanStopped, StopReason, run_confined

__all__ = ("docker_binary", "run_container", "run_local")

_DOCKER_PATH = (
    "/usr/bin:/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin"
)
_OUTPUT = LIMITS.notebook_lean_worker_max_output
_MEMORY = LIMITS.notebook_lean_second_memory_bytes


def docker_binary() -> str | None:
    return shutil.which("docker", path=_DOCKER_PATH)


def run_local(binary: Path, export: Path, seconds: int) -> LeanExit | LeanStopped:
    # The sandbox can read the runtime tree but may only write under its working directory.
    if binary.parent.parent != export.parent or binary.parent.name != "bin":
        return LeanStopped(StopReason.DID_NOT_RUN, "invalid Doppio staging layout")
    scratch = export.parent / "scratch"
    scratch.mkdir(mode=0o700)
    return run_confined(
        binary, scratch, [str(export)], Bounds(seconds, _OUTPUT, _MEMORY), environment={}
    )


def _collect(process: subprocess.Popen, seconds: int) -> LeanExit | LeanStopped:
    deadline = time.monotonic() + seconds
    assert process.stdout is not None
    data = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while len(data) <= _OUTPUT:
            left = deadline - time.monotonic()
            if left <= 0 or not selector.select(left):
                break
            size = min(LIMITS.doppio_read_chunk_bytes, _OUTPUT + 1 - len(data))
            chunk = os.read(process.stdout.fileno(), size)
            if not chunk:
                try:
                    code = process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    break
                return LeanExit(code, data.decode("utf-8", errors="replace"))
            data.extend(chunk)
    if len(data) > _OUTPUT:
        return LeanStopped(StopReason.OUTPUT_LIMIT, "Doppio output limit")
    return LeanStopped(StopReason.TIME_LIMIT, "Doppio time limit")


def run_container(binary: Path, export: Path, image: str, seconds: int) -> LeanExit | LeanStopped:
    docker = docker_binary()
    if not docker:
        return LeanStopped(StopReason.DID_NOT_RUN, "Docker unavailable")
    name = f"doppio-{secrets.token_hex(16)}"
    command = [
        docker,
        "run",
        "--rm",
        "--name",
        name,
        "--pull",
        "never",
        "--platform",
        "linux/amd64",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "65534:65534",
        "--pids-limit",
        "16",
        "--cpus",
        "1",
        "--memory",
        str(_MEMORY),
        "--log-driver",
        "none",
        "--entrypoint",
        "/doppio",
        "-v",
        f"{binary}:/doppio:ro",
        "-v",
        f"{export}:/input.ndjson:ro",
        image,
        "/input.ndjson",
    ]
    with subprocess.Popen(
        command,
        cwd=export.parent,
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    ) as process:
        try:
            return _collect(process, seconds)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=LIMITS.notebook_child_stop_seconds)
                subprocess.run(
                    [docker, "rm", "--force", name],
                    env={},
                    cwd=export.parent,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=LIMITS.notebook_child_stop_seconds,
                    check=True,
                )
