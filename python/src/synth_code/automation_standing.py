"""What still watches or runs for the person, as one line above the message box: its group, kind, purpose and last sign.

Both clients show these lines. How many of them fit is decided here too, so a low window folds alike in both.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from .automation_inline import CHECK_ID, CardView
from .automation_model import AutomationKind, AutomationRow, AutomationState, PanelDefinition
from .automation_words import KIND_LABEL, STATE_LABEL, plain

__all__ = ["GROUP_LABEL", "Room", "StandingGroup", "StandingView", "rooms", "standing_view"]

ENTRIES_MAX: Final = 3  # Lines of one open group before "N more".
LINES_MAX: Final = 6  # Lines of all groups together, their names included.


class StandingGroup(StrEnum):
    """In the order in which they stand above the message box."""

    JOBS = "jobs"
    WATCHERS = "watchers"
    AUTOMATIONS = "automations"


GROUP_LABEL: Final[Mapping[StandingGroup, str]] = MappingProxyType({
    StandingGroup.JOBS: "Jobs",
    StandingGroup.WATCHERS: "Watchers",
    StandingGroup.AUTOMATIONS: "Automations",
})
_WATCHING: Final = frozenset({AutomationKind.CHECK, AutomationKind.EVENT})
_ENDED: Final = frozenset({AutomationState.DONE, AutomationState.CANCELLED})
_ALERT: Final = frozenset({AutomationState.FAILED, AutomationState.STALE})


@dataclass(frozen=True, slots=True)
class StandingView:
    """`until_seen`: its state asks for a look, and the line goes once the person had it."""

    group: StandingGroup
    kind: str  # For VoiceOver; what is drawn is `tag`.
    tag: str
    purpose: str
    note: str
    until_seen: bool

    def to_dict(self) -> dict[str, object]:
        return {"group": self.group.value, "kind": self.kind, "tag": self.tag, "purpose": self.purpose, "note": self.note,
                "until_seen": self.until_seen}


def standing_view(row: AutomationRow, card: CardView) -> StandingView | None:
    """None for one that has ended: its card in the conversation says how."""
    if row.state in _ENDED:
        return None
    alert = row.state in _ALERT
    latest = card.latest if alert else card.latest.partition(" · ")[0]
    said = STATE_LABEL[row.state] if alert or row.state is AutomationState.PAUSED else ""
    return StandingView(
        group=_group(row), kind=KIND_LABEL[row.kind],
        # The name of the group says already that it is a watcher.
        tag="" if row.kind is AutomationKind.CHECK else KIND_LABEL[row.kind], purpose=_purpose(row, card),
        note=" · ".join(filter(None, (said, latest))),
        until_seen=alert)


def _group(row: AutomationRow) -> StandingGroup:
    wakes = isinstance(row.definition, PanelDefinition) and row.definition.monitor_id is not None
    return StandingGroup.WATCHERS if row.kind in _WATCHING or wakes else StandingGroup.AUTOMATIONS


def _purpose(row: AutomationRow, card: CardView) -> str:
    """A monitor of an agent and a live panel have no name but an id; the others have the one the owner approved."""
    if row.id.startswith(CHECK_ID) or isinstance(row.definition, PanelDefinition):
        return card.does
    return f"{plain(row.label)} · {card.does}"


@dataclass(frozen=True, slots=True)
class Room:
    """The lines one group gets under its name. MORE counts the entries that got none; no line at all is folded."""

    entries: int
    more: int

    @property
    def lines(self) -> int:
        return self.entries + (self.more > 0) if self.entries else 0


def rooms(counts: Sequence[int], folded: Sequence[bool], lines: int, first: int | None = None) -> list[Room]:
    """Share LINES among groups of COUNTS entries, each with its name; one that would show only a count is folded.

    FIRST is the group a person just opened: it takes what it needs before the others get any.
    """
    left = min(lines, LINES_MAX) - len(counts)
    wants = [0 if shut else min(count, ENTRIES_MAX) + (count > ENTRIES_MAX) for count, shut in zip(counts, folded, strict=True)]
    while True:
        gets, free = [0] * len(counts), left
        if first is not None and free > 0:
            gets[first] = min(wants[first], free)
            free -= gets[first]
        while free > 0 and any(got < want for got, want in zip(gets, wants, strict=True)):
            for place, want in enumerate(wants):
                if free > 0 and gets[place] < want:
                    gets[place], free = gets[place] + 1, free - 1
        # The last of them goes first: one line for several entries could only count them.
        bare = [place for place, got in enumerate(gets) if got == 1 < counts[place]]
        if not bare:
            break
        wants[bare[-1]] = 0
    return [_room(count, got) for count, got in zip(counts, gets, strict=True)]


def _room(count: int, lines: int) -> Room:
    if lines == 0:
        return Room(0, count)
    return Room(count, 0) if lines >= count else Room(lines - 1, count - lines + 1)
