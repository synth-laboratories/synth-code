"""The quiet groups directly above the terminal's message box: jobs, watchers and automations that are still there."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from .automation_model import AutomationState
from .automation_standing import ENTRIES_MAX, GROUP_LABEL, LINES_MAX, Room, StandingGroup, StandingView, rooms
from .automation_view import AutomationsView
from .automation_words import STATE_LABEL
from .cells import cell_width, fit_cells
from .terminal_dock import Line, Segment

__all__ = ["Spot", "StandingFrame", "StandingStack"]

# An entry that ends and one that begins at once leave the box where it is.
GRACE_SECONDS: Final = 2.0
# A narrower terminal shows the names of the groups alone.
OPEN_CELLS_MIN: Final = 48
# The stack takes one row in this many of the conversation's.
_ROOM_SHARE: Final = 3
_PURPOSE_CELLS_MIN: Final = 28  # What the purpose keeps before the note is cut to the state or left out.
_MARKS: Final[Mapping[AutomationState, tuple[str, str]]] = {
    AutomationState.RUNNING: ("◆", "task-running"),
    AutomationState.WAITING: ("◇", "muted"),
    AutomationState.PAUSED: ("◇", "muted"),
    AutomationState.STALE: ("!", "task-failed"),
    AutomationState.FAILED: ("×", "task-failed"),
    AutomationState.DONE: ("◇", "muted"),
    AutomationState.CANCELLED: ("◇", "muted"),
}


@dataclass(frozen=True, slots=True)
class Spot:
    """What the arrow keys can stand on: the name of a group, or one entry of it."""

    group: StandingGroup
    entry: str | None = None


@dataclass(frozen=True, slots=True)
class _Entry:
    id: str
    state: AutomationState
    view: StandingView
    # When it was found gone; it keeps its line for the grace.
    gone_at: float | None = None


@dataclass(frozen=True, slots=True)
class StandingFrame:
    """The painted rows. JOB_LINES is the room that the tray of jobs has under its name."""

    spots: tuple[Spot, ...]
    job_lines: int
    paint: Callable[[Sequence[tuple[str, str]]], list[Line]]

    def next(self, spot: Spot | None, step: int) -> Spot | None:
        """The place STEP away; from the message box the first entry, before any name of a group."""
        if spot in self.spots:
            return self.spots[(self.spots.index(spot) + step) % len(self.spots)]
        return next((one for one in self.spots if one.entry is not None), self.spots[0] if self.spots else None)


class StandingStack:
    """Which groups are folded, which states were seen, and what stands now."""

    def __init__(self, saved: Mapping[str, object] | None = None) -> None:
        saved = saved if isinstance(saved, Mapping) else {}
        folded, seen = saved.get("folded"), saved.get("seen")
        names = {group.value for group in StandingGroup}
        self._folded = {StandingGroup(name) for name in folded if name in names} if isinstance(folded, list) else set()
        self._seen: dict[str, str] = (
            {name: state for name, state in seen.items() if isinstance(state, str)} if isinstance(seen, dict) else {})
        self._view: AutomationsView | None = None
        self._entries: dict[str, _Entry] = {}
        # The group a person opened last, which has its lines before the others and in a low window too.
        self._first: StandingGroup | None = None
        self._open: frozenset[StandingGroup] = frozenset()
        self._low = False

    def snapshot(self) -> dict[str, object]:
        return {"folded": sorted(self._folded), "seen": dict(self._seen)}

    def toggle(self, group: StandingGroup) -> None:
        """Open GROUP, or fold it. Where the window folds by itself, the session keeps no fold of it."""
        if group in self._open:
            self._first = None
            if not self._low:
                self._folded.add(group)
            return
        self._folded.discard(group)
        self._first = group

    def see(self, automation_id: str | None) -> None:
        """The person has the detail of this one open."""
        entry = None if automation_id is None else self._entries.get(automation_id)
        if entry is not None and entry.view.until_seen:
            self._seen[entry.id] = entry.state.value

    def hold(self, view: AutomationsView | None, now: float, pills: Collection[str] = ()) -> None:
        """Take the list as it was last read; NOW is monotonic. One of PILLS stands as a pill and gets no line here."""
        if view is not None and view is not self._view:
            self._view = view
            # One that recovered is news again when it fails the next time.
            states = {detail.row.id: detail.row.state.value for detail in view.details}
            self._seen = {name: state for name, state in self._seen.items() if states.get(name) == state}
        details = () if self._view is None else self._view.details
        here = {
            detail.row.id: _Entry(detail.row.id, detail.row.state, detail.standing) for detail in details
            if detail.standing is not None and detail.row.id not in pills
            and not (detail.standing.until_seen and detail.row.id in self._seen)}
        words = {detail.row.id: detail for detail in details}
        for name, entry in self._entries.items():
            if name in here or name in pills or entry.gone_at is not None and now - entry.gone_at >= GRACE_SECONDS:
                continue
            detail = words.get(name)
            if detail is not None and detail.standing is not None:
                continue  # It is still there: the person has seen it, and wants it gone now.
            state = entry.state if detail is None else detail.row.state
            here[name] = replace(
                entry, state=state, gone_at=now if entry.gone_at is None else entry.gone_at,
                view=entry.view if detail is None else replace(entry.view, note=STATE_LABEL[state], until_seen=False))
        self._entries = dict(sorted(here.items(), key=lambda item: not item[1].view.until_seen))

    def timeout_ms(self, now: float) -> int | None:
        left = [entry.gone_at + GRACE_SECONDS - now for entry in self._entries.values() if entry.gone_at is not None]
        return max(0, math.ceil(min(left) * 1000)) if left else None

    def frame(
        self, job_ids: Sequence[str], selected: Spot | None, *, width: int, view: int, waits: bool = False,
    ) -> StandingFrame:
        """VIEW are the rows that the conversation and the stack share; a request that WAITS leaves only the names."""
        members: dict[StandingGroup, list[str]] = {group: [] for group in StandingGroup}
        members[StandingGroup.JOBS] = list(job_ids)
        for entry in self._entries.values():
            members[entry.view.group].append(entry.id)
        groups = [group for group in StandingGroup if members[group]]
        room = min(LINES_MAX, max(0, view // _ROOM_SHARE))
        low = waits or width < OPEN_CELLS_MIN
        counts = [len(members[group]) for group in groups]
        first = groups.index(self._first) if self._first in groups and not waits else None
        if first is not None:
            # What a person opens may take more than the share, but not the whole conversation.
            room = max(room, min(LINES_MAX, view // 2, len(groups) + min(counts[first], ENTRIES_MAX + 1)))
        folded = [group in self._folded or low and place != first for place, group in enumerate(groups)]
        got = rooms(counts, folded, room, first)
        self._open = frozenset(group for group, part in zip(groups, got, strict=True) if part.entries)
        self._low = low
        groups, got = groups[:room], got[:room]
        spots = tuple(
            spot for group, part in zip(groups, got, strict=True)
            for spot in (Spot(group), *(Spot(group, name) for name in members[group] if part.entries)))
        jobs = next((part for group, part in zip(groups, got, strict=True) if group is StandingGroup.JOBS), Room(0, 0))

        def paint(tray: Sequence[tuple[str, str]]) -> list[Line]:
            """TRAY are the rows of the jobs, which carry their own question before a stop."""
            lines: list[Line] = []
            for group, part in zip(groups, got, strict=True):
                lines.append(self._name(group, len(members[group]), bool(part.entries), selected == Spot(group)))
                if group is StandingGroup.JOBS:
                    lines.extend((Segment("  ", style), Segment(fit_cells(text, width - 2), style)) for style, text in tray)
                    continue
                lines.extend(self._entries_shown(members[group], part, selected, width))
            if StandingGroup.JOBS not in groups:
                lines[:0] = [(Segment(text, style),) for style, text in tray]
            return lines

        return StandingFrame(spots, jobs.lines, paint)

    def _name(self, group: StandingGroup, count: int, is_open: bool, selected: bool) -> Line:
        name = Segment(f"{'⌄' if is_open else '▸'} {GROUP_LABEL[group]} {count}", "selection" if selected else "muted")
        alerts = [entry for entry in self._entries.values() if entry.view.group is group and entry.view.until_seen]
        if is_open or not alerts:
            return (name,)
        states = [entry.state for entry in alerts]
        said = " · ".join(
            f"{states.count(state)} {STATE_LABEL[state].lower()}" for state in (AutomationState.FAILED, AutomationState.STALE)
            if state in states)
        return name, Segment(f" · {said}", "task-failed")

    def _entries_shown(self, names: Sequence[str], part: Room, selected: Spot | None, width: int) -> list[Line]:
        at = next((place for place, name in enumerate(names) if selected is not None and selected.entry == name), 0)
        start = max(0, at - part.entries + 1)
        shown = names[start:start + part.entries]
        lines = [_line(self._entries[name], width, selected is not None and selected.entry == name) for name in shown]
        if part.entries and part.more:
            lines.append((Segment(f"    {part.more} more", "muted"),))
        return lines


def _line(entry: _Entry, width: int, selected: bool) -> Line:
    """`  ◆ Watch the 10M run until it finishes          Last check 2:31 PM`."""
    mark, tone = _MARKS[entry.state]
    head, kind = f"  {mark} ", entry.view.tag + "  " if entry.view.tag else ""
    room = width - cell_width(head) - cell_width(kind)
    note = entry.view.note
    alert = entry.view.until_seen
    purpose = entry.view.purpose
    # The purpose goes before a time; that it failed goes before the purpose.
    if room - cell_width(note) - 2 < min(_PURPOSE_CELLS_MIN, cell_width(purpose)):
        note = STATE_LABEL[entry.state] if alert else ""
    taken = cell_width(note) + 2 if note else 0
    if (space := room - taken) < cell_width(purpose):
        purpose = fit_cells(purpose, max(0, space - 1)).rstrip() + "…"
    gap = " " * max(0, room - cell_width(purpose) - cell_width(note))
    if selected:
        return (Segment(head + kind + purpose + gap + note, "selection"),)
    return (
        Segment(head, tone), Segment(kind, "task-running"), Segment(purpose, "detail"),
        Segment(gap + note, tone if alert else "muted"))
