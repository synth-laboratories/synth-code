"""Harbor views over the shared Glyph fold."""

from __future__ import annotations

from dataclasses import replace

from synth_code.harbor_runtime_projection import runtime_progress
from synth_code.views import LogTail, Pill, Progress, Table, TableRow

from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

from .retained import follow

__all__ = ["PACK"]

_COUNT_FIELDS = ("total", "completed", "errored", "cancelled", "running", "pending")
_COUNTS = record(_COUNT_FIELDS, **{name: {"type": "integer"} for name in _COUNT_FIELDS})
_TRIAL = record(("id", "status"), id=text(256), status=text(64), reward=NUMBER)
_SCHEMA = record(
    job=text(128),
    harbor_job_id=text(128),
    glyph_run_id=text(128),
    status=text(64),
    completed=COUNT,
    total=COUNT,
    judged=COUNT,
    counts=_COUNTS,
    errored=COUNT,
    trials=sequence(_TRIAL),
    logs=sequence(text(512)),
)


def present(view, fact, frame, selected):
    data = fact | frame
    if "counts" in data:
        data = data | runtime_progress(data["counts"])
    if view == "harbor-pill":
        return Pill(data.get("job", "Harbor"), data.get("status", "Unknown"))
    if view == "harbor-progress":
        return Progress("Harbor trials", data.get("completed"), data.get("total"))
    if view == "harbor-logs":
        return LogTail(tuple(data.get("logs", ())))
    return Table(
        ("Trial", "Status", "Reward"),
        tuple(
            TableRow((trial["id"], trial["status"], trial.get("reward")), trial["id"])
            for trial in data.get("trials", ())
        ),
    )


_JOB_INPUT = record(("job",), job=text(32))
# The native wire format validates bounded shape. The isolated executable owns
# the narrower agent allowlist, dataset identity and task-count limits.
_BACKEND_SCHEMAS = {
    "harbor-launch-input": record(
        ("dataset", "agent", "tasks"),
        dataset=text(200),
        agent=text(16),
        tasks={"type": "integer"},
    ),
    "harbor-job-input": _JOB_INPUT,
    "harbor-job-output": record(
        ("job", "state", "counts"),
        job=text(32),
        state=text(32),
        counts=_COUNTS,
    ),
    "harbor-rollouts-output": record(
        ("job", "rollouts", "counts"),
        job=text(32),
        rollouts=sequence(record(("trial", "state"), trial=text(256), state=text(64), reward=NUMBER), 8),
        counts=_COUNTS,
    ),
}

_PACK = load_pack(
    __name__,
    {"trial-key": text(256), "harbor-state": _SCHEMA},
    present,
    follow,
    tiling="harbor-eval",
    launch_receipts=True,
)

# Register the bounded backend schemas alongside the existing status façade.
PACK = replace(_PACK, schemas=_PACK.schemas | _BACKEND_SCHEMAS)
