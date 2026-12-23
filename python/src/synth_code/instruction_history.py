"""Whether an `AGENTS.md` says something else than the last session that read it.

The runtime records the digest of each file a session's first Core turn read. This module reads
those rows; it writes nothing.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS

__all__ = ["CHANGE_WORDS", "ChangeWords", "InstructionChange", "changes"]

_COLUMNS = "SELECT sha256,rowid FROM turn_context_docs WHERE kind='agents_md' AND role='core' AND path IN (?,?)"
_HERE = f"{_COLUMNS} AND run=? ORDER BY rowid LIMIT 1"
_EARLIER = f"{_COLUMNS} AND run<>? AND rowid<coalesce(?,rowid+1) ORDER BY rowid DESC LIMIT 1"


class InstructionChange(StrEnum):
    """One file against what the runtime recorded of it."""

    FIRST_READ = "first_read"  # no earlier session read it
    UNCHANGED = "unchanged"
    CHANGED = "changed_since_last_session"
    EDITED = "edited_since_this_session_read_it"
    NO_DIGEST = "no_digest"  # one of the two texts was not read whole
    NO_RECORD = "no_record"  # this computer has no session record yet
    RECORD_UNREADABLE = "record_unreadable"


@dataclass(frozen=True, slots=True)
class ChangeWords:
    label: str
    rest: str

    def text(self) -> str:
        return f"{self.label.lower()} {self.rest}"


# The other values are ordinary, so no surface says a word about them. `--json` names every one.
CHANGE_WORDS: Mapping[InstructionChange, ChangeWords] = {
    InstructionChange.CHANGED: ChangeWords("Changed", "since last session"),
    InstructionChange.EDITED: ChangeWords("Edited", "since this session read it"),
}


@dataclass(frozen=True, slots=True)
class _Read:
    sha256: str | None
    order: int


def _one(journal: sqlite3.Connection, query: str, *values: object) -> _Read | None:
    row = journal.execute(query, values).fetchone()
    return None if row is None else _Read(row[0], row[1])


def _change(journal: sqlite3.Connection, run: str, path: Path, on_disk: str | None) -> InstructionChange:
    names = (str(path), str(path.resolve()))
    here = _one(journal, _HERE, *names, run)
    if here is not None and None not in (here.sha256, on_disk) and here.sha256 != on_disk:
        return InstructionChange.EDITED
    # A session that began later than this one is not its last session.
    earlier = _one(journal, _EARLIER, *names, run, None if here is None else here.order)
    if earlier is None:
        return InstructionChange.FIRST_READ
    now = on_disk if here is None else here.sha256
    if now is None or earlier.sha256 is None:
        return InstructionChange.NO_DIGEST
    return InstructionChange.UNCHANGED if now == earlier.sha256 else InstructionChange.CHANGED


def changes(state: Path | None, run: str, files: Mapping[Path, str | None]) -> dict[Path, InstructionChange]:
    """FILES by path with the digest each has on disk, None when it was not read whole."""
    journal = None if state is None else state / "journal.sqlite"
    if journal is None or not journal.is_file():
        return dict.fromkeys(files, InstructionChange.NO_RECORD)
    try:
        with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True, timeout=LIMITS.journal_read_wait_seconds)) as db:
            return {path: _change(db, run, path, on_disk) for path, on_disk in files.items()}
    except sqlite3.Error:
        return dict.fromkeys(files, InstructionChange.RECORD_UNREADABLE)
