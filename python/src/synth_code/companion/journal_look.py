"""One bounded look into the journal of a workspace, for the Mac app's lists.

A look only reads: it starts no runtime, takes no lock that a runtime waits for, and leaves the folder as it was.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..session import state_for

__all__ = ("JournalUnread", "NoJournal", "Place", "Unread", "journal_at", "place_of")

# SQLite asks after this many of its own steps whether the time is over.
_STEPS = 1000


class Unread(StrEnum):
    """Why a journal was not read."""

    FOLDER_GONE = "folder_gone"
    NOT_ITS_JOURNAL = "not_its_journal"
    NO_ACCESS = "no_access"
    BUSY = "busy"
    TOO_SLOW = "too_slow"
    # The log has no index beside it, as in a copied folder. Reading would write one.
    NO_INDEX = "no_index"
    DAMAGED = "damaged"


class NoJournal(Exception):
    """Nothing was ever run in this workspace."""


class JournalUnread(Exception):
    def __init__(self, why: Unread, cause: object = None) -> None:
        self.why, self.cause = why, cause
        super().__init__(why.value)


@dataclass(frozen=True, slots=True)
class Place:
    """A workspace and the folder of its state."""

    workspace: Path
    state: Path

    @property
    def journal(self) -> Path:
        return self.state / "journal.sqlite"


def place_of(workspace: str, state: str | None = None) -> Place:
    """STATE None: the state folder that belongs to WORKSPACE."""
    try:
        folder = Path(workspace).resolve(strict=True)
        return Place(folder, state_for(folder) if state is None else Path(state))
    except (FileNotFoundError, NotADirectoryError) as error:
        raise JournalUnread(Unread.FOLDER_GONE, error) from error
    except (OSError, RuntimeError) as error:  # RuntimeError: a loop of links, before Python 3.13.
        raise JournalUnread(Unread.NO_ACCESS, error) from error


def _why(error: sqlite3.Error) -> Unread:
    # The low byte is the kind of the error; the rest says more of it.
    match error.sqlite_errorcode & 0xFF:
        case sqlite3.SQLITE_INTERRUPT:
            return Unread.TOO_SLOW
        case sqlite3.SQLITE_BUSY | sqlite3.SQLITE_LOCKED:
            return Unread.BUSY
        case _:
            return Unread.DAMAGED


@dataclass(frozen=True, slots=True)
class _Stamp:
    changed: int
    size: int
    log: int
    """The bytes that wait beside the journal; 0 also without a log."""

    @classmethod
    def of(cls, journal: Path) -> _Stamp:
        found = journal.stat()
        try:
            log = _log(journal).stat().st_size
        except FileNotFoundError:
            log = 0
        return cls(found.st_mtime_ns, found.st_size, log)


def _log(journal: Path) -> Path:
    return journal.with_name(journal.name + "-wal")


def _open(journal: Path, stamp: _Stamp, seconds: float) -> sqlite3.Connection:
    if stamp.log and not journal.with_name(journal.name + "-shm").exists():
        raise JournalUnread(Unread.NO_INDEX)
    # With an empty log everything is in the journal. An ordinary reader would leave a log and an index behind.
    mode = "?mode=ro" if stamp.log else "?mode=ro&immutable=1"
    return sqlite3.connect(journal.as_uri() + mode, uri=True, timeout=seconds)


@contextmanager
def journal_at(place: Place, seconds: float) -> Iterator[sqlite3.Connection]:
    """The journal of PLACE at one moment, for SECONDS. Raises `NoJournal` or `JournalUnread`, also for the body."""
    deadline = time.monotonic() + seconds
    try:
        if place.journal.is_symlink():
            raise JournalUnread(Unread.NOT_ITS_JOURNAL)
        if not place.journal.exists():
            raise NoJournal
        before = _Stamp.of(place.journal)
        with closing(_open(place.journal, before, seconds)) as db:
            db.set_progress_handler(lambda: time.monotonic() > deadline, _STEPS)
            db.execute("BEGIN")  # One moment of the journal for all that follows.
            if db.execute("SELECT target FROM binding WHERE id=1").fetchone() != (str(place.workspace),):
                raise JournalUnread(Unread.NOT_ITS_JOURNAL)
            yield db
        if not before.log and _Stamp.of(place.journal) != before:
            raise JournalUnread(Unread.BUSY)  # A runtime began to write under a look that takes no lock.
    except sqlite3.Error as error:
        raise JournalUnread(_why(error), error) from error
    except OSError as error:
        raise JournalUnread(Unread.NO_ACCESS, error) from error
