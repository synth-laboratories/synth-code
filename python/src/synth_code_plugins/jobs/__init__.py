"""Project a retained research job into the authenticated Temper run."""

import base64
from pathlib import Path

from synth_code.job_tray import JobRow, TERMINAL
from synth_code.research_jobs import Job, Runner
from synth_code.views import Card, Pill

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

def present(view, fact, frame, selected):
    row = JobRow.project(fact, frame)
    if view == "jobs-pill":
        return Pill(row.label, " · ".join(part for part in (row.state, row.progress) if part))
    return Card(row.label, (row.state, row.progress, *row.tail.splitlines()[-8:]))


def follow(source, endpoint):
    if not endpoint:
        raise ValueError("A retained job operation is required")
    gateway = source.gateway
    workspace = Path(gateway.send("describe")["target"])
    job = Job(gateway.state, gateway.run, workspace, endpoint)
    request = job.read_request()
    identity = {"job": job.identity, "operation": endpoint}
    node = (job.read("dispatch") or {}).get("node")
    if source.spec.dialect_version == 2 and isinstance(node, dict):
        identity.update(node_id=node["node_id"], attempt=node["attempt"])
    if source.spec.dialect_version == 2 and (rex := job.read("rex-block")) is not None:
        identity.update(rex_session_id=rex["session_id"], rex_block_id=rex["block_id"])
    source.bind_job(job.identity, identity)
    source.health(Health.CONNECTED)
    cursor = 0
    tail = ""
    while True:
        for page in job.follow(after=cursor, wait_seconds=60):
            cursor = page["cursor"]
            tail = (
                tail
                + base64.b64decode(page["output_base64"]).decode("utf-8", "replace")
            )[-1024:]
            tail = "".join(c for c in tail if c == "\n" or c.isprintable())
            payload = {
                **identity,
                "status": page["state"],
                "tail": tail,
            }
            if source.spec.dialect_version == 2:
                payload.update(tray_details(request, page))
            progress = page.get("progress", {})
            if progress.get("state") == "measured":
                payload.update(
                    completed=progress["completed_trials"],
                    total=progress["total_trials"],
                )
                if source.spec.dialect_version == 2:
                    payload.update(
                        errored=progress["errored_trials"],
                        harbor_job_id=progress["harbor_job_id"],
                    )
            elif progress.get("state") == "output_progress":
                payload.update(completed=progress["completed"], total=progress["total"])
            if page["state"] in TERMINAL and cursor >= page["output_bytes"]:
                source.fact(f"{source.job_key}-{page['state']}", payload)
                source.update(payload)
                return
            source.update(payload)


_SCOPE = {Runner.LOCAL: "shared", Runner.HARBOR: "isolated", Runner.MODAL_LOGS: "remote"}


def tray_details(request, page):
    # Use only named task references. General command arguments can carry credentials.
    task = None
    if request.runner == Runner.HARBOR:
        task = Path(request.arguments[0]).name
    elif request.runner == Runner.MODAL_LOGS:
        task = page["backend"].get("app_id")
    elif request.runner == Runner.LOCAL:
        task = Path(request.arguments[0]).name
    details = {"scope": _SCOPE[request.runner]}
    if task:
        details["task"] = task[:128]
    started = (page["started"] or {}).get("started_at_ns")
    if started is not None:
        if page["state"] in TERMINAL:
            end = (page["result"] or {}).get("settled_at_ns")
            # The job's own fact keeps its exit code: a reopened view whose history starts after
            # `job.failed` still reads `failed · exit code 2` (qjb7 02B).
            code = (page["result"] or {}).get("exit_code")
            if type(code) is int and code >= 0:
                details["exit_code"] = code
            if end is not None and end >= started:
                details["elapsed_seconds"] = (end - started) // 1_000_000_000
        else:
            details["started_at_ns"] = started
    return details


_BASE_STATE = {
    "job": text(64),
    "operation": text(64),
    "status": text(64),
    "tail": text(1024),
    "completed": COUNT,
    "total": COUNT,
}

_SCOPE_VALUES = tuple(_SCOPE.values())
_SCOPE_WIRE_SCHEMA = text(max(map(len, _SCOPE_VALUES)))
_V2_FIELDS = {
    **_BASE_STATE,
    "rex_session_id": text(104),
    "rex_block_id": text(102),
    "errored": COUNT,
    "harbor_job_id": text(128),
    "node_id": text(64),
    "attempt": COUNT,
    "task": text(128),
    "started_at_ns": COUNT,
    "elapsed_seconds": COUNT,
    "exit_code": COUNT,
    "cost_usd": NUMBER,
    "budget_usd": NUMBER,
    "result": NUMBER,
    "confidence_interval": sequence(NUMBER, 2),
    "step": COUNT,
    "best": NUMBER,
    "delta": NUMBER,
}

PACK = load_pack(
    __name__,
    {
        "jobs-state": record(**_BASE_STATE),
        "jobs-state-v2": record(
            **_V2_FIELDS, scope=_SCOPE_WIRE_SCHEMA | {"enum": list(_SCOPE_VALUES)},
        ),
    },
    present,
    follow,
    launch_receipts=True,
    source_wire_schemas={"jobs-state-v2": record(**_V2_FIELDS, scope=_SCOPE_WIRE_SCHEMA)},
)
