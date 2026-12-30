"""A card of a connected tool's result in the terminal's text, and the reading of the cards beside the conversation.

The first row says what it is, how it stands and what it cost; then its blocks. A card asks nothing of a server: it is
drawn from the journal. Which numbers `/results` takes for a card and its sources stands in the rows themselves.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import Future
from datetime import UTC, datetime
from time import monotonic
from typing import Final

from .cells import fit_cells, wrap_cells
from .client import Client
from .limits import LIMITS
from .render_types import Row
from .result_cards import Block, Card, CardState, Fields, Item, Items, ResultCards, Table, Words, read_cards
from .tool_render import width_cells

__all__ = ["ResultFeed", "lasted", "result_rows"]

_INDENT: Final = "  "
_CHANGES: Final = frozenset({
    "tool.started", "tool.settled", "tool.finished", "tool.approval_pending", "mcp.call.settled", "turn.finished", "effect.proposed",
    "effect.approved", "effect.denied", "effect.deferred", "effect.succeeded", "effect.refused", "effect.in_doubt",
    "approval.closed",
})
_STYLES: Final = {CardState.FAILED: "error", CardState.NEEDS_YOU: "agent-warning"}


def lasted(since: datetime, now: datetime) -> str:
    """`0:42`, as the app counts it."""
    seconds = max(0, int((now - since).total_seconds()))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def result_rows(card: Card, width: int, now: datetime | None = None) -> tuple[Row, ...]:
    """CARD in at most WIDTH columns."""
    room = max(1, min(width, LIMITS.result_card_width_cells) - len(_INDENT))
    clock = "" if card.since is None else lasted(card.since, now or datetime.now(UTC))
    rest = " · ".join(filter(None, (card.word, clock, *card.facts)))
    name = fit_cells(card.name, max(1, room - width_cells(rest) - 3)) if width_cells(rest) + 8 < room else ""
    # The state and the cost are what the row is for; in a narrow window they go on in the next one.
    head = [f"{name} · {rest}"] if name else [card.name, *_wrapped(rest, room)]
    rows = [Row(_STYLES.get(card.state, "normal"), _INDENT + fit_cells(one, room)) for one in head]
    for block in card.blocks:
        rows += [Row(style, _INDENT + text) for style, text in _block(block, room)]
    if card.acts:
        rows += [Row("muted", _INDENT + one) for one in _wrapped(" · ".join(act.label for act in card.acts), room)]
    return tuple(rows)


def _wrapped(text: str, room: int) -> list[str]:
    """TEXT in rows of ROOM cells, broken between words where there are any."""
    rows: list[str] = []
    for paragraph in text.split("\n"):
        kept = ""
        for word in paragraph.split(" "):
            joined = f"{kept} {word}" if kept else word
            if width_cells(joined) <= room:
                kept = joined
                continue
            if kept:
                rows.append(kept)
            *full, kept = wrap_cells(word, room) or [""]
            rows += full
        rows.append(kept)
    return rows


def _block(block: Block, room: int) -> list[tuple[str, str]]:
    match block:
        case Words(text, quiet):
            rows = _wrapped(text, room)
            kept = rows[:LIMITS.result_card_text_rows]
            return [*(("muted" if quiet else "normal", one) for one in kept), *_more(len(rows) - len(kept), "more rows")]
        case Fields(rows, more):
            names = min(room // 3, max((width_cells(name) for name, _ in rows), default=0))
            lines = []
            for name, value in rows:
                first, *others = _wrapped(value, max(1, room - names - 2))
                lines.append(("normal", f"{_pad(name, names)}  {first}"))
                lines += [("normal", " " * (names + 2) + one) for one in others]
            return lines + _more(more, "more")
        case Table(columns, rows, more, more_columns):
            # A column that gets no room is counted with the ones that are left out.
            fits = max(1, min(len(columns), (room + 2) // (LIMITS.result_card_column_cells_min + 2)))
            lines = [row[:fits] for row in (columns, *rows)]
            widths = _widths(lines, room)
            drawn = [("normal" if at else "muted", "  ".join(map(_pad, one, widths)).rstrip()) for at, one in enumerate(lines)]
            hidden = more_columns + len(columns) - fits
            return [*drawn, *_more(more, "more"), *_more(hidden, "more column" if hidden == 1 else "more columns")]
        case Items(title, items, more):
            lines = [("muted", title)]
            for item in items:
                lines += _item(item, room)
            return lines + _more(more, "more")


def _item(item: Item, room: int) -> list[tuple[str, str]]:
    """The first row holds the number, the title and the price; a passage stands below it, as it is in the source."""
    mark = f"[{item.mark}] "
    right = " · ".join(filter(None, (item.note, item.act.label if item.act else "")))
    inside = max(1, room - len(mark))
    rows = _wrapped(" · ".join(filter(None, (item.title, right))), inside)
    lines = [("normal", (mark if not at else " " * len(mark)) + one) for at, one in enumerate(rows)]
    passage = _wrapped(item.passage, inside) if item.passage.strip() else []
    kept = passage[:LIMITS.result_card_passage_rows]
    if len(passage) > len(kept):
        kept[-1] = fit_cells(kept[-1], max(1, inside - 1)) + "…"
    return lines + [("muted", " " * len(mark) + one) for one in kept]


def _widths(lines: Sequence[Sequence[str]], room: int) -> list[int]:
    """What each column needs; when that is more than ROOM, the widest ones give way first."""
    widths = [max(1, *map(width_cells, column)) for column in zip(*lines, strict=True)]
    room = max(len(widths), room - 2 * (len(widths) - 1))
    while (over := sum(widths) - room) > 0:
        widest = max(widths)
        at = widths.index(widest)
        others = [width for width in widths if width < widest]
        widths[at] -= min(over, max(1, widest - max(others, default=widest - 1)))
    return widths


def _more(count: int, noun: str) -> list[tuple[str, str]]:
    return [("muted", f"{count} {noun}")] if count > 0 else []


def _pad(text: str, width: int) -> str:
    kept = fit_cells(text, width)
    return kept + " " * (width - width_cells(kept))


class ResultFeed:
    """Reads the cards on the terminal's worker when the journal tells of a change, so a frame never waits."""

    def __init__(self, client: Client | None, clock: Callable[[], float] = monotonic) -> None:
        self._client, self._clock = client, clock
        self._read_at = -1
        self._last = 0.0
        self._reading: Future[ResultCards | None] | None = None
        self._runs = False
        self._ticked = 0.0

    def refresh(self, timeline: Sequence, submit: Callable[..., Future[ResultCards | None]]) -> ResultCards | None:
        """The cards of a read that has ended, or None. TIMELINE is every event the terminal has."""
        found = None
        if self._reading is not None:
            if not self._reading.done():
                return None
            found, self._reading = self._reading.result(), None
            if found is not None:
                self._runs = any(card.since is not None for cards in found.values() for card in cards)
        now = self._clock()
        if self._client is None or self._read_at == len(timeline) or now - self._last < LIMITS.inline_view_read_seconds:
            return found
        seen = self._read_at if 0 <= self._read_at <= len(timeline) else 0
        fresh = any(timeline[at]["kind"] in _CHANGES for at in range(seen, len(timeline)))
        self._read_at = len(timeline)
        if fresh:
            self._last = now
            self._reading = submit(read_cards, self._client)
        return found

    def ticks(self) -> bool:
        """True once a second while a search runs: its clock is drawn again, and nothing is read."""
        now = self._clock()
        if not self._runs or now - self._ticked < 1.0:
            return False
        self._ticked = now
        return True

    def wait_ms(self, now: float) -> int | None:
        return max(0, round((self._ticked + 1.0 - now) * 1000)) if self._runs else None
