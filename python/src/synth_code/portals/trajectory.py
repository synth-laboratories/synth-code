"""Owner-only timeline projection. Stable cursors select a committed prefix."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from ..history import events
from ..history_wire import message_text, shown_input
from ..redact import redact
from ..side_quiet import is_quiet_side_message
from ..synth_extra import SynthExtraMissing
from . import Portal

if TYPE_CHECKING:
    from synth_containers.tracing.trajectory import Journal

__all__ = ["document", "export", "mount", "open_source", "project", "sync", "view"]


def project(journal: Journal, records, *, client=None, portal_name=None):
    """Project a prefix, including only owner-visible text and tool identifiers."""
    from synth_containers.tracing.trajectory import NS, event

    pending = {}
    for old in journal.rows():
        e = old["event"]
        for action in e.get("step", {}).get("actions", []):
            pending[action["extensions"][NS]["call_id"]] = action["action_id"]
        if "action" in e:
            pending.pop(e["extensions"][NS]["fields"]["call_id"])
    for row in records:
        kind, p, at = row["kind"], row["payload"], row["at"]
        fields = {"journal_sequence": row["seq"]}
        result = None
        role = "system"
        text = ""
        actions = []
        metrics = None
        if kind == "run.started":
            if portal_name:
                fields["portal_filter"] = portal_name
            fields["coverage"] = "visible messages, tool names, output digests and portal changes"
        elif kind == "portal.changed" and p.get("change") == "document":
            if portal_name and p["name"] != portal_name:
                continue
            fields.update(name=p["name"], revision=p["revision"])
            if client:
                version = Portal(client, p["name"]).inspect(p["revision"])
                fields["document_digest"] = version["digest"]
            text = f"{p['name']} · r{p['revision']}"
        elif portal_name:
            continue
        elif kind == "input.received":
            role, text = "user", shown_input(p)
        elif kind == "message.completed" and not is_quiet_side_message(p):
            role, text = "agent", message_text(client, p)
        elif kind == "step.answered":
            role = "agent"
            usage = p.get("receipt", {}).get("usage") or {}
            metrics = {k: usage[k] for k in ("input_tokens", "output_tokens") if k in usage}
            for source_key, detail_key, target_key in [
                ("input_tokens_details", "cached_tokens", "cache_read_tokens"),
                ("input_tokens_details", "cache_write_tokens", "cache_write_tokens"),
                ("output_tokens_details", "reasoning_tokens", "reasoning_tokens"),
            ]:
                detail = usage.get(source_key) or {}
                if detail_key in detail:
                    metrics[target_key] = detail[detail_key]
            for call in p.get("function_calls", []):
                if call["call_id"] in pending:
                    raise ValueError("Ambiguous active tool call")
                pending[call["call_id"]] = f"{row['seq']}-{call['call_id']}"
                actions.append(
                    {
                        "arguments": {},
                        "name": call["name"],
                        "action_id": f"{row['seq']}-{call['call_id']}",
                        "extensions": {NS: {"call_id": call["call_id"], "arguments_omitted": True}},
                    }
                )
        elif kind == "tool.settled":
            fields.update(call_id=p["call_id"], output_digest=p["output_digest"])
            if p["call_id"] in pending:
                result = {
                    "action_id": pending.pop(p["call_id"]),
                    "output": [{"text": "Output digest " + p["output_digest"]}],
                }
            else:
                fields["uncorrelated"] = True
        elif kind == "turn.finished":
            fields["outcome"] = p["outcome"]["kind"]
        else:
            continue
        record = event(
            journal.run,
            journal.head + 1,
            at,
            kind,
            actor="synth-code",
            text=redact(text)[0],
            source=role,
            actions=tuple(actions),
            metrics=metrics or None,
            fields=fields,
            identity=str(row["seq"]),
        )
        if result:
            del record["event"]["step"]
            record["event"]["action"] = result
        journal.append(record)


def sync(client, journal: Journal, *, portal_name=None):
    from synth_containers.tracing.trajectory import NS

    if client.viewer is not None or client.run != journal.run:
        raise ValueError("Requires the source owner")
    after = 0
    if journal.head:
        initial = next(journal.rows(0, 1))["event"]["extensions"][NS]["fields"]
        if initial.get("portal_filter") != portal_name:
            raise ValueError("Projection filter changed")
        last = next(journal.rows(journal.head - 1))["event"]
        after = last["extensions"][NS]["fields"]["journal_sequence"]
    end = client.snapshot()["cursor"]
    if end < after:
        raise ValueError("Source cursor reset")
    if end > after:
        project(
            journal, events(client, after=after, until=end), client=client, portal_name=portal_name
        )
    return journal.head


def export(client, format_name):
    try:
        from synth_containers.tracing.adapters.atif_v2 import consolidated
        from synth_containers.tracing.trajectory import Journal
    except ModuleNotFoundError as error:
        raise SynthExtraMissing(f"export --format {format_name}", extra="trajectories", module="synth_containers") from error

    with tempfile.TemporaryDirectory() as root:
        j = Journal(Path(root) / "projection.db", client.run)
        try:
            sync(client, j)
            data = j.events()
            return consolidated(data) if format_name == "atif-v2" else data
        finally:
            j.close()


def duration(seconds):
    if seconds is None:
        return "—"
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes // 60:02}:{minutes % 60:02}:{seconds:02}"


def safe(s):
    return " ".join("".join(ch if ch.isprintable() else " " for ch in s).split())


def view(journal: Journal, through: int, now=None):
    from synth_containers.tracing.trajectory import NS, instant

    clock = journal.clock(through, now)
    rows = list(journal.rows(through=through))
    start = instant(rows[0]["event"]["timestamp"])
    last = rows[-1]["event"]["timestamp"]
    notes = list(journal.notes(through, now if now and through == journal.head else last))
    timeline = [["Elapsed", "Activity", "Ref"]]
    actors = set()
    actions = []
    evidence = []
    parent = None
    tokens = 0
    measured = False
    for r in rows:
        e = r["event"]
        meta = e["extensions"][NS]
        if "parent_trajectory_id" in e.get("trajectory", {}):
            parent = e["trajectory"]
        actors.add(meta["actor"])
        fields = meta["fields"]
        step = e.get("step", {})
        elapsed = duration((instant(e["timestamp"]) - start).total_seconds())
        timeline.append([elapsed, safe(meta["kind"])[:40], str(e["seq"])])
        for act in step.get("actions", []):
            actions.append([elapsed, safe(act["name"])[:50], str(e["seq"])])
        if "metrics" in step:
            usage = step["metrics"]
            if "input_tokens" in usage and "output_tokens" in usage:
                measured = True
                tokens += usage["input_tokens"] + usage["output_tokens"]
        for key in ("document_digest", "artifact_sha256", "output_digest", "digest"):
            if fields.get(key):
                evidence.append([str(e["seq"]), key, safe(fields[key])[:16]])
    header = {
        "kind": "table",
        "label": "Execution",
        "rows": [
            ["Status", "Elapsed", "Active", "Remaining"],
            [
                ("Snapshot" if clock.status == "running" and not now else clock.status),
                duration(clock.elapsed),
                duration(clock.active),
                duration(clock.remaining),
            ],
        ],
    }
    blocks = [header]
    if notes:
        note = notes[-1]
        blocks.append(
            {
                "kind": "text",
                "label": f"Observation · {safe(note['author'])[:40]} · #{note['through']}",
                "value": safe(note["text"])[:560],
            }
        )
    blocks.append({"kind": "table", "label": "Timeline", "rows": timeline[:1] + timeline[1:][-6:]})
    detail = [
        {"kind": "text", "label": "Agents", "value": ", ".join(sorted(map(safe, actors)))[:180]},
        {
            "kind": "metric",
            "label": "Recorded tokens",
            "value": str(tokens) if measured else "Unavailable",
        },
        {"kind": "text", "label": "Last checkpoint", "value": duration(clock.last_checkpoint)},
    ]
    if parent:
        detail.append(
            {
                "kind": "text",
                "label": "Parent",
                "value": safe(parent["parent_reason"] + " · " + parent["parent_trajectory_id"])[
                    :180
                ],
            }
        )
    pages = [
        {"id": "timeline", "name": "Timeline", "blocks": blocks},
        {"id": "resources", "name": "Resources", "blocks": detail},
    ]
    for key, title, columns, items in [
        ("tools", "Tools", ["Elapsed", "Tool", "Ref"], actions),
        ("evidence", "Evidence", ["Ref", "Source", "SHA-256 prefix"], evidence),
    ]:
        if items:
            pages.append(
                {
                    "id": key,
                    "name": title,
                    "blocks": [
                        {
                            "kind": "table",
                            "label": f"{title} · latest {min(10, len(items))} of {len(items)}",
                            "rows": [columns] + items[-10:],
                        }
                    ],
                }
            )
    return {
        "schema": "synth.portal/1",
        "title": safe(journal.run)[:60] + " · " + str(through),
        "pages": pages,
    }


def document(journal, through, now=None):
    doc = view(journal, through, now)
    if len(json.dumps(doc, ensure_ascii=False).encode()) > 24576:
        raise ValueError("Portal document exceeds the host budget")
    return doc


def mount(portal, journal, through, base):
    doc = document(journal, through)
    mutation = hashlib.sha256(
        json.dumps([portal.name, base, doc], sort_keys=True).encode()
    ).hexdigest()[:32]
    return portal.put(doc, base, mutation)


def import_steps(doc, cache):
    """Index a single portable trajectory. Never invent missing wall times."""
    import atif
    from synth_containers.tracing.trajectory import Journal, event

    if isinstance(doc, atif.v2.documents.AtifEventsDocument):
        doc = atif.consolidate(doc)
    if len(doc.trajectories) != 1:
        raise ValueError("Select a single trajectory before importing this session")
    item = doc.trajectories[0]
    t = item.trajectory
    if not t.start_time or any(not s.start_time for s in item.steps):
        raise ValueError("Portable timeline requires observed timestamps")
    j = Journal(cache, item.trajectory_id)
    try:
        actor = t.agent.name
        j.append(
            event(
                j.run,
                1,
                t.start_time,
                "start",
                actor=actor,
                fields={"coverage": "consolidated step metadata", "parent": t.parent_trajectory_id},
            )
        )
        for step in item.steps:
            fields = {"original_step": step.step_id}
            actions = tuple({"action_id": act.action_id, "name": act.name} for act in step.actions)
            metrics = None
            if step.metrics:
                metrics = step.metrics.model_dump(
                    mode="json",
                    exclude_none=True,
                    include={
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "reasoning_tokens",
                        "cost_usd",
                    },
                )
            j.append(
                event(
                    j.run,
                    j.head + 1,
                    step.start_time,
                    "step." + str(step.source),
                    actor=actor,
                    fields=fields,
                    actions=actions,
                    metrics=metrics,
                    source="system",
                )
            )
        if t.end_time and t.status and t.status != "running":
            j.append(event(j.run, j.head + 1, t.end_time, "terminal", actor=actor, status=t.status))
        return j
    except BaseException:
        j.close()
        raise


def open_source(path, cache):
    """Prefer original event cursors. Portable inputs use consolidated step order."""
    from synth_containers.tracing.adapters.atif_v2 import read_archive, validated
    from synth_containers.tracing.trajectory import NS, Journal, Observation

    if path.stat().st_size > 96 << 20:
        raise ValueError("Import size limit")
    raw = path.read_bytes()
    if path.name.endswith(".tar.zst"):
        files = read_archive(raw)
        raw = files.get("atif-e.jsonl", files["atif.jsonl"])
    doc = validated(raw)
    records = [json.loads(line) for line in raw.splitlines()][1:]
    if not records:
        raise ValueError("Empty stream")

    if NS not in records[0].get("event", {}).get("extensions", {}):
        return import_steps(doc, cache)
    j = Journal(cache, records[0]["trajectory_id"])
    try:
        for row in records:
            if row["type"] == "event":
                j.append(row)
            elif (
                row["type"] == "extension"
                and row["extension"]["namespace"] == NS + ".observation"
                and row["trajectory_id"] == j.run
            ):
                item = row["extension"]["data"]
                actual = j.observe(
                    item["through"],
                    Observation(
                        item["author"],
                        item["text"],
                        tuple(item["evidence"]),
                        item["at"],
                        item["supersedes"],
                    ),
                )
                if actual != item["id"]:
                    raise ValueError("Observation identity mismatch")
            else:
                raise ValueError("Unsupported timeline profile")
        return j
    except BaseException:
        j.close()
        raise


def timeline(portal, path, through, base, *, follow=False):
    """Follow the private cache, coalescing writes at the reader's polling rate."""
    import time

    from synth_containers.tracing.trajectory import Journal

    if follow and through is not None:
        raise ValueError("Live mode cannot fix a historical cursor")
    with tempfile.TemporaryDirectory() as root:
        if follow:
            journal = Journal.reader(path)
            journal.db.rollback()
        else:
            journal = open_source(path, Path(root) / "journal")
        try:
            prev = None
            while True:
                n = through if through is not None else journal.head
                if n and prev != n:
                    result = mount(portal, journal, n, base)
                    base = result["revision"]
                    print(json.dumps(dict(through=n, **result)), flush=True)
                    prev = n
                if not follow or (
                    n and journal.clock(n).status in ("failed", "completed", "cancelled")
                ):
                    return
                time.sleep(1)
        finally:
            journal.close()
