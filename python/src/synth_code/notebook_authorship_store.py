"""What the owner's private store knows of an agent's text: which agent, from where, when it was accepted.

The notebook holds an opaque reference only. The names, runs and conversations are here, on this Mac.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from . import notebook_threads as threads
from .limits import LIMITS
from .notebook_agent_names import Project, agent_names

__all__ = ("AuthorshipStore", "CopiedWords", "Source", "SourceKind")

_SCHEMA = """CREATE TABLE IF NOT EXISTS text_source (
 reference TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, agent TEXT, conversation TEXT, message TEXT,
 proposal TEXT, hunk TEXT, accepted REAL, units INTEGER NOT NULL, earlier TEXT,
 UNIQUE(project, proposal, hunk)
)"""


class SourceKind(StrEnum):
    # An agent's proposal that the owner accepted.
    PROPOSAL = "proposal"
    # An answer of a notebook conversation that the owner put on a page.
    ANSWER = "answer"
    # Words of a conversation of the app that the owner put on a page.
    MESSAGE = "message"


@dataclass(frozen=True, slots=True)
class Source:
    """Where agent text comes from. ACCEPTED is None when only an old review record proves the text."""

    reference: str
    kind: SourceKind
    agent: str | None
    conversation: str | None
    message: str | None
    accepted: float | None
    units: int


@dataclass(frozen=True, slots=True)
class CopiedWords:
    """Words of a conversation that the owner puts on a page, by their extent."""

    agent: str
    conversation: str
    message: str
    units: int


@dataclass(frozen=True, slots=True)
class AuthorshipStore:
    project: Project
    owner: Path

    @contextmanager
    def _table(self) -> Iterator[tuple[sqlite3.Connection, str]]:
        # Optional attribution must not hold up an edit for the full thread reservation window.
        with threads._database(self.owner, self.project, wait_seconds=LIMITS.notebook_database_wait_seconds) as db:
            db.execute(_SCHEMA)
            yield db, self.project.read().project_id

    def proposed(self, proposal: str, hunk: str, kind: SourceKind, agent: str | None) -> str:
        """The reference of one edit of a proposal. It stays the same when the change is written again."""
        with self._table() as (db, project):
            db.execute(
                "INSERT OR IGNORE INTO text_source(reference,project,kind,agent,proposal,hunk,units)"
                " VALUES(?,?,?,?,?,?,0)",
                (uuid4().hex, project, str(kind), agent, proposal, hunk),
            )
            row = db.execute(
                "SELECT reference FROM text_source WHERE project=? AND proposal=? AND hunk=?", (project, proposal, hunk)
            ).fetchone()
        return row["reference"]

    def accepted(self, reference: str, *, units: int, earlier: str | None) -> None:
        """The owner accepts it now. EARLIER is the record of the line before, which taking it back restores."""
        with self._table() as (db, _project):
            db.execute(
                "UPDATE text_source SET accepted=?, units=?, earlier=? WHERE reference=?",
                (time.time(), units, earlier, reference),
            )

    def measured(self, reference: str | None, units: int) -> None:
        """The extent of agent text that only an old review record proves. When it was accepted is not known."""
        with self._table() as (db, _project):
            db.execute("UPDATE text_source SET units=? WHERE reference=? AND accepted IS NULL", (units, reference))

    def came_from(self, reference: str, *, conversation: str, message: str) -> None:
        with self._table() as (db, _project):
            db.execute(
                "UPDATE text_source SET conversation=?, message=? WHERE reference=?", (conversation, message, reference)
            )

    def earlier(self, proposal: str, hunk: str) -> str | None:
        with self._table() as (db, project):
            row = db.execute(
                "SELECT earlier FROM text_source WHERE project=? AND proposal=? AND hunk=?", (project, proposal, hunk)
            ).fetchone()
        return None if row is None else row["earlier"]

    def copied(self, rows: Sequence[CopiedWords]) -> tuple[str, ...]:
        """A reference for each of ROWS, which the owner puts on a page now. They are written together."""
        if not rows:
            return ()
        references, now = tuple(uuid4().hex for _ in rows), time.time()
        with self._table() as (db, project):
            db.executemany(
                "INSERT INTO text_source(reference,project,kind,agent,conversation,message,accepted,units)"
                " VALUES(?,?,?,?,?,?,?,?)",
                [(reference, project, str(SourceKind.MESSAGE), row.agent, row.conversation, row.message, now, row.units)
                 for reference, row in zip(references, rows, strict=True)],
            )
        return references

    def answer(self, thread: str, turn: str) -> tuple[str, str | None] | None:
        """The text of a finished answer of this notebook and the name of who gave it."""
        with self._table() as (db, project):
            row = db.execute(
                "SELECT turn.answer, thread.analyst FROM turn JOIN thread ON thread.id=turn.thread_id"
                " WHERE turn.id=? AND thread.id=? AND thread.project_id=? AND turn.answer IS NOT NULL",
                (turn, thread, project),
            ).fetchone()
        return None if row is None else (row["answer"], row["analyst"])

    def sources(self, references: Collection[str]) -> tuple[Source, ...]:
        """What is known of these references, with the name the owner sees for each agent."""
        with self._table() as (db, project):
            rows = db.execute(
                "SELECT text_source.* FROM text_source JOIN json_each(?) AS asked ON asked.value=reference"
                " WHERE project=? ORDER BY text_source.rowid", (json.dumps(sorted(references)), project),
            ).fetchall()
            # An answer that made a proposal says so in its own receipt, which the program writes.
            turns = {} if not rows else {
                row["proposal"]: row for row in db.execute(
                    "SELECT turn.id AS turn, thread.id AS thread, thread.analyst,"
                    " json_extract(turn.citations,'$[0].proposal_id') AS proposal"
                    " FROM turn JOIN thread ON thread.id=turn.thread_id"
                    " WHERE thread.project_id=? AND instr(turn.citations,'\"proposal_id\"')>0", (project,),
                )
            }
        names = agent_names(self.project, self.owner) if rows else {}
        found = []
        for row in rows:
            turn = turns.get(row["proposal"]) if row["kind"] == SourceKind.PROPOSAL else None
            found.append(Source(
                row["reference"], SourceKind(row["kind"]),
                names.get(row["agent"]) or (row["agent"] if turn is None else turn["analyst"] or row["agent"]),
                row["conversation"] if turn is None else turn["thread"],
                row["message"] if turn is None else turn["turn"], row["accepted"], row["units"],
            ))
        return tuple(found)
