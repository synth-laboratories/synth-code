"""A live view of the conversation in the terminal's text, drawn with the Glyph widgets that every panel uses.

One header row, then one row for each line of data, then for a chart one row that says its range. How many rows there
are follows from the view's definition, so new data never move the conversation. A closed view is its header.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import Future
from datetime import datetime
from time import monotonic
from typing import Final

from synth_glyph.widgets.charts import Series as Strip
from synth_glyph.widgets.charts import render_chart
from synth_glyph.widgets.model import Density
from synth_glyph.widgets.primitives import Progress, RenderContext, Table, TableRow, render_content

from .cells import fit_cells
from .client import Client
from .inline_views import InlineKind, InlineView, InlineViews, Point, Series, number, read_views
from .limits import LIMITS
from .panel_pill import PillState, face_text
from .render_types import Row
from .tool_render import width_cells

__all__ = ["InlineFeed", "inline_rows"]

_INDENT: Final = "  "
# A job ends in the journal, not in its own stream.
_CHANGES: Final = frozenset({"glyph.event", "agent.ui.changed", "tool.started", "tool.completed", "job.launch.settled", "job.failed"})
_STYLES: Final = {PillState.FAILED: "error", PillState.STALE: "agent-warning", PillState.NEEDS_YOU: "agent-warning"}


def inline_rows(view: InlineView, width: int) -> tuple[Row, ...]:
    """VIEW in at most WIDTH columns. Every row fits; a long name gives way before a number does."""
    room = max(1, min(width, LIMITS.inline_view_width_cells) - len(_INDENT))
    header = Row(_STYLES.get(view.state, "normal"), _INDENT + _header(view, room))
    if not view.shown:
        return (header,)
    lines = _lines(view, room)
    return (header, *(Row("muted", _INDENT + fit_cells(line, room)) for line in lines))


def _header(view: InlineView, room: int) -> str:
    mark = "▾ " if view.shown else "▸ "
    said = face_text(view.face(), datetime.now().astimezone())
    name, _, rest = said.partition(" · ")
    # The name gives way: the state and the number are what the row is for.
    kept = fit_cells(name, max(1, room - len(mark) - width_cells(rest) - 3))
    return fit_cells(f"{mark}{kept} · {rest}", room)


def _lines(view: InlineView, room: int) -> list[str]:
    match view.kind:
        case InlineKind.LINE:
            lines = _charts(view, room)
        case InlineKind.PROGRESS:
            lines = _progress(view, room)
        case InlineKind.METRIC:
            lines = _values(view, room)
        case InlineKind.BARS:
            lines = _bars(view, room)
        case InlineKind.TABLE:
            lines = _table(view, room)
    most = _height(view)
    return (lines + [""] * most)[:most]


def _height(view: InlineView) -> int:
    match view.kind:
        case InlineKind.LINE | InlineKind.TABLE:
            return view.rows + 1
        case _:
            return view.rows


def _full(room: int, rows: int) -> RenderContext:
    return RenderContext(Density.FULL, room, rows, None)


def _named(view: InlineView, room: int) -> int:
    """The columns of the names, when there is more than the one the header already says."""
    return min(room // 3, max((width_cells(series.name) for series in view.series), default=0))


def _pad(text: str, width: int) -> str:
    kept = fit_cells(text, width)
    return kept + " " * (width - width_cells(kept))


def _charts(view: InlineView, room: int) -> list[str]:
    alone = len(view.series) == 1
    names = 0 if alone else _named(view, room) + 2
    values = [number(series.last, series.unit) for series in view.series]
    most = max(map(width_cells, values), default=0)
    plot = max(LIMITS.inline_view_strip_cells_min, min(LIMITS.inline_view_strip_cells_max, room - names - (0 if alone else most + 2)))
    lines = []
    for series, value in zip(view.series, values):
        strip = next(iter(render_chart(Strip(series.name, _columns(series.points, plot)), RenderContext(Density.FULL, plot, 1, None)))).text
        lines.append(strip if alone else f"{_pad(series.name, names)}{_pad(strip, plot)}  {value}")
    held = [series for series in view.series if series.min is not None]
    if not held:
        return [*lines, "No values yet"]
    if alone:
        only = held[0]
        said = f"min {number(only.min)} · max {number(only.max)}"
        count = f"{only.readings} readings"
        return [*lines, f"{said} · {count}" if width_cells(said) + len(count) + 3 <= room else said]
    # Each line has its own scale, and its row says so by its own range only when that is asked for.
    return [*lines, "Each line has its own scale"]


def _columns(points: Sequence[Point], most: int) -> tuple[float | None, ...]:
    """One value for each column. A column of several points shows the highest or lowest of all when it holds it."""
    if len(points) <= most:
        return tuple(point.last for point in points)
    top = max((point.max for point in points if point.max is not None), default=None)
    low = min((point.min for point in points if point.min is not None), default=None)
    shown = []
    for column in range(most):
        part = points[column * len(points) // most:(column + 1) * len(points) // most]
        extreme = [value for point in part for value in (point.max, point.min) if value is not None and value in (top, low)]
        shown.append(extreme[-1] if extreme else part[-1].last)
    # The newest reading is the last column in every width.
    shown[-1] = points[-1].last
    return tuple(shown)


def _progress(view: InlineView, room: int) -> list[str]:
    match view.series:
        case (Series(last=float() | int()) as done, Series(last=float() | int()) as total):
            pass
        case _:
            return ["No values yet"]
    counts = f"{number(done.last)} of {number(total.last)} {total.unit or done.unit}".rstrip()
    bar = max(1, min(LIMITS.inline_view_progress_cells_max, room - width_cells(counts) - 2))
    drawn = list(render_content(Progress("", int(view.share * 1000) if view.share is not None else None, 1000), _full(bar, 2)))
    return [f"{drawn[1].text}  {counts}" if len(drawn) > 1 else counts]


def _values(view: InlineView, room: int) -> list[str]:
    names = _named(view, room)
    return [f"{_pad(series.name, names)}  {number(series.last, series.unit)}" for series in view.series]


def _bars(view: InlineView, room: int) -> list[str]:
    """Bars from zero, so their lengths compare. A negative value has no bar and keeps its number."""
    names = _named(view, room)
    values = [number(series.last, series.unit) for series in view.series]
    plot = max(1, min(LIMITS.inline_view_bar_cells_max, room - names - 4 - max(map(width_cells, values), default=0)))
    top = max((series.last for series in view.series if series.last is not None), default=0)
    lines = []
    for series, value in zip(view.series, values):
        length = 0 if series.last is None or series.last <= 0 or top <= 0 else max(1, round(series.last / top * plot))
        lines.append(f"{_pad(series.name, names)}  {'█' * length}{' ' * (plot - length)}  {value}")
    return lines


def _table(view: InlineView, room: int) -> list[str]:
    if not view.series:
        return ["No values yet"]
    left = len(view.series) - view.rows
    shown = view.series if left <= 0 else view.series[:view.rows - 1]
    rows = tuple(TableRow((series.name, number(series.last, series.unit), number(series.min), number(series.max)), str(at))
                 for at, series in enumerate(shown))
    lines = [line.text for line in render_content(Table(("Metric", "Last", "Min", "Max"), rows), _full(room, len(rows) + 1))]
    return lines if left <= 0 else [*lines, f"{left + 1} more"]


class InlineFeed:
    """Reads the views on the terminal's worker when the journal tells of a change, so a frame never waits."""

    def __init__(self, client: Client | None, clock: Callable[[], float] = monotonic) -> None:
        self._client = client
        self._clock = clock
        self._read_at = -1
        self._last = 0.0
        # Seconds between two reads while a view runs; None while nothing moves.
        self._every: float | None = None
        self._reading: Future[InlineViews | None] | None = None

    def refresh(self, timeline: Sequence, submit: Callable[..., Future[InlineViews | None]]) -> InlineViews | None:
        """The views of a read that has ended, or None. TIMELINE is every event the terminal has."""
        found = None
        if self._reading is not None:
            if not self._reading.done():
                return None
            found, self._reading = self._reading.result(), None
            if found is not None:
                self._every = min((view.every for views in found.values() for view in views
                                   if view.shown and view.state is PillState.RUNNING), default=None)
        now = self._clock()
        if self._client is None or now - self._last < LIMITS.inline_view_read_seconds:
            return found
        # Between two events of the journal a running view still moves with its source.
        due = self._every is not None and now - self._last >= self._every
        if self._read_at == len(timeline) and not due:
            return found
        # A view stands at a tool step, so a conversation without one has nothing to read.
        seen = self._read_at if 0 <= self._read_at <= len(timeline) else 0
        fresh = any(timeline[at]["kind"] in _CHANGES for at in range(seen, len(timeline)))
        self._read_at = len(timeline)
        if fresh or due:
            self._last = now
            self._reading = submit(read_views, self._client)
        return found

    def wait_ms(self, now: float) -> int | None:
        """When a running view is due again; None while nothing moves."""
        if self._every is None or self._client is None:
            return None
        return max(0, round((self._last + self._every - now) * 1000))
