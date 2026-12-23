"""Accessible paired-seed view shared by local and hosted HTML artifacts."""

from __future__ import annotations

from html import escape

from .research_events import research_event


def score(value):
    return "not scored" if value is None else f"{value:g}"


def comparison(events):
    groups = {}
    for raw in events:
        event = research_event(raw)
        if event["kind"] == "experiment.paired_grade":
            pair = event["payload"]["pair"]
            key = tuple(
                pair[k] for k in ("metric", "split", "baseline_hash", "candidate_hash")
            )
            groups.setdefault(key, {})[pair["seed"]] = (pair, event["seq"])
    result = []
    for (metric, split, baseline, candidate), rows in groups.items():
        matched = [
            p["candidate"] - p["baseline"]
            for p, _ in rows.values()
            if p["candidate"] is not None and p["baseline"] is not None
        ]
        delta = f"{sum(matched) / len(matched):+.2f}" if matched else "not scored"
        result.append(
            f"<section><h2>{escape(metric)} · {escape(split)}</h2><p>{len(matched)} / {len(rows)} paired · mean change {delta}</p><details><summary>Policies</summary><p>{escape(baseline)} → {escape(candidate)}</p></details><table><thead><tr><th>Seed</th><th>Baseline</th><th>Candidate</th><th>Outcome</th></tr></thead><tbody>"
        )
        for seed, (pair, seq) in sorted(rows.items()):
            result.append(
                f'<tr><td><a href="#event-{seq}">{seed}</a></td><td>{score(pair["baseline"])}</td><td>{score(pair["candidate"])}</td><td>{escape(pair["disposition"])}</td></tr>'
            )
        result.append("</tbody></table></section>")
    return "".join(result)
