"""The detached worker that owns one launched script's lifetime (SYN-6629).

``python -I -m synth_code.script_supervisor <effect root>`` first builds the launch's package
environment when it named packages (a ``running`` snapshot with ``phase: preparing_env``; the
install runs on the host, with network, whatever the script's own ``network`` flag says). It then
runs the confined command the launcher wrote to ``job.json`` with a literal environment
(``LC_ALL``, the Glyph and output directories and run id), passes on by pipe only the approved
credentials this worker received by pipe, kills its process group at the approved timeout or when the output directory
outgrows its cap, and then closes the run if the script did not:

- a run-subject ``finalize``, or a run-subject ``*:progress`` whose lifecycle is terminal, means
  the script closed its own run; the worker adds nothing (a clean exit after ``completed``
  without ``finalize`` gets the ``finalize``);
- a clean exit with no terminal lifecycle writes ``completed`` and ``finalize``;
- a nonzero exit writes ``failed`` with reason ``script_exit_<code>``;
- a timeout writes ``in_doubt`` (``script_timeout``), a signal ``in_doubt`` (``script_signal_<n>``);
- a failed environment build writes ``failed`` (``script_env_install_failed``) with the redacted
  install log tail, and the script never starts;
- an output directory over its cap writes ``failed`` (``script_output_too_large``).

The worker writes through its own Glyph producer on the launcher's run. It records the outcome in
``exit.json``. No credential value is ever written: the stderr detail is redacted first.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final
from uuid import UUID, uuid5

from synth_glyph import Writer

from . import credential_pipe
from .glyph_progress import GLYPH_DIR_ENV, OUTPUT_DIR_ENV, RUN_ENV
from .limits import LIMITS
from .process_group import signal_group
from .rex_protocol import OSC7577_TOKEN_ENV, scrub_osc7577_env
from .script_sandbox import Builder, EnvInstallFailed, PackageEnv, ensure_env

__all__ = ("Ending", "Outcome", "close_run", "main", "terminal_state")

WORKLOAD = "script"
_TERMINAL = frozenset({"completed", "failed", "in_doubt", "cancelled"})
_BWRAP_SIGNAL: Final = 128


class Ending(StrEnum):
    EXITED = "exited"
    TIMEOUT = "timeout"
    SIGNALED = "signaled"
    WORKER_STOPPED = "worker_stopped"
    ENV_INSTALL_FAILED = "env_install_failed"
    OUTPUT_TOO_LARGE = "output_too_large"


@dataclass(frozen=True, slots=True)
class Outcome:
    ending: Ending
    status: int | None
    detail: str | None


@dataclass(frozen=True, slots=True)
class TerminalState:
    lifecycle: str | None
    finalized: bool


def terminal_state(glyph: Path, run: UUID) -> TerminalState:
    """What the run's own rows say, read with the bridge's rule (run subject only)."""
    lifecycle, finalized = None, False
    subject = str(run)
    for path in sorted(glyph.glob("producers/*/*.ndjson")):
        for line in path.read_bytes().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("run_id") != subject or row.get("subject") != subject:
                continue
            kind = row.get("kind")
            if kind == "finalize":
                finalized = True
            elif isinstance(kind, str) and kind.endswith(":progress"):
                body = row.get("body")
                state = body.get("lifecycle") if isinstance(body, dict) else None
                if state in _TERMINAL:
                    lifecycle = state
    return TerminalState(lifecycle, finalized)


def _progress(writer: Writer, run: UUID, body: dict) -> None:
    writer.emit(run, f"{WORKLOAD}:progress", body)


def close_run(glyph: Path, run: UUID, outcome: Outcome) -> str | None:
    """Write the terminal rows a silent death left out; return the lifecycle written, if any."""
    state = terminal_state(glyph, run)
    if state.finalized or state.lifecycle in {"failed", "in_doubt", "cancelled"}:
        return None
    clean = outcome.ending is Ending.EXITED and outcome.status == 0
    writer = Writer(glyph, run, producer_id=uuid5(run, "script-supervisor"))
    try:
        if clean:
            written = None
            if state.lifecycle != "completed":
                _progress(writer, run, {"lifecycle": "completed", "closed_by": "worker"})
                written = "completed"
            writer.finalize(run, {"finality": "sealed"})
            return written or "finalized"
        if outcome.ending is Ending.EXITED:
            lifecycle, reason = "failed", f"script_exit_{outcome.status}"
        elif outcome.ending is Ending.TIMEOUT:
            lifecycle, reason = "in_doubt", "script_timeout"
        elif outcome.ending is Ending.SIGNALED:
            lifecycle, reason = "in_doubt", f"script_signal_{outcome.status}"
        elif outcome.ending is Ending.ENV_INSTALL_FAILED:
            lifecycle, reason = "failed", "script_env_install_failed"
        elif outcome.ending is Ending.OUTPUT_TOO_LARGE:
            lifecycle, reason = "failed", "script_output_too_large"
        else:
            lifecycle, reason = "in_doubt", "script_worker_stopped"
        body = {"lifecycle": lifecycle, "reason": reason, "closed_by": "worker"}
        try:
            _progress(writer, run, {**body, "detail": outcome.detail} if outcome.detail else body)
        except ValueError:
            # A detail the producer refuses must never cost the run its terminal row.
            _progress(writer, run, body)
        return lifecycle
    finally:
        writer.__exit__(None, None, None)


def _detail(stderr: Path, secrets: list[str]) -> str | None:
    """The last stderr line, credential values redacted, bounded."""
    try:
        with stderr.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 4096))
            lines = stream.read().decode("utf-8", "replace").strip().splitlines()
    except OSError:
        return None
    if not lines:
        return None
    line = lines[-1].strip()
    for secret in secrets:
        line = line.replace(secret, "[redacted]")
    limit = LIMITS.script_launch_reason_detail_chars
    return line if len(line) <= limit else line[: limit - 1] + "…"


class _Stopped(Exception):
    pass


def _stop(_signum, _frame):
    raise _Stopped


def _output_bytes(output: Path) -> int:
    total = 0
    for directory, _, files in os.walk(output):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                continue
    return total


def _write_json_atomic(path: Path, payload: object) -> None:
    descriptor, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def _prepare(root: Path, job: dict, glyph: Path, run: UUID, secrets: list[str]) -> Outcome | None:
    """Build the launch's package environment; the failed Outcome when the build failed."""
    spec = job["env"]
    env = PackageEnv(spec["key"], tuple(spec["requirements"]), Path(spec["root"]))
    tool = Builder(job["builder"]["kind"], Path(job["builder"]["executable"]))
    # Its own producer: the prepare phase is the worker's, never the script's.
    with Writer(glyph, run, producer_id=uuid5(run, "script-env")) as writer:
        _progress(writer, run, {"lifecycle": "running", "phase": "preparing_env",
                                "packages": list(env.requirements)})
    try:
        built = ensure_env(env, tool, root / "env-install.log", secrets=secrets)
    except EnvInstallFailed as error:
        detail = error.detail or error.cause
        return Outcome(Ending.ENV_INSTALL_FAILED, None, f"{error.cause}: {detail}" if error.detail else detail)
    _write_json_atomic(root / "env.json", {"key": env.key, "built": built})
    return None


def ended(status: int, platform: str = sys.platform) -> tuple[Ending, int]:
    """How the script's program ended. On Linux Bubblewrap waits for it and reports signal N as 128 + N."""
    if status < 0:
        return Ending.SIGNALED, -status
    if platform == "linux" and _BWRAP_SIGNAL < status < _BWRAP_SIGNAL + signal.NSIG:
        return Ending.SIGNALED, status - _BWRAP_SIGNAL
    return Ending.EXITED, status


def _run_script(root: Path, job: dict, env: dict[str, str], credentials: dict[str, str]) -> tuple[Ending, int | None]:
    output = Path(job["output"])
    poll = LIMITS.script_launch_output_poll_ms / 1000
    deadline = time.monotonic() + job["timeout_seconds"]
    with (root / "stdout.log").open("wb") as out, (root / "stderr.log").open("wb") as err:
        process = subprocess.Popen(
            job["argv"], cwd=job["snapshot"], env=scrub_osc7577_env(env), stdin=subprocess.PIPE,
            stdout=out, stderr=err, start_new_session=True,
        )
        # A script that ended before reading is reported by its own exit status below.
        with suppress(BrokenPipeError):
            credential_pipe.send(process, credentials)
        ending, status = Ending.TIMEOUT, None
        try:
            while True:
                try:
                    ending, status = ended(process.wait(timeout=max(0.0, min(poll, deadline - time.monotonic()))))
                    break
                except subprocess.TimeoutExpired:
                    if _output_bytes(output) > LIMITS.script_launch_output_dir_bytes_max:
                        ending = Ending.OUTPUT_TOO_LARGE
                        break
                    if time.monotonic() >= deadline:
                        break
        except _Stopped:
            ending, status = Ending.WORKER_STOPPED, None
        if process.poll() is None or ending is not Ending.EXITED:
            signal_group(process.pid, signal.SIGKILL)
            process.wait()
    if ending is Ending.EXITED and _output_bytes(output) > LIMITS.script_launch_output_dir_bytes_max:
        ending, status = Ending.OUTPUT_TOO_LARGE, None
    return ending, status


def supervise(root: Path, received: dict[str, str]) -> Outcome:
    job = json.loads((root / "job.json").read_bytes())
    run = UUID(job["run_id"])
    glyph = Path(job["glyph"])
    names = [credential["name"] for credential in job["credentials"]]
    credentials = {
        name: received[name]
        for name in names
        if name in received and name != OSC7577_TOKEN_ENV
    }
    secrets = [value for value in credentials.values() if value]
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)
    try:
        outcome = _prepare(root, job, glyph, run, secrets) if job["packages"] else None
    except _Stopped:
        outcome = Outcome(Ending.WORKER_STOPPED, None, "stopped while preparing the package environment")
    if outcome is None:
        env = {"LC_ALL": "C", GLYPH_DIR_ENV: str(glyph), RUN_ENV: str(run), OUTPUT_DIR_ENV: job["output"]}
        ending, status = _run_script(root, job, env, credentials)
        failed = not (ending is Ending.EXITED and status == 0)
        detail = _detail(root / "stderr.log", secrets) if failed and ending is not Ending.OUTPUT_TOO_LARGE else None
        outcome = Outcome(ending, status, detail)
    written = close_run(glyph, run, outcome)
    receipt = {"ending": outcome.ending.value, "status": outcome.status, "closed": written}
    _write_json_atomic(root / "exit.json", receipt)
    return outcome


def main() -> int:
    (root,) = sys.argv[1:]
    supervise(Path(root), credential_pipe.receive())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
