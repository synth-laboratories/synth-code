"""What the threads that are not open are doing, read from their journals for the Mac app's sidebar.

A look only reads. It never starts a runtime, and a turn that a dead runtime left open is not work.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from pydantic import Field

from ..limits import LIMITS
from ..transport import connect_socket
from .journal_look import JournalUnread, NoJournal, Unread, journal_at, place_of
from .storage import Closed

__all__ = ("Finish", "Outcome", "Reading", "ThreadState", "Unread", "last_finish", "read_thread", "thread_states")

_LOG = logging.getLogger(__name__)


class ThreadState(StrEnum):
    NEEDS_YOU = "needs_you"
    WORKING = "working"
    QUIET = "quiet"
    UNREADABLE = "unreadable"


class _Phase(StrEnum):
    """The words of the runtime for what waits for the person: `EffectPhase` and `ApprovalPhase` in its source."""

    EFFECT = "proposed"
    PROVIDER = "pending"


class Outcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    # Somebody stopped it, or it never ran.
    OTHER = "other"

    @classmethod
    def of(cls, word: object) -> Outcome:
        """WORD is the journal's. Older turns end with `success`."""
        match word:
            case "completed" | "success":
                return cls.COMPLETED
            case "failed":
                return cls.FAILED
            case _:
                return cls.OTHER


@dataclass(frozen=True, slots=True)
class Finish:
    """The end of Core's last finished turn."""

    seq: int
    outcome: Outcome

    def to_wire(self) -> dict[str, int | str]:
        return {"seq": self.seq, "outcome": self.outcome.value}


def last_finish(events: Sequence[Mapping[str, object]]) -> Finish | None:
    """Core's last finished turn among EVENTS, the newest of an open thread. None: it ended before them, or never."""
    for event in reversed(events):
        match event:
            case {"kind": "turn.finished", "seq": int(seq), "payload": {"role": "core", "outcome": outcome}}:
                return Finish(seq, Outcome.of(outcome["kind"] if isinstance(outcome, Mapping) else outcome))
    return None


@dataclass(frozen=True, slots=True)
class Reading:
    state: ThreadState
    finish: Finish | None = None
    """None: no turn of Core has finished, or the state is not known."""
    unread: Unread | None = None
    """Set with `UNREADABLE` alone."""

    def __post_init__(self) -> None:
        if (self.state is ThreadState.UNREADABLE) != (self.unread is not None):
            raise ValueError("thread_reading_invalid")

    def to_wire(self) -> dict[str, object]:
        return {"state": self.state.value} | ({"finished": self.finish.to_wire()} if self.finish else {}) | (
            {"unread": self.unread.value} if self.unread else {})


class ThreadAsk(Closed):
    workspace: str = Field(pattern=r"^/[^\x00]*$", max_length=4096)
    run: str = Field(min_length=1, max_length=128)
    state: str | None = Field(default=None, pattern=r"^/[^\x00]*$", max_length=4096)
    """The thread's own state folder. None: the one of its workspace."""


class ThreadsAsk(Closed):
    threads: list[ThreadAsk] = Field(max_length=LIMITS.thread_states_max)


_NEEDS_YOU = "SELECT EXISTS(SELECT 1 FROM effects WHERE run=? AND phase=?)"
# Journals of older versions have no such table until their runtime opens them again.
_PROVIDER_ASKS = "SELECT EXISTS(SELECT 1 FROM provider_approvals WHERE run=? AND phase=?)"
_WORKING = "SELECT EXISTS(SELECT 1 FROM turns WHERE run=? AND role='core' AND result IS NULL)"
_FINISH = """
SELECT seq, coalesce(json_extract(payload, '$.outcome.kind'), json_extract(payload, '$.outcome')) FROM events
WHERE run=? AND kind='turn.finished' AND json_extract(payload, '$.role')='core' ORDER BY seq DESC LIMIT 1"""


def _served(state: Path) -> bool:
    """Whether a runtime answers at STATE. Connecting starts none and does not count as a client."""
    try:
        connect_socket(state / "agent.sock", timeout=LIMITS.thread_states_journal_seconds).close()
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    except TimeoutError:
        return True  # Something holds the socket and is slow to answer.
    return True


def _read(db: sqlite3.Connection, ask: ThreadAsk, served: Callable[[], bool]) -> Reading:
    def held(query: str, *more: str) -> bool:
        return db.execute(query, (ask.run, *more)).fetchone() == (1,)

    if not held("SELECT EXISTS(SELECT 1 FROM runs WHERE run=?)"):
        raise JournalUnread(Unread.NOT_ITS_JOURNAL)
    asks = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_approvals'").fetchone()
    last = db.execute(_FINISH, (ask.run,)).fetchone()
    finish = None if last is None else Finish(last[0], Outcome.of(last[1]))
    if held(_NEEDS_YOU, _Phase.EFFECT.value) or (asks is not None and held(_PROVIDER_ASKS, _Phase.PROVIDER.value)):
        return Reading(ThreadState.NEEDS_YOU, finish)
    return Reading(ThreadState.WORKING if held(_WORKING) and served() else ThreadState.QUIET, finish)


def read_thread(ask: ThreadAsk, *, seconds: float = LIMITS.thread_states_journal_seconds,
                served: Callable[[Path], bool] = _served) -> Reading:
    """One thread within SECONDS. A thread without a journal has not started: it is quiet."""

    try:
        place = place_of(ask.workspace, ask.state)
        with journal_at(place, seconds) as db:
            return _read(db, ask, lambda: served(place.state))
    except NoJournal:
        return Reading(ThreadState.QUIET)
    except JournalUnread as error:
        _LOG.debug("thread state not read: run=%s why=%s cause=%s", ask.run, error.why.value, error.cause)
        return Reading(ThreadState.UNREADABLE, unread=error.why)


def thread_states(arguments: Mapping[str, object]) -> dict[str, list[dict[str, object]]]:
    """One reading for each asked thread, in the order they were asked."""
    if arguments.get("comparisons") is True:
        asked = ThreadsAsk.model_validate({key: value for key, value in arguments.items() if key != "comparisons"})
        return {"comparisons": _comparisons(asked.threads)}
    asked = ThreadsAsk.model_validate(arguments).threads
    deadline = time.monotonic() + LIMITS.thread_states_total_seconds
    readings = [
        read_thread(ask) if time.monotonic() < deadline else Reading(ThreadState.UNREADABLE, unread=Unread.TOO_SLOW)
        for ask in asked
    ]
    return {"threads": [reading.to_wire() for reading in readings]}


# Explicit inbox requests only. Ordinary sidebar reads never inspect comparison payloads.
_COMPARISONS = """
SELECT e.seq, m.kind_version,
       CASE WHEN length(CAST(m.actor AS BLOB)) <= ?1 THEN m.actor END,
       CASE WHEN length(CAST(m.turn AS BLOB)) <= ?1 THEN m.turn END,
       CASE WHEN length(CAST(m.subject AS BLOB)) <= ?1 THEN m.subject END,
       CASE WHEN length(CAST(m.cause AS BLOB)) <= ?1 THEN m.cause END,
       CASE WHEN length(CAST(e.payload AS BLOB)) <= ?1 THEN e.payload END
FROM events AS e LEFT JOIN fact_metadata AS m USING (run, seq)
WHERE e.run = ?2 AND e.kind = ?3 ORDER BY e.seq DESC LIMIT ?4
"""


def _summary(row: tuple) -> dict[str, object] | None:
    """Use the same checked card as the open transcript. No questions, pair bodies or command text leave here."""
    from .. import research_comparison

    seq, version, actor, turn, subject, cause, encoded = row
    if (
        type(seq) is not int or seq <= 0 or version != 1 or not isinstance(turn, str) or not turn
        or not all(isinstance(field, str) for field in (actor, subject, cause, encoded))
    ):
        return None
    try:
        event = {
            "kind": research_comparison.KIND, "seq": seq, "actor_ref": json.loads(actor),
            "turn": turn, "payload": json.loads(encoded),
        }
        item = research_comparison.item(event)
        if item is None or json.loads(cause) != {"kind": "turn", "id": turn}:
            return None
        card = item["comparison"]
        if json.loads(subject) != {"kind": "job", "id": card["job"]}:
            return None
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return None
    return {
        "source": {
            "sequence": seq, "job": card["job"], "digest": card["stdout_sha256"], "metric": card["metric"],
            "baseline": card["baseline"], "candidate": card["candidate"], "count": card["count"],
            "higher": card["higher"], "lower": card["lower"],
        },
        "estimate": {
            "baseline": card["baseline_mean"], "candidate": card["candidate_mean"], "delta": card["difference"],
        },
    }


def _comparisons(threads: Sequence[ThreadAsk]) -> list[dict[str, object]]:
    """One bounded read per named local thread. No socket probe or runtime activation."""
    from ..research_comparison import KIND

    deadline = time.monotonic() + LIMITS.thread_states_total_seconds
    remaining = LIMITS.thread_comparisons_total
    replies = []
    for ask in threads:
        row: dict[str, object] = {"thread": ask.model_dump(exclude_none=True), "complete": False, "results": []}
        replies.append(row)
        now = time.monotonic()
        thread_deadline = min(deadline, now + LIMITS.thread_states_journal_seconds)
        if remaining <= 0 or thread_deadline <= now:
            continue
        limit = min(remaining, LIMITS.thread_comparisons_per_run)
        complete, results = True, []
        try:
            with journal_at(place_of(ask.workspace, ask.state), thread_deadline - now) as db:
                if not db.execute("SELECT 1 FROM runs WHERE run=?", (ask.run,)).fetchone():
                    continue
                cursor = db.execute(_COMPARISONS, (LIMITS.comparison_bytes_max, ask.run, KIND, limit + 1))
                for index, entry in enumerate(cursor):
                    if index >= limit or time.monotonic() >= thread_deadline:
                        complete = False
                        break
                    remaining -= 1
                    if (summary := _summary(entry)) is None:
                        complete = False
                    else:
                        results.append(summary)
        except NoJournal:
            row["complete"] = True
            continue
        except JournalUnread:
            continue
        row.update(complete=complete, results=results)
    return replies
