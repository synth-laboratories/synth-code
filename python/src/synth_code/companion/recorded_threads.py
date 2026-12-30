"""The threads that the journals hold, for the Mac app's list: those of one project, or the conversations without one.

The app knows by itself only what it opened. A thread of the terminal, or of another copy of the app, is found here.
"""

from __future__ import annotations

import heapq
import json
import logging
import re
import sqlite3
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, TypeAlias

from pydantic import Field, model_validator

from ..known_notebooks import threads_folder
from ..limits import LIMITS
from .desktop_agents import SHIPPED_RECIPIENTS
from .journal_look import JournalUnread, NoJournal, Place, Unread, journal_at, place_of
from .manager_sessions import MANAGER_PREFIX
from .opening import OPENING_KIND, opening_text, opens
from .storage import Closed

__all__ = ("CONVERSATION_RUN", "PERSONS_RUNS", "Listing", "ListingState", "Mark", "RecordedThread", "Search",
           "conversations", "conversations_root", "project_threads", "recorded_threads")

_LOG = logging.getLogger(__name__)
# A conversation without a project has a folder of its own, named like its run.
CONVERSATION_RUN = re.compile(r"code-[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
# Manager keeps its sessions and tasks beside the threads of a person.
PERSONS_RUNS = f"SELECT run FROM runs WHERE run NOT GLOB '{MANAGER_PREFIX}*'"


def conversations_root() -> Path:
    return threads_folder(Path.home())


class ListingState(StrEnum):
    READ = "read"
    NO_JOURNAL = "no_journal"
    # Not all could be read. The threads that were read are there.
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class RecordedThread:
    run: str
    opening: str
    """What the person wrote first. The app makes the title of it. It is never logged."""
    at: str
    """When its journal last grew, in UTC as the journal writes it."""

    def to_wire(self) -> dict[str, str]:
        return {"run": self.run, "opening": self.opening, "at": self.at}


@dataclass(frozen=True, slots=True)
class Listing:
    state: ListingState
    folder: Path | None = None
    """Where a change shows that there is something new. None: the project's folder is gone."""
    threads: tuple[RecordedThread, ...] = ()
    more: bool = False
    """Older threads were left out."""
    unread: Unread | None = None
    """The first cause. Set with `UNREADABLE` alone."""

    def __post_init__(self) -> None:
        if (self.state is ListingState.UNREADABLE) != (self.unread is not None):
            raise ValueError("thread_listing_invalid")

    def to_wire(self) -> dict[str, object]:
        return {"state": self.state.value, "threads": [thread.to_wire() for thread in self.threads],
                "more": self.more} | ({"folder": str(self.folder)} if self.folder else {}) | (
            {"unread": self.unread.value} if self.unread else {})


RunName: TypeAlias = Annotated[str, Field(min_length=1, max_length=128)]


@dataclass(frozen=True, slots=True)
class Search:
    words: str
    titled: frozenset[str] = frozenset()

    def finds(self, run: str, opening: str) -> bool:
        return run in self.titled or self.words.casefold() in opening.casefold()


class Mark(Closed):
    """The last thread of a list that was cut."""

    at: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
    run: RunName


class ThreadsOf(Closed):
    workspace: str | None = Field(pattern=r"^/[^\x00]*$", max_length=4096)
    """None: the conversations without a project."""
    older: Mark | None = None
    """The threads after this one."""
    find: str | None = Field(default=None, min_length=1, max_length=LIMITS.thread_opening_chars_max)
    """Only the threads with these words in their opening."""
    titled: list[RunName] = Field(default_factory=list, max_length=LIMITS.recorded_threads_max)
    """Runs that the app calls by a title with the words of `find`. The journals do not have these titles."""

    @model_validator(mode="after")
    def _titles_are_for_a_search(self) -> ThreadsOf:
        if self.titled and self.find is None:
            raise ValueError("thread_search_invalid")
        return self

    @property
    def search(self) -> Search | None:
        return Search(self.find, frozenset(self.titled)) if self.find else None


_NEWEST = f"""
SELECT run, (SELECT at FROM event_time WHERE event_time.run=found.run ORDER BY seq DESC LIMIT 1) AS last
FROM ({PERSONS_RUNS}) AS found WHERE last IS NOT NULL AND (:at IS NULL OR last < :at OR last = :at AND run > :run)
ORDER BY last DESC, run"""
_INPUTS = "SELECT kind, payload FROM events WHERE run=? AND kind IN (?, 'history.carried', 'run.forked') ORDER BY seq"


def _opening(db: sqlite3.Connection, run: str) -> str | None:
    from .desktop_branch import opening

    for kind, written in db.execute(_INPUTS, (run, OPENING_KIND)):
        payload = json.loads(written)
        if title := opening(kind, payload):
            return title
        if kind == OPENING_KIND and opens(payload, SHIPPED_RECIPIENTS):
            return opening_text(payload)
    return None


def _threads(db: sqlite3.Connection, older: Mark | None, search: Search | None) -> Iterator[RecordedThread]:
    """Newest first. A run that nobody wrote to is no thread."""
    for run, at in db.execute(_NEWEST, {"at": older and older.at, "run": older and older.run}):
        opening = _opening(db, run)
        if opening is not None and (search is None or search.finds(run, opening)):
            yield RecordedThread(run, opening, at)


def _read(place: Place, seconds: float, most: int, older: Mark | None, search: Search | None,
          into: list[RecordedThread]) -> bool:
    """Adds at most MOST threads. Says whether there are more. What was read before a failure is INTO all the same."""
    try:
        with journal_at(place, seconds) as db:
            for count, thread in enumerate(_threads(db, older, search)):
                if count == most:
                    return True
                into.append(thread)
    except (ValueError, KeyError, TypeError) as error:  # A payload that no runtime wrote.
        raise JournalUnread(Unread.DAMAGED, type(error).__name__) from error
    return False


def _log(place: Path, error: JournalUnread) -> None:
    _LOG.debug("recorded threads not read: place=%s why=%s cause=%s", place, error.why.value, error.cause)


def project_threads(workspace: str, *, older: Mark | None = None, search: Search | None = None,
                    most: int = LIMITS.recorded_threads_max,
                    seconds: float = LIMITS.recorded_threads_seconds) -> Listing:
    folder = None
    found: list[RecordedThread] = []
    try:
        place = place_of(workspace)
        folder = place.state
        more = _read(place, seconds, most, older, search, found)
    except NoJournal:
        return Listing(ListingState.NO_JOURNAL, folder)
    except JournalUnread as error:
        _log(Path(workspace), error)
        # A journal that changed during the look may have been read wrongly. One that takes long was not.
        kept = tuple(found) if error.why is Unread.TOO_SLOW else ()
        return Listing(ListingState.UNREADABLE, folder, kept, more=bool(kept), unread=error.why)
    return Listing(ListingState.READ, folder, tuple(found), more)


def _changed(place: Place) -> float:
    try:
        return place.journal.stat().st_mtime
    except OSError:  # Nothing was run there, or the look at it says why it is not read.
        return 0.0


def _order(thread: RecordedThread) -> tuple[float, str]:
    return -datetime.fromisoformat(thread.at).timestamp(), thread.run


def conversations(root: Path, *, older: Mark | None = None, search: Search | None = None,
                  most: int = LIMITS.recorded_threads_max,
                  seconds: float = LIMITS.recorded_threads_seconds) -> Listing:
    """The conversations below ROOT, each with a journal of its own."""
    deadline = time.monotonic() + seconds
    try:
        folders = [entry for entry in root.iterdir()
                   if CONVERSATION_RUN.fullmatch(entry.name) and not entry.is_symlink()]
    except FileNotFoundError:
        return Listing(ListingState.NO_JOURNAL, root)
    except OSError as error:
        _log(root, JournalUnread(Unread.NO_ACCESS, error))
        return Listing(ListingState.UNREADABLE, root, unread=Unread.NO_ACCESS)
    found: list[RecordedThread] = []
    causes: list[Unread] = []

    def failed(folder: Path, error: JournalUnread) -> None:
        _log(folder, error)
        causes.append(error.why)

    places: list[Place] = []
    for folder in folders:
        try:
            places.append(place_of(str(folder)))
        except JournalUnread as error:
            failed(folder, error)
    for changed, place in sorted(((_changed(place), place) for place in places), key=lambda one: -one[0]):
        # A journal is written after its last event at the earliest, so the ones that are left hold older threads.
        if len(found) > most and changed < -_order(heapq.nsmallest(most + 1, found, key=_order)[-1])[0]:
            break
        if (left := deadline - time.monotonic()) <= 0:
            failed(root, JournalUnread(Unread.TOO_SLOW))
            break
        threads: list[RecordedThread] = []
        try:
            _read(place, min(left, LIMITS.thread_states_journal_seconds), LIMITS.recorded_threads_max, older, search,
                  threads)
        except NoJournal:
            continue
        except JournalUnread as error:
            failed(place.workspace, error)
        else:
            found.extend(thread for thread in threads if thread.run == place.workspace.name)
    found.sort(key=_order)
    if causes:
        return Listing(ListingState.UNREADABLE, root, tuple(found[:most]), len(found) > most, causes[0])
    return Listing(ListingState.READ, root, tuple(found[:most]), len(found) > most)


def recorded_threads(arguments: Mapping[str, object]) -> dict[str, object]:
    asked = ThreadsOf.model_validate(arguments)
    if asked.workspace is None:
        return conversations(conversations_root(), older=asked.older, search=asked.search).to_wire()
    return project_threads(asked.workspace, older=asked.older, search=asked.search).to_wire()
