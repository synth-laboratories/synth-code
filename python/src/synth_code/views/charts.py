"""Text charts for bounded numerical source snapshots."""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from .model import Density, Style, StyledLine

if TYPE_CHECKING:
    from .primitives import RenderContext

__all__ = ["Heatmap", "Point", "Scatter", "Series", "render_chart"]

Number = float | int
Measurement = Number | None
T = TypeVar("T")

_MAX_POINTS = 4096
_MAX_GRID_SIDE = 64
_MAX_PLOT_COLUMNS = 64
_UNKNOWN = "·"


def _check_number(value: Measurement) -> None:
    if value is None:
        return
    if type(value) is int and abs(value) <= 1 << 53:
        return
    if type(value) is float and math.isfinite(value):
        return
    raise ValueError("chart values must be absent, finite floats, or exact binary64 integers")


def _check_length(values: tuple[T, ...], maximum: int) -> None:
    if len(values) > maximum:
        raise ValueError(f"chart has {len(values)} items, maximum {maximum}")


@dataclass(frozen=True, slots=True)
class Series:
    label: str
    values: tuple[Measurement, ...]

    def __post_init__(self) -> None:
        _check_length(self.values, _MAX_POINTS)
        for value in self.values:
            _check_number(value)


@dataclass(frozen=True, slots=True)
class Heatmap:
    label: str
    cells: tuple[tuple[Measurement, ...], ...]

    def __post_init__(self) -> None:
        _check_length(self.cells, _MAX_GRID_SIDE)
        if not self.cells:
            return
        width = len(self.cells[0])
        for row in self.cells:
            _check_length(row, _MAX_GRID_SIDE)
            if len(row) != width:
                raise ValueError(f"heatmap row has {len(row)} cells, expected {width}")
            for value in row:
                _check_number(value)


@dataclass(frozen=True, slots=True)
class Point:
    x: Measurement
    y: Measurement

    def __post_init__(self) -> None:
        _check_number(self.x)
        _check_number(self.y)


@dataclass(frozen=True, slots=True)
class Scatter:
    label: str
    points: tuple[Point, ...]

    def __post_init__(self) -> None:
        _check_length(self.points, _MAX_POINTS)


@dataclass(frozen=True, slots=True)
class Scale:
    low: Number
    high: Number

    def bucket(self, value: Number, upper: int) -> int:
        if self.low == self.high:
            return upper // 2
        if value == self.high:
            return upper
        # For opposite-signed extremes, high - low may overflow.
        norm = max(abs(self.low), abs(self.high))
        low = self.low / norm
        high = self.high / norm
        normalized = value / norm
        if high == low:
            fraction = (value - self.low) / (self.high - self.low)
        else:
            fraction = (normalized - low) / (high - low)
        return min(upper, max(0, int(fraction * upper)))


def _sample(values: tuple[T, ...], limit: int) -> tuple[T, ...]:
    if len(values) <= limit:
        return values
    if limit == 1:
        return values[-1:]
    return tuple(values[index * (len(values) - 1) // (limit - 1)] for index in range(limit))


def _strip(values: tuple[Measurement, ...], glyphs: str, scale: Scale, columns: int) -> str:
    return "".join(
        _UNKNOWN if value is None else glyphs[scale.bucket(value, len(glyphs) - 1)]
        for value in _sample(values, columns)
    )


def _series(content: Series, context: RenderContext) -> Iterator[StyledLine]:
    known = [value for value in content.values if value is not None]
    if not known:
        yield StyledLine("No measurements", Style.MUTED)
        return
    scale = Scale(min(known), max(known))
    columns = min(context.columns, _MAX_PLOT_COLUMNS)
    plot = _strip(content.values, "▁▂▃▄▅▆▇█", scale, columns)
    if context.rows == 1:
        yield StyledLine(plot)
        return
    yield StyledLine(content.label, Style.HEADING)
    yield StyledLine(plot)
    if context.density == Density.FULL:
        yield StyledLine(f"{scale.low} … {scale.high}", Style.MUTED)


def _heatmap(content: Heatmap, context: RenderContext) -> Iterator[StyledLine]:
    known = [value for row in content.cells for value in row if value is not None]
    if not known:
        yield StyledLine("No measurements", Style.MUTED)
        return
    scale = Scale(min(known), max(known))
    columns = min(context.columns, _MAX_PLOT_COLUMNS)
    rows = context.rows
    if rows > 1:
        yield StyledLine(content.label, Style.HEADING)
        rows -= 1
    for row in _sample(content.cells, rows):
        yield StyledLine(_strip(row, "░▒▓█", scale, columns))


def _scatter(content: Scatter, context: RenderContext) -> Iterator[StyledLine]:
    points = [
        (point.x, point.y)
        for point in content.points
        if point.x is not None and point.y is not None
    ]
    if not points:
        yield StyledLine("No measured points", Style.MUTED)
        return
    known = f"{len(points)}/{len(content.points)} points"
    heading = f"{content.label[:128]} · {known}"
    yield StyledLine(heading, Style.HEADING)
    if context.rows == 1:
        return
    xs, ys = zip(*points, strict=True)
    horizontal = Scale(min(xs), max(xs))
    vertical = Scale(min(ys), max(ys))
    height = context.rows - 1
    width = min(context.columns, _MAX_PLOT_COLUMNS)
    plot = [[" "] * width for _ in range(height)]
    for x, y in points:
        col = horizontal.bucket(x, width - 1)
        row = height - 1 - vertical.bucket(y, height - 1)
        plot[row][col] = "•"
    for row in plot:
        yield StyledLine("".join(row).rstrip())


def render_chart(
    content: Series | Heatmap | Scatter, context: RenderContext
) -> Iterator[StyledLine]:
    match content:
        case Series():
            yield from _series(content, context)
        case Heatmap():
            yield from _heatmap(content, context)
        case Scatter():
            yield from _scatter(content, context)
