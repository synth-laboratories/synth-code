"""Host-local research job custody and replay (SYN-6271)."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS

__all__ = ["Job", "Runner", "WorkflowNode"]


def let_go(descriptor: int) -> None:
    """Release an flock on ``descriptor`` and close it (kept local for pre-notebook scopes)."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)

SCHEMA = "synth-code.research-job.v1"
OUTPUT_BYTES_MAX = LIMITS.research_job_output_bytes_max
PAGE_BYTES_MAX = LIMITS.research_job_page_bytes_max
REQUEST_BYTES_MAX = LIMITS.research_job_request_bytes_max
POLL_SECONDS = LIMITS.research_job_poll_seconds
TIMEOUT_SECONDS_MAX = LIMITS.research_job_timeout_seconds_max
STOP_ALREADY_FINISHED = "The selected job has already finished"
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")


@dataclass(frozen=True, slots=True)
class WorkflowNode:
    """The DAG node and attempt a workflow job runs; plain jobs have none."""

    node_id: str
    attempt: int

    def __post_init__(self):
        if not IDENTIFIER.fullmatch(self.node_id):
            raise ValueError("Invalid workflow node id")
        if type(self.attempt) is not int or not 1 <= self.attempt <= 1024:
            raise ValueError("Workflow node attempt must be between 1 and 1024")


class Runner(StrEnum):
    LOCAL = "local"
    HARBOR = "harbor"
    MODAL_LOGS = "modal_logs"


@dataclass(frozen=True, slots=True)
class Request:
    schema: str
    operation: str
    run: str
    workspace: str
    runner: Runner
    arguments: tuple[str, ...]
    timeout_seconds: int

    def __post_init__(self):
        if self.schema != SCHEMA:
            raise ValueError("Unsupported research job schema")
        if not IDENTIFIER.fullmatch(self.operation) or not self.run:
            raise ValueError("Invalid research job operation or run")
        if not Path(self.workspace).is_absolute():
            raise ValueError("Research job workspace must be absolute")
        if not self.arguments or any(
            not isinstance(arg, str) or "\0" in arg for arg in self.arguments
        ):
            raise ValueError("Invalid research job arguments")
        if (
            type(self.timeout_seconds) is not int
            or not 1 <= self.timeout_seconds <= TIMEOUT_SECONDS_MAX
        ):
            raise ValueError(
                f"Job timeout must be between 1 and {TIMEOUT_SECONDS_MAX} seconds"
            )
        if len(encode(asdict(self))) > REQUEST_BYTES_MAX:
            raise ValueError("Research job request too large")


class ResearchJobUnknown(ValueError):
    """No job has the name that was asked for."""


class Job:
    def __init__(self, state: Path, run: str, workspace: Path, operation: str):
        # Detached Rex jobs (SYN-6289) are a public v0.0.2 surface; only the research
        # `job record` and `job snapshot` actions are gated (edition.FEATURE_JOB_ACTIONS).
        if not IDENTIFIER.fullmatch(operation):
            raise ValueError("Invalid research job operation")
        self.scope = (run, str(workspace.resolve()), operation)
        self.identity = hashlib.sha256(encode(self.scope)).hexdigest()
        self.directory = state.resolve() / "research-jobs" / self.identity
        self._harbor_measurement = None

    def launch(
        self,
        runner: Runner,
        arguments: tuple[str, ...],
        *,
        timeout_seconds: int,
        rex_dispatch: Callable[[Job], None] | None = None,
        owner_client=None,
        node: WorkflowNode | None = None,
    ) -> dict:
        run, workspace, operation = self.scope
        if owner_client is not None and (
            runner != Runner.LOCAL or rex_dispatch is not None
            or owner_client.viewer is not None or owner_client.run != run
            or owner_client.state.resolve() != self.directory.parent.parent
        ):
            raise ValueError("Job launch custody requires the bound local owner")
        request = Request(
            SCHEMA, operation, run, workspace, runner, arguments, timeout_seconds
        )
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lock(self.directory / "request.lock"):
            modal = self.read("modal")
            if runner == Runner.MODAL_LOGS:
                if modal is None or rex_dispatch is None:
                    raise ValueError(
                        "Detached Modal logs require an existing attachment"
                    )
            elif modal is not None:
                raise ValueError(
                    "Research job operation already belongs to a Modal app"
                )
            previous = self.read_request(required=False)
            if previous is not None and previous != request:
                raise ValueError(
                    f"Research job operation conflicts with retained request: {operation}"
                )
            launcher = "headless" if rex_dispatch is None else "rex"
            if previous is None:
                # Resolve the executable and local paths before accepting launch intent.
                argv, backend = self._prepare(request)
                request_digest = hashlib.sha256(encode(asdict(request))).hexdigest()
                self.write(
                    "dispatch",
                    {
                        "argv": argv,
                        "backend": backend,
                        "launcher": launcher,
                        "request_sha256": request_digest,
                        **({"launch_custody": True} if owner_client is not None else {}),
                        **({"node": asdict(node)} if node is not None else {}),
                    },
                )
                self.write("request", asdict(request))
            dispatch = self.read("dispatch")
            if dispatch is None or dispatch.get("launcher", "headless") != launcher:
                raise ValueError(
                    "Research job operation belongs to a different launcher"
                )
            if rex_dispatch is not None:
                rex_dispatch(self)
            elif self.read("claim") is None and self.read("result") is None:
                if dispatch.get("launch_custody") is True:
                    if previous is None:
                        from .research_job_launch_custody import launch_worker

                        worker = launch_worker(
                            owner_client, self, dispatch["request_sha256"], node=node,
                        )
                    else:
                        # The existing supervisor may still be waiting to claim the job.
                        # Its one-use witness cannot be recovered from the journal.
                        worker = None
                else:
                    command = [
                        sys.executable, "-P", "-m", "synth_code.research_job_worker", str(self.directory),
                    ]
                    with (self.directory / "worker.log").open("ab") as log:
                        worker = subprocess.Popen(
                            command,
                            stdin=subprocess.DEVNULL,
                            stdout=log,
                            stderr=log,
                            start_new_session=True,
                        )
                if worker is not None:
                    threading.Thread(target=worker.wait, daemon=True).start()
        return self.status()

    def status(self) -> dict:
        request = self.read_request()
        result = self.read("result")
        started = self.read("started")
        stop = self.read("stop")
        # The worker holds custody across claim, process creation, and result publication.
        with lock(
            self.directory / "worker.lock", wait=False, exclusive=False
        ) as acquired:
            if acquired:
                result = self.read("result")
                started = self.read("started")
            claim = self.read("claim")
        if result is not None:
            state = result["state"]
        elif acquired and claim is not None:
            state = "in_doubt"
        elif started is not None:
            state = "stop_requested" if stop is not None else "running"
        else:
            state = "dispatch_pending"
        dispatch = self.read("dispatch")
        if dispatch is None:
            raise ValueError("Research job dispatch record is missing")
        status = {
            "job": self.identity,
            "operation": request.operation,
            "run": request.run,
            "runner": request.runner,
            "glyph_directory": str(self.directory / "glyph"),
            "backend": dispatch["backend"],
            "request_sha256": dispatch["request_sha256"],
            "state": state,
            "started": started,
            "stop": stop,
            "result": result,
        }
        if (node := dispatch.get("node")) is not None:
            status["node"] = node
        if (rex := self.read("rex-block")) is not None:
            status["rex"] = rex
        if request.runner == Runner.HARBOR:
            status["progress"] = self._progress(dispatch, result)
        elif (measured := self.read("glyph-progress")) is not None:
            status["progress"] = {"state": "output_progress", **measured}
        return status

    def _progress(self, dispatch: dict, result: dict | None) -> dict:
        from .research_job_harbor import progress

        path = Path(dispatch["backend"]["results_directory"]) / "result.json"
        try:
            info = path.stat()
        except FileNotFoundError:
            return {"state": "awaiting_harbor_result"}
        fingerprint = (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        if (
            self._harbor_measurement is None
            or self._harbor_measurement[0] != fingerprint
        ):
            self._harbor_measurement = fingerprint, progress(path)
        measured = self._harbor_measurement[1]
        if (
            result is not None
            and (receipt := result.get("harbor_result")) is not None
            and measured.get("sha256") is not None
            and measured["sha256"] != receipt["sha256"]
        ):
            return {"state": "harbor_result_changed_after_settlement"}
        return measured

    def observe(self, *, after: int) -> dict:
        state = self.status()
        if type(after) is not int or not 0 <= after <= OUTPUT_BYTES_MAX:
            raise ValueError("Invalid research job output cursor")
        try:
            with (self.directory / "output").open("rb") as output:
                end = os.fstat(output.fileno()).st_size
                if after > end:
                    raise ValueError(
                        f"Output cursor {after} exceeds retained extent {end}"
                    )
                output.seek(after)
                data = output.read(PAGE_BYTES_MAX)
        except FileNotFoundError:
            if after:
                raise ValueError("Research job has no retained output") from None
            end, data = 0, b""
        return {
            **state,
            "after": after,
            "cursor": after + len(data),
            "output_bytes": end,
            "output_base64": base64.b64encode(data).decode("ascii"),
        }

    def follow(self, *, after: int, wait_seconds: int) -> Iterator[dict]:
        if type(wait_seconds) is not int or not 1 <= wait_seconds <= 3600:
            raise ValueError("Job follow wait must be between 1 and 3600 seconds")
        deadline = time.monotonic() + wait_seconds
        previous = None
        while time.monotonic() < deadline:
            page = self.observe(after=after)
            progress = page.get("progress", {})
            transition = (
                page["state"],
                page["started"],
                page["stop"],
                page["result"],
                progress.get("state"),
                progress.get("completed"),
                progress.get("total"),
                progress.get("completed_trials"),
                progress.get("errored_trials"),
            )
            if previous != transition or page["cursor"] != after:
                yield page
                previous = transition
            after = page["cursor"]
            if after < page["output_bytes"]:
                continue
            if page["state"] in {
                "in_doubt",
                "succeeded",
                "failed",
                "stopped",
                "timed_out",
                "launch_failed",
            }:
                return
            time.sleep(POLL_SECONDS)

    def stop(self, *, require_active: bool = False) -> dict:
        request = self.read_request()
        if request.runner != Runner.LOCAL:
            raise ValueError("Stop is available for owned local jobs only")
        with lock(self.directory / "request.lock"):
            status = self.status()
            if status["state"] == "in_doubt":
                raise ValueError("Research job worker custody is in doubt")
            if require_active and status["result"] is not None:
                raise ValueError(STOP_ALREADY_FINISHED)
            if status["result"] is None and status["stop"] is None:
                self.write(
                    "stop", {"job": self.identity, "requested_at_ns": time.time_ns()}
                )
            if status["result"] is None and self.read("claim") is None:
                self.write(
                    "result",
                    {
                        "job": self.identity,
                        "backend": status["backend"],
                        "state": "stopped",
                        "settled_at_ns": time.time_ns(),
                        "cleanup": "never_started",
                        "exit_code": None,
                    },
                )
        return self.status()

    def read_request(self, *, required: bool = True) -> Request | None:
        value = self.read("request")
        if value is None:
            if required:
                raise ResearchJobUnknown(f"No research job is named {self.scope[2]}")
            return None
        value["runner"] = Runner(value["runner"])
        value["arguments"] = tuple(value["arguments"])
        request = Request(**value)
        if (request.run, request.workspace, request.operation) != self.scope:
            raise ValueError("Research job request has the wrong scope")
        return request

    def read(self, name: str) -> dict | None:
        try:
            return json.loads((self.directory / f"{name}.json").read_bytes())
        except FileNotFoundError:
            return None

    def write(self, name: str, value: dict):
        target = self.directory / f"{name}.json"
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as temporary:
            path = Path(temporary.name)
            try:
                temporary.write(encode(value) + b"\n")
                temporary.flush()
                os.fsync(temporary.fileno())
                os.replace(path, target)
                with directory_descriptor(self.directory) as descriptor:
                    os.fsync(descriptor)
            finally:
                path.unlink(missing_ok=True)

    def _prepare(self, request: Request) -> tuple[list[str], dict]:
        workspace = Path(request.workspace)
        backend = {"job_id": self.identity, "host": os.uname().nodename}
        if request.runner == Runner.LOCAL:
            command, *args = request.arguments
            executable = resolve_executable(command, workspace)
            return [executable, *args], backend
        if request.runner == Runner.MODAL_LOGS:
            from .research_job_modal import attached_binding

            (tail,) = request.arguments
            binding = attached_binding(self)
            executable = resolve_executable("modal", workspace)
            return [
                executable,
                "app",
                *binding.log_args(None if tail == "follow" else int(tail)),
                "--env",
                binding.environment,
            ], backend | {"app_id": binding.app_id}
        task, agent = request.arguments
        task = (workspace / task).resolve(strict=True)
        manifest = task / "task.toml"
        if (
            not task.is_relative_to(workspace.resolve(strict=True))
            or not task.is_dir() or manifest.is_symlink() or not manifest.is_file()
        ):
            raise ValueError(
                "Harbor requires a local task directory containing task.toml"
            )
        if not IDENTIFIER.fullmatch(agent):
            raise ValueError("Harbor requires a named installed agent")
        name = f"synth-code-{self.identity[:32]}"
        jobs = self.directory / "harbor"
        executable = resolve_executable("harbor", workspace)
        return [
            executable,
            "run",
            "--env",
            "docker",
            "--path",
            str(task),
            "--agent",
            agent,
            "--n-concurrent",
            "1",
            "--job-name",
            name,
            "--jobs-dir",
            str(jobs),
            "--quiet",
        ], backend | {"job_id": name, "results_directory": str(jobs / name)}


def resolve_executable(command: str, workspace: Path) -> str:
    if "/" in command:
        command = str(workspace / command)
    executable = shutil.which(command)
    if executable is None:
        raise ValueError(f"Research job executable is unavailable: {command}")
    return str(Path(executable).absolute())


def encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@contextlib.contextmanager
def directory_descriptor(path: Path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def lock(path: Path, *, wait: bool = True, exclusive: bool = True):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("unsafe research job lock")
        try:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(descriptor, mode | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        let_go(descriptor)
