"""Surface-neutral view inputs and rendered slot records."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from synth_glyph.widgets.model import Density, Health, Style, StyledLine

from synth_code.limits import LIMITS

__all__ = [
    "Capture",
    "CellLine",
    "Cursor",
    "CursorBinding",
    "Density",
    "Extent",
    "Health",
    "Layout",
    "Placement",
    "RenderedSlot",
    "Slot",
    "SlotFault",
    "Style",
    "StyledLine",
    "Tiling",
    "ViewFrame",
    "ViewMount",
    "Viewport",
]


@dataclass(frozen=True, slots=True)
class CellLine(StyledLine):
    """A display line with existing semantic styles on bounded text segments."""

    spans: tuple[StyledLine, ...] = ()

    @classmethod
    def compose(cls, *spans: StyledLine) -> CellLine:
        return cls("".join(span.text for span in spans), spans=spans)


def line_spans(line: StyledLine) -> tuple[StyledLine, ...]:
    return line.spans if isinstance(line, CellLine) else (line,)


class Slot(StrEnum):
    INLINE = "transcript.inline"
    COMPOSER_TOP = "composer.top"
    RIGHT_TOP = "right.top"
    RIGHT_BOTTOM = "right.bottom"
    FOOTER = "footer"
    REX_RIGHT = "rex.split[right]"
    REX_BELOW = "rex.split[below]"


class Tiling(StrEnum):
    BALANCED = "balanced"
    COMPACT = "compact"
    SUBAGENT_SWARM = "subagent-swarm"
    HARBOR_EVAL = "harbor-eval"
    HILLCLIMB_DASHBOARD = "hillclimb-dashboard"
    REX_DUAL = "rex-dual"


class SlotFault(StrEnum):
    SOURCE_MISSING = "source_missing"
    SOURCE_INVALID = "source_invalid"
    VIEW_FAILED = "view_failed"


@dataclass(frozen=True, slots=True)
class Cursor:
    channel: str
    key: str


@dataclass(frozen=True, slots=True)
class CursorBinding:
    channel: str


@dataclass(frozen=True, slots=True)
class ViewMount:
    view_id: str
    source_id: str
    slot: Slot
    density: Density = Density.FULL
    consumes: CursorBinding | None = None
    emits: CursorBinding | None = None
    full_rows: int | None = None
    # The width the view keys its layout tier on, when the host's chrome makes the panel
    # narrower than the terminal the user sees (the full-screen source viewer).
    tier_columns: int | None = None

    def __post_init__(self) -> None:
        if self.full_rows is not None and (
            type(self.full_rows) is not int or not 1 <= self.full_rows < 2**32
        ):
            raise ValueError("full_rows must be a positive 32-bit integer")
        if self.tier_columns is not None and (
            type(self.tier_columns) is not int or not 0 <= self.tier_columns < 2**16
        ):
            raise ValueError("tier_columns must be a 16-bit nonnegative integer")



_MAX_MOUNTS = LIMITS.plugin_host_mounts_max
_MAX_CURSORS = LIMITS.plugin_host_layout_cursors_max


@dataclass(frozen=True, slots=True)
class Layout:
    revision: int
    tiling: Tiling
    mounts: tuple[ViewMount, ...]
    cursors: tuple[Cursor, ...] = ()

    def __post_init__(self) -> None:
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError(f"layout revision must be a nonnegative integer, got {self.revision}")
        if len(self.mounts) > _MAX_MOUNTS:
            raise ValueError(f"layout has {len(self.mounts)} mounts, maximum {_MAX_MOUNTS}")
        if len(self.cursors) > _MAX_CURSORS:
            raise ValueError(f"layout has {len(self.cursors)} cursors, maximum {_MAX_CURSORS}")
        channels = {cursor.channel for cursor in self.cursors}
        if len(channels) != len(self.cursors):
            raise ValueError("layout cursor channels must be unique")


@dataclass(frozen=True, slots=True)
class Extent:
    columns: int
    rows: int

    def __post_init__(self) -> None:
        if self.columns < 0 or self.rows < 0:
            raise ValueError(f"extent must be nonnegative, got {self.columns}×{self.rows}")


@dataclass(frozen=True, slots=True)
class Viewport:
    """Writable capacities supplied by the adapter, excluding composer and approvals.

    Inline capacity counts only rows the transcript adapter can allocate to views.
    Side slots share the screen's height, and Rex extents describe existing panes.
    """

    columns: int
    rows: int
    transcript_width: int
    transcript_rows: int
    composer_top_rows: int
    footer_rows: int
    right_width: int = 0
    rex_right: Extent | None = None
    rex_below: Extent | None = None
    right_rows: int | None = None

    def __post_init__(self) -> None:
        columns = self.transcript_width + self.right_width
        rows = self.transcript_rows + self.composer_top_rows + self.footer_rows
        if (
            min(
                self.columns,
                self.rows,
                self.transcript_width,
                self.right_width,
                self.transcript_rows,
                self.composer_top_rows,
                self.footer_rows,
            )
            < 0
            or columns > self.columns
            or rows > self.rows
        ):
            raise ValueError(
                f"view areas {columns}×{rows} exceed viewport {self.columns}×{self.rows} "
                "or a dimension is negative"
            )
        if self.right_rows is not None and not 0 <= self.right_rows <= self.rows:
            raise ValueError(f"side rows must be in 0..{self.rows}, got {self.right_rows}")


@dataclass(frozen=True, slots=True)
class Placement:
    slot: Slot
    row: int
    columns: int
    rows: int
    density: Density


@dataclass(frozen=True, slots=True)
class Capture:
    view_revision: int
    source_seq: int | None
    view_id: str
    source_id: str


@dataclass(frozen=True, slots=True)
class RenderedSlot:
    mount: ViewMount
    placement: Placement
    capture: Capture
    lines: tuple[StyledLine, ...]
    health: Health
    fault: SlotFault | None = None
    selectable_keys: tuple[str, ...] = ()

    @property
    def slot(self) -> Slot:
        """The requested slot, which survives viewport degradation."""
        return self.mount.slot

    def select(self, key: str) -> Cursor | None:
        if self.mount.emits is None or key not in self.selectable_keys:
            return None
        return Cursor(self.mount.emits.channel, key)


@dataclass(frozen=True, slots=True)
class ViewFrame:
    revision: int
    slots: tuple[RenderedSlot, ...]
    hidden: tuple[ViewMount, ...]
