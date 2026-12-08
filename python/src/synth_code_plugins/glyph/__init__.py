"""Publish Glyph's native board as a shared Temper source."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from hashlib import sha256
from itertools import islice
from pathlib import Path

from synth_code.limits import LIMITS
from synth_code.views import Density, Metric, Metrics, Pill, Table, TableRow
from synth_code.views.primitives import render_content

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text
from synth_code_plugins._sdk.schemas import SchemaCatalog

from .backend.synth_glyph_backend import COUNTS, project_board
from .specs import (
    read_spec,
    render_episode,
    render_evidence,
    render_inspect_hint,
    render_spec,
    render_widgets,
)

__all__ = ["PACK", "read_board"]

# AR-single/AR-swarm snapshots (deferred to v0.0.4, SYN-6466). A release that ships their views
# validates them here; a release without `autoresearch` drops them before any view sees them.
_AR_SNAPSHOTS: dict = {}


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
    if view == "glyph-evidence":
        data = fact | frame
        yield from render_evidence(data, context)
        return
    if view in ("glyph-job", "glyph-job-pill"):
        data = fact | frame
        compact = view == "glyph-job-pill" or (
            context.density is Density.COMPACT and "held-out" in data["spec"]["pill"]
        )
        episode = () if compact else render_episode(data, context)
        if episode:
            yield from episode
            if context.rows > len(episode):
                yield from render_inspect_hint(data, episode, context)
            return
        summary = tuple(islice(render_spec(data, context, compact=compact), context.rows))
        yield from summary
        remaining = context.rows - len(summary)
        if compact or not remaining:
            return
        widgets = tuple(render_widgets(data, replace(context, rows=remaining)))
        yield from widgets
        if remaining > len(widgets):
            yield from render_inspect_hint(data, (*summary, *widgets), context)
        return
    yield from render_content(present(view, fact, frame, context.selected_key), context)


def read_board(path, *, required_workload=None):
    path = Path(path)
    profile, data = project_board(path, required_workload=required_workload)
    if "hillclimb" in data:
        progress = data["hillclimb"]
        obs_keys = _PROGRESS_OBSERVATIONS["properties"]
        ev_keys = _PROGRESS_EVIDENCE["properties"]
        gepa_ai_keys = _PROGRESS_GEPA_AI["properties"]
        observations = {key: progress[key] for key in obs_keys if key in progress}
        evidence = {key: progress[key] for key in ev_keys if key in progress}
        gepa_ai = {key: progress[key] for key in gepa_ai_keys if key in progress}
        base_progress = {
            key: value
            for key, value in progress.items()
            if key not in obs_keys and key not in ev_keys and key not in gepa_ai_keys
        }
        if isinstance(base_progress.get("lineage"), list):
            stripped_lineage = []
            for row in base_progress["lineage"]:
                if isinstance(row, dict):
                    detail = {k: v for k, v in row.items() if k not in {"parent", "candidate", "disposition"}}
                    if detail:
                        _HILLCLIMB_CATALOG.encode("lineage-detail", data["run"], detail, 8192)
                    stripped_lineage.append({
                        k: row[k] for k in ("parent", "candidate", "disposition") if k in row
                    })
                else:
                    stripped_lineage.append(row)
            base_progress["lineage"] = stripped_lineage
        _HILLCLIMB_CATALOG.encode("progress", data["run"], base_progress, 16384)
        if observations:
            _HILLCLIMB_CATALOG.encode("progress-observations", data["run"], observations, 8192)
            visual = observations.get("gepa_visual_evidence")
            if visual is not None and visual["run_id"] != data["run"]:
                raise ValueError("GEPA visual provenance belongs to another run")
        if evidence:
            _HILLCLIMB_CATALOG.encode("progress-evidence", data["run"], evidence, 16384)
        if gepa_ai:
            _HILLCLIMB_CATALOG.encode("progress-gepa-ai", data["run"], gepa_ai, 16384)
    for key in ("ar_single", "ar_swarm"):
        if key not in data:
            continue
        validate = _AR_SNAPSHOTS.get(key)
        if validate is None:
            data = {name: value for name, value in data.items() if name != key}
        else:
            validate(data["run"], data[key])
    return {"spec": read_spec(path, profile), **data}


def follow(source, endpoint, *, required_workload=None):
    if not endpoint:
        raise ValueError("Glyph requires a run directory or producer file")
    path = Path(endpoint).resolve(strict=True)
    previous = None
    heard = time.monotonic()
    while True:
        payload = read_board(path, required_workload=required_workload)
        if source.spec.dialect_version == 1:
            payload.pop("hillclimb", None)
            payload.pop("ar_single", None)
            payload.pop("ar_swarm", None)
            payload.pop("map_rollout", None)
            payload.pop("trial_maps", None)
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
            heard = time.monotonic()
        elif time.monotonic() - heard >= LIMITS.source_heartbeat_seconds:
            # An unchanged board sends no frame; the heartbeat keeps the daemon from
            # declaring a live producer silent (rust_source_silent_seconds).
            source.health(Health.CONNECTED)
            heard = time.monotonic()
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
_CANDIDATE_SUMMARY = record(("id",), id=text(95), score=NUMBER)
_LINEAGE_DETAIL = record(
    reason=_optional(text(256)),
    parent_score=NUMBER,
    candidate_score=NUMBER,
    rollout=_optional(text(95)),
    trial_id=_optional(text(95)),
    diff=sequence(text(512), 32),
    lineage_status=_optional(text(48)),
    example_deltas=sequence(
        record(
            ("example", "delta"),
            example=text(95),
            parent=NUMBER,
            candidate=NUMBER,
            delta=NUMBER,
        ),
        LIMITS.gepa_ai_glyph_example_deltas_max,
    ),
    feedback=sequence(
        text(LIMITS.gepa_ai_glyph_feedback_chars),
        LIMITS.gepa_ai_glyph_feedback_rows,
    ),
)
_PROGRESS_OBSERVATIONS = record(
    observed_dev=NUMBER,
    selected_dev=NUMBER,
    paired_policies=record(("selected", "seed"), selected=text(95), seed=text(95)),
    score_curve_kind={"const": "completed_validation"},
    gepa_visual_evidence=record(
        ("run_id", "event_seq", "evidence_schema"),
        run_id=text(36),
        event_seq=_SEQ,
        evidence_schema={"const": "hillclimb.gepa-evidence.v1"},
    ),
    observed_dev_curve=sequence(record(("seq", "score"), seq=_SEQ, score=NUMBER), 64),
    in_flight=_optional(_SEQ),
    spend_state={"enum": ["unavailable", "unknown", "in_doubt"]},
    unpriced_ops=_SEQ,
    incumbent=_CANDIDATE_SUMMARY,
    challenger=_CANDIDATE_SUMMARY,
    phase=_optional(text(LIMITS.hillclimb_glyph_decision_chars_max)),
    reason=_optional(text(LIMITS.provider_fault_cause_chars)),
)
_PROGRESS_GEPA_AI = record(
    objective_name=_optional(text(64)),
    active_candidates=_optional(_SEQ),
    iteration=_optional(_SEQ),
    eval_budget=_optional(record(used=_optional(_SEQ), total=_optional(_SEQ))),
    splits=_optional(
        record(
            train=_optional(text(64)),
            validation=_optional(text(64)),
            held_out=_optional(text(64)),
            present=sequence(text(64), 8),
            missing=sequence(text(64), 8),
        )
    ),
    frontier=sequence(
        record(
            ("id",),
            id=text(95),
            score=NUMBER,
            parent=_optional(text(95)),
            source=_optional(text(32)),
        ),
        LIMITS.gepa_ai_glyph_frontier_rows,
    ),
)
_PROGRESS_EVIDENCE = record(
    paired_worlds=sequence(
        record(
            ("world", "delta"),
            world=text(95),
            delta=NUMBER,
            champion=NUMBER,
            seed=NUMBER,
            rollout=_optional(text(95)),
        ),
        32,
    ),
    failed_attempts=sequence(
        record(
            ("reason",),
            reason=text(256),
            candidate=_optional(text(95)),
            world=_optional(text(95)),
            rollout=_optional(text(95)),
        ),
        32,
    ),
    trial_maps=sequence(
        record(
            ("trial", "rows"),
            trial=text(95),
            rows=sequence(text(96), 24),
            step=_optional(_SEQ),
            rollout=_optional(text(95)),
        ),
        32,
    ),
    policy_diffs=sequence(
        record(
            ("candidate", "diff"),
            candidate=text(95),
            diff=sequence(text(512), 32),
        ),
        32,
    ),
)
_HILLCLIMB_CATALOG = SchemaCatalog(
    "glyph",
    {
        "progress": _PROGRESS,
        "progress-observations": _PROGRESS_OBSERVATIONS,
        "progress-evidence": _PROGRESS_EVIDENCE,
        "progress-gepa-ai": _PROGRESS_GEPA_AI,
        "lineage-detail": _LINEAGE_DETAIL,
    },
)
_BOARD_SCHEMA_V2 = {
    **BOARD_SCHEMA,
    "properties": {
        **BOARD_SCHEMA["properties"],
        "hillclimb": {"type": "object"},
        "ar_single": {"type": "object"},
        "ar_swarm": {"type": "object"},
        "map_rollout": text(95),
        "trial_maps": {"type": "object"},
    },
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
