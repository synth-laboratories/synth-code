"""Publish Glyph's native board as a shared Temper source."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from hashlib import sha256
from itertools import islice
from pathlib import Path

from synth_code.views import Metric, Metrics, Pill, Table, TableRow
from synth_code.views.primitives import render_content

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text
from synth_code_plugins._sdk.schemas import SchemaCatalog

from .backend.synth_glyph_backend import COUNTS, project_board
from .specs import read_spec, render_episode, render_spec, render_widgets

__all__ = ["PACK", "read_board"]


def present(view, fact, frame, selected):
    data = fact | frame
    if view == "glyph-pill":
        ended = data.get("ended", "—")
        planned = data.get("planned", "—")
        return Pill(f"Glyph {ended}/{planned}", data.get("status", "unknown"))
    if view == "glyph-trials":
        return Table(
            ("Attempt", "State"),
            tuple(
                TableRow((row["id"], row["status"]), key=row["id"])
                for row in data.get("trials", ())
            ),
        )
    metrics = [Metric(key.title(), data.get(key)) for key in COUNTS]
    metrics.extend(
        Metric(item["name"], item["value"]) for item in data.get("metrics", ())
    )
    return Metrics(tuple(metrics))


def responsive(view, fact, frame, context):
    if view in ("glyph-job", "glyph-job-pill"):
        data = fact | frame
        compact = view == "glyph-job-pill"
        episode = () if compact else render_episode(data, context)
        if episode:
            yield from episode
            return
        summary = tuple(islice(render_spec(data, context, compact=compact), context.rows))
        yield from summary
        remaining = context.rows - len(summary)
        if not compact and remaining:
            yield from render_widgets(data, replace(context, rows=remaining))
        return
    yield from render_content(present(view, fact, frame, context.selected_key), context)


def read_board(path, *, required_workload=None):
    path = Path(path)
    profile, data = project_board(path, required_workload=required_workload)
    if "hillclimb" in data:
        progress = data["hillclimb"]
        observations = {
            key: progress[key]
            for key in _PROGRESS_OBSERVATIONS["properties"]
            if key in progress
        }
        _HILLCLIMB_CATALOG.encode(
            "progress",
            data["run"],
            {key: value for key, value in progress.items() if key not in observations},
            16384,
        )
        if observations:
            _HILLCLIMB_CATALOG.encode("progress-observations", data["run"], observations, 4096)
            visual = observations.get("gepa_visual_evidence")
            if visual is not None and visual["run_id"] != data["run"]:
                raise ValueError("GEPA visual provenance belongs to another run")
    return {"spec": read_spec(path, profile), **data}


def follow(source, endpoint, *, required_workload=None):
    if not endpoint:
        raise ValueError("Glyph requires a run directory or producer file")
    path = Path(endpoint).resolve(strict=True)
    previous = None
    while True:
        payload = read_board(path, required_workload=required_workload)
        if source.spec.dialect_version == 1:
            payload.pop("hillclimb", None)
        if previous is None:
            source.bind_job(payload["run"], {"run": payload["run"]})
            source.health(Health.CONNECTED)
        elif payload["run"] != previous["run"]:
            raise ValueError("Glyph run identity changed while following its source")
        if payload != previous:
            # The revision includes its predecessor so a return to an older board
            # still becomes the latest fact and survives a daemon restart.
            snapshot = source.gateway.send("source.snapshot", source=source.identity)
            latest = snapshot.get("facts", {}).get("state", {}).get("fact", {})
            if latest.get("payload") != payload:
                wire = json.dumps([latest.get("id"), payload], sort_keys=True).encode()
                source.fact(
                    f"{source.job_key}-{sha256(wire).hexdigest()[:32]}", payload
                )
            source.update(payload)
            previous = payload
        time.sleep(1)


BOARD_SCHEMA = record(
    run=text(128),
    status=text(32),
    spec={"type": "object"},
    map=sequence(text(96), 24),
    **dict.fromkeys(COUNTS, COUNT),
    trials=sequence(record(("id", "status"), id=text(95), status=text(64)), 64),
    metrics=sequence(record(("name", "value"), name=text(256), value=NUMBER), 256),
)


def _optional(schema):
    return {**schema, "type": [schema["type"], "null"]}


_SEQ = {"type": "integer", "minimum": 0}
_PROGRESS = record(
    (
        "cursor",
        "lifecycle",
        "seed_score",
        "best_score",
        "score_curve",
        "lineage",
        "spend_micros",
        "subscription_window",
        "held_out",
        "failures",
    ),
    cursor=_SEQ,
    lifecycle=_optional(text(32)),
    seed_score=NUMBER,
    best_score=NUMBER,
    score_curve=_optional(
        sequence(record(("seq", "score"), seq=_SEQ, score=NUMBER), 64)
    ),
    lineage=_optional(
        sequence(
            record(
                ("parent", "candidate", "disposition"),
                parent=_optional(text(95)),
                candidate=_optional(text(95)),
                disposition=text(48),
            ),
            32,
        )
    ),
    spend_micros=_optional(_SEQ),
    failures=_optional(_SEQ),
    rollouts_completed=_optional(_SEQ),
    subscription_window=_optional(
        record(
            ("used_percent", "reset_at"),
            used_percent=NUMBER,
            reset_at=_optional(text(32)),
        )
    ),
    held_out=_optional(
        record(
            ("mean_delta", "pairs", "ci_low", "ci_high"),
            mean_delta=NUMBER,
            pairs=_optional(_SEQ),
            ci_low=NUMBER,
            ci_high=NUMBER,
            ci_method=_optional(text(48)),
        )
    ),
)
_PROGRESS_OBSERVATIONS = record(
    observed_dev=NUMBER,
    selected_dev=NUMBER,
    score_curve_kind={"const": "completed_validation"},
    gepa_visual_evidence=record(
        ("run_id", "event_seq", "evidence_schema"),
        run_id=text(36),
        event_seq=_SEQ,
        evidence_schema={"const": "hillclimb.gepa-evidence.v1"},
    ),
    observed_dev_curve=sequence(record(("seq", "score"), seq=_SEQ, score=NUMBER), 64),
)
_HILLCLIMB_CATALOG = SchemaCatalog(
    "glyph", {"progress": _PROGRESS, "progress-observations": _PROGRESS_OBSERVATIONS}
)
_BOARD_SCHEMA_V2 = {
    **BOARD_SCHEMA,
    "properties": {**BOARD_SCHEMA["properties"], "hillclimb": {"type": "object"}},
}


PACK = load_pack(
    __name__,
    {
        "trial-key": text(95),
        "glyph-state": BOARD_SCHEMA,
        "glyph-state-v2": _BOARD_SCHEMA_V2,
    },
    present,
    follow,
    launch_receipts=True,
    responsive=responsive,
)
