"""Explicit owner-configured local collaborators. Proposals cannot mutate a project."""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .backend.synth_econ_project import EconError, encode
from .backend.synth_econ_trace import CallStatus
from .backend.synth_econ_trace_recorder import EndedCall, RunRecorder

INPUTS = {
    "novelty": ("source", "novelty"),
    "argument": ("source", "novelty", "argument"),
    "figure": ("source", "argument", "model", "target", "manuscript"),
    "model": ("source", "argument", "model"),
    "target": ("source", "argument", "model", "target"),
    "solution": ("model", "target", "solution"),
    "explanation": ("source", "argument", "explanation", "witness"),
    "manuscript": ("source", "argument", "explanation", "manuscript", "witness"),
    "submission": ("attribution", "manuscript", "novelty"),
    "mentor": ("source", "explanation", "manuscript", "witness", "figure"),
    "grader": ("source", "argument", "explanation", "manuscript", "witness", "figure"),
}
LIMIT = 2 * 1024 * 1024


def request(project, state, task, lesson=None, question=""):
    roles = INPUTS[task]
    artifacts = {
        r: state["artifacts"][r]["sha256"] for r in roles if r in state["artifacts"]
    }
    payload = {
        "schema": "synth.econ.collaborate.v1",
        "task": task,
        "question": state["question"],
        "revision": state["revision"],
        "hashes": artifacts,
        "prompt": question,
        "inputs": {},
    }
    for role, sha in artifacts.items():
        payload["inputs"][role] = project.content(sha).decode()
    if task == "argument":
        payload["checkpoints"] = state["checkpoints"][-8:]
    if task == "mentor":
        payload["dialogue"] = lesson["turns"][-10:]
    if task == "grader":
        if not lesson["phase"].endswith(" grading"):
            raise EconError("No answer ready for grading")
        payload["assessment"] = lesson["phase"]
        payload["answer"] = lesson["turns"][-1]["body"]
        if lesson["phase"] == "counterfactual grading":
            payload["challenge"] = lesson["turns"][-2]["body"]
    if task == "figure":
        from .curves import PROMPT

        payload["prompt"] += "\n" + PROMPT
    data = encode(payload)
    if len(data) > LIMIT:
        raise EconError("Collaborator input exceeds 2 MiB")
    return data


def run_local(executable: Path, data: bytes, root: Path):
    if not executable.is_absolute() or not executable.is_file():
        raise EconError("An absolute local collaborator executable is required")
    with tempfile.TemporaryDirectory(dir=root, prefix=".collaborator-") as scratch:
        path = Path(scratch) / "request.json"
        path.write_bytes(data)
        output = bytearray()
        deadline = time.monotonic() + 90
        with (
            path.open("rb") as source,
            subprocess.Popen(
                [str(executable)],
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=scratch,
                env={
                    "HOME": scratch,
                    "TMPDIR": scratch,
                    "PATH": os.defpath,
                    "LANG": "en_US.UTF-8",
                },
            ) as proc,
        ):
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        if time.monotonic() >= deadline or not selector.select(
                            max(0, deadline - time.monotonic())
                        ):
                            raise EconError("Collaborator deadline exceeded")
                        chunk = os.read(proc.stdout.fileno(), 8192)
                        if not chunk:
                            break
                        output.extend(chunk)
                        if len(output) > LIMIT:
                            raise EconError("Collaborator output exceeded 2 MiB")
                    if proc.wait(timeout=max(0, deadline - time.monotonic())):
                        raise EconError("Collaborator failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
    result = json.loads(output)
    task = json.loads(data)["task"]
    keys = {"body", "verdict"} if task == "grader" else {"body"}
    if (
        type(result) is not dict
        or result.keys() != keys
        or type(result["body"]) is not str
        or not result["body"].strip()
    ):
        raise EconError("Expected a nonempty proposal")
    if task == "grader" and result["verdict"] not in ("pass", "reject"):
        raise EconError("Expected pass or reject")
    return result


def run_recorded(executable: Path, data: bytes, root: Path, recorder: RunRecorder):
    """Run the collaborator and record the call as it ends, whatever its outcome."""
    call_id, started = f"collaborator-{uuid4().hex}", datetime.now(UTC)
    clock = time.monotonic()

    def record(status: CallStatus, *, answer: bytes | None = None, failure: bytes | None = None):
        recorder.record(
            EndedCall(
                id=call_id,
                model="unreported",
                status=status,
                request=data,
                config=encode({"executable": executable.name, "protocol": "synth.econ.collaborate.v1"}),
                events=None,
                answer=answer,
                failure=failure,
                usage=None,
                started_at=started.isoformat(),
                ended_at=datetime.now(UTC).isoformat(),
                duration_ms=round((time.monotonic() - clock) * 1000, 3),
            )
        )

    try:
        result = run_local(executable, data, root)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        record(
            CallStatus.FAILED,
            failure=encode({"error": type(error).__name__, "detail": str(error)}),
        )
        raise
    record(CallStatus.COMPLETED, answer=encode(result))
    return result
