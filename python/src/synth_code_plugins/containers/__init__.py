"""Synth Containers rollout actions and Glyph journal views."""

from dataclasses import replace

from synth_code.views import Metric, Metrics, Pill
from synth_code_plugins._sdk.contracts import ContractError, Refusal, RefusalCode
from synth_code_plugins._sdk.research_overview import field, heading, observation, overview, value, completion
from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import record, sequence, text
from synth_code_plugins.glyph import BOARD_SCHEMA, COUNTS, follow as follow_glyph
from synth_code_plugins.glyph.backend.synth_glyph_backend import WorkloadMismatch


def layout(data, ctx):
    yield heading(f"◇ Synth Containers  ·  {data.get('status', 'Unknown')}")
    yield field("Run", data.get("run", "—"))
    yield field("Ended", completion(data.get("ended"), data.get("planned"), ctx.columns))
    yield field("Running", f"{value(data.get('running'))}   Queued  {value(data.get('queued'))}   Judged  {value(data.get('judged'))}")
    for metric in data.get("metrics", ()):
        yield field(metric["name"], value(metric.get("value")))
    yield heading("Rollouts")
    for trial in data.get("trials", ()):
        yield observation(trial, f"{trial['status']}  ·  {trial['id']}", ctx.selected_key)


def present(view, fact, frame, selected):
    data = fact | frame
    if view == "containers-pill":
        return Pill("Containers", data.get("status", "unknown"))
    rows = [Metric(key.title(), data.get(key)) for key in COUNTS]
    rows.extend(Metric(row["name"], row["value"]) for row in data.get("metrics", ()))
    return Metrics(tuple(rows))


def follow(source, endpoint):
    try:
        follow_glyph(source, endpoint, required_workload="containers")
    except WorkloadMismatch as error:
        raise ContractError(
            Refusal(RefusalCode.PAYLOAD_INVALID, "containers", "workload", str(error))
        ) from error


PACK = load_pack(
    __name__,
    {"containers-state": BOARD_SCHEMA, "rollout-key": text(95)},
    present,
    follow,
    responsive=overview("containers-overview", present, layout),
    launch_receipts=True,
)

# The pack catalog and native registry use a bounded schema vocabulary.
# The backend validates identifier syntax and numeric ranges before runtime I/O.
_ID = text(96)
_INTEGER = {"type": "integer"}
_EVENT = record(
    ("sequence", "kind"),
    sequence={"type": ["integer", "null"]},
    kind=text(128),
    message=text(512),
)
PACK = replace(PACK, schemas=PACK.schemas | {
    "containers-start-input": record(
        ("task_instance_id",),
        task_instance_id=text(192),
        seed=_INTEGER,
    ),
    "containers-rollout-input": record(("rollout_id",), rollout_id=_ID),
    "containers-logs-input": record(("rollout_id",), rollout_id=_ID, after=_INTEGER),
    "containers-fork-input": record(("rollout_id", "checkpoint_id"), rollout_id=_ID, checkpoint_id=_ID),
    "containers-rollout-output": record(
        ("rollout_id", "job_id", "status"), rollout_id=_ID, job_id=_ID, status=text(64),
    ),
    "containers-checkpoints-output": record(
        ("rollout_id", "checkpoints"), rollout_id=_ID, checkpoints=sequence(text(69), 32),
    ),
    "containers-logs-output": record(
        ("rollout_id", "events", "next", "has_more"),
        rollout_id=_ID,
        events=sequence(_EVENT, 32),
        next=_INTEGER,
        has_more={"type": "boolean"},
    ),
})
