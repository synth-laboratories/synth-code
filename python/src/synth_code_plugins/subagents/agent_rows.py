"""The one row of every agent list: side agents (F2), subagents and swarm members (F3), and the rail.

A row says who, how it stands and since when. A second line appears only when the agent has something
to say. A standing is a word and a mark, so it reads the same without colour.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from synth_code.agent_incidents import SIGN_IN_NEEDED
from synth_code.cells import clip_words

__all__ = ["STANDINGS", "AgentRow", "Standing", "first_line", "refusal_lines", "render", "standing_of", "whole_items"]

_INDENT: Final = "      "
_NAME_CELLS_MIN: Final = 16
"""A long name gives way to the time only down to this many cells."""
_NAME_CELLS_LEAST: Final = 4
"""A name cut shorter than this says nobody: the need stands alone, any other agent keeps its name."""


class Standing(StrEnum):
    """How an agent stands. The value is the word a person reads."""

    NEEDS_YOU = "Needs you"
    UNAVAILABLE = "Unavailable"
    SIGN_IN = "Sign in required"
    BLOCKED = "Blocked"
    STALLED = "Stalled"
    LATE = "Late"
    DECLINED = "Declined"
    DENIED = "Denied"
    NEWS = "New finding"
    STALE = "Stale"
    RUNNING = "Running"
    STOPPING = "Stopping"
    FAILED = "Failed"
    REFUSED = "Refused"
    OVER_BUDGET = "Budget exceeded"
    TIMED_OUT = "Timed out"
    WATCHING = "Watching"
    READY = "Ready"
    QUEUED = "Queued"
    DONE = "Done"
    SUPERSEDED = "Superseded"
    RESTARTED = "Restarted"
    STOPPED = "Stopped"
    OFF = "Off"
    RUN_CLOSED = "Run closed"


@dataclass(frozen=True, slots=True)
class _Look:
    mark: str
    style: str
    rank: int
    """Rows are listed by rank: what needs the person is 0 or 1, what is over is last."""


STANDINGS: Final[dict[Standing, _Look]] = {
    Standing.NEEDS_YOU: _Look("●", "approval", 0),
    Standing.UNAVAILABLE: _Look("?", "approval", 1),
    Standing.SIGN_IN: _Look("○", "muted", 1),
    Standing.BLOCKED: _Look("×", "task-failed", 1),
    Standing.STALLED: _Look("!", "approval", 1),
    Standing.LATE: _Look("!", "approval", 2),
    Standing.DECLINED: _Look("−", "muted", 2),
    Standing.NEWS: _Look("○", "brand", 2),
    Standing.STALE: _Look("!", "approval", 3),
    Standing.RUNNING: _Look("◐", "task-running", 3),
    Standing.STOPPING: _Look("◐", "muted", 3),
    Standing.FAILED: _Look("×", "task-failed", 4),
    Standing.REFUSED: _Look("×", "task-failed", 4),
    Standing.OVER_BUDGET: _Look("×", "task-failed", 4),
    Standing.TIMED_OUT: _Look("×", "task-failed", 4),
    Standing.WATCHING: _Look("○", "muted", 5),
    Standing.READY: _Look("○", "muted", 5),
    Standing.QUEUED: _Look("○", "muted", 5),
    Standing.DONE: _Look("✓", "muted", 6),
    Standing.DENIED: _Look("−", "muted", 6),
    Standing.SUPERSEDED: _Look("−", "muted", 7),
    Standing.RESTARTED: _Look("−", "muted", 7),
    Standing.STOPPED: _Look("−", "muted", 7),
    Standing.OFF: _Look("−", "muted", 7),
    Standing.RUN_CLOSED: _Look("−", "muted", 7),
}

# The states whose own word is not the one a person reads.
_STATE_WORDS: Final = {
    "Approval needed": Standing.NEEDS_YOU,
    "Status unavailable": Standing.UNAVAILABLE,
    "Waiting for a decision": Standing.READY,
    "Cancelled": Standing.STOPPED,
}


def standing_of(state: str) -> Standing | None:
    """The standing a lifecycle state names; None for a label only its own runtime knows."""
    known = _STATE_WORDS.get(state)
    if known is not None:
        return known
    try:
        return Standing(state)
    except ValueError:
        return None


def first_line(rendered: str) -> str:
    """What a rendered result says first, with an ellipsis when it goes on. One that opens with its table
    gives the table's first data row: `markdown_text` draws a heading row over a `───` rule."""
    lines = [line.strip() for line in rendered.splitlines() if line.strip()]
    if not lines:
        return ""
    if len(lines) > 2 and not lines[1].strip("─━ "):
        return " · ".join(re.split(r"\s{2,}", lines[2])) + (" …" if len(lines) > 3 else "")
    return lines[0] + (" …" if len(lines) > 1 else "")


def whole_items(items: Sequence[str], width: int) -> str:
    """The items that fit as whole items, then how many are left out; "" when not even one fits."""
    for shown in range(len(items), 0, -1):
        left = len(items) - shown
        line = ", ".join(items[:shown]) + (f" +{left}" if left else "")
        if cell_len(line) <= width:
            return line
    return ""


@dataclass(frozen=True, slots=True)
class AgentRow:
    name: str
    standing: Standing | None
    """None: WORD is a label only the runtime that sent it knows."""
    word: str
    since: str = ""
    """How long it runs or ran, or when it last looked."""
    watches: tuple[str, ...] = ()
    says: str = ""
    """What it does now, waits for or last said."""
    unread: bool = False

    @classmethod
    def signed_out(cls, name: str, *, unread: bool) -> AgentRow:
        """A missing sign-in is the whole row: how the agent stands and the one step that changes it."""
        return cls(name, Standing.SIGN_IN, SIGN_IN_NEEDED, unread=unread)

    @property
    def rank(self) -> int:
        return STANDINGS[self.standing].rank if self.standing is not None else STANDINGS[Standing.READY].rank

    def _fit(self, width: int, lead: int) -> tuple[str, str]:
        """The name and the word in WIDTH: first the command goes, then the end of the name, then one of the two."""
        room = width - lead - cell_len(" · ")
        word = self.word
        if cell_len(self.name) + cell_len(word) > room:
            word = word.partition(" · /")[0]
        left = room - cell_len(word)
        if left >= min(_NAME_CELLS_LEAST, cell_len(self.name)):
            return clip_words(self.name, left), word
        needed = self.standing is not None and STANDINGS[self.standing].rank <= 1
        if needed and cell_len(word) <= width - lead:
            return "", word
        return clip_words(self.name, max(1, width - lead)), ""

    def _state(self, room: int, word: str) -> str:
        """The state in words, as much of it as fits whole."""
        if self.watches and self.standing is Standing.WATCHING:
            watched = whole_items(self.watches, room - cell_len(f"{word} "))
            word = f"{word} {watched}" if watched else word
        full = f"{word} · {self.since}" if self.since else word
        return full if cell_len(full) <= room else word

    def heading(self, width: int, cursor: str = "") -> tuple[str, tuple[Segment, ...]]:
        look = STANDINGS[self.standing] if self.standing is not None else STANDINGS[Standing.READY]
        tint = Style(meta={"task_state": look.style})
        lead = f"{cursor}{look.mark} "
        name, word = self._fit(width, cell_len(lead))
        timed = cell_len(lead) + cell_len(f" · {self.word} · {self.since}")
        if self.since and cell_len(name) + timed > width and width - timed >= _NAME_CELLS_MIN:
            name = clip_words(self.name, width - timed)
        between = " · " if name and word else ""
        state = self._state(width - cell_len(lead) - cell_len(name) - cell_len(between), word) if word else ""
        return "detail", (
            Segment(cursor),
            Segment(f"{look.mark} ", tint),
            Segment(name, Style(bold=True) if cursor.strip() else None),
            Segment(f"{between}{state}", tint),
        )

    def rows(self, width: int, cursor: str = "") -> list[tuple[str, object]]:
        shown: list[tuple[str, object]] = [self.heading(width, cursor)]
        if self.says and width > len(_INDENT) + 1:
            line = clip_words(self.says, width - len(_INDENT))
            shown.append(("detail" if self.unread or self.standing is Standing.NEEDS_YOU else "muted", _INDENT + line))
        elif self.standing is Standing.WATCHING and self.since and self.since not in _text(shown[0][1]):
            # What an agent watches takes the whole first line of a narrow list; when it last looked still shows.
            shown.append(("muted", _INDENT + clip_words(self.since, max(1, width - len(_INDENT)))))
        elif (step := self.word.partition(" · /")[2]) and f"/{step}" not in _text(shown[0][1]) and (
                len(_INDENT) + 1 + cell_len(step) <= width):
            shown.append(("detail", f"{_INDENT}/{step}"))
        return shown


def refusal_lines(refused: Iterable[str], now: tuple[str, str] | None, width: int) -> list[tuple[str, str]]:
    """`Too many at once · 4 more can start`: each reason once, and what can start NOW beside the one that holds.

    The heading above counts the refused ones; two reasons share them out.
    """
    counts = Counter(refused)
    shared = len(counts) > 1
    if now is not None and now[0] not in counts:
        counts[now[0]] = 0
    lines = []
    for reason, count in counts.items():
        said = f"{count} refused · {reason}" if shared and count else reason
        if now is None or reason != now[0]:
            lines.append(("muted", said))
        elif cell_len(whole := f"{said} · {now[1]}") <= width:
            lines.append(("detail", whole))
        else:
            lines += [("detail", said), ("muted", now[1])]
    return lines


def _text(segments: Iterable[Segment]) -> str:
    return "".join(segment.text for segment in segments)


def render(rows: Iterable[tuple[str, AgentRow]], width: int, selected: str | None) -> list[tuple[str, object]]:
    """The list as it is painted. The order is the caller's (`AgentRow.rank`)."""
    return [
        line for key, row in rows for line in row.rows(width, "› " if key == selected else "  ")
    ]
