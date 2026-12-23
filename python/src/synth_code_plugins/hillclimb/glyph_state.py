"""Project the Hillclimb view of one authoritative Glyph fold."""

from __future__ import annotations

import json
import time
from hashlib import sha256
from pathlib import Path

from synth_glyph.cli import project

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

from .operator_snapshot import read_snapshot

__all__ = ["OPERATOR_SCHEMA", "STATE_SCHEMA", "follow", "project_state", "publish_fact"]

_ROWS = {
    "pareto": ("policy", "score", "parent"),
    "lineage": ("policy", "parent", "reason"),
    "pair": ("candidate", "baseline", "delta", "ci_low", "ci_high"),
    "experiment": ("id", "status", "critic", "consult"),
    "report": ("id", "summary", "status", "reply_action"),
    "meter": ("id", "unit", "value", "source", "reset_at", "budget", "forecast"),
    "provider": ("id", "role", "status"),
}
_STATES = frozenset(
    {"running", "paused", "quota_paused", "completed", "failed", "cancelled"}
)
_LIMIT = 32

STATE_SCHEMA = record(
    ("run",),
    run=text(128),
    job=text(128),
    status=text(32),
    target=text(128),
    completed=COUNT,
    total=COUNT,
    score=NUMBER,
    heldout=NUMBER,
    ci_low=NUMBER,
    ci_high=NUMBER,
    cost_usd=NUMBER,
    pareto=sequence(
        record(("policy",), policy=text(128), score=NUMBER, parent=text(128)), _LIMIT
    ),
    lineage=sequence(
        record(("policy",), policy=text(128), parent=text(128), reason=text(256)),
        _LIMIT,
    ),
    pair=sequence(
        record(
            ("candidate",),
            candidate=text(128),
            baseline=text(128),
            delta=NUMBER,
            ci_low=NUMBER,
            ci_high=NUMBER,
        ),
        _LIMIT,
    ),
    trials=sequence(record(("id", "status"), id=text(95), status=text(64)), _LIMIT),
)

OPERATOR_SCHEMA = record(
    ("run",),
    run=text(128),
    status=text(32),
    watermark=COUNT,
    project=sequence(
        record(("name", "status"), name=text(256), status=text(32)),
        _LIMIT,
    ),
    experiment=sequence(
        record(
            ("id",), id=text(128), status=text(32), critic=text(96), consult=text(128)
        ),
        _LIMIT,
    ),
    report=sequence(
        record(
            ("id",),
            id=text(128),
            summary=text(256),
            project=text(256),
            status=text(32),
            reply_action=text(128),
            limit_event_id=text(36),
            event_id=text(36),
            reply_event_ids=sequence(text(36), 4),
        ),
        _LIMIT,
    ),
    meter=sequence(
        record(
            ("id",),
            id=text(128),
            unit=text(32),
            project=text(256),
            period={"type": "string"},
            value=NUMBER,
            source=text(32),
            reset_at=text(64),
            budget=NUMBER,
            forecast=NUMBER,
            forecast_text=text(64),
        ),
        _LIMIT,
    ),
    limit_decision=sequence(
        record(
            ("event_id", "project_id", "project", "scope", "action", "observed"),
            event_id=text(36),
            project_id=text(128),
            project=text(256),
            scope=text(32),
            action=text(8),
            observed=NUMBER,
            meter=text(128),
            unit=text(32),
            budget=NUMBER,
            source=text(32),
            reset_at=text(64),
        ),
        _LIMIT,
    ),
    provider=sequence(
        record(("id",), id=text(128), role=text(64), status=text(32), project=text(256)), _LIMIT
    ),
)


def project_state(fold: dict) -> dict:
    run_id = fold["run_id"]
    records = fold["records"]
    run = records[run_id]["body"]
    board = fold["board"]
    if run.get("workload", run.get("operation")) not in {
        "hillclimb",
        "gepa",
        "ar-single",
        "ar-swarm",
    }:
        raise ValueError("Glyph run is outside the Hillclimb workload")
    state = {
        "run": run_id,
        "job": run_id,
        "target": run.get("target", "?"),
        "completed": board["ended"],
        "total": board["planned"],
        "status": "running" if board["running"] or board["queued"] else "unknown",
        "trials": [
            {
                "id": item_id,
                "status": item["termination"] or item["execution"] or "unknown",
            }
            for item_id, item in records.items()
            if item["kind"] == "attempt"
        ][:_LIMIT],
    }
    rows: dict[str, dict[str, dict]] = {}
    for extension in fold["extensions"]:
        namespace, _, kind = extension["kind"].partition(":")
        if namespace != "hillclimb":
            continue
        data = extension["body"]
        if kind == "state":
            status = data["status"]
            if status not in _STATES:
                raise ValueError("Unknown Hillclimb Glyph lifecycle state")
            state["status"] = status
            for metric in ("score", "heldout", "ci_low", "ci_high"):
                if metric in data:
                    state[metric] = data[metric]
        elif kind in _ROWS:
            columns = _ROWS[kind]
            primary = data[columns[0]]
            projected = {key: data[key] for key in columns if key in data}
            rows.setdefault(kind, {})[primary] = projected
    for kind, values in rows.items():
        state[kind] = list(values.values())[-_LIMIT:]
    # Carry the total from the published USD meter. Do not add different scopes or estimates.
    usd = rows.get("meter", {}).get("usd", {})
    if usd.get("unit") == "USD" and usd.get("source") == "receipt":
        state["cost_usd"] = usd.get("value")
    return state


def publish_fact(source, payload: dict) -> None:
    """Publish ``payload`` as the source's latest fact unless the gateway already holds it."""
    latest = source.gateway.send("source.snapshot", source=source.identity).get("facts", {})
    fact = latest.get("state", {}).get("fact", {})
    previous = fact.get("payload")
    if previous == payload:
        return
    if isinstance(previous, dict) and previous.get("status") == payload.get("status") == "recorded":
        prior = previous.get("watermark")
        next_watermark = payload.get("watermark")
        if prior is not None and (next_watermark is None or next_watermark <= prior):
            raise ValueError("Hillclimb operator snapshot is stale or conflicts with its watermark")
    digest = sha256(json.dumps([fact.get("id"), payload], sort_keys=True).encode()).hexdigest()
    source.fact(f"{source.job_key}-{digest[:32]}", payload)


def follow(source, endpoint: str | None) -> None:
    if not endpoint:
        raise ValueError("Hillclimb requires a Glyph run directory or producer file")
    path = Path(endpoint).resolve(strict=True)
    if source.spec.id == "hillclimb-operator" and (snapshot := read_snapshot(path)) is not None:
        source.bind_job(snapshot["run"], {"run": snapshot["run"]})
        publish_fact(source, snapshot)
        source.health(Health.STALE)
        return
    previous = None
    schema = OPERATOR_SCHEMA if source.spec.id == "hillclimb-operator" else STATE_SCHEMA
    columns = schema["properties"]
    while True:
        payload = {
            key: value
            for key, value in project_state(project(path)).items()
            if key in columns
        }
        run_id = payload["run"]
        if previous is None:
            source.bind_job(run_id, {"run": run_id})
            source.health(Health.CONNECTED)
        elif previous["run"] != run_id:
            raise ValueError("Glyph source changed its Hillclimb run identity")
        if payload != previous:
            publish_fact(source, payload)
            source.update(payload)
            previous = payload
        if payload["status"] in {"completed", "failed", "cancelled"}:
            return
        time.sleep(1)
