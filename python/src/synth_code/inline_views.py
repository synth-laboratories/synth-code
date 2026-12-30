"""The small live views that stand in a conversation, as the runtime decides them (`src/surface/inline_data.rs`).

The terminal and the Mac app read the same answer of `inline.views`. A view keeps its place, the step that made it, and
its height, which follows from its definition alone: new data never move the text around it. Every label comes from
data, so it is text of one line and nothing else. A value that nobody measured is None and is never drawn as zero.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, TypeAlias

from .block_text import plain_line
from .cells import sanitize_text
from .client import Client, Rejected
from .limits import LIMITS
from .panel_pill import PillFace, PillState

__all__ = ["COMMAND", "InlineKind", "InlineView", "InlineViews", "Point", "Series", "StepKey", "number", "read_views", "show_view"]

_LOG = logging.getLogger(__name__)
COMMAND: Final = "inline.views"
OWNER_COMMAND: Final = "agent_ui_owner"
UNKNOWN: Final = "—"

# The turn and the call of the step where a view stands.
StepKey: TypeAlias = tuple[str, str]


class InlineKind(StrEnum):
    PROGRESS = "progress"
    METRIC = "metric"
    LINE = "line"
    BARS = "bars"
    TABLE = "table"


@dataclass(frozen=True, slots=True)
class Point:
    """One window of readings. The runtime joins neighbours and keeps their lowest, highest and last value."""

    at_ms: int
    last: float | None
    min: float | None
    max: float | None


@dataclass(frozen=True, slots=True)
class Series:
    name: str
    unit: str
    readings: int
    last: float | None
    min: float | None
    max: float | None
    points: tuple[Point, ...] = ()


@dataclass(frozen=True, slots=True)
class InlineView:
    id: str
    source: str
    kind: InlineKind
    title: str
    fields: tuple[str, ...]
    step: StepKey
    shown: bool
    state: PillState
    updated: datetime | None
    series: tuple[Series, ...]
    # Where the step stands in the journal; None when the runtime has no record of it.
    seq: int | None = None
    # How many summaries its longest line has.
    summaries: int = 0

    @property
    def rows(self) -> int:
        """How many lines of data the view has room for, from its first moment to its end."""
        if self.kind is InlineKind.PROGRESS:
            return 1
        return len(self.fields) or LIMITS.inline_view_open_table_rows

    @property
    def every(self) -> float:
        """How many seconds a client that shows the view leaves between two reads while it runs."""
        long = self.summaries > LIMITS.inline_view_long_summaries
        return LIMITS.inline_view_long_seconds if long else LIMITS.inline_view_live_seconds

    def face(self) -> PillFace:
        """What a pill of this view says. The words and the number are the ones of the view's own first line."""
        name = _cut(self.title, LIMITS.pill_name_bytes) or "View"
        if self.kind is InlineKind.PROGRESS:
            share = self.share
            return PillFace(name, self.state, None if share is None else round(share * 100), "" if share is None else "%")
        first = self.series[0] if len(self.series) == 1 else None
        if first is None or first.last is None:
            return PillFace(name, self.state)
        return PillFace(name, self.state, _short(first.last), _cut(first.unit, LIMITS.block_unit_bytes))

    @property
    def share(self) -> float | None:
        """How much of the work is done, from 0 to 1; None while nobody said how much there is."""
        match self.series:
            case (Series(last=float() | int() as done), Series(last=float() | int() as total)) if total > 0:
                return min(1.0, max(0.0, done / total))
        return None

    def to_wire(self, points_max: int) -> dict[str, object]:
        """The view for the Mac app: what it draws, with at most POINTS_MAX points for each line."""
        return {
            "id": self.id, "source": self.source, "kind": self.kind.value, "title": self.title, "rows": self.rows, "shown": self.shown, "every": self.every,
            "face": self.face().to_json(), "share": self.share,
            "updated": None if self.updated is None else self.updated.isoformat().replace("+00:00", "Z"),
            "series": [{"name": series.name, "unit": series.unit, "readings": series.readings, "last": series.last,
                        "min": series.min, "max": series.max,
                        "points": [[point.at_ms, point.last, point.min, point.max] for point in thinned(series.points, points_max)]}
                       for series in self.series],
        }


def _short(value: float) -> float:
    """At most four significant digits: what a head says. The exact value is on the point or the row a person chooses."""
    return float(f"{value:.4g}")


def exact(value: float | None, unit: str = "") -> str:
    """The value in twelve digits: what a source wrote, without the last bits that a reader of JSON turns."""
    if value is None:
        return UNKNOWN
    return f"{value:.0f} {unit}".rstrip() if abs(value) < 1e15 and value == int(value) else f"{value:.12g} {unit}".rstrip()


def thinned(points: tuple[Point, ...], most: int) -> tuple[Point, ...]:
    """At most MOST points. Neighbours become one that keeps their lowest, highest and last value, as in the runtime."""
    if len(points) <= most:
        return points
    kept = []
    for at in range(most):
        part = points[at * len(points) // most:(at + 1) * len(points) // most]
        kept.append(Point(part[-1].at_ms, part[-1].last, min((p.min for p in part if p.min is not None), default=None),
                          max((p.max for p in part if p.max is not None), default=None)))
    return tuple(kept)


InlineViews: TypeAlias = Mapping[StepKey, tuple[InlineView, ...]]


def number(value: float | None, unit: str = "") -> str:
    """`2.415 nats`, as a pill writes it; a dash for what nobody measured."""
    return UNKNOWN if value is None else f"{value:,.6g} {unit}".rstrip()


def _label(raw: str) -> str:
    """One visible line of a text from data: no control, no turned direction, no break."""
    line = " ".join(sanitize_text(raw).split())
    return line if plain_line(line) else "".join(char for char in line if char.isprintable())


def _cut(text: str, most: int) -> str:
    return text.encode()[:most].decode(errors="ignore").strip()


def _number(raw: object) -> float | None:
    if raw is None or isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw
    raise ValueError("inline_views_malformed: a value is no number")


def _point(raw: object) -> Point:
    match raw:
        case {"at_ms": int(at), "last": last, "min": low, "max": high, **rest} if not rest:
            return Point(at, _number(last), _number(low), _number(high))
    raise ValueError("inline_views_malformed: point")


def _series(raw: object) -> Series:
    match raw:
        case {"name": str(name), "unit": str() | None as unit, "readings": int(readings), "last": last, "min": low, "max": high,
              "points": list(points), **rest} if not rest:
            return Series(_label(name), _label(unit or ""), readings, _number(last), _number(low), _number(high),
                          tuple(map(_point, points)))
    raise ValueError("inline_views_malformed: series")


def _view(raw: object) -> InlineView:
    match raw:
        case {"id": str(name), "revision": int() | None, "source": str(source), "kind": str(kind), "title": str(title), "fields": list(fields),
              "anchor": {"turn": str(turn), "tool": str(tool)}, "seq": int() | None as seq, "summaries": int(summaries), "shown": bool(shown), "state": str(state),
              "updated_ms": int() | None as updated, "series": list(series), **rest} if not rest:
            at = None if updated is None else datetime.fromtimestamp(updated / 1000, UTC)
            return InlineView(name, source, InlineKind(kind), _label(title), tuple(map(_label, fields)), (turn, tool), shown,
                              PillState(state), at, tuple(map(_series, series)), seq, summaries)
    raise ValueError("inline_views_malformed: view")


def decode(raw: object, run: str) -> tuple[int, InlineViews]:
    """The end of the views' own journal, and the views by the step where they stand."""
    match raw:
        case {"run": str(named), "revision": int(revision), "views": list(views), "omitted": int(), **rest} if not rest and named == run:
            placed: dict[StepKey, tuple[InlineView, ...]] = {}
            for view in map(_view, views):
                placed[view.step] = (*placed.get(view.step, ()), view)
            return revision, placed
    raise ValueError("inline_views_malformed")


def read_views(client: Client) -> InlineViews | None:
    """The views now, or None when they cannot be read. The conversation is there without them."""
    try:
        return decode(client.send(COMMAND), client.run)[1]
    except (Rejected, OSError, ValueError) as error:
        _LOG.warning("inline.views could not be read: %s", error)
        return None


def show_view(client: Client, view: str, shown: bool) -> None:
    """The person opens or closes a view. Only the person can: this is a command of the owner, not a tool."""
    revision, placed = decode(client.send(COMMAND), client.run)
    if not any(view == held.id for views in placed.values() for held in views):
        raise ValueError("inline_view_unknown")
    client.send(OWNER_COMMAND, action="show_inline", expected_revision=revision, id=view, shown=shown)
