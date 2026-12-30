"""What each notebook turn's tools did, and the read grant the turn holds while it runs.

Both live in the owner's private thread store. Neither is a ``threads/`` action: the renderer
can read the history through ``threads/get`` and cannot write it.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from enum import StrEnum

__all__ = ("SCHEMA", "ToolCallRecord", "ToolOutcome", "calls", "held_grant", "hold_grant", "record")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_call (
 turn_id TEXT NOT NULL REFERENCES turn(id), seq INTEGER NOT NULL, record TEXT NOT NULL,
 PRIMARY KEY(turn_id,seq)
);
CREATE TABLE IF NOT EXISTS tool_grant (
 turn_id TEXT PRIMARY KEY REFERENCES turn(id), grant_id TEXT NOT NULL
);
"""


class ToolOutcome(StrEnum):
    READ = "read"
    PROPOSED = "proposed"
    # A marker on a view row, and a request the researcher may start. Neither changes a note.
    MARKED = "marked"
    REQUESTED = "requested"
    # Lean ran on steps the agent wrote. Nothing was checked and nothing changed.
    TRIED = "tried"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    """One call as the researcher sees it. Note text and proposed text stay in their own stores."""

    tool: str
    outcome: ToolOutcome
    revision: str
    # Size and digest of the exact text prepared for the model.
    result_bytes: int
    result_sha256: str
    # What the model asked about, when its arguments could be decoded.
    query: str | None
    targets: tuple[str, ...]
    code: str | None
    detail: str | None
    proposal_id: str | None

    def __post_init__(self) -> None:
        if (self.outcome is ToolOutcome.REFUSED) != (self.code is not None):
            raise ValueError("a refusal, and only that, has a code")
        if (self.outcome is ToolOutcome.PROPOSED) != (self.proposal_id is not None):
            raise ValueError("a proposal, and only that, has a proposal_id")

    def wire(self) -> dict[str, object]:
        return {
            "tool": self.tool,
            "outcome": str(self.outcome),
            "revision": self.revision,
            "result_bytes": self.result_bytes,
            "result_sha256": self.result_sha256,
            "query": self.query,
            "targets": list(self.targets),
            "code": self.code,
            "detail": self.detail,
            "proposal_id": self.proposal_id,
        }


def record(db: sqlite3.Connection, turn_id: str, call: ToolCallRecord) -> int:
    """Append one call and return its position in the turn."""
    seq = len(calls(db, turn_id)) + 1
    db.execute(
        "INSERT INTO tool_call VALUES(?,?,?)",
        (turn_id, seq, json.dumps(call.wire(), sort_keys=True, ensure_ascii=False)),
    )
    return seq


def calls(db: sqlite3.Connection, turn_id: str) -> list[dict[str, object]]:
    rows = db.execute("SELECT seq,record FROM tool_call WHERE turn_id=? ORDER BY seq", (turn_id,))
    return [{"seq": row["seq"], **json.loads(row["record"])} for row in rows]


def hold_grant(db: sqlite3.Connection, turn_id: str, grant_id: str) -> None:
    """Record the turn's read grant so that Stop, in another process, can revoke it."""
    db.execute("INSERT INTO tool_grant VALUES(?,?)", (turn_id, grant_id))


def held_grant(db: sqlite3.Connection, turn_id: str) -> str | None:
    row = db.execute("SELECT grant_id FROM tool_grant WHERE turn_id=?", (turn_id,)).fetchone()
    return None if row is None else row["grant_id"]
