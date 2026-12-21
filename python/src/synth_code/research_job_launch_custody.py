"""Bind a local owner launch to the supervisor that observes its terminal result."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import sys
from pathlib import Path
from secrets import token_bytes

__all__ = ["launch_worker", "read_witness", "record_stop_refused", "report_terminal"]

WITNESS_BYTES = 32


def launch_worker(client, job, request_sha256: str, *, node=None) -> subprocess.Popen:
    witness = token_bytes(WITNESS_BYTES)
    _, workspace, operation = job.scope
    # Isolated Python keeps the private descriptor away from workspace imports
    # and ambient PYTHONPATH before the supervisor closes it.
    bootstrap = (
        "import runpy, sys; "
        "sys.path.insert(0, sys.argv.pop(1)); "
        "runpy.run_module('synth_code.research_job_worker', run_name='__main__', alter_sys=True)"
    )
    read_fd, write_fd = os.pipe()
    try:
        try:
            if os.write(write_fd, witness) != len(witness):
                raise OSError("Incomplete local job launch witness")
        finally:
            os.close(write_fd)
        with (job.directory / "worker.log").open("ab") as log:
            reply = client.send(
                "job.launch.bind",
                workspace=workspace,
                operation=operation,
                job=job.identity,
                request_sha256=request_sha256,
                custody_sha256=hashlib.sha256(witness).hexdigest(),
                **({"node": {"node_id": node.node_id, "attempt": node.attempt}} if node is not None else {}),
            )
            _check_reply(reply, job.identity, "bound")
            if reply["replayed"]:
                raise ValueError("Local job launch binding was already used")
            return subprocess.Popen(
                [
                    sys.executable, "-I", "-c", bootstrap,
                    str(Path(__file__).resolve().parents[1]), str(job.directory),
                    "--launch-custody-fd", str(read_fd),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                pass_fds=(read_fd,),
            )
    finally:
        os.close(read_fd)


def read_witness(descriptor: int) -> bytes:
    if descriptor < 3:
        raise ValueError("Invalid local job launch witness descriptor")
    try:
        if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            raise ValueError("Local job launch witness requires an anonymous pipe")
        os.set_blocking(descriptor, False)
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            witness = source.read(WITNESS_BYTES + 1)
        if witness is None or len(witness) != WITNESS_BYTES:
            raise ValueError("Invalid local job launch witness")
        return witness
    finally:
        os.close(descriptor)


def report_terminal(client, job, request_sha256: str, witness: bytes, result: dict) -> None:
    terminal = {key: result[key] for key in ("state", "exit_code", "settled_at_ns")}
    if result["job"] != job.identity:
        raise ValueError("Local job terminal result belongs to a different launch")
    reply = client.send(
        "job.launch.settle",
        job=job.identity,
        request_sha256=request_sha256,
        custody=witness.hex(),
        terminal=terminal,
    )
    _check_reply(reply, job.identity, terminal["state"])


def record_stop_refused(client, job, operation: str, *, reason: str = "already_finished") -> bool:
    """Journal one `job.stop.refused` fact for a Stop the job had already outlived.

    Best effort: the owner's refusal stands whether or not the record lands, so a
    failure to record is reported as False and never raised.
    """
    try:
        reply = client.send(
            "job.stop.refused",
            job=job.identity,
            operation=operation,
            reason=reason,
            request_id=f"stop-{token_bytes(8).hex()}",
        )
    except Exception:  # noqa: BLE001 - recording must never change the Stop refusal
        return False
    return isinstance(reply, dict) and reply.get("job") == job.identity


def _check_reply(reply: object, job: str, state: str) -> None:
    if (
        not isinstance(reply, dict)
        or set(reply) != {"job", "seq", "state", "replayed"}
        or reply.get("job") != job
        or reply.get("state") != state
        or type(reply.get("seq")) is not int
        or reply["seq"] <= 0
        or type(reply.get("replayed")) is not bool
    ):
        raise ValueError("Invalid local job launch custody reply")
