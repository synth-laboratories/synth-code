"""Deterministic routes from requested slots to writable surface regions."""

from __future__ import annotations

from collections.abc import Mapping

from .model import Density, Extent, Placement, Slot, Tiling, ViewMount, Viewport

__all__ = ["Router", "viewport_extents"]

WIDE_COLUMNS = 120
_MAX_DEDICATED_REX_ROWS = 48
_REX_SLOTS = frozenset({Slot.REX_RIGHT, Slot.REX_BELOW})
_MIN_SIDE_COLUMNS = 24
_MIN_STANDARD_COLUMNS = 28
_MIN_FULL_COLUMNS = 44
_DENSITY_ROWS = {
    Density.COMPACT: 1,
    Density.STANDARD: 4,
    Density.FULL: 12,
}

_INLINE = (Slot.INLINE, Slot.COMPOSER_TOP, Slot.FOOTER)
_COMPOSER = (Slot.COMPOSER_TOP, Slot.INLINE, Slot.FOOTER)
_FOOTER = (Slot.FOOTER, Slot.COMPOSER_TOP, Slot.INLINE)
_RIGHT_TOP = (Slot.RIGHT_TOP, *_COMPOSER)
_RIGHT_BOTTOM = (Slot.RIGHT_BOTTOM, *_COMPOSER)
_REX_RIGHT = (Slot.REX_RIGHT, *_RIGHT_TOP)
_REX_BELOW = (Slot.REX_BELOW, *_RIGHT_BOTTOM)

_ROUTES = {
    Slot.INLINE: _INLINE,
    Slot.COMPOSER_TOP: _COMPOSER,
    Slot.RIGHT_TOP: _RIGHT_TOP,
    Slot.RIGHT_BOTTOM: _RIGHT_BOTTOM,
    Slot.FOOTER: _FOOTER,
    Slot.REX_RIGHT: _REX_RIGHT,
    Slot.REX_BELOW: _REX_BELOW,
}

# Order matters when the adapter supplies existing Rex panes. Neither routing
# nor rendering opens one.
_PRESET_ROUTES = {
    Tiling.SUBAGENT_SWARM: {Slot.RIGHT_TOP: _REX_RIGHT},
    Tiling.HARBOR_EVAL: {Slot.RIGHT_TOP: (Slot.REX_BELOW, *_RIGHT_TOP)},
    Tiling.HILLCLIMB_DASHBOARD: {
        Slot.RIGHT_TOP: _REX_RIGHT,
        Slot.RIGHT_BOTTOM: _REX_BELOW,
    },
    Tiling.REX_DUAL: {Slot.RIGHT_TOP: _REX_RIGHT, Slot.RIGHT_BOTTOM: _REX_BELOW},
}


def viewport_extents(viewport: Viewport) -> dict[Slot, Extent]:
    width = viewport.transcript_width
    extents = {
        Slot.INLINE: Extent(width, viewport.transcript_rows),
        Slot.COMPOSER_TOP: Extent(width, viewport.composer_top_rows),
        Slot.FOOTER: Extent(width, viewport.footer_rows),
    }
    if viewport.right_width:
        side_rows = viewport.rows if viewport.right_rows is None else viewport.right_rows
        top_rows = (side_rows + 1) // 2
        extents[Slot.RIGHT_TOP] = Extent(viewport.right_width, top_rows)
        extents[Slot.RIGHT_BOTTOM] = Extent(viewport.right_width, side_rows - top_rows)
    if viewport.rex_right is not None:
        extents[Slot.REX_RIGHT] = viewport.rex_right
    if viewport.rex_below is not None:
        extents[Slot.REX_BELOW] = viewport.rex_below
    return extents


def _density(tiling: Tiling, slot: Slot, extent: Extent, requested: Density) -> Density:
    if tiling == Tiling.COMPACT or slot == Slot.FOOTER:
        return Density.COMPACT
    if extent.columns < _MIN_STANDARD_COLUMNS or extent.rows < 2:
        return Density.COMPACT
    if (
        slot in (Slot.INLINE, Slot.COMPOSER_TOP)
        or extent.columns < _MIN_FULL_COLUMNS
        or extent.rows < 5
    ):
        return Density.STANDARD if requested == Density.FULL else requested
    return requested


class Router:
    """Owns only one frame's remaining row capacity."""

    def __init__(self, tiling: Tiling, columns: int, extents: Mapping[Slot, Extent]) -> None:
        self._tiling = tiling
        self._extents = {
            slot: extent
            for slot, extent in extents.items()
            if slot not in (Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM)
            or (columns >= WIDE_COLUMNS and extent.columns >= _MIN_SIDE_COLUMNS)
        }
        self._used: dict[Slot, int] = dict.fromkeys(self._extents, 0)

    def plan(
        self, mounts: tuple[ViewMount, ...], *, overflow_priority: tuple[int, ...] = (),
    ) -> tuple[Placement | None, ...]:
        """Keep normal routes unless a higher-priority mount lost the shared composer band."""
        dedicated_rex = (
            len(mounts) == 1
            and mounts[0].slot in _REX_SLOTS
            and self._extents.keys() == {mounts[0].slot}
        )
        placements: list[Placement | None] = [None] * len(mounts)

        def reserve(indices, dedicated=False):
            for index in indices:
                placements[index] = self._place(mounts[index], fallback=False, dedicated_rex=dedicated)
            for index in indices:
                if placements[index] is None:
                    placements[index] = self._place(mounts[index], fallback=True)

        reserve(range(len(mounts)), dedicated_rex)
        if self._extents.keys() == {Slot.COMPOSER_TOP} and overflow_priority:
            visible = [score for score, placement in zip(overflow_priority, placements, strict=True) if placement]
            hidden = [score for score, placement in zip(overflow_priority, placements, strict=True) if placement is None]
            if visible and hidden and max(hidden) > min(visible):
                self._used[Slot.COMPOSER_TOP] = 0
                for score in sorted(set(overflow_priority), reverse=True):
                    indices = tuple(index for index, priority in enumerate(overflow_priority) if priority == score)
                    reserve(indices)
        # A standard comparison normally gets four rows. Only use unclaimed
        # room after siblings have been placed, never expand into the composer.
        for index, (mount, placed) in enumerate(zip(mounts, placements)):
            if (placed is None or placed.slot not in (Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM)
                    or placed.density is not Density.STANDARD or mount.density is not Density.STANDARD
                    or not mount.comparison or mount.comparison.get("rows") != ["metrics"]
                    or placed.row + placed.rows != self._used[placed.slot]):
                continue
            rows = min(_DENSITY_ROWS[Density.FULL], self._extents[placed.slot].rows - placed.row)
            self._used[placed.slot] = placed.row + rows
            placements[index] = Placement(placed.slot, placed.row, placed.columns, rows, placed.density)
        return tuple(placements)

    def _place(
        self, mount: ViewMount, *, fallback: bool, dedicated_rex: bool = False
    ) -> Placement | None:
        overrides = _PRESET_ROUTES.get(self._tiling, {})
        for slot in overrides.get(mount.slot, _ROUTES[mount.slot]):
            reflow = slot != mount.slot and slot in _COMPOSER
            if fallback != reflow:
                continue
            extent = self._extents.get(slot)
            if extent is None:
                continue
            used = self._used[slot]
            available = extent.rows - used
            if extent.columns == 0 or available == 0:
                continue
            requested = Density.COMPACT if fallback else mount.density
            profile = _density(self._tiling, slot, Extent(extent.columns, available), requested)
            limit = _DENSITY_ROWS[profile]
            if reflow and mount.view_id == "glyph-job" and profile is Density.COMPACT:
                limit = 2
            # Narrow dedicated inspectors keep their explicit vertical budget.
            # Shared layouts still reserve room for sibling mounts.
            if mount.full_rows is not None and (
                profile is Density.FULL or (dedicated_rex and requested is Density.FULL)
            ):
                limit = mount.full_rows
            elif profile is Density.FULL and dedicated_rex:
                limit = _MAX_DEDICATED_REX_ROWS
            rows = min(available, limit)
            self._used[slot] += rows
            return Placement(slot, used, extent.columns, rows, profile)
        return None
