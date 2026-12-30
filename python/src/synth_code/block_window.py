"""Which rows of a long panel stand on a short screen, and the line that says how many more there are."""
from __future__ import annotations

from dataclasses import dataclass

__all__ = ["Span", "span"]


@dataclass(frozen=True, slots=True)
class Span:
    """Rows `first` up to `end` of `total` are on the screen."""

    first: int
    end: int
    total: int

    @property
    def more(self) -> str:
        """`↑ 3 more · ↓ 12 more`, or nothing when every row is on the screen."""
        below = self.total - self.end
        return " · ".join(filter(None, (f"↑ {self.first} more" if self.first else "", f"↓ {below} more" if below else "")))


def span(total: int, room: int, first: int = 0) -> Span:
    """ROOM lines from row FIRST on. When rows are left out, the last line is for the sign, while a row still fits above it."""
    assert total >= 0 and room >= 0
    if total <= room:
        return Span(0, total, total)
    fits = room - 1 if room > 1 else room
    first = max(0, min(first, total - fits))
    return Span(first, first + fits, total)
