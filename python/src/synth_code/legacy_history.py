"""Convert v1 journal history to a standalone, read-only transcript (§14)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import TextIO, TypeVar

__all__ = ["Conversion", "convert", "publish_archive", "write_entry", "write_header"]

_Result = TypeVar("_Result")


@dataclass(frozen=True, slots=True)
class Conversion:
    rows: int
    unreadable: int


def _string(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"invalid text field {field}")
    return value


def _object(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise TypeError(f"invalid object field {field}")
    return value


# The v1 daemon migrated these names on writable open (src/role_migration.rs).
# An archive reader can encounter both generations, including a live WAL.
_ROLES = {"horst": "core", "hengis": "side"}
_DISPLAY_KINDS = (
    "user.message", "user.steer", "core.turn.activity", "core.turn.complete",
    "core.turn.unresolved", "core.turn.output", "side.recommendation",
)
_LEGACY_KINDS = tuple(
    first + kind[len(current):]
    for first, current in _ROLES.items()
    for kind in _DISPLAY_KINDS
    if kind.startswith(current + ".")
)
_KIND_MARKERS = ",".join("?" for _ in (*_DISPLAY_KINDS, *_LEGACY_KINDS))


def _canonical_kind(kind: str) -> str:
    role, dot, rest = kind.partition(".")
    return _ROLES.get(role, role) + dot + rest


def _messages(data: dict) -> tuple[str, ...]:
    result = _object(data.get("result"), "result")
    messages = result.get("messages")
    if not isinstance(messages, list):
        raise TypeError("invalid message list")
    return tuple(_string(_object(item, "message").get("text"), "text") for item in messages)


def _display(kind: str, data: dict, settled: set[str]) -> Iterator[tuple[str, str]]:
    if kind in {"user.message", "user.steer"}:
        yield "User", _string(data.get("summary"), "summary")
    elif kind == "side.recommendation":
        yield "Side recommendation", _string(data.get("summary"), "summary")
    elif kind == "core.turn.activity":
        if "tool" in data:
            tool = _object(data["tool"], "tool")
            state = _string(tool.get("state"), "state")
            target = _string(tool.get("target"), "target")
            preview = tool.get("preview", [])
            if not isinstance(preview, list):
                raise TypeError("invalid tool preview")
            yield f"Tool · {state}", "\n".join([target, *(_string(s, "preview") for s in preview)])
    elif kind == "core.turn.complete":
        role = _string(data.get("role"), "role")
        _string(data.get("id"), "id")
        for text in _messages(data):
            yield _ROLES.get(role, role), text
    elif kind == "core.turn.output" and _string(data.get("id"), "id") not in settled:
        yield "Partial reply", _string(data.get("text"), "text")
    elif kind == "core.turn.unresolved":
        yield "Turn stopped", _string(data.get("reason"), "reason")


def _read(db: sqlite3.Connection, run: str, output: TextIO) -> Conversion:
    # Hold the same SQLite snapshot across both scans, including a live WAL.
    db.execute("BEGIN")
    (version,) = db.execute("PRAGMA user_version").fetchone()
    if version not in (0, 1):
        raise ValueError(f"Unsupported legacy journal user_version={version}")
    if db.execute("SELECT 1 FROM runs WHERE run = ?", (run,)).fetchone() is None:
        raise ValueError(f"unknown legacy run {run!r}")
    settled: set[str] = set()
    for (raw,) in db.execute(
        "SELECT payload FROM events WHERE run = ? AND kind IN ('core.turn.complete','horst.turn.complete')", (run,)
    ):
        try:
            data = _object(json.loads(raw), "payload")
            if any(_messages(data)):
                _string(data.get("role"), "role")
                settled.add(_string(data.get("id"), "id"))
        except (TypeError, ValueError):
            # The ordered scan reports the corrupt receipt and keeps its streamed text.
            continue
    write_header(output, run)
    rows = unreadable = 0
    for seq, kind, raw in db.execute(
        "SELECT seq, kind, payload FROM events WHERE run = ? "
        f"AND kind IN ({_KIND_MARKERS}) ORDER BY seq", (run, *_DISPLAY_KINDS, *_LEGACY_KINDS)
    ):
        try:
            entries = tuple(_display(_canonical_kind(kind), _object(json.loads(raw), "payload"), settled))
        except (TypeError, ValueError) as error:
            entries = (("Unreadable event", f"{kind} at sequence {seq}: {error}"),)
            unreadable += 1
        for speaker, body in entries:
            write_entry(output, str(seq), speaker, body)
            rows += 1
    return Conversion(rows, unreadable)


def write_header(output: TextIO, title: str) -> None:
    """Start the shared standalone archive page used by every legacy converter."""
    output.write('<!doctype html><meta charset="utf-8"><title>Archived session</title>\n')
    output.write(f"<h1>{escape(title)}</h1>\n")


def write_entry(output: TextIO, position: str, speaker: str, body: str) -> None:
    output.write(f'<section data-seq="{escape(position)}"><h2>{escape(speaker)}</h2>')
    output.write(f"<pre>{escape(body)}</pre></section>\n")


def publish_archive(destination: Path, render: Callable[[TextIO], _Result]) -> _Result:
    """Render into a private temporary file, then link it into place without clobbering."""
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=destination.parent, delete=False
    ) as output:
        pending = Path(output.name)
        try:
            result = render(output)
            output.flush()
            os.fsync(output.fileno())
            os.link(pending, destination)  # Atomic publication, including the no-clobber check.
        finally:
            pending.unlink()
    return result


def convert(journal: Path, run: str, destination: Path) -> Conversion:
    """Publish an owner-readable HTML file only after a successful read-only scan."""
    uri = journal.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return publish_archive(destination, lambda output: _read(db, run, output))
