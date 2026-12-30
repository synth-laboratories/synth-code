"""The closed steps before the live desktop frame. These rows never issue actions.

Read the same cursor-bound display pages as the terminal. A client opening a
detached journal has no runtime, so it can read a bounded, read-only slice.
Keep controls and private worker traffic out of both paths.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
import time
from collections.abc import Collection, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

from .. import research_comparison, run_plan
from ..cells import sanitize_text
from ..context_checkpoint import CheckpointSizes, checkpoint_text
from ..limits import LIMITS
from ..redact import redact
from ..renderer_events import EventKind
from . import desktop_branch
from .desktop_agents import NOTICE_KINDS
from .desktop_tools import CallState, CommandFinding, ToolCall, ToolRows

_PAGES = 8
_ROWS = 800
_KINDS = (
    "input.received", "input.queued", "input.withdrawn", "input.steered", "input.admitted", "input.quarantined",
    "input.not_delivered", "turn.steer_refused", "provider.paused", "message.completed", "agent.message", "turn.reserved",
    "step.checkpoint_requested", "step.checkpoint_applied", "step.checkpoint_written", "context.checkpoint", "step.closed",
    "agent.ui.changed", "step.answered", "tool.started", "tool.finished", *desktop_branch.KINDS,
    *sorted(run_plan.KINDS), *research_comparison.KINDS, *sorted(NOTICE_KINDS),
)


# Preserve at least 180 live events. Moving the boundary in groups of 20
# keeps all 180–199 in four normal 50-row RPCs and avoids decoding up to
# eight unchanging history pages on every step of a running experiment.
_RECENT = 180
_STRIDE = 20


def live_start(cursor: int) -> int:
    return max(0, cursor - _RECENT) // _STRIDE * _STRIDE


class _LiveEvents(NamedTuple):
    owner: Any
    connection: object
    run: str
    epoch: str
    recipients: frozenset[str]
    cursor: int
    packet: bytes


def live_events(local: Any, epoch: str, cursor: int, recipients: Collection[str]) -> list[dict[str, Any]]:
    """Keep one immutable window of committed events per connected owner.

    A provider pulse can change the live display without appending to the journal.
    Only the append-only events are reusable. Each frame still reads the session,
    active turns, authorization, stream, approvals and other live projections.
    """
    client = local.client
    connection = getattr(client, "event_connection", None)
    if getattr(client, "viewer", None) is not None:
        raise ValueError("desktop_owner_required")
    start = live_start(cursor)
    run, roles = client.run, frozenset(recipients)
    kept: _LiveEvents | None = getattr(local, "desktop_events", None)
    after, rows = start, []
    if (kept and connection is not None and kept.owner is client and kept.connection is connection
            and kept.run == run and kept.epoch == epoch and kept.recipients == roles
            and start < kept.cursor <= cursor):
        rows = json.loads(kept.packet)
        if kept.cursor == cursor:
            return rows
        rows = [row for row in rows if row["seq"] > start]
        after = kept.cursor
    if kept:
        local.desktop_events = None
    for _ in range(12):
        if after >= cursor:
            break
        page = client.page(after)
        if not page or page[0]["seq"] > cursor:
            raise ValueError("desktop_history_changed")
        for event in page:
            if event["seq"] > cursor:
                break
            if event["seq"] <= after:
                raise ValueError("event_cursor_stalled")
            after = event["seq"]
            rows.append(event)
    if (after != cursor or client is not local.client or client.run != run
            or getattr(client, "viewer", None) is not None or connection is not getattr(client, "event_connection", None)):
        raise ValueError("desktop_history_changed")
    if connection is not None and rows:
        # A downstream projection may edit nested values. Keep a private, bounded
        # snapshot rather than holding the mutable objects used by a prior frame.
        packet = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
        if len(packet) <= LIMITS.transport_response_bytes_max:
            local.desktop_events = _LiveEvents(client, connection, run, epoch, roles, cursor, packet)
    return rows


_RECENT_RESULTS = 3


class _Measurements(NamedTuple):
    owner: Any
    connection: object
    run: str
    epoch: str
    cursor: int
    packet: bytes


def _measurement_sequences(client: Any, cursor: int) -> list[int]:
    """Only seek here. The connected owner still reads and validates each event."""
    journal = Path(client.state).resolve() / "journal.sqlite"
    sql = "SELECT seq FROM events WHERE run=? AND kind=? AND seq<=? ORDER BY seq DESC LIMIT ?"
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.03)) as db:
        deadline = time.monotonic() + 0.05
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
        return [seq for (seq,) in db.execute(sql, (client.run, research_comparison.KIND, cursor, _RECENT_RESULTS))]


def earlier_results(local: Any, epoch: str, cursor: int, events: list[dict[str, Any]],
                    visible: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the last three measurements reachable when the live transcript rolls past them."""
    client = local.client
    connection = getattr(client, "event_connection", None)
    if connection is None or getattr(client, "viewer", None) is not None or not getattr(client, "state", None):
        local.desktop_measurements = None
        return []
    shown = {row["seq"]: row for row in visible if "comparison" in row}
    if len(shown) >= _RECENT_RESULTS:
        local.desktop_measurements = None
        return []
    run = client.run
    prior: _Measurements | None = getattr(local, "desktop_measurements", None)
    if (prior and prior.owner is client and prior.connection is connection and prior.run == run
            and prior.epoch == epoch and live_start(cursor) <= prior.cursor <= cursor
            and not any(e["kind"] == research_comparison.KIND and e["seq"] > prior.cursor for e in events)):
        measured = json.loads(prior.packet)
        local.desktop_measurements = prior._replace(cursor=cursor)
    else:
        local.desktop_measurements = None
        try:
            measured = []
            for seq in reversed(_measurement_sequences(client, cursor)):
                if seq in shown:
                    measured.append(shown[seq])
                    continue
                event = client.event(seq)
                if (event.get("run") != run or event.get("seq") != seq
                        or event.get("kind") != research_comparison.KIND):
                    return []
                source = comparison_sources([event], client=client).get(seq)
                if row := research_comparison.item(event, source=source):
                    measured.append(row)
        except (sqlite3.Error, OSError, ValueError):
            # A busy journal or an unavailable event must not block reading the live thread.
            return []
        if (local.client is not client or client.run != run or client.event_connection is not connection
                or client.viewer is not None):
            return []
        packet = json.dumps(measured, ensure_ascii=False, separators=(",", ":")).encode()
        if len(packet) <= 65_536:
            local.desktop_measurements = _Measurements(client, connection, run, epoch, cursor, packet)
        else:
            return []
    first = min(shown, default=cursor + 1)
    return [row for row in measured if row["seq"] < first]


class EarlierMessages(NamedTuple):
    key: tuple[str, str, int, int]
    messages: list[dict[str, Any]]
    events: tuple[dict[str, Any], ...]
    calls: dict[int, ToolCall]
    notes: set[int]
    recipients: frozenset[str]
    has_earlier: bool
    client: Any
    viewer: str | None
    connection: object | None

    def matches(self, client: Any, epoch: str, cursor: int, before: int, recipients: Collection[str]) -> bool:
        run, previous_epoch, at, end = self.key
        if (client is not self.client or run != client.run or previous_epoch != epoch or end != before
                or self.connection is not getattr(client, "event_connection", None)
                or self.recipients != frozenset(recipients) or self.viewer != getattr(client, "viewer", None)):
            return False
        if at == cursor:
            return True
        # Only the owner uses the closed prefix across advances. Rebuild on rewind,
        # a connection change or a different boundary. Live controls always refresh.
        return (self.viewer is None and 0 < cursor - at < _STRIDE
                and live_start(cursor) == live_start(at) == before - 1
                and all(call.state is not CallState.RUNNING for call in self.calls.values()))


class DisplayRows(list[dict[str, Any]]):
    """The live thread holds a tail. The full conversation remains readable in the journal."""

    has_earlier = False


def _detached(client: Any, before: int) -> DisplayRows:
    journal = Path(client.state).resolve() / "journal.sqlite"
    sql = (
        "SELECT e.seq, e.kind, e.payload, t.at, r.id, e.cause FROM events e "
        "LEFT JOIN event_time t ON t.run=e.run AND t.seq=e.seq "
        "LEFT JOIN turns r ON r.run=e.run AND r.cause=e.cause "
        f"WHERE e.run=? AND e.seq<? AND e.kind IN ({','.join('?' * len(_KINDS))}) ORDER BY e.seq DESC LIMIT ?"
    )
    rows = DisplayRows()
    try:
        with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.5)) as db:
            for seq, kind, raw, at, turn, cause in db.execute(sql, (client.run, before, *_KINDS, _ROWS + 1)):
                if len(rows) == _ROWS:
                    rows.has_earlier = True
                    break
                data = json.loads(raw)
                rows.append({"seq": seq, "kind": kind, "payload": data, "at": at, "turn": data.get("turn") or turn,
                             "cause": cause, "actor": data.get("actor") or data.get("role") or data.get("from")})
            # Steps cause checklist revisions and results. Only the recorded turn
            # tells us which revisions belong together and which command ran.
            measured = any(row["kind"] in research_comparison.KINDS for row in rows)
            kinds = {"plan.updated"}
            if measured:
                kinds.update((*research_comparison.KINDS, "step.answered"))
            selected = {row["seq"]: row for row in rows if row["kind"] in kinds}
            # Older plan-only journals can lack attribution. Keep those rows distinct.
            if selected and (measured or db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='fact_metadata'"
            ).fetchone()):
                query = ("SELECT seq, turn, actor FROM fact_metadata WHERE run=? "
                         f"AND seq IN ({','.join('?' * len(selected))})")
                for seq, turn, actor in db.execute(query, (client.run, *selected)):
                    if turn and selected[seq]["kind"] == "plan.updated":
                        selected[seq]["turn"] = turn
                    elif turn and actor:
                        selected[seq].update(turn=turn, actor_ref=json.loads(actor))
    except (sqlite3.Error, ValueError) as exc:
        raise ValueError("desktop_history_unreadable") from exc
    rows.reverse()
    return rows


# Most gaps between two transcript blocks are only a handful of events.
# For a long gap, check for desktop-only rows before skipping thousands of wakes.
_SEEK_KINDS = (
    "input.received", "input.withdrawn", "input.admitted", "input.steered", "message.completed",
    "agent.message", "tool.started", "tool.finished", "step.checkpoint_written", "context.checkpoint",
    *desktop_branch.KINDS, *sorted(run_plan.KINDS), *research_comparison.KINDS, *sorted(NOTICE_KINDS),
)


def _previous(client: Any, history: dict[str, Any], state: dict[str, Any]) -> int | None:
    """Seek by sequence only. The pinned page still supplies every displayed byte."""
    from ..client import previous_display_page

    bound = history["before"]
    target = previous_display_page(history, state)
    if target is not None and bound - target < 100:
        return bound
    folder = getattr(client, "state", None)
    if not folder or getattr(client, "viewer", None) is not None:
        return bound
    sql = (
        "SELECT seq FROM events WHERE run=? AND seq>=? AND seq<? "
        f"AND kind IN ({','.join('?' * len(_SEEK_KINDS))}) ORDER BY seq DESC LIMIT 1"
    )
    try:
        journal = Path(folder).resolve() / "journal.sqlite"
        with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.03)) as db:
            deadline = time.monotonic() + 0.05
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
            found = db.execute(sql, (client.run, target or 1, bound, *_SEEK_KINDS)).fetchone()
    except (OSError, sqlite3.Error):
        # A detached or busy journal cannot establish a quiet gap. Read the normal page.
        return bound
    return found[0] + 1 if found else target


def _at_cursor(page: list[dict[str, Any]], transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A call can end after the page boundary. Its anchored block has the outcome at this cursor."""
    finished = {block["seq"]: block for block in transcript if block["kind"] == "tool" and block.get("finish")}
    if not finished:
        return page
    resolved = []
    for row in page:
        if row["kind"] == "tool.started" and (block := finished.get(row["seq"])):
            if block["turn"] != row.get("turn") or block["tool_id"] != row["payload"]["tool_id"]:
                raise ValueError("desktop_history_changed")
            change = {"cursor": row["seq"], "display": True, "upsert": block}
            row = {**row, "history_change": change}
        resolved.append(row)
    return resolved


def display_rows(client: Any, cursor: int, before: int) -> DisplayRows:
    if not hasattr(client, "history_page"):
        return _detached(client, min(cursor + 1, before))
    rows = DisplayRows()
    for _ in range(_PAGES):
        history, state = client.history_page(at=cursor, before=before)
        # The terminal can skip to the previous text or tool anchor. The desktop also
        # draws plans, results and checkpoints in the gap, even ahead of the first anchor.
        previous = history.get("before")
        page = history["rows"]
        if (history["cursor"] != cursor
                or previous is not None and (type(previous) is not int or not 0 < previous < before)
                or any(row["seq"] >= before or row["seq"] > cursor for row in page)):
            raise ValueError("desktop_history_changed")
        rows[:0] = _at_cursor(page, history.get("transcript", []))
        if previous is None:
            break
        earlier = _previous(client, history, state)
        if earlier is None:
            break
        before = earlier
    else:
        rows.has_earlier = True
    return rows


def _plain(text: str) -> str:
    return redact(sanitize_text(text, expand_tabs=False))[0]


def _source_text(raw: object) -> str | None:
    """Render argument boundaries faithfully. Redact before clipping a long program."""
    try:
        args = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(args, dict):
        return None
    argv, command = args.get("argv"), args.get("command")
    if isinstance(argv, list) and argv and all(isinstance(arg, str) for arg in argv):
        text = shlex.join([_plain(arg) for arg in argv])
    elif isinstance(command, str) and command.strip():
        text = command
    else:
        return None
    cwd = args.get("cwd")
    if isinstance(cwd, str) and cwd not in ("", "."):
        text = f"(cd {shlex.quote(_plain(cwd))} &&\n{text}\n)"
    clean = _plain(text)
    return clean if len(clean) <= 4000 else clean[:3999] + "…"


def command_preview(client: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Read one settled Core command for an expanded row. Never read files or return tool output."""
    if getattr(client, "viewer", None) is not None:
        raise ValueError("desktop_owner_required")
    seq, turn = args.get("seq"), args.get("turn")
    if (set(args) != {"epoch", "seq", "turn"} or type(seq) is not int or not 0 < seq < 2**63
            or not isinstance(turn, str) or not 0 < len(turn) <= 256):
        raise ValueError("invalid_arguments")
    query = """
        SELECT c.arguments FROM events e
        JOIN fact_metadata m USING (run,seq)
        JOIN turns t ON t.run=m.run AND t.id=m.turn AND t.role='core'
        JOIN turn_step_calls c ON c.run=m.run AND c.turn=m.turn
          AND c.call_id=json_extract(e.payload,'$.tool_id')
        WHERE e.run=? AND e.seq=? AND m.turn=? AND e.kind='tool.started'
          AND json_extract(e.payload,'$.role')='core' AND json_extract(e.payload,'$.target')='command_run'
          AND c.name='command_run' AND c.state='settled' AND json_extract(c.output,'$.status')='complete'
        LIMIT 2
    """
    journal = Path(client.state).resolve() / "journal.sqlite"
    try:
        with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.2)) as db:
            rows = db.execute(query, (client.run, seq, turn)).fetchall()
    except (sqlite3.Error, OSError) as exc:
        raise ValueError("command_unavailable") from exc
    if len(rows) != 1 or not (text := _source_text(rows[0][0])):
        raise ValueError("command_unavailable")
    return {"seq": seq, "turn": turn, "preview": text}


def _retained_sources(client: Any, missing: list[dict[str, Any]]) -> dict[int, str]:
    """A history page omits step.answered. Read only the exact owner's settled
    command for this job. Never fetch a model message or a provider receipt.
    """
    state = getattr(client, "state", None)
    if not state or not missing or getattr(client, "viewer", None) is not None:
        return {}
    journal = Path(state).resolve() / "journal.sqlite"
    sql = (
        "SELECT c.arguments FROM turn_steps s JOIN turn_step_calls c USING (run, turn, step) "
        "WHERE s.run=? AND s.turn=? AND s.answered_seq=? AND c.name='command_run' AND c.state='settled' "
        "AND json_extract(c.output,'$.output.job')=? LIMIT 2"
    )
    found = {}
    try:
        with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.2)) as db:
            for row in missing:
                job = row["payload"].get("job")
                if not isinstance(job, str) or not job:
                    continue
                args = db.execute(sql, (client.run, row["turn"], row["cause"], job)).fetchall()
                if len(args) == 1 and (text := _source_text(args[0][0])):
                    found[row["seq"]] = text
    except (sqlite3.Error, OSError):
        # Read-only exports and archived projects may have summaries alone.
        return {}
    return found


def comparison_sources(rows: list[dict[str, Any]], *, client: Any = None) -> dict[int, str]:
    """Use the retained step and the existing redaction policy. Never guess between parallel calls."""
    if getattr(client, "viewer", None) is not None:
        return {}
    samples = [row for row in rows if row["kind"] == research_comparison.KIND and row.get("turn")
               and row.get("cause") and isinstance(row.get("payload"), dict)]
    wanted = {(row["turn"], row["cause"]): row["seq"] for row in samples}
    sources = {}
    if not wanted:
        return sources
    for step in rows:
        seq = wanted.get((step.get("turn"), step["seq"]))
        if not seq or step["kind"] != "step.answered":
            continue
        calls = [call for call in step["payload"].get("function_calls") or ()
                 if isinstance(call, dict) and call.get("name") == "command_run"]
        if len(calls) == 1 and (detail := _source_text(calls[0].get("arguments"))):
            sources[seq] = detail
    sources.update(_retained_sources(client, [row for row in samples if row["seq"] not in sources]))
    return sources


def steps(rows: list[dict[str, Any]], limit: int, *, client: Any = None) -> tuple[dict[int, dict[str, Any]], dict[int, ToolCall], set[int]]:
    """Match calls by turn and ID. Only a journal's own completion can close a step."""
    from .cli import _tool_call_preview

    tools, sizes = ToolRows(), CheckpointSizes()
    starts: dict[tuple[str | None, str], int] = {}
    previews, items, notes = {}, {}, set()
    reported = {row.get("turn") for row in rows if row["kind"] == "plan.updated"}
    for event in rows:
        seq, kind, turn, data = event["seq"], event["kind"], event.get("turn"), event["payload"]
        if (data.get("role") or event.get("actor")) not in (None, "", "core"):
            continue
        if kind.startswith("step."):
            sizes.observe(event)
        if kind == EventKind.CHECKPOINT_WRITTEN:
            notes.add(seq)
            items[seq] = {"seq": seq, "turn": turn, "recipient": "core", "role": "activity",
                          "call": CallState.ENDED.value, "output": checkpoint_text(data)}
        elif kind == "step.answered":
            owner = getattr(client, "viewer", None) is None
            if owner:
                tools.earlier_arguments(event)
            for call in data.get("function_calls") or ():
                if isinstance(call, dict) and call.get("call_id") and call.get("name") != "command_run":
                    previews[turn, call["call_id"]] = _tool_call_preview(call.get("name"), call.get("arguments"))
        elif kind == "tool.started":
            tools.record_start({**event, "payload": {"kind": "?", **data}})
            starts[turn, data["tool_id"]] = seq
        elif kind == "tool.finished" and (turn, data["tool_id"]) in starts:
            if data.get("replaced_by"):
                tools.superseded(turn, data["tool_id"], data.get("path"))
            else:
                tools.record_finish({**event, "payload": {"preview": [], "omitted_lines": 0, **data}})
    for seq in notes:
        items[seq]["text"] = sizes.label(seq)
    calls = {}
    for key, call in tools.settled(client).items():
        turn, _ = key
        target = call.start.target
        if turn in reported and target in ("update_plan", "synth_agents/update_plan") and call.state is CallState.ENDED:
            continue
        seq = starts[key]
        calls[seq] = call
        item = {"seq": seq, "turn": turn, "recipient": "core", "role": "activity", **call.row().to_wire()}
        if target == "command_run" and not call.superseded and (command := call.view["subject"]):
            item["text"] = _plain(_tool_call_preview(target, {"command": command})[0])
        elif key in previews or call.subject:
            text, detail = previews[key] if key in previews else _tool_call_preview(target, {"path": call.subject})
            item["text"] = _plain(text)
            if detail and target != "command_run":
                item["detail"] = _plain(detail)
        if call.state is CallState.FAILED:
            item["outcome"] = "Failed"
            if call.finding is CommandFinding.PRIVATE:
                item["outcome"] = "Partial" if call.partial_output else "Blocked"
        if call.took_ms is not None:
            item["duration_ms"] = call.took_ms
        items[seq] = item
    if len(calls) > limit:
        _summarise(rows, items, calls, set(list(calls)[:-limit]))
    return items, calls, notes


def _summarise(rows: list[dict[str, Any]], items: dict[int, dict[str, Any]], calls: dict[int, ToolCall],
               older: Collection[int]) -> None:
    """Bound tool detail without merging steps across a reply, plan, or turn."""
    group, count, failed, blocked, partial = None, 0, 0, 0, False
    for event in rows:
        seq = event["seq"]
        if event["kind"] in ("message.completed", "input.received", "agent.message", EventKind.CHECKPOINT_WRITTEN,
                            "context.checkpoint", "agent.ui.changed", *run_plan.KINDS,
                            *research_comparison.KINDS, *NOTICE_KINDS):
            group = None
        if seq not in older:
            continue
        item = items.pop(seq)
        call = calls.pop(seq)
        if group is None or group["turn"] != item["turn"]:
            group = {part: item[part] for part in ("seq", "turn", "recipient", "role")}
            items[seq] = group
            count, failed, blocked, partial = 0, 0, 0, False
        count += 1
        if call.finding is CommandFinding.PRIVATE:
            blocked += 1
            partial |= call.partial_output
        elif call.state is CallState.FAILED:
            failed += 1
        words = [f"{count} step" + ("s" if count != 1 else "")]
        if failed:
            words.append(f"{failed} failed")
            group.update(outcome="Failed", call=CallState.FAILED.value)
        if blocked:
            words.append(f"{blocked} limited by notebook privacy")
            if not failed:
                group.update(outcome="Partial" if partial else "Blocked", call=CallState.ENDED.value)
        group["text"] = " · ".join([*words, item["text"]])
