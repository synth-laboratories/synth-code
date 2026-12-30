"""Shared rows and scrolling for terminal docks, independent of context collection."""

from __future__ import annotations

import curses
from collections.abc import Sequence
from dataclasses import dataclass

from .limits_python import LIMITS as PY_LIMITS

CLOSE_HINT = "Esc to close"
SCROLL_HINT = "↑↓ scroll"
# Transcript rows the dock always leaves on screen.
TRANSCRIPT_ROWS_MIN = PY_LIMITS.terminal_transcript_rows


@dataclass(frozen=True, slots=True)
class Segment:
    text: str
    style: str = ""
    bold: bool = False


Line = tuple[Segment, ...]


def fit(lines: Sequence[Line], room: int, offset: int = 0) -> list[Line]:
    """The dock from row ``offset`` in at most ``room`` rows; a clipped dock ends with how many rows are below."""
    if room <= 0 or not lines:
        return []
    shown = list(lines)
    if len(shown) + 1 <= room:
        return [*shown, (Segment(CLOSE_HINT, "muted"),)]
    if room == 1:
        return [shown[0]]
    page = room - 1
    start = max(0, min(offset, len(shown) - page))
    below = len(shown) - start - page
    more = [f"+{below} more {'row' if below == 1 else 'rows'}"] if below else []
    return [*shown[start : start + page], (Segment(" · ".join([*more, SCROLL_HINT, CLOSE_HINT]), "muted"),)]


def fit_below_transcript(lines: Sequence[Line], room: int, offset: int = 0) -> list[Line]:
    """`fit`, led by one blank row taken from the dock's own rows, so the dock never sits flush
    against the last transcript row (qya51 12B)."""
    docked = fit(lines, room - 1, offset)
    return [(), *docked] if docked else fit(lines, room, offset)


@dataclass(slots=True)
class DockScroll:
    """Where the open dock stands. A dock that fits whole takes no key."""

    offset: int = 0
    page: int = 0
    end: int = 0

    def paint(self, lines: Sequence[Line], room: int) -> list[Line]:
        """The dock's rows in ROOM rows below the transcript."""
        self.page = max(1, room - 2)
        # Below three rows there is no room for the hint, so nothing says that it scrolls.
        self.end = max(0, len(lines) - self.page) if room > 2 and len(lines) + 2 > room else 0
        self.offset = min(self.offset, self.end)
        return fit_below_transcript(lines, room, self.offset)

    def move(self, rows: int) -> bool:
        """Scroll by ROWS; whether this dock scrolls at all."""
        self.offset = max(0, min(self.end, self.offset + rows))
        return self.end > 0

    def press(self, key: int | str) -> bool:
        """The arrows and the page keys, as in every other view that is longer than the screen."""
        rows = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -self.page, curses.KEY_NPAGE: self.page}.get(key)
        return rows is not None and self.move(rows)
