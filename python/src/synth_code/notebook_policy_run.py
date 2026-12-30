"""Owner-side notebook dispatch journal and confined Python worker (SUB-866).

The caller is the local approval authority. The journal is private local state
outside the project and is never transported with project content.
"""

from __future__ import annotations

import os
import selectors
import signal
import sqlite3
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from synth_code import notebook_cell_failure as failure
from synth_code import notebook_cell_sandbox as sandbox
from synth_code.notebook_cell_failure import CellFailure, FailureCode
from synth_code.notebook_cell_outputs import (
    NO_OUTPUTS,
    OUTPUT_BOUNDS,
    CollectedOutputs,
    OutputError,
    OutputFile,
    OutputRefusal,
    RefusedOutput,
    check_usage,
    collect_outputs,
)
from synth_code.notebook_policy import (
    ExecutionRequest,
    OwnerGrant,
    PolicyError,
    Refusal,
    ReviewedInputs,
    Tool,
    authorize_dispatch,
)
from synth_code.notebook_python_env import (
    PythonEnvironment,
    resolve_python_env,
    selected_python_env,
)
from synth_code.notebook_python_prepare import PreparedEnvironment, prepared_environment
from synth_code.notebook_runtime import RuntimeConfigError

from .limits import LIMITS
from .process_group import signal_group

__all__ = ("DispatchJournal", "RunOutcome", "RunState")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch (
    project_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    return_code INTEGER,
    output BLOB NOT NULL DEFAULT X'',
    detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project_id, action_id)
)
"""
# One row per entry of a succeeded cell's output directory: kept bytes or a refusal.
_OUTPUT_SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_output (
    project_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    size INTEGER,
    sha256 TEXT,
    refusal TEXT,
    PRIMARY KEY (project_id, action_id, position),
    CHECK ((refusal IS NULL) = (sha256 IS NOT NULL AND size IS NOT NULL))
)
"""
_FAILURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_failure (
    project_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    code TEXT NOT NULL,
    package TEXT,
    PRIMARY KEY (project_id, action_id)
)
"""
_POLL_SECONDS = LIMITS.notebook_policy_run_poll_seconds
_USAGE_SECONDS = LIMITS.notebook_policy_run_usage_seconds
_STACK_MARGIN_SECONDS = LIMITS.notebook_policy_run_stack_margin_seconds
_DATABASE_TIMEOUT_SECONDS = LIMITS.notebook_policy_run_database_timeout_seconds
_READ_BYTES_MAX = 65536

# Live output never becomes an accepted result. The finished receipt replaces
# the tail atomically and only a successful run can feed a plot or comparison.
_TAIL_BYTES = LIMITS.notebook_policy_run_tail_bytes_max
_HEARTBEAT_SECONDS = LIMITS.notebook_policy_run_heartbeat_seconds
_PROGRESS_SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_progress (
    project_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    observed REAL NOT NULL,
    elapsed REAL NOT NULL,
    bytes_seen INTEGER NOT NULL,
    tail BLOB NOT NULL,
    PRIMARY KEY (project_id, action_id)
)
"""


class RunState(StrEnum):
    IN_DOUBT = "in_doubt"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    OUTPUT_LIMIT = "output_limit"
    OUTPUT_FILES_LIMIT = "output_files_limit"
    OUTPUT_FILES_FAILED = "output_files_failed"
    ENVIRONMENT_CHANGED = "environment_changed"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class RunOutcome:
    project_id: str
    action_id: str
    digest: str
    state: RunState
    cancel_requested: bool
    return_code: int | None
    output: bytes
    detail: str
    outputs: CollectedOutputs = NO_OUTPUTS
    failure: CellFailure | None = None


@dataclass(frozen=True, slots=True)
class _WorkerOutcome:
    state: RunState
    return_code: int | None
    output: bytes
    detail: str = ""
    outputs: CollectedOutputs = NO_OUTPUTS
    failure: CellFailure | None = None


class DispatchJournal:
    """Reserve once, retain exact output, and never repeat interrupted work."""

    def __init__(self, owner_directory: Path, *, project_root: Path):
        expected = owner_directory.absolute()
        root = project_root.resolve(strict=True)
        if expected.resolve(strict=True) != expected:
            raise PolicyError(Refusal.UNAPPROVED, "owner journal directory cannot be a symlink")
        if expected.is_relative_to(root) or root.is_relative_to(expected):
            raise PolicyError(Refusal.UNAPPROVED, "owner journal must be separate from project")
        metadata = expected.stat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
        ):
            raise PolicyError(Refusal.UNAPPROVED, "owner journal requires private directory")
        self._directory = expected
        self._project_root = root
        self._database = expected / "dispatch.sqlite"
        if self._database.exists() or self._database.is_symlink():
            database_metadata = self._database.lstat()
            if (
                not stat.S_ISREG(database_metadata.st_mode)
                or database_metadata.st_nlink != 1
                or database_metadata.st_uid != os.getuid()
            ):
                raise PolicyError(Refusal.UNAPPROVED, "invalid owner journal file")
        with closing(self._connect()) as connection, connection:
            connection.execute(_SCHEMA)
            connection.execute(_OUTPUT_SCHEMA)
            connection.execute(_FAILURE_SCHEMA)
            connection.execute(_PROGRESS_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database, timeout=_DATABASE_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        return connection

    def inspect(self, project_id: str, action_id: str) -> RunOutcome | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM dispatch WHERE project_id = ? AND action_id = ?",
                (project_id, action_id),
            ).fetchone()
            entries = connection.execute(
                """SELECT name, size, sha256, refusal FROM dispatch_output
                   WHERE project_id = ? AND action_id = ? ORDER BY position""",
                (project_id, action_id),
            ).fetchall()
            cause = connection.execute(
                "SELECT code, package FROM dispatch_failure WHERE project_id = ? AND action_id = ?",
                (project_id, action_id),
            ).fetchone()
        return None if row is None else _outcome(row, _outputs(entries), cause)

    def progress(self, project_id: str, action_id: str) -> dict | None:
        """A single observation scoped to the same reservation as the eventual receipt."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT state, digest, cancel_requested, observed, elapsed, bytes_seen, tail
                   FROM dispatch LEFT JOIN dispatch_progress USING (project_id, action_id)
                   WHERE project_id = ? AND action_id = ?""", (project_id, action_id),
            ).fetchone()
        if row is None:
            return None
        observed = row["observed"]
        age = None if observed is None else time.time() - observed
        recent = age is not None and 0 <= age <= 3 * _HEARTBEAT_SECONDS
        tail = (row["tail"] or b"").decode("utf-8", errors="replace")
        return {
            "execution_digest": row["digest"], "status": row["state"],
            "cancel_requested": bool(row["cancel_requested"]), "recent": recent,
            "observed": observed, "elapsed_seconds": row["elapsed"], "bytes_seen": row["bytes_seen"],
            "tail": "".join(c if c.isprintable() or c in "\n\t" else "\ufffd" for c in tail),
        }

    def _publish(self, request: ExecutionRequest, elapsed: float, output: bytearray) -> None:
        """A contended diagnostic write must not delay cancellation or fail the worker."""
        try:
            with closing(sqlite3.connect(self._database, timeout=0)) as connection, connection:
                connection.execute(
                    """INSERT OR REPLACE INTO dispatch_progress
                       SELECT project_id, action_id, ?, ?, ?, ? FROM dispatch
                       WHERE project_id = ? AND action_id = ? AND digest = ? AND state = ?""",
                    (time.time(), elapsed, len(output), bytes(output[-_TAIL_BYTES:]),
                     request.project_id, request.action_id, request.digest, RunState.IN_DOUBT),
                )
        except sqlite3.OperationalError:
            # Until the next successful heartbeat the reader shows the last observation as stale.
            return

    def cancel(self, project_id: str, action_id: str) -> RunOutcome | None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """UPDATE dispatch SET cancel_requested = 1
                   WHERE project_id = ? AND action_id = ? AND state = ?""",
                (project_id, action_id, RunState.IN_DOUBT),
            )
        return self.inspect(project_id, action_id)

    def dispatch(
        self,
        request: ExecutionRequest,
        grant: OwnerGrant | None,
        *,
        current_project_id: str,
        current_revision: str,
    ) -> RunOutcome:
        snapshot = authorize_dispatch(
            request,
            grant,
            current_project_id=current_project_id,
            current_revision=current_revision,
            root=self._project_root,
        )
        environment = self._reviewed_environment(request)
        prepared = None if environment is None else prepared_environment(self._directory, environment)
        with closing(self._connect()) as connection, connection:
            reserved = (
                connection.execute(
                    """INSERT INTO dispatch (project_id, action_id, digest, state)
                   VALUES (?, ?, ?, ?) ON CONFLICT(project_id, action_id) DO NOTHING""",
                    (request.project_id, request.action_id, request.digest, RunState.IN_DOUBT),
                ).rowcount
                == 1
            )

        if not reserved:
            existing = self._require_outcome(request)
            if existing.digest != request.digest:
                raise PolicyError(Refusal.STALE, "action already reserved with different request")
            return existing

        # A committed reservation precedes all effects. On an interrupted worker
        # or write, the unresolved row remains in doubt and is never rerun.
        result = _run_python(
            snapshot,
            self._directory,
            self._project_root,
            lambda: self._require_outcome(request).cancel_requested,
            environment,
            prepared,
            lambda elapsed, output: self._publish(request, elapsed, output),
        )
        if result.state == RunState.SUCCEEDED and environment is not None:
            result = self._confirm_environment(result, environment)
        with closing(self._connect()) as connection, connection:
            changed = connection.execute(
                """UPDATE dispatch SET state = ?, return_code = ?, output = ?, detail = ?
                   WHERE project_id = ? AND action_id = ? AND state = ?""",
                (
                    result.state,
                    result.return_code,
                    result.output,
                    result.detail,
                    request.project_id,
                    request.action_id,
                    RunState.IN_DOUBT,
                ),
            ).rowcount
            assert changed == 1
            connection.execute("DELETE FROM dispatch_progress WHERE project_id = ? AND action_id = ?",
                               (request.project_id, request.action_id))
            connection.executemany(
                "INSERT INTO dispatch_output VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (request.project_id, request.action_id, position, *row)
                    for position, row in enumerate(_output_rows(result.outputs))
                ],
            )
            if result.failure is not None:
                connection.execute(
                    "INSERT INTO dispatch_failure VALUES (?, ?, ?, ?)",
                    (request.project_id, request.action_id, result.failure.code, result.failure.package),
                )
        return self._require_outcome(request)

    def _reviewed_environment(self, request: ExecutionRequest) -> PythonEnvironment | None:
        """Take the interpreter from the owner's settings, never from the request."""
        if request.tool != Tool.PYTHON:
            return None
        environment = selected_python_env(self._directory, forbidden_roots=(self._project_root,))
        if request.environment_digest != (None if environment is None else environment.digest):
            raise PolicyError(Refusal.STALE, "Python environment changed since approval")
        return environment

    def _confirm_environment(self, result: _WorkerOutcome, used: PythonEnvironment) -> _WorkerOutcome:
        """A long cell imports lazily, so its packages must still match when it ends."""
        try:
            current = resolve_python_env(
                used.root, forbidden_roots=(self._directory, self._project_root)
            )
        except RuntimeConfigError as exc:
            detail = f"Python environment unavailable after the run: {exc}"
        else:
            if current.digest == used.digest:
                return result
            detail = "Python environment changed during the run"
        return replace(
            result, state=RunState.ENVIRONMENT_CHANGED, detail=detail, outputs=NO_OUTPUTS
        )

    def _require_outcome(self, request: ExecutionRequest) -> RunOutcome:
        outcome = self.inspect(request.project_id, request.action_id)
        assert outcome is not None
        return outcome


def _output_rows(
    outputs: CollectedOutputs,
) -> list[tuple[str, int | None, str | None, OutputRefusal | None]]:
    return [
        *((file.name, file.size, file.sha256, None) for file in outputs.files),
        *((entry.name, None, None, entry.reason) for entry in outputs.refused),
    ]


def _outputs(rows: list[sqlite3.Row]) -> CollectedOutputs:
    return CollectedOutputs(
        tuple(OutputFile(r["name"], r["size"], r["sha256"]) for r in rows if r["refusal"] is None),
        tuple(
            RefusedOutput(r["name"], OutputRefusal(r["refusal"])) for r in rows if r["refusal"] is not None
        ),
    )


def _outcome(
    row: sqlite3.Row, outputs: CollectedOutputs, cause: sqlite3.Row | None
) -> RunOutcome:
    return RunOutcome(
        row["project_id"],
        row["action_id"],
        row["digest"],
        RunState(row["state"]),
        bool(row["cancel_requested"]),
        row["return_code"],
        row["output"],
        row["detail"],
        outputs,
        None if cause is None else CellFailure(FailureCode(cause["code"]), cause["package"]),
    )


def _run_python(
    snapshot: ReviewedInputs,
    owner_directory: Path,
    project_root: Path,
    cancelled: Callable[[], bool],
    environment: PythonEnvironment | None,
    prepared: PreparedEnvironment | None,
    progress: Callable[[float, bytearray], None] | None = None,
) -> _WorkerOutcome:
    request = snapshot.request
    if request.tool != Tool.PYTHON or not sandbox.available():
        return _WorkerOutcome(RunState.REFUSED, None, b"", str(Refusal.ISOLATION_UNAVAILABLE))
    interpreter = sandbox.CellInterpreter.select(environment)
    if sandbox.overlaps(interpreter, project_root=project_root, owner=owner_directory):
        return _WorkerOutcome(RunState.REFUSED, None, b"", "trusted runtime overlaps private state")
    if cancelled():
        return _WorkerOutcome(RunState.CANCELLED, None, b"")
    cores = os.cpu_count()
    assert cores is not None

    with tempfile.TemporaryDirectory(prefix="notebook-run-", dir=owner_directory) as temporary:
        folder = sandbox.RunFolder.create(Path(temporary))
        for pin, data in snapshot.contents:
            path = folder.inputs / pin.relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        working_directory = folder.inputs / request.working_directory
        working_directory.mkdir(parents=True, exist_ok=True)
        if prepared is not None:
            prepared.install_fonts(folder.matplotlib)
        # Both processes read this clock, which every macOS interpreter shares.
        stop_at = time.clock_gettime(time.CLOCK_UPTIME_RAW) + request.timeout_seconds
        program = sandbox.ConfinedProgram(
            failure.BOOTSTRAP,
            (
                # Numeric libraries use every core, so the CPU limit covers all of them.
                str(request.timeout_seconds * cores),
                # One byte over the bound lets collection report the limit.
                str(OUTPUT_BOUNDS.scratch_bytes_max + 1),
                str(stop_at - _STACK_MARGIN_SECONDS),
                str(folder.notes),
                str(folder.inputs / request.target),
                *(() if interpreter.packages is None else (str(interpreter.packages),)),
            ),
            working_directory,
            request.timeout_seconds,
            bytecode=None if prepared is None else prepared.bytecode,
        )
        try:
            process = sandbox.start(interpreter, folder, program)
        except OSError as exc:
            return _WorkerOutcome(RunState.REFUSED, None, b"", f"sandbox start failed: {exc.errno}")
        result = _collect(process, request, cancelled, folder, progress)
        return _explain(_keep_outputs(result, folder, owner_directory), folder, interpreter.packages)


def _explain(result: _WorkerOutcome, folder: sandbox.RunFolder, packages: Path | None) -> _WorkerOutcome:
    """Name a cause that lies in the environment, before the run's notes disappear."""
    match result.state:
        case RunState.FAILED:
            return replace(result, failure=failure.missing_package(folder.notes))
        case RunState.TIMED_OUT:
            return replace(result, failure=failure.stopped_while_importing(folder.notes, packages))
        case _:
            return result


def _keep_outputs(result: _WorkerOutcome, folder: sandbox.RunFolder, owner_directory: Path) -> _WorkerOutcome:
    """Only a finished cell has results. Everything else leaves its files behind."""
    if result.state not in (RunState.SUCCEEDED, RunState.FAILED):
        return result
    try:
        if result.state == RunState.FAILED:
            # A write refused at the file size limit fails the cell; name the real cause.
            check_usage(folder.outputs, folder.scratch)
            return result
        return replace(result, outputs=collect_outputs(folder.outputs, folder.scratch, owner_directory))
    except OutputError as exc:
        return replace(result, state=_output_state(exc), detail=str(exc))


def _output_state(error: OutputError) -> RunState:
    return RunState.OUTPUT_FILES_LIMIT if error.exceeds_bound else RunState.OUTPUT_FILES_FAILED


def _collect(
    process: subprocess.Popen[bytes],
    request: ExecutionRequest,
    cancelled: Callable[[], bool],
    folder: sandbox.RunFolder,
    progress: Callable[[float, bytearray], None] | None = None,
) -> _WorkerOutcome:
    assert process.stdout is not None
    output, detail = bytearray(), ""
    started = time.monotonic()
    next_heartbeat = started
    deadline = started + request.timeout_seconds
    next_usage = time.monotonic() + _USAGE_SECONDS
    try:
        with process.stdout, selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            output_closed = False
            while True:
                if cancelled():
                    state = RunState.CANCELLED
                    break
                now = time.monotonic()
                if progress is not None and now >= next_heartbeat:
                    progress(now - started, output)
                    next_heartbeat = now + _HEARTBEAT_SECONDS
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    state = RunState.TIMED_OUT
                    break
                if time.monotonic() >= next_usage:
                    try:
                        check_usage(folder.outputs, folder.scratch)
                    except OutputError as exc:
                        state, detail = _output_state(exc), str(exc)
                        break
                    next_usage = time.monotonic() + _USAGE_SECONDS
                if output_closed:
                    code = process.poll()
                    if code is not None:
                        state = RunState.SUCCEEDED if code == 0 else RunState.FAILED
                        break
                    time.sleep(min(_POLL_SECONDS, remaining))
                    continue
                if not selector.select(min(_POLL_SECONDS, remaining)):
                    continue
                allowed = request.output_bytes_max - len(output)
                chunk = os.read(process.stdout.fileno(), min(_READ_BYTES_MAX, allowed + 1))
                if not chunk:
                    # A process can close stdout and keep running. Keep polling
                    # cancellation and the deadline until its supervisor exits.
                    selector.unregister(process.stdout)
                    output_closed = True
                    continue
                output.extend(chunk[:allowed])
                if len(chunk) > allowed:
                    state = RunState.OUTPUT_LIMIT
                    break
    finally:
        if process.poll() is None:
            signal_group(process.pid, signal.SIGKILL)
            process.wait(timeout=LIMITS.notebook_run_stop_seconds)
    return _WorkerOutcome(state, process.returncode, bytes(output), detail)
