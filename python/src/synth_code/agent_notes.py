"""What became of the messages that agents sent to Core in this run, read from the journal.

The journal names a message that opened a turn of Core, and each recommendation that Core was handed. It has no
fact for any other message that reached a running turn. Core takes queued messages in order, so a later one that
arrived proves the earlier ones; what nothing proves is counted as not recorded, never as undelivered.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType

from .agent_labels import ANSWER_COUNTS, Answer

__all__ = ["CoreNotes", "concerns_notes"]

_CORE = "core"
_RESERVED, _MESSAGE = "turn.reserved", "agent.message"
_REVIEWED, _INCLUDED, _RESOLVED = "advisor.review.finished", "advisor.handoff_included", "advisor.handoff_resolved"


@dataclass(frozen=True, slots=True)
class _Note:
    role: str
    queued: bool  # it waits in line; a recommendation leaves the line when newer evidence replaces it
    included: bool = False
    answer: Answer | None = None


def concerns_notes(event: Mapping) -> bool:
    """EVENT is a message to Core or says what became of one."""
    kind, data = event["kind"], event["payload"]
    return (kind in (_INCLUDED, _RESOLVED) or kind == _MESSAGE and data["to"] == _CORE
            or kind == _RESERVED and bool(data.get("inbox")))


def _handed(kind: str, data: Mapping) -> frozenset[int]:
    """The messages that this event says a request of Core carried."""
    if kind == _RESERVED and data["role"] == _CORE:
        return frozenset(row["event"] for row in data.get("inbox", ()))
    return frozenset({data["message_seq"]}) if kind == _INCLUDED and data["recipient"] == _CORE else frozenset()


@dataclass(frozen=True, slots=True)
class CoreNotes:
    """The messages to Core by the number of their event."""

    notes: Mapping[int, _Note] = field(default_factory=lambda: MappingProxyType({}))
    taken: int = 0  # the newest message that a recorded request of Core carried

    def after(self, events: Iterable[Mapping]) -> CoreNotes:
        notes, taken = dict(self.notes), self.taken
        for event in events:
            kind, data = event["kind"], event["payload"]
            if kind == _MESSAGE and data["to"] == _CORE and data["summary"]:
                notes[event["seq"]] = _Note(data["from"], queued=data.get("mode") == "queue")
                continue
            handed = _handed(kind, data)
            taken = max(taken, *handed, 0)
            for seq in notes.keys() & handed:
                notes[seq] = replace(notes[seq], included=True)
            if (seq := data.get("message_seq")) in notes:
                if kind == _REVIEWED:
                    notes[seq] = replace(notes[seq], queued=False)
                elif kind == _RESOLVED:
                    notes[seq] = replace(notes[seq], answer=Answer(data["disposition"]))
        return CoreNotes(MappingProxyType(notes), taken)

    def label(self, roles: Iterable[str], confirmed: Iterable[int]) -> str:
        """How many messages of ROLES reached Core and what it answered. The runtime's snapshot named those in CONFIRMED."""
        taken = max([self.taken, *(seq for seq in confirmed if seq in self.notes and self.notes[seq].queued)])
        sent = [(seq, note) for seq, note in self.notes.items() if note.role in roles]
        delivered = sum(note.included or (note.queued and seq <= taken) for seq, note in sent)
        return " · ".join(filter(None, (_delivery_label(len(sent), delivered), *_answer_labels(note for _, note in sent))))


def _delivery_label(sent: int, delivered: int) -> str:
    if not sent:
        return ""
    unrecorded = sent - delivered
    if not delivered:
        return f"{_counted(sent)} to Core · Delivery not recorded"
    label = f"{_counted(delivered)} delivered to Core"
    return f"{label} · {unrecorded:,} without a delivery record" if unrecorded else label


def _answer_labels(notes: Iterable[_Note]) -> Iterable[str]:
    answered = Counter(note.answer for note in notes)
    return (f"{answered[answer]:,} {words}" for answer, words in ANSWER_COUNTS.items() if answered[answer])


def _counted(notes: int) -> str:
    return f"{notes:,} {'note' if notes == 1 else 'notes'}"
