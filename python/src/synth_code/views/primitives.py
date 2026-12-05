"""Pure renderers for the view engine's declarative primitives."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from itertools import islice

from ..view import fit_cells, render_char
from .charts import Heatmap, Scatter, Series, render_chart
from .model import Density, Health, Style, StyledLine

__all__ = [
    "Card",
    "Content",
    "Diff",
    "DiffKind",
    "DiffLine",
    "LogTail",
    "Metric",
    "Metrics",
    "Pill",
    "Progress",
    "RenderContext",
    "SourceSnapshot",
    "Table",
    "TableRow",
    "render_content",
]

Scalar = str | int | float | None

# Bound input work before formatting or sanitizing any plugin text.
TEXT_SCAN_LIMIT = 2048
UNKNOWN = "—"
_MAX_COLUMNS = 16
_MAX_TABLE_ROWS = 4096


@dataclass(frozen=True, slots=True)
class Pill:
    label: str
    status: str
    details: tuple[Metric, ...] = ()


@dataclass(frozen=True, slots=True)
class Progress:
    label: str
    completed: int | None
    total: int | None

    def __post_init__(self) -> None:
        for name, value in (("completed", self.completed), ("total", self.total)):
            if value is not None and (type(value) is not int or not 0 <= value < 1 << 64):
                raise ValueError(f"progress {name} must be absent or a u64")


@dataclass(frozen=True, slots=True)
class Metric:
    label: str
    value: Scalar
    unit: str = ""


@dataclass(frozen=True, slots=True)
class Metrics:
    items: tuple[Metric, ...]


@dataclass(frozen=True, slots=True)
class TableRow:
    values: tuple[Scalar, ...]
    key: str | None = None


@dataclass(frozen=True, slots=True)
class Table:
    headers: tuple[str, ...]
    rows: tuple[TableRow, ...]

    def __post_init__(self) -> None:
        if not 1 <= len(self.headers) <= _MAX_COLUMNS:
            raise ValueError(f"table has {len(self.headers)} columns, expected 1..{_MAX_COLUMNS}")
        if len(self.rows) > _MAX_TABLE_ROWS:
            raise ValueError(f"table has {len(self.rows)} rows, maximum {_MAX_TABLE_ROWS}")
        keys: set[str] = set()
        for row in self.rows:
            if len(row.values) != len(self.headers):
                raise ValueError(
                    f"table row has {len(row.values)} cells, expected {len(self.headers)}"
                )
            if row.key is not None:
                if row.key in keys:
                    raise ValueError("table row keys must be unique")
                keys.add(row.key)


class DiffKind(StrEnum):
    CONTEXT = " "
    ADD = "+"
    REMOVE = "-"


@dataclass(frozen=True, slots=True)
class DiffLine:
    kind: DiffKind
    text: str


@dataclass(frozen=True, slots=True)
class Diff:
    title: str
    lines: tuple[DiffLine, ...]


@dataclass(frozen=True, slots=True)
class LogTail:
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Card:
    title: str
    body: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Payload:
    """A validated source record formatted by a pack-specific renderer."""

    plugin: str
    fact: Mapping[str, object]
    live: Mapping[str, object]


Content = Payload | Pill | Progress | Metrics | Table | Diff | LogTail | Card | Series | Heatmap | Scatter


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    """One already-delivered source state. The adapter owns push and resync."""

    seq: int
    content: Content | None
    health: Health = Health.CONNECTED

    def __post_init__(self) -> None:
        if type(self.seq) is not int or self.seq < 0:
            raise ValueError(f"source sequence must be a nonnegative integer, got {self.seq}")
        if not isinstance(self.health, Health):
            raise TypeError("source health must be a Health member")


@dataclass(frozen=True, slots=True)
class RenderContext:
    density: Density
    columns: int
    rows: int
    selected_key: str | None


def _scalar(value: Scalar) -> str:
    if value is None:
        return UNKNOWN
    if isinstance(value, str):
        return value[:TEXT_SCAN_LIMIT]
    if type(value) is int and -(1 << 63) <= value < 1 << 64:
        return str(value)
    if type(value) is float and math.isfinite(value):
        return str(value)
    raise ValueError("expected a text, finite numeric, or absent measurement")


def _metric(metric: Metric) -> str:
    label = metric.label[:TEXT_SCAN_LIMIT]
    value = _scalar(metric.value)
    unit = "" if metric.value is None else metric.unit[:TEXT_SCAN_LIMIT]
    return f"{label} {value}{unit}"


def _progress(content: Progress, context: RenderContext) -> Iterator[StyledLine]:
    completed, total = content.completed, content.total
    label = content.label[:TEXT_SCAN_LIMIT]
    counters = f"{_scalar(completed)}/{_scalar(total)}"
    # Preserve values when the label is wider than the pane.
    label = fit_cells(label, max(0, context.columns - len(counters) - 1))
    yield StyledLine(f"{label} {counters}" if label else counters)
    if context.density != Density.COMPACT and completed is not None and total:
        width = min(24, context.columns)
        filled = min(completed, total) * width // total
        yield StyledLine("█" * filled + "░" * (width - filled), Style.HEADING)


def _table(content: Table, context: RenderContext) -> Iterator[StyledLine]:
    if not content.rows:
        yield StyledLine("No rows", Style.MUTED)
        return
    start = 0
    if context.selected_key is not None:
        for index, row in enumerate(content.rows):
            if row.key == context.selected_key:
                start = max(0, index - max(0, context.rows - 2))
                break
    if context.density == Density.COMPACT or context.rows == 1:
        row = content.rows[start]
        yield StyledLine(" · ".join(_scalar(value) for value in row.values), key=row.key)
        return
    min_column_width = 7
    columns = min(len(content.headers), max(1, context.columns // min_column_width))
    separator = "  "
    cell_width, extra = divmod(context.columns - (columns - 1) * len(separator), columns)
    widths = tuple(cell_width + (index < extra) for index in range(columns))

    def cells(values: tuple[Scalar, ...]) -> str:
        cells = []
        for width, value in zip(widths, values):
            cell = fit_cells(_scalar(value), width)
            # fit_cells can return a multicolumn grapheme or a combining sequence.
            used = sum(render_char(char)[1] for char in cell)
            cells.append(cell + " " * (width - used))
        return separator.join(cells).rstrip()

    yield StyledLine(cells(content.headers), Style.HEADING)
    for row in content.rows[start : start + context.rows - 1]:
        selected = context.selected_key is not None and row.key == context.selected_key
        yield StyledLine(cells(row.values), Style.SELECTED if selected else Style.NORMAL, row.key)


def render_content(content: Content, context: RenderContext) -> Iterator[StyledLine]:
    """Yield display lines as needed. The engine applies the final slot budget."""
    match content:
        case Pill(label, status, details):
            yield StyledLine(
                f"{label[:TEXT_SCAN_LIMIT]} · {status[:TEXT_SCAN_LIMIT]}", Style.HEADING
            )
            if context.density != Density.COMPACT:
                yield from (StyledLine(_metric(item)) for item in islice(details, context.rows - 1))
        case Progress():
            yield from _progress(content, context)
        case Metrics(items):
            if context.density == Density.COMPACT:
                yield StyledLine(" · ".join(_metric(item) for item in islice(items, 2)))
            else:
                yield from (StyledLine(_metric(item)) for item in islice(items, context.rows))
        case Table():
            yield from _table(content, context)
        case Diff(title, lines):
            yield StyledLine(title, Style.HEADING)
            if context.density != Density.COMPACT:
                styles = {
                    DiffKind.CONTEXT: Style.NORMAL,
                    DiffKind.ADD: Style.ADDED,
                    DiffKind.REMOVE: Style.REMOVED,
                }
                for line in islice(lines, context.rows - 1):
                    yield StyledLine(line.kind + line.text[:TEXT_SCAN_LIMIT], styles[line.kind])
        case LogTail(lines):
            for line in lines[-context.rows :]:
                yield StyledLine(line)
        case Card(title, body):
            yield StyledLine(title, Style.HEADING)
            if context.density != Density.COMPACT:
                yield from (StyledLine(line) for line in islice(body, context.rows - 1))
        case Series() | Heatmap() | Scatter():
            yield from render_chart(content, context)
        case _:
            raise TypeError(f"unsupported view content: {type(content).__name__}")
