"""Feed a view frame into the terminal's existing synchronized frame painter."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import combinations
from types import MappingProxyType

from ..cells import cell_width
from .engine import ViewEngine
from .model import Capture, Extent, Layout, RenderedSlot, Slot, ViewFrame, line_spans
from .primitives import SourceSnapshot

__all__ = ["CaptureRefused", "CursesGeometry", "Rect", "capture_slot", "paint_views"]

Painter = Callable[[int, int, str, int, str], None]


@dataclass(frozen=True, slots=True)
class Rect:
    row: int
    col: int
    columns: int
    rows: int

    def __post_init__(self) -> None:
        if min(self.row, self.col, self.columns, self.rows) < 0:
            raise ValueError(f"screen rectangle has a negative coordinate or extent: {self}")

    @property
    def right(self) -> int:
        return self.col + self.columns

    @property
    def bottom(self) -> int:
        return self.row + self.rows

    def overlaps(self, other: Rect) -> bool:
        return min(self.right, other.right) > max(self.col, other.col) and min(
            self.bottom, other.bottom
        ) > max(self.row, other.row)


@dataclass(frozen=True, slots=True)
class CursesGeometry:
    """Absolute screen cells allocated by the existing terminal layout.

    The caller reserves all body text, composer, menu, and approval cells that
    plugins must leave alone. Disabled plugin regions are absent from the map.
    """

    columns: int
    rows: int
    regions: Mapping[Slot, Rect]
    protected: tuple[Rect, ...]

    def __post_init__(self) -> None:
        if self.columns <= 0 or self.rows <= 0:
            raise ValueError(
                f"screen must have positive dimensions, got {self.columns}×{self.rows}"
            )
        for rect in self.protected:
            if rect.bottom > self.rows or rect.right > self.columns:
                raise ValueError(f"protected region {rect} exceeds screen cells")
        regions = dict(self.regions)
        for slot, rect in regions.items():
            margin = 2 if rect.bottom == self.rows and self.columns > 3 else 1
            if rect.bottom > self.rows or rect.right > self.columns - margin:
                raise ValueError(f"{slot} region {rect} exceeds writable screen cells")
            if any(rect.overlaps(protected) for protected in self.protected):
                raise ValueError(f"{slot} region {rect} overlaps protected screen cells")
        for left, right in combinations(regions, 2):
            if regions[left].overlaps(regions[right]):
                raise ValueError(f"{left} and {right} regions overlap")
        object.__setattr__(self, "regions", MappingProxyType(regions))


class CaptureRefused(ValueError):
    """The requested cell slice has no exact capture binding."""


def capture_slot(frame: ViewFrame, slot: Slot, row: int, *, expected: Capture) -> RenderedSlot:
    """Read rendered lines at a routed slot and row for a precise source revision."""
    if frame.revision != expected.view_revision:
        raise CaptureRefused(
            f"expected view revision {expected.view_revision}, painted {frame.revision}"
        )
    for item in frame.slots:
        if item.placement.slot != slot or item.placement.row != row:
            continue
        if item.capture != expected:
            raise CaptureRefused(f"expected capture {expected}, painted {item.capture}")
        return item
    raise CaptureRefused(f"no painted view at {slot} row {row} for revision {frame.revision}")


def paint_views(
    engine: ViewEngine,
    layout: Layout,
    sources: Mapping[str, SourceSnapshot],
    geometry: CursesGeometry,
    put: Painter,
) -> ViewFrame:
    """Queue bounded styled lines without changing focus, cursor, or refresh state."""
    frame = engine.render_regions(
        layout,
        sources,
        columns=geometry.columns,
        regions={slot: Extent(rect.columns, rect.rows) for slot, rect in geometry.regions.items()},
    )
    for item in frame.slots:
        placement = item.placement
        rect = geometry.regions[placement.slot]
        for offset, line in enumerate(item.lines, start=placement.row):
            col = rect.col
            for span in line_spans(line):
                put(rect.row + offset, col, span.text, placement.columns - (col - rect.col), span.style.value)
                col += cell_width(span.text)
    return frame
