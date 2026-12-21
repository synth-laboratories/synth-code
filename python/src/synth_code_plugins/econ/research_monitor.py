"""Econ pack views over private, attributed research snapshots."""

from __future__ import annotations

from synth_code.portals.trajectory import document, duration, safe

from .network_creation import explain

__all__ = ["overview", "research"]


def research(journal, through, now=None):
    from synth_containers.tracing.trajectory import NS, instant

    doc = document(journal, through, now)
    doc["title"] = journal.run.partition("__")[0].upper() + " · Research"
    timeline = doc["pages"][0]
    timeline["name"] = "Research"
    checkpoint = next(journal.rows(through - 1, through))["event"]
    notes = list(journal.notes(through, checkpoint["timestamp"]))
    if notes and notes[-1]["author"] == "report-extract/2":
        note = notes[-1]
        label, statement, outline = note["text"].split("\n", 2)
        summary = (
            [
                {
                    "kind": "text",
                    "label": safe(label) + " · #" + str(note["through"]),
                    "value": safe(statement),
                }
            ]
            if statement
            else []
        )
        if outline:
            summary.append(
                {
                    "kind": "text",
                    "label": "Argument" if statement else safe(label),
                    "value": safe(outline),
                }
            )
        if summary:
            timeline["blocks"][1:2] = summary
    timeline["blocks"][0]["rows"][0][0] = "Run"
    stamps = [["Elapsed", "Draft", "Digest"]]
    digests = []
    marks = []
    active = 0.0
    first = next(journal.rows(through=1))["event"]
    start = instant(first["timestamp"])
    budget = first["extensions"][NS]["fields"].get("budget_seconds")
    previous = None
    paused = False
    for row in journal.rows(through=through):
        e = row["event"]
        meta = e["extensions"][NS]
        at = instant(e["timestamp"])
        if previous is not None and not paused:
            active += (at - previous).total_seconds()
        previous = at
        if meta["kind"] in ("resume", "pause"):
            paused = meta["kind"] == "pause"
        if meta["kind"] != "checkpoint":
            continue
        fields = meta["fields"]
        marks.append(active)
        digests.append(fields["artifact_sha256"])
        if len(stamps) == 13:
            del stamps[1]
        stamps.append(
            [
                duration((at - start).total_seconds()),
                str(fields["draft"]),
                fields["artifact_sha256"][:12],
            ]
        )
    if len(stamps) > 1:
        doc["pages"].append(
            {
                "id": "drafts",
                "name": "Drafts",
                "blocks": [
                    {
                        "kind": "table",
                        "label": "Research checkpoints",
                        "rows": stamps,
                    }
                ],
            }
        )
    if journal.run == "fe-192__C7kAKQv":
        explain(doc, digests)
    clock = journal.clock(through, now)
    if budget is not None:
        total = budget
        used = min(32, int(32 * clock.active / total))
        bar = list("━" * used + "─" * (32 - used))
        for mark in marks:
            bar[min(31, int(32 * mark / total))] = "◆"
        timeline["blocks"][0]["label"] = (
            f"Budget · {min(1, clock.active / total):.0%}   {''.join(bar)}"
        )
    return doc


def overview(sources):
    if not 1 <= len(sources) <= 12:
        raise ValueError("Expected one to twelve runs")
    rows = [["Problem", "State", "Elapsed", "Remaining", "Last draft"]]
    for j, cursor in sources:
        clock = j.clock(cursor)
        rows.append(
            [
                safe(j.run.partition("__")[0]).upper()[:20],
                clock.status,
                duration(clock.elapsed),
                duration(clock.remaining),
                duration(clock.last_checkpoint),
            ]
        )
    return {
        "schema": "synth.portal/1",
        "title": "Research",
        "pages": [
            {
                "id": "runs",
                "name": "Runs",
                "blocks": [{"kind": "table", "label": "Discovery", "rows": rows}],
            }
        ],
    }


if __name__ == "__main__":
    from synth_code.portals.trajectory_host import main

    main(render=research)
