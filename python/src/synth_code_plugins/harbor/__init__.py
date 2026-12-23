"""Harbor views over the shared Glyph fold."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from synth_code.cells import fit_cells, sanitize_text
from synth_code.harbor_runtime_projection import runtime_progress
from synth_code.views import LogTail, Pill, Progress, Table, TableRow
from synth_code.views.model import StyledLine
from synth_code.views.primitives import render_content

from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

from synth_code_plugins.harbor.evidence import compare_jobs
from .overview import layout
from .retained import follow

__all__ = ["PACK", "compare_jobs", "layout", "merge_harbor_state"]

_TELEMETRY_KEYS = ("logs", "source_health", "last_read_age_s", "conflict")
_SETTLED_STATUSES = frozenset({"completed", "succeeded", "failed", "interrupted", "cancelled", "stopped"})

_COUNT_FIELDS = ("total", "completed", "errored", "cancelled", "running", "pending")
_COUNTS = record(_COUNT_FIELDS, **{name: {"type": "integer"} for name in _COUNT_FIELDS})
_TRIAL = record(("id", "status"), id=text(256), status=text(64), reward=NUMBER)
_V1_PROPERTIES = {
    "job": text(128),
    "harbor_job_id": text(128),
    "glyph_run_id": text(128),
    "status": text(64),
    "completed": COUNT,
    "total": COUNT,
    "judged": COUNT,
    "counts": _COUNTS,
    "errored": COUNT,
    "trials": sequence(_TRIAL),
    "logs": sequence(text(512)),
}
_SCHEMA = record(**_V1_PROPERTIES)
_STR = {"type": "string"}
_INT = {"type": "integer"}
_OBJ = {"type": "object"}
_SEALED_SCHEMA = record(
    schema=_STR,
    grade_disposition=_STR,
    grade_error=_STR,
    score=_OBJ,
    worlds=_INT,
    aggregates=_OBJ,
    aggregates_omitted=_INT,
    policy_sha256=_STR,
    sealed_suite_sha256=_STR,
    sealed_suite_basis=_STR,
    metric=_STR,
    unit=_STR,
    scores=_OBJ,
)
_EVIDENCE = record(
    ("attempt_id",),
    attempt_id=text(256),
    identity=_OBJ,
    outcome={"type": "object", "required": ["reward"]},
    timing=_OBJ,
    usage={"type": "object", "required": ["source"]},
    cost={"type": "object", "required": ["reported_usd"]},
    sealed=_SEALED_SCHEMA,
    public_checks={
        "type": "object",
        "required": ["count", "omitted_count", "cap", "policy_digest_recorded"],
    },
    public_vs_sealed=_OBJ,
    states=_OBJ,
)
_REFUSAL = record(("code", "stage", "cause"), code=text(64), stage=text(32), cause=text(128))
_SCHEMA_V2 = record(
    **_V1_PROPERTIES,
    evidence=sequence(_EVIDENCE, 32),
    evidence_omitted=COUNT,
    refusal=_REFUSAL,
    conflict=_OBJ,
    revision=COUNT,
    correction_of=text(128),
    observed_fact_seq=COUNT,
    source_health=text(24),
    last_read_age_s=NUMBER,
)
_EVIDENCE_WIRE = record(
    ("attempt_id",),
    attempt_id=text(256),
    identity=_OBJ,
    outcome=_OBJ,
    timing=_OBJ,
    usage=_OBJ,
    cost=_OBJ,
    sealed=_SEALED_SCHEMA,
    public_checks=_OBJ,
    public_vs_sealed=_OBJ,
    states=_OBJ,
)
_WIRE_SCHEMA_V2 = record(
    **_V1_PROPERTIES,
    evidence=sequence(_EVIDENCE_WIRE, 32),
    evidence_omitted=COUNT,
    refusal=_REFUSAL,
    conflict=_OBJ,
    revision=COUNT,
    correction_of=text(128),
    observed_fact_seq=COUNT,
    source_health=text(24),
    last_read_age_s=NUMBER,
)


def _is_in_doubt(payload: Mapping) -> bool:
    return payload.get("status") == "in_doubt" or isinstance(payload.get("refusal"), dict)


def _overlay_telemetry(base: dict, frame: Mapping) -> dict:
    for key in _TELEMETRY_KEYS:
        if key in frame:
            base[key] = frame[key]
    return base


def _frame_advances_unsettled_fact(fact: Mapping, frame: Mapping) -> bool:
    if fact.get("status") in _SETTLED_STATUSES:
        return False
    old_completed = fact.get("completed")
    new_completed = frame.get("completed")
    if type(old_completed) is int and type(new_completed) is int and new_completed > old_completed:
        return True
    return frame.get("status") in _SETTLED_STATUSES


def merge_harbor_state(fact: Mapping, frame: Mapping) -> dict:
    """Keep durable settled facts authoritative while projecting bound telemetry and refusals."""
    if not fact:
        return dict(frame)
    if not frame:
        return dict(fact)
    fact_seq = fact.get("observed_fact_seq")
    frame_seq = frame.get("observed_fact_seq")
    has_seq_pair = type(fact_seq) is int and type(frame_seq) is int
    if _is_in_doubt(frame):
        if has_seq_pair and frame_seq < fact_seq:
            return _overlay_telemetry(dict(frame) | dict(fact), frame)
        return dict(fact) | dict(frame)
    if _is_in_doubt(fact):
        if has_seq_pair and frame_seq > fact_seq:
            return dict(fact) | dict(frame)
        return _overlay_telemetry(dict(frame) | dict(fact), frame)
    if has_seq_pair:
        if frame_seq > fact_seq:
            return dict(fact) | dict(frame)
        return _overlay_telemetry(dict(frame) | dict(fact), frame)
    if _frame_advances_unsettled_fact(fact, frame):
        return dict(fact) | dict(frame)
    return _overlay_telemetry(dict(frame) | dict(fact), frame)


def present(view, fact, frame, selected):
    data = merge_harbor_state(fact, frame)
    if data.get("status") == "in_doubt" or isinstance(data.get("refusal"), dict):
        if view == "harbor-pill":
            return Pill(data.get("job", "Harbor"), "in doubt")
        if view == "harbor-progress":
            return Progress("Harbor trials", None, None)
        if view == "harbor-logs":
            return LogTail(tuple(data.get("logs", ())))
        return Table(("Trial", "Status", "Reward"), ())
    if "counts" in data:
        data = data | runtime_progress(data["counts"])
    if view == "harbor-pill":
        return Pill(data.get("job", "Harbor"), data.get("status", "Unknown"))
    if view == "harbor-progress":
        return Progress("Harbor trials", data.get("completed"), data.get("total"))
    if view == "harbor-logs":
        return LogTail(tuple(data.get("logs", ())))
    ungraded = {
        item.get("attempt_id")
        for item in (data.get("evidence") or ())
        if isinstance(item, dict)
        and (item.get("sealed") or {}).get("grade_disposition") not in (None, "measured")
    }
    return Table(
        ("Trial", "Status", "Reward"),
        tuple(
            TableRow(
                (trial["id"], trial["status"], None if trial["id"] in ungraded else trial.get("reward")),
                trial["id"],
            )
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

def _responsive(view, fact, frame, ctx):
    if view != "harbor-overview":
        yield from render_content(present(view, fact, frame, ctx.selected_key), ctx)
        return
    for line_text, style, key in layout(merge_harbor_state(fact, frame), ctx):
        yield StyledLine(fit_cells(sanitize_text(line_text), ctx.columns), style, key)


_PACK = load_pack(
    __name__,
    {"trial-key": text(256), "harbor-state": _SCHEMA, "harbor-state-v2": _SCHEMA_V2},
    present,
    follow,
    tiling="harbor-eval",
    responsive=_responsive,
    launch_receipts=True,
    source_wire_schemas={"harbor-state-v2": _WIRE_SCHEMA_V2},
)

# Register the bounded backend schemas alongside the existing status façade.
PACK = replace(_PACK, schemas=_PACK.schemas | _BACKEND_SCHEMAS)
