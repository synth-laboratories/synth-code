"""How much every agent has done in this run: its finished turns, their tokens and what became of its messages
to Core, added up from the journal.

A client keeps only the last events, so the sums are read from the record itself, from its first event on.
Until all of it was read there is no sum to show: a part would pass for the whole. A turn whose provider
reported no tokens is counted as such and never as zero.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Protocol

from .agent_labels import TOKENS_UNAVAILABLE, lost_answers_label
from .agent_notes import CoreNotes, concerns_notes
from .limits import LIMITS
from .side_model_bindings import TokenCounts

__all__ = ["AgentTotals", "EventPages"]

_SKIPPED = "side_digest.skipped_unchanged"
_FINISHED = "turn.finished"
_COMPLETED = "completed"
# Manager also answers its owner, so not each of its turns is a review.
_MANAGER = "manager"


class EventPages(Protocol):
    """The journal of one run, read forward from a cursor."""

    def page(self, after: int, /) -> list: ...


@dataclass(frozen=True, slots=True)
class _Sum:
    completed: int = 0
    ended: int = 0  # turns that failed or were stopped
    tokens: int = 0
    unreported: int = 0  # turns without a token count
    repeated: int = 0  # calls sent again after a lost answer

    def add(self, outcome: str, tokens: int | None, repeated: int) -> _Sum:
        return _Sum(
            self.completed + (outcome == _COMPLETED), self.ended + (outcome != _COMPLETED),
            self.tokens + (tokens or 0), self.unreported + (tokens is None), self.repeated + repeated)

    def label(self, noun: str) -> str:
        turns = self.completed + self.ended
        parts = [f"{self.completed:,} {noun if self.completed == 1 else noun + 's'}"]
        if self.ended:
            parts.append(f"{self.ended:,} not finished")
        if self.unreported < turns:
            parts.append(f"{self.tokens:,} tokens")
        if self.unreported:
            parts.append(TOKENS_UNAVAILABLE if self.unreported == turns
                         else f"{self.unreported:,} without a token count")
        if self.repeated:
            parts.append(lost_answers_label(self.repeated))
        return " · ".join(parts)


@dataclass(frozen=True, slots=True)
class _Tally:
    """The sums of the events up to `cursor`. `whole` says that the record had no more when it was read."""

    cursor: int = 0
    whole: bool = False
    sums: Mapping[str, _Sum] = field(default_factory=lambda: MappingProxyType({}))
    skipped: frozenset[str] = frozenset()  # turns that settled without asking a model and have not finished yet
    notes: CoreNotes = field(default_factory=CoreNotes)

    def after(self, events: list) -> _Tally:
        sums, skipped, cursor = dict(self.sums), set(self.skipped), self.cursor
        for event in events:
            if event["seq"] <= cursor:
                raise ValueError("event_cursor_stalled")
            cursor, kind, data = event["seq"], event["kind"], event["payload"]
            if kind == _SKIPPED:
                skipped.add(event["turn"])
            elif kind == _FINISHED and event["turn"] in skipped:
                skipped.discard(event["turn"])
            elif kind == _FINISHED:
                counted = TokenCounts.from_mapping(data.get("usage"))
                sums[data["role"]] = sums.get(data["role"], _Sum()).add(
                    data["outcome"]["kind"], counted.display_total if counted is not None else None,
                    data.get("repeated_calls") or 0)
        return _Tally(
            cursor, sums=MappingProxyType(sums), skipped=frozenset(skipped), notes=self.notes.after(events))

    def read_on(self, journal: EventPages, pages: int) -> _Tally:
        """At most PAGES further pages of JOURNAL."""
        tally = self
        for _ in range(pages):
            events = journal.page(tally.cursor)
            if not events:
                return replace(tally, whole=True)
            tally = tally.after(events)
        return tally


class AgentTotals:
    """The sums of one run, read again only after an event that changes them."""

    def __init__(self) -> None:
        self._tally = _Tally()
        self._told = 0  # the newest event that this client was told of and that changes a sum
        self._confirmed: set[int] = set()  # messages to Core that the runtime itself says arrived
        self._asked: int | None = None
        self._failed = False
        self._reading: Future[_Tally] | None = None

    @property
    def partial(self) -> bool:
        """Some of the record is still to be read."""
        return not self._tally.whole or self._told > self._tally.cursor

    def note(self, event: Mapping) -> None:
        if event["kind"] == _FINISHED or concerns_notes(event):
            self._told = max(self._told, event["seq"])

    def confirm(self, message: int) -> None:
        """The runtime's snapshot says that this message reached Core."""
        self._confirmed.add(message)

    def read(self, journal: EventPages) -> None:
        """Read on in this thread, a bounded part at a time."""
        if self.partial:
            self._tally = self._tally.read_on(journal, LIMITS.agent_totals_pages_per_read)

    def refresh(self, journal: EventPages, submit: Callable[..., Future[_Tally]]) -> bool:
        """Read on through SUBMIT, which runs it beside the caller. True when there are new sums to draw.

        A read that failed is tried again after the next such event.
        """
        if self._reading is not None:
            if not self._reading.done():
                return False
            reading, self._reading = self._reading, None
            self._failed = reading.exception() is not None
            if self._failed:
                return True
            before, self._tally = self._tally, reading.result()
            if not self.partial:
                return True
            if self._tally.cursor > before.cursor:
                self._asked = None
        if self.partial and self._asked != self._told:
            self._asked = self._told
            self._reading = submit(self._tally.read_on, journal, LIMITS.agent_totals_pages_per_read)
        return False

    def label(self, *roles: str) -> str:
        """What the agent recorded under ROLES did in all; empty while the record is still being read."""
        if self._failed:
            return "In all · Unavailable"
        if not self._tally.whole:
            return ""
        sums = [self._tally.sums[role] for role in roles if role in self._tally.sums]
        if not sums:
            return ""
        total = _Sum(*(sum(column) for column in zip(*((s.completed, s.ended, s.tokens, s.unreported, s.repeated) for s in sums))))
        return " · ".join(filter(None, (
            "In all", total.label("turn" if _MANAGER in roles else "review"),
            self._tally.notes.label(roles, self._confirmed))))
