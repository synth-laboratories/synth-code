"""Detached worker for host-local research jobs (SYN-6271)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .job_glyph import JobGlyph
from .limits import LIMITS
from .research_job_harbor import RESULT_BYTES_MAX
from .research_jobs import OUTPUT_BYTES_MAX, POLL_SECONDS, Job, Runner, encode, lock
from .rex_linux_ports import ListenerReceipt

__all__ = []

STOP_GRACE_SECONDS = LIMITS.research_job_stop_grace_seconds
READ_BYTES = LIMITS.research_job_read_chunk_bytes
_rex_stop_requested = False


def _request_rex_stop(_signum, _frame):
    global _rex_stop_requested
    _rex_stop_requested = True


def _run(
    job: Job, *, mirror: bool = False, request_digest: str | None = None
) -> dict | None:
    with lock(job.directory / "worker.lock"):
        with lock(job.directory / "request.lock"):
            if job.read("claim") is not None or job.read("result") is not None:
                return
            request = job.read_request()
            dispatch = job.read("dispatch")
            if dispatch is None:
                raise ValueError("Research job dispatch record is missing")
            if dispatch.get("launch_custody") is True or request_digest is not None:
                if (
                    request_digest is None
                    or request.runner != Runner.LOCAL
                    or dispatch.get("launcher") != "headless"
                    or dispatch.get("launch_custody") is not True
                    or dispatch.get("request_sha256") != request_digest
                    or hashlib.sha256(encode(asdict(request))).hexdigest() != request_digest
                ):
                    raise ValueError("Local job launch witness does not match retained dispatch")
            job.write("claim", {"job": job.identity, "claimed_at_ns": time.time_ns()})
            if job.read("stop") is not None:
                return _settle(
                    job, dispatch, "stopped", exit_code=None, cleanup="never_started"
                )
            glyph = JobGlyph(job)
            glyph.started(request.operation)
            environment = glyph.environment()
            if request.runner == Runner.MODAL_LOGS:
                from .research_job_modal import attached_binding

                environment = attached_binding(job).scoped_environment(environment)
            try:
                child = subprocess.Popen(
                    dispatch["argv"],
                    cwd=request.workspace,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as error:
                glyph.finished("launch_failed", None)
                glyph.stream.close()
                return _settle(
                    job,
                    dispatch,
                    "launch_failed",
                    exit_code=None,
                    cleanup="never_started",
                    error=str(error),
                )
        with child:
            try:
                job.write(
                    "started",
                    {
                        "job": job.identity,
                        "pid": child.pid,
                        "started_at_ns": time.time_ns(),
                    },
                )
                result = _collect(
                    job,
                    child,
                    timeout_seconds=request.timeout_seconds,
                    mirror=mirror,
                    glyph=glyph,
                )
            except (OSError, ValueError):
                _signal(child, signal.SIGKILL)
                raise
        state, exit_code, digest, count, truncated, mirror_disconnect = result
        glyph.finished(state, exit_code)
        glyph.stream.close()
        cleanup = "child_reaped"
        if request.runner == Runner.HARBOR:
            cleanup = "harbor_resources_unverified"
        result_ref = None
        if request.runner == Runner.HARBOR:
            harbor_result = (
                Path(dispatch["backend"]["results_directory"]) / "result.json"
            )
            try:
                with harbor_result.open("rb") as source:
                    content = source.read(RESULT_BYTES_MAX + 1)
            except FileNotFoundError:
                result_ref = None
            else:
                result_ref = {
                    "path": str(harbor_result),
                    "sha256": hashlib.sha256(content).hexdigest()
                    if len(content) <= RESULT_BYTES_MAX
                    else None,
                }
        with lock(job.directory / "request.lock"):
            return _settle(
                job,
                dispatch,
                state,
                exit_code=exit_code,
                cleanup=cleanup,
                harbor_result=result_ref,
                output={"bytes": count, "sha256": digest, "truncated": truncated},
                **(
                    {
                        "rex_mirror": {
                            "state": "disconnected",
                            "errno": mirror_disconnect,
                        }
                    }
                    if mirror_disconnect is not None
                    else {}
                ),
            )


def _collect(
    job: Job,
    child: subprocess.Popen,
    *,
    timeout_seconds: int,
    mirror: bool,
    glyph: JobGlyph,
):
    deadline = time.monotonic() + timeout_seconds
    termination = None
    kill_at = None
    digest = hashlib.sha256()
    count = 0
    truncated = False
    mirror_disconnect = None
    listener = ListenerReceipt(job, child, rex=mirror)
    if child.stdout is None:
        raise ValueError("Research job output pipe is missing")
    with (
        selectors.DefaultSelector() as poller,
        (job.directory / "output").open("xb", buffering=0) as output,
    ):
        os.set_blocking(child.stdout.fileno(), False)
        poller.register(child.stdout, selectors.EVENT_READ)

        def retain(data: bytes):
            nonlocal count, truncated, mirror_disconnect
            glyph.output(data)
            retained = data[: OUTPUT_BYTES_MAX - count]
            truncated |= len(retained) < len(data)
            written = output.write(retained)
            if written != len(retained):
                raise OSError("Incomplete research job output write")
            digest.update(retained)
            count += written
            if mirror and retained and mirror_disconnect is None:
                try:
                    _mirror(retained)
                except OSError as error:
                    if error.errno not in {errno.EIO, errno.EPIPE}:
                        raise
                    # Closing the pane can cut its output pipe before the child
                    # exits. The retained output and exit receipt still settle.
                    mirror_disconnect = error.errno

        while True:
            glyph.heartbeat()
            listener.observe()
            if poller.get_map():
                for key, _ in poller.select(POLL_SECONDS):
                    data = os.read(key.fd, READ_BYTES)
                    if data:
                        retain(data)
                    else:
                        poller.unregister(key.fileobj)
            else:
                time.sleep(POLL_SECONDS)
            exit_code = child.poll()
            if exit_code is not None:
                # Drain ready bytes without waiting on open fds inherited by descendants.
                for _ in range(128):
                    if not poller.get_map() or not poller.select(0):
                        break
                    data = os.read(child.stdout.fileno(), READ_BYTES)
                    if not data:
                        break
                    retain(data)
                else:
                    truncated = True
                break
            now = time.monotonic()
            if termination is None and (
                now >= deadline or _rex_stop_requested or job.read("stop") is not None
            ):
                termination = "timed_out" if now >= deadline else "stopped"
                _signal(child, signal.SIGTERM)
                kill_at = now + STOP_GRACE_SECONDS
            elif kill_at is not None and now >= kill_at:
                _signal(child, signal.SIGKILL)
                kill_at = None
        os.fsync(output.fileno())
    listener.close()
    state = (
        termination
        if termination is not None
        else ("succeeded" if exit_code == 0 else "failed")
    )
    return state, exit_code, digest.hexdigest(), count, truncated, mirror_disconnect


def _mirror(data: bytes):
    remaining = memoryview(data)
    while remaining:
        written = os.write(sys.stdout.fileno(), remaining)
        if written == 0:
            raise OSError(errno.EIO, "Rex output pipe closed")
        remaining = remaining[written:]


def _signal(child: subprocess.Popen, signum: int):
    if child.returncode is not None:
        return
    try:
        os.killpg(child.pid, signum)
    except ProcessLookupError:
        if child.poll() is None:
            raise


def _settle(job: Job, dispatch: dict, state: str, **receipt) -> dict:
    result = {
        "job": job.identity,
        "backend": dispatch["backend"],
        "state": state,
        "settled_at_ns": time.time_ns(),
        **receipt,
    }
    job.write("result", result)
    return result


def main():
    options = sys.argv[2:]
    witness = None
    if len(options) == 2 and options[0] == "--launch-custody-fd":
        from .research_job_launch_custody import read_witness

        witness = read_witness(int(options[1]))
    directory = Path(sys.argv[1]).resolve(strict=True)
    value = json.loads((directory / "request.json").read_bytes())
    job = Job(
        directory.parent.parent,
        value["run"],
        Path(value["workspace"]),
        value["operation"],
    )
    if directory != job.directory:
        raise ValueError(
            "Research job worker directory does not match the retained request"
        )
    mirror = options == ["--rex"]
    request_digest = None
    if witness is not None:
        request_digest = hashlib.sha256(encode(asdict(job.read_request()))).hexdigest()
    if mirror:
        for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, _request_rex_stop)
    result = _run(job, mirror=mirror, request_digest=request_digest)
    if witness is not None and request_digest is not None and result is not None:
        from .client import Client
        from .research_job_launch_custody import report_terminal

        with Client(directory.parent.parent, job.scope[0]) as client:
            report_terminal(client, job, request_digest, witness, result)
    if mirror:
        result = job.read("result")
        if result is None:
            raise ValueError("Rex job worker exited without settlement")
        code = result["exit_code"]
        raise SystemExit(
            (128 - code if code < 0 else code) if isinstance(code, int) else 1
        )


if __name__ == "__main__":
    main()
