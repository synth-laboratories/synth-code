"""Generate a cold research view with durable run and event links."""

import json
from dataclasses import replace

from . import approvals
from .panels import comparison, escaped
from .redact import redact_value
from .research_events import research_event


def _decision_line(decision: approvals.Decision) -> str:
    """The terminal's decision line with its exact UTC time: an exported page is read elsewhere,
    where the terminal's local `1:05 AM` names no zone (b119ff29b made the clock local)."""
    line = replace(decision, at=None).line()
    return f"{line} · {decision.at}" if decision.at else line


def report(events):
    if not events:
        raise ValueError("empty history")
    events = [research_event(event) for event in events]
    run = events[0]["run"]
    rows = []
    targets: dict[str, str] = {}
    for event in events:
        payload = event["payload"]
        decision = approvals.decision(event, targets)
        body = _decision_line(decision) if decision else payload.get("summary")
        if event["kind"] == "experiment.paired_grade":
            pair = payload["pair"]
            score = lambda value: "not scored" if value is None else str(value)
            body = (
                f"Seed {pair['seed']} · {pair['metric']} · {pair['split']} · "
                f"{score(pair['baseline'])} → {score(pair['candidate'])} · {pair['disposition']}"
            )
        if body is None:
            body = json.dumps(redact_value(payload), ensure_ascii=False)
        refs = {"cause": event["cause"]} | {
            k: payload[k] for k in ("grade", "constraint") if k in payload
        }
        links = " ".join(
            f'<a href="#event-{v}">{k} {v}</a>'
            for k, v in refs.items()
            if type(v) is int and v > 0
        )
        seq = escaped(event["seq"])
        rows.append(
            f'<article id="event-{seq}"><header>{seq} · {escaped(event["kind"])}</header>'
            f"<p>{escaped(body)}</p>{links}</article>"
        )
    visual = events[-1]["payload"].get("visual")
    if visual == "measurement_status":
        counts = {}
        for e in events:
            if e["kind"] == "experiment.paired_grade":
                state = e["payload"]["pair"]["disposition"]
                counts[state] = counts.get(state, 0) + 1
        overview = (
            "<section><h2>Measurements</h2><dl>"
            + "".join(
                f"<dt>{escaped(k)}</dt><dd>{v}</dd>"
                for k, v in sorted(counts.items())
            )
            + "</dl></section>"
        )
    elif visual == "decision_note":
        chosen = events[-1]["payload"]
        choice = escaped(chosen.get("choice") or "Review recommendation")
        grade = escaped(chosen.get("grade", 0))
        overview = (
            f"<section><h2>Decision</h2><p>{choice}</p>"
            f'<a href="#event-{grade}">Grade {grade}</a></section>'
        )
    else:
        overview = comparison(events)
    escaped_run = escaped(run)
    return (
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'\">"
        "<style>body{font:16px system-ui;max-width:62rem;margin:3rem auto;padding:1rem;background:#171614;color:#eee}"
        "table{border-collapse:collapse;font-variant-numeric:tabular-nums}td,th{padding:.35rem .8rem;text-align:left}article{padding:1rem 0;border-top:1px solid #59534d;overflow-wrap:anywhere}header{font:14px monospace}"
        "a{color:#ffac75;margin-right:1em}article:target{border-left:4px solid #fd6600;padding-left:1em}</style>"
        f"<title>Run {escaped_run}</title><h1>Run {escaped_run}</h1>"
        + overview
        + "".join(rows)
    )
