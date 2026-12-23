"""Which Codex turn an Advisor's note belongs to, and whether a newer turn has started since.

The runtime writes a checkpoint for each review of a bound Codex session. A note names its review,
so the journal alone ties the note to the turn. The transcript, `/angel` and the Mac frame use
these words. This module needs no companion package: an edition without one still has a transcript.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .approval_marks import local_clock
from .limits import LIMITS

__all__ = ("STALE", "ReviewPoint", "ReviewedTurn", "TurnMoment", "TurnNote", "TurnNotes", "moment_words")

_CHECKPOINT, _NOTICE = "advisor.checkpoint", "agent.notice"
STALE = "Stale"


class ReviewPoint(StrEnum):
    """Where in a turn the review was asked for, in the runtime's own words."""

    KICKOFF = "kickoff"
    DRAFT_READY = "draft_ready"


class TurnMoment(StrEnum):
    """Where a Codex turn is. The last three are its three different ends."""

    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


_MOMENTS: Mapping[TurnMoment, str] = {
    TurnMoment.STARTED: "started", TurnMoment.COMPLETED: "ended",
    TurnMoment.FAILED: "failed", TurnMoment.INTERRUPTED: "interrupted",
}
_POINTS: Mapping[ReviewPoint, TurnMoment] = {
    ReviewPoint.KICKOFF: TurnMoment.STARTED, ReviewPoint.DRAFT_READY: TurnMoment.COMPLETED,
}


def moment_words(moment: TurnMoment, at: str) -> str:
    """`Codex turn ended 10:42`. A turn has no name of its own, so its time names it."""
    return f"Codex turn {_MOMENTS[moment]} {local_clock(at)}"


@dataclass(frozen=True, slots=True)
class ReviewedTurn:
    """The turn that one review was about. A kickoff may come before the host's first turn."""

    turn: str | None
    point: ReviewPoint
    at: str

    @classmethod
    def decode(cls, event: Mapping[str, Any]) -> ReviewedTurn:
        data = event["payload"]
        return cls(data["host_turn"], ReviewPoint(data["kind"]), event["at"])

    @property
    def words(self) -> str:
        return moment_words(_POINTS[self.point], self.at)


@dataclass(frozen=True, slots=True)
class TurnNote:
    """One note of the Advisor, with the turn it is about."""

    sequence: int
    text: str
    about: ReviewedTurn

    def words(self, *, stale: bool) -> str:
        return f"{self.about.words} · {STALE}" if stale else self.about.words


class TurnNotes:
    """A fold over the journal of one run. Reviews and notes beyond the last few are let go."""

    def __init__(self) -> None:
        self._reviews: OrderedDict[str, ReviewedTurn] = OrderedDict()
        self._notes: OrderedDict[int, TurnNote] = OrderedDict()
        self._newest: ReviewedTurn | None = None

    def observe(self, event: Mapping[str, Any]) -> tuple[TurnNote, ...]:
        """Take one event. Returns the notes that it makes stale: those of an earlier turn."""
        if event["kind"] == _CHECKPOINT:
            fresh = [note for note in self._notes.values() if not self.stale(note)]
            self._reviews[event["payload"]["turn"]] = self._newest = ReviewedTurn.decode(event)
            while len(self._reviews) > LIMITS.codex_turn_reviews_kept:
                self._reviews.popitem(last=False)
            return tuple(note for note in fresh if self.stale(note))
        if event["kind"] == _NOTICE and (about := self._reviews.get(event.get("turn") or "")) is not None:
            self._notes[event["seq"]] = TurnNote(event["seq"], event["payload"]["text"], about)
            while len(self._notes) > LIMITS.codex_turn_notes_shown:
                self._notes.popitem(last=False)
        return ()

    def read(self, events: Iterable[Mapping[str, Any]]) -> TurnNotes:
        for event in events:
            self.observe(event)
        return self

    def of(self, sequence: int) -> TurnNote | None:
        return self._notes.get(sequence)

    def stale(self, note: TurnNote, newest: str | None = None) -> bool:
        """NEWEST is the turn that Codex reports now. Without it, the newest reviewed turn decides."""
        about, latest = note.about, self._newest
        if newest is not None and about.turn != newest:
            return True
        # A review without a turn came before the host's first one: any later review is about something newer.
        return latest is not None and about is not latest and (about.turn is None or about.turn != latest.turn)

    @property
    def newest_first(self) -> tuple[TurnNote, ...]:
        return tuple(reversed(self._notes.values()))
