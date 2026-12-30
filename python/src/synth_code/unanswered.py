"""Core's last turn ended without an answer: what the owner may still do about their question."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Final
from uuid import NAMESPACE_OID, uuid5

from .agent_labels import RECOVERY_LABELS, Recovery
from .client import Client, Rejected
from .commands import StatusRow
from .limits import LIMITS
from .unfinished_work import send_again

__all__ = ["Unanswered", "UnansweredJournal", "UnansweredView", "ask_again"]

_CORE: Final = "core"
_STARTS: Final = frozenset({"turn.reserved", "turn.started"})


@dataclass(frozen=True, slots=True)
class Unanswered:
    """The owner's own message whose turn failed. `question` is its input id."""

    question: str

    @property
    def operation(self) -> str:
        """The id of the new message. It comes from the question, so a second press is the same message."""
        return uuid5(NAMESPACE_OID, f"send-again:{self.question}").hex

    @property
    def label(self) -> str:
        return f"No answer · Enter {RECOVERY_LABELS[Recovery.SEND_AGAIN].lower()}"


@dataclass(frozen=True, slots=True)
class _Read:
    """What was found when the journal ended at `cursor`."""

    cursor: int
    found: Unanswered | None


def _last_unanswered(newest_first: Iterable[Mapping], *, known: _Read | None = None) -> Unanswered | None:
    """Read back from the end of the journal: Core's failed turn, what started it, and who wrote that.

    `None` when a newer message, a running turn, a refusal, a wake, an automation or another agent is found.
    KNOWN is what was found up to an earlier event.
    """
    turn = question = None
    for event in newest_first:
        kind, data = event["kind"], event["payload"]
        if question is not None:
            if kind == "input.received" and data.get("id") == question:
                return Unanswered(question) if data.get("from") == "owner" else None
        elif turn is not None:
            if kind == "turn.reserved" and data.get("id") == turn:
                match data.get("trigger"):
                    case {"cause": {"kind": "input", "id": str(question)}}:
                        continue
                return None
        elif known is not None and event["seq"] <= known.cursor:
            return known.found
        elif kind == "input.received" and data.get("target") == _CORE:
            return None  # A newer message is on its way.
        elif data.get("role") == _CORE and kind in _STARTS | {"turn.finished"}:
            turn = event.get("turn") or data.get("id")
            if kind in _STARTS or not isinstance(turn, str):
                return None
            outcome = data.get("outcome")
            if not (isinstance(outcome, Mapping) and outcome.get("kind") == "failed"):
                return None
            from .turn_failure import may_ask_again

            if not may_ask_again(data):
                return None
    return None


def _back(client: Client, cursor: int, recent: Sequence[Mapping]) -> Iterator[Mapping]:
    """The journal up to CURSOR from its end: RECENT, then the pages before it, read as they are needed."""
    yield from reversed(recent)
    first = recent[0]["seq"] if recent else cursor + 1
    while first > 1:
        start = after = max(0, first - 1 - LIMITS.client_event_page_rows)
        rows: list[Mapping] = []
        while after < first - 1 and (page := client.page(after)):
            rows += [event for event in page if event["seq"] < first]
            after = page[-1]["seq"]
        yield from reversed(rows)
        first = start + 1


def ask_again(client: Client, held: Unanswered) -> StatusRow:
    """Send the question again. The conversation shows it, so the foot of the screen says nothing."""
    send_again(client, held.question, held.operation)
    return StatusRow("")


class UnansweredView:
    """Reads the journal again only when it grew."""

    def __init__(self) -> None:
        self._read: tuple[int, int] | None = None
        self._found: Unanswered | None = None

    def current(self, cursor: int, events: Sequence[Mapping]) -> Unanswered | None:
        if (read := (cursor, len(events))) != self._read:
            self._read, self._found = read, _last_unanswered(reversed(events))
        return self._found


class UnansweredJournal:
    """The same for a client that holds only the newest events: a long turn is followed back to its question."""

    def __init__(self, client: Client) -> None:
        self._client = client
        self._read: _Read | None = None

    def current(self, cursor: int, recent: Sequence[Mapping] = ()) -> Unanswered | None:
        known = self._read if self._read is not None and self._read.cursor <= cursor else None
        if known is None or known.cursor != cursor:
            known = _Read(cursor, _last_unanswered(_back(self._client, cursor, recent), known=known))
            self._read = known
        return known.found

    def ask_again(self, cursor: int, question: str) -> None:
        """Send QUESTION again while it is the unanswered one. A repeated press finds its message and sends none."""
        held = Unanswered(question)
        if self.current(cursor) == held:
            ask_again(self._client, held)
        elif not self._sent(held):
            raise ValueError("message_changed")

    def _sent(self, held: Unanswered) -> bool:
        try:
            return self._client.send("get_input", id=held.operation)["target"] == _CORE
        except Rejected:
            return False
