"""Apply a layout and one pushed source snapshot to a surface viewport."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from itertools import islice

from ..view import fit_cells
from .model import (
    Capture,
    Extent,
    Health,
    Layout,
    Placement,
    RenderedSlot,
    Slot,
    SlotFault,
    Style,
    StyledLine,
    ViewFrame,
    ViewMount,
    Viewport,
)
from .primitives import (
    TEXT_SCAN_LIMIT,
    Content,
    RenderContext,
    SourceSnapshot,
    render_content,
)
from .tiling import Router, viewport_extents

__all__ = ["Renderer", "ViewEngine"]

Renderer = Callable[[Content, RenderContext], Iterable[StyledLine]]

MAX_LINE_CHARS = 512
_MAX_CHARS_PER_COLUMN = 4
_NO_DATA = StyledLine("No data", Style.MUTED)
_HEALTH_STYLE = {
    Health.CONNECTED: Style.NORMAL,
    Health.STALE: Style.WARNING,
    Health.IN_DOUBT: Style.WARNING,
    Health.UNAVAILABLE: Style.WARNING,
    Health.ERROR: Style.ERROR,
}


def _fit(line: StyledLine, columns: int) -> StyledLine:
    if not isinstance(line, StyledLine) or not isinstance(line.style, Style):
        raise TypeError("renderer must yield StyledLine records with a valid Style")
    if line.key is not None and not isinstance(line.key, str):
        raise TypeError("renderer line key must be text or absent")
    if not isinstance(line.text, str):
        raise TypeError("renderer line text must be text")
    chars = min(MAX_LINE_CHARS, columns * _MAX_CHARS_PER_COLUMN)
    text = fit_cells(line.text[:TEXT_SCAN_LIMIT], columns)[:chars]
    return StyledLine(text, line.style, line.key)


class ViewEngine:
    """Stateless frame renderer. Plugins pass already-received typed content.

    Optional renderers are synchronous, pure formatters. The source adapter owns
    data acquisition, timeouts, and source health.
    """

    def __init__(self, renderers: Mapping[str, Renderer] | None = None) -> None:
        self._renderers = {} if renderers is None else dict(renderers)

    def render(
        self, layout: Layout, viewport: Viewport, sources: Mapping[str, SourceSnapshot]
    ) -> ViewFrame:
        return self.render_regions(
            layout, sources, columns=viewport.columns, regions=viewport_extents(viewport)
        )

    def render_regions(
        self,
        layout: Layout,
        sources: Mapping[str, SourceSnapshot],
        *,
        columns: int,
        regions: Mapping[Slot, Extent],
    ) -> ViewFrame:
        """Render to exact independent slot extents supplied by a surface adapter."""
        router = Router(layout.tiling, columns, regions)
        cursors = {cursor.channel: cursor.key for cursor in layout.cursors}
        slots: list[RenderedSlot] = []
        hidden: list[ViewMount] = []
        for mount, placement in zip(layout.mounts, router.plan(layout.mounts), strict=True):
            if placement is None:
                hidden.append(mount)
                continue
            selected = cursors.get(mount.consumes.channel) if mount.consumes is not None else None
            rendered = self._render_mount(
                mount, placement, layout.revision, sources.get(mount.source_id), selected
            )
            slots.append(rendered)
        return ViewFrame(layout.revision, tuple(slots), tuple(hidden))

    def _render_mount(
        self,
        mount: ViewMount,
        placement: Placement,
        revision: int,
        source: SourceSnapshot | None,
        selected: str | None,
    ) -> RenderedSlot:
        capture = Capture(
            revision,
            source.seq if isinstance(source, SourceSnapshot) else None,
            mount.view_id,
            mount.source_id,
        )
        if source is None:
            line = _fit(
                StyledLine("[unavailable] Source missing", Style.WARNING), placement.columns
            )
            return RenderedSlot(
                mount, placement, capture, (line,), Health.UNAVAILABLE, SlotFault.SOURCE_MISSING
            )
        if not isinstance(source, SourceSnapshot):
            line = _fit(StyledLine("[error] Invalid source", Style.ERROR), placement.columns)
            return RenderedSlot(
                mount, placement, capture, (line,), Health.ERROR, SlotFault.SOURCE_INVALID
            )
        try:
            lines = self._render_source(mount.view_id, placement, source, selected)
        except Exception as error:  # noqa: BLE001 - isolate arbitrary plugin renderers
            # The fault belongs to this renderer invocation. Exception text can
            # contain unbounded input or private source data.
            reason = type(error).__name__[:64]
            line = _fit(
                StyledLine(f"[error] View failed ({reason})", Style.ERROR), placement.columns
            )
            return RenderedSlot(
                mount, placement, capture, (line,), source.health, SlotFault.VIEW_FAILED
            )
        keys = tuple(line.key for line in lines if line.key is not None)
        return RenderedSlot(mount, placement, capture, lines, source.health, selectable_keys=keys)

    def _render_source(
        self, view_id: str, placement: Placement, source: SourceSnapshot, selected: str | None
    ) -> tuple[StyledLine, ...]:
        badge = f"[{source.health.value}]"
        style = _HEALTH_STYLE[source.health]
        if source.health in (Health.UNAVAILABLE, Health.ERROR):
            return (_fit(StyledLine(badge, style), placement.columns),)

        degraded = source.health != Health.CONNECTED
        own_badge_row = degraded and placement.rows > 1
        rows = placement.rows - own_badge_row
        context = RenderContext(placement.density, placement.columns, rows, selected)
        renderer = self._renderers.get(view_id, render_content)
        if source.content is None:
            body = (_fit(_NO_DATA, placement.columns),)
        else:
            body = tuple(
                _fit(line, placement.columns)
                for line in islice(renderer(source.content, context), rows)
            )
            if not body:
                body = (_fit(_NO_DATA, placement.columns),)
        if own_badge_row:
            return (_fit(StyledLine(badge, style), placement.columns), *body)
        if degraded:
            line = body[0]
            return (_fit(StyledLine(f"{badge} {line.text}", style, line.key), placement.columns),)
        return body
