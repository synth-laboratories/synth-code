"""The whole open thread as Markdown, from its journal: Core's conversation, then the Manager's.

The app reads the text in parts, because one answer over its pipe holds at most 1 MiB. THROUGH stays the same for all
parts, so they fit together also while Core goes on.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import Any, Final

from .. import research_comparison, run_plan
from ..agent_progress import without_handoff_markers
from ..history_wire import message_text, whole_input
from ..limits import LIMITS
from ..secret_fields import without_any_secret
from . import desktop_branch
from .desktop_agents import NOTICE_KINDS, notice_items
from .desktop_queue import split_queue
from .desktop_waiting import OwnerQueue

__all__ = ("export_part", "thread_events")

_KINDS: Final = (
    "input.received", "input.queued", "input.withdrawn", "input.steered", "input.admitted", "input.quarantined",
    "input.not_delivered", "turn.steer_refused", "provider.paused", "message.completed", "agent.message", "turn.reserved",
    "step.checkpoint_requested", "step.checkpoint_applied", "step.closed",
    *desktop_branch.KINDS, *sorted(run_plan.KINDS), *research_comparison.KINDS, *sorted(NOTICE_KINDS),
)
_EVENTS: Final = (
    "SELECT e.seq, e.kind, e.payload, m.turn, m.actor FROM events e "
    "LEFT JOIN fact_metadata m ON m.run = e.run AND m.seq = e.seq "
    f"WHERE e.run = ? AND e.seq <= ? AND e.kind IN ({','.join('?' * len(_KINDS))}) ORDER BY e.seq"
)


# The last export that has more parts to give, by session, title and THROUGH: its stored texts are read once.
_open_export: Final[dict[tuple[str, str, str, int], str]] = {}


def thread_events(state: Path, run: str, through: int | None) -> tuple[list[dict[str, Any]], int]:
    """The events of the conversation up to THROUGH, or to the newest one, and where that is."""
    journal = Path(state).resolve() / "journal.sqlite"
    try:
        with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
            if through is None:
                through = db.execute("SELECT coalesce(max(seq), 0) FROM events WHERE run = ?", (run,)).fetchone()[0]
            rows = db.execute(_EVENTS, (run, through, *_KINDS)).fetchall()
    except sqlite3.Error as error:
        raise ValueError(f"desktop_export_unreadable: the journal of this session could not be read: {error}") from error
    events = []
    for seq, kind, body, turn, actor in rows:
        payload = json.loads(body)
        events.append({"seq": seq, "kind": kind, "turn": turn or payload.get("turn"), "actor": payload.get("role") or "",
                       "actor_ref": json.loads(actor) if actor and kind in research_comparison.KINDS else None,
                       "payload": payload})
    return events, through


def preview(row: dict[str, Any]) -> dict[str, Any]:
    """Keep a stable reference to long Core replies without resending them in every frame."""
    text = row["text"]
    if len(text) > 8000:
        if row["role"] == "user":
            row["whole"] = text
        elif row["role"] == "agent" and row["recipient"] == "core":
            row["reply_sha256"] = sha256(text.encode()).hexdigest()
        row["text"] = text[:8000] + "…"
    return row


def _reply(client: Any, events: list[dict[str, Any]], recipients: Collection[str], seq: int, digest: str) -> str:
    """Resolve only an exported Core reply. A sequence number alone cannot authorize a read."""
    if "core" in recipients and getattr(client, "viewer", None) is None:
        rows, _ = _rows(client, events, recipients)
        for row in rows:
            if row.get("seq") == seq and row.get("role") == "agent" and row.get("recipient") == "core":
                text = row["text"]
                if len(text) > 8000 and sha256(text.encode()).hexdigest() == digest:
                    return text
    raise ValueError("reply_unavailable")


def export_part(client: Any, args: Mapping[str, Any], *, workspace: str, recipients: Collection[str]) -> dict[str, Any]:
    """The part from FROM on, with the place of the next one. None: this was the last."""
    start, through = args.get("from"), args.get("through")
    if (type(start) is not int or start < 0
            or not (through is None and start == 0 or type(through) is int and 0 <= through < 2**63)):
        raise ValueError("invalid_arguments")
    fields = set(args) - {"epoch", "from", "through"}
    if "epoch" not in args or "through" not in args:
        raise ValueError("invalid_arguments")
    if fields == {"title"} and isinstance(args["title"], str):
        session = (str(client.state), client.run, args["title"])
        text = _open_export.get((*session, through)) if start and through is not None else None
        if text is None:
            events, through = thread_events(client.state, client.run, through)
            text = _markdown(client, events, title=args["title"].strip(), workspace=workspace, recipients=recipients)
    elif (fields == {"reply_seq", "reply_sha256"} and type(args["reply_seq"]) is int and 0 < args["reply_seq"] < 2**63
          and isinstance(args["reply_sha256"], str) and len(args["reply_sha256"]) == 64):
        events, through = thread_events(client.state, client.run, through)
        text = _shown(_reply(client, events, recipients, args["reply_seq"], args["reply_sha256"]))
    else:
        raise ValueError("invalid_arguments")
    end = start + LIMITS.desktop_export_part_chars_max
    _open_export.clear()
    more = end < len(text)
    if more and fields == {"title"}:
        _open_export[*session, through] = text
    return {"markdown": text[start:end], "next": end if more else None, "through": through}


def _markdown(client: Any, events: list[dict[str, Any]], *, title: str, workspace: str, recipients: Collection[str]) -> str:
    rows, models = _rows(client, events, recipients)
    sections = [f"# {_shown(title) or 'Synth Code Session'}",
                f"- **Session:** `{client.run}`\n- **Working directory:** `{_shown(workspace)}`"]
    sections += _sections((row for row in rows if row["recipient"] == "core"), models, "##", "Assistant")
    if manager := _sections((row for row in rows if row["recipient"] == "manager"), models, "###", "Manager"):
        sections += ["---", "## Manager", *manager]
    return "\n\n".join(sections) + "\n"


def _rows(client: Any, events: list[dict[str, Any]], recipients: Collection[str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    from .cli import _checkpoint_message_seqs, _desktop_handoffs, _desktop_requeued, _desktop_role

    hidden = _desktop_requeued(events) | _checkpoint_message_seqs(events)
    rows, models = [], {}
    for event in events:
        kind, data = event["kind"], event["payload"]
        if kind == "turn.reserved" and data.get("model"):
            models[event["turn"] or data.get("id")] = data["model"]
        elif kind in desktop_branch.KINDS:
            if (carried := desktop_branch.message(client, event)) is not None:
                rows.append(carried)
        elif comparison := research_comparison.item(event):
            rows.append(comparison)
        elif plan := run_plan.item(event):
            rows.append(plan)
        elif kind == "agent.message":
            rows += _desktop_handoffs(event, recipients)
        elif kind in NOTICE_KINDS:
            rows += notice_items(event)
        elif event["seq"] not in hidden and (kind == "message.completed" or kind == "input.received" and data.get("from") == "owner"):
            mine = kind == "input.received"
            rows.append({
                "seq": event["seq"], "turn": event["turn"], "recipient": _desktop_role(data["target"] if mine else data.get("role")),
                "role": "user" if mine else "agent", **({"input_id": data["id"]} if mine else {}),
                "text": whole_input(client, data) if mine else without_handoff_markers(_answer(client, data)),
            })
    kept, waiting = split_queue(run_plan.coalesce(rows), OwnerQueue(events))
    # What still waits stands last, as in the app.
    return kept + [row | {"role": "user", "recipient": "core", "turn": None} for row in waiting], models


def _answer(client: Any, data: dict[str, Any]) -> str:
    try:
        return message_text(client, data)
    except ValueError:  # Refused, damaged or too large: the rest of the thread is still exported.
        return f"[Message: {data['text_ref']['bytes']} bytes could not be read]"


def _shown(text: str) -> str:
    """TEXT without the secrets that the screen or sharing a notebook hides, and with `~` for the person's home folder."""
    # JSON may write `\/` for a slash, and macOS has two more names for the disk's own folders.
    home = r"\\{0,8}/".join(map(re.escape, Path.home().parts[1:]))
    return re.sub(rf"(?P<before>://|(?<![\w-])-[A-Za-z]{{1,16}}|\\[nrt]|(?<![\w.~/\\-]))(?:/private|/System/Volumes/Data)?\\{{0,8}}/{home}(?![\w-]|\.\w)",
                  r"\g<before>~", without_any_secret(text, "[REDACTED:{}]"))


def _sections(rows: Iterable[Mapping[str, Any]], models: Mapping[str, str], heading: str, agent: str) -> list[str]:
    sections = []
    for row in rows:
        text = run_plan.describe(row["plan"]) if row.get("plan") else row["text"].strip()
        if result := row.get("comparison"):
            text = research_comparison.describe(result, text)
        text = _shown(text)
        if not text:
            continue
        if row["role"] == "user":
            sections.append(f"{heading} User\n\n{text}")
        elif row["role"] == "agent":
            model = models.get(row["turn"])
            sections.append(f"{heading} {agent}{f' (`{model}`)' if model else ''}\n\n{text}")
        else:
            label = row.get("label")
            sections.append("\n".join(f"> {line}".rstrip() for line in (f"**{label}:** {text}" if label else text).splitlines()))
    return sections
