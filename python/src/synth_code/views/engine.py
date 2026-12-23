"""Apply a layout and one pushed source snapshot to a surface viewport."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from itertools import islice
from typing import Any

from ..cells import cell_width, fit_cells, sanitize_text
from ..labels import code_words
from ..source_standing import Shown, ShownSnapshot, Standing
from ..transcript_wrap import wrap_line
from .model import (
    MAX_LINE_SPANS,
    Capture,
    CellLine,
    CellSpan,
    Density,
    Extent,
    Health,
    Layout,
    Placement,
    RenderedFrame,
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
    LogTail,
    Payload,
    RenderContext,
    SourceSnapshot,
    TieredRenderContext,
    render_content,
)
from .tiling import Router, viewport_extents

__all__ = ["Renderer", "ViewEngine"]

Renderer = Callable[[Content, RenderContext], Iterable[StyledLine] | RenderedFrame]

MAX_LINE_CHARS = 512
_MAX_CHARS_PER_COLUMN = 4
_NO_DATA = StyledLine("No data", Style.MUTED)
# A stale source keeps its last rows; the badge says so in words (qfr27 showed a bare `[stale]`).
STALE_BADGE = "View out of date"
BADGE_JOIN = " · "


def health_badge(health: Health, shown: Shown | None = None) -> str:
    """The badge row a degraded source's view leads with. A stale one says when its value was recorded."""
    if health is not Health.STALE:
        return f"[{code_words(health.value)}]"
    recorded = None if shown is None else shown.recorded()
    return STALE_BADGE if recorded is None else f"{STALE_BADGE}{BADGE_JOIN}{recorded}"


def badged(badge: str, text: str) -> str:
    """BADGE and a view's first row on one line."""
    return f"{badge}{BADGE_JOIN if badge.startswith(STALE_BADGE) else ' '}{text}"


_SOURCE_TIME = "Source time "
# On the source time of a reading taken after Core's latest answer.
AFTER_ANSWER = ", after the answer"
# Measurement segments that give way, in order, so the source time always shows (qib19: `Source time 3:4`).
_YIELDING_SEGMENTS = (re.compile(r"Source cursor \S+"), re.compile(r"(?:Last value|Fresh) .+"))


def _time_wrapped(parts: list[str], time: str, columns: int) -> tuple[str, ...]:
    """The card with its source time on a second indented line; empty when that does not fit."""
    head, second = BADGE_JOIN.join(part for part in parts if part is not time), "  " + time
    return (head, second) if max(cell_width(head), cell_width(second)) <= columns else ()


def fit_measurement_line(text: str, columns: int) -> tuple[str, ...]:
    """A one-line measurement card in COLUMNS: whole segments drop (`Source cursor N`, then the
    value), never the source time and never mid-token; past that the time wraps to a second
    indented line. A reading marked AFTER_ANSWER wraps before it drops its value. Other lines
    are unchanged."""
    if cell_width(text) <= columns or _SOURCE_TIME not in text:
        return (text,)
    parts = text.split(BADGE_JOIN)
    time = next(part for part in parts if part.startswith(_SOURCE_TIME))
    marked = time.endswith(AFTER_ANSWER)
    for pattern in _YIELDING_SEGMENTS:
        index = next((i for i, part in enumerate(parts) if pattern.fullmatch(part)), None)
        if index is None:
            continue
        del parts[index]
        if parts[index - 1:index] == ["Value"]:
            del parts[index - 1]  # `Value · Fresh 5` goes as one segment
        if cell_width(BADGE_JOIN.join(parts)) <= columns:
            return (BADGE_JOIN.join(parts),)
        if marked and (rows := _time_wrapped(parts, time, columns)):
            return rows
    if rows := _time_wrapped(parts, time, columns):
        return rows
    if marked:
        return fit_measurement_line(text.replace(AFTER_ANSWER, ""), columns)
    # One row: the lead (the badge or the project) and the time, then the time alone.
    for kept in ((parts[0], time), (time,)):
        line = BADGE_JOIN.join(dict.fromkeys(kept))
        if cell_width(line) <= columns:
            return (line,)
    return (fit_cells(time, max(columns - 1, 0)) + "…",)


_HEALTH_STYLE = {
    Health.CONNECTED: Style.NORMAL,
    Health.STALE: Style.WARNING,
    Health.IN_DOUBT: Style.WARNING,
    Health.UNAVAILABLE: Style.WARNING,
    Health.ERROR: Style.ERROR,
}


_RETAINED_TERMINAL_LIFECYCLES = frozenset({"failed", "cancelled", "in_doubt"})
_RETAINED_HARBOR_STATUSES = frozenset(
    {"completed", "succeeded", "failed", "interrupted", "stopped", "cancelled", "in_doubt"}
)

_RETAINED_JOB_STATUSES = _RETAINED_HARBOR_STATUSES | {"timed_out", "launch_failed"}


def _retained_result(mount: ViewMount, content: Content | None) -> bool:
    # Every view of a finished campaign or Harbor job shows the same durable fact: a terminal
    # source stops changing by design, so no view badges it stale or unavailable (live16-gepa11).
    if not isinstance(content, Payload):
        return False
    if content.plugin == "harbor":
        return (
            bool(content.fact.get("job"))
            and content.fact.get("status") in _RETAINED_HARBOR_STATUSES
        )
    if content.plugin == "jobs":
        # A finished job's row is its final state, not an out-of-date view (qfr7).
        return content.fact.get("status") in _RETAINED_JOB_STATUSES
    if content.plugin != "glyph" or not content.fact.get("run"):
        return False
    if mount.view_id == "glyph-local-review" and content.fact.get("status") == "completed":
        return isinstance(content.fact.get("local_review"), Mapping)
    progress = content.fact.get("hillclimb")
    if isinstance(progress, Mapping):
        lifecycle = progress.get("lifecycle")
        if lifecycle in _RETAINED_TERMINAL_LIFECYCLES:
            return True
        if lifecycle == "completed" and isinstance(progress.get("held_out"), Mapping):
            return True
    eval_board = content.fact.get("eval")
    return isinstance(eval_board, Mapping) and eval_board.get("phase") in {"settled", "incomplete"}


def _fit(line: StyledLine, columns: int) -> StyledLine:
    if not isinstance(line, StyledLine) or not isinstance(line.style, Style):
        raise TypeError("renderer must yield StyledLine records with a valid Style")
    if line.key is not None and not isinstance(line.key, str):
        raise TypeError("renderer line key must be text or absent")
    if not isinstance(line.text, str):
        raise TypeError("renderer line text must be text")
    chars = min(MAX_LINE_CHARS, columns * _MAX_CHARS_PER_COLUMN)
    if isinstance(line, CellLine):
        if len(line.spans) > MAX_LINE_SPANS:
            raise TypeError("invalid segmented renderer line")
        spans: list[StyledLine] = []
        for span in line.spans:
            if not isinstance(span, StyledLine) or not isinstance(span.style, Style):
                raise TypeError("invalid renderer segment")
            if span.key is not None or not isinstance(span.text, str):
                raise TypeError("invalid renderer segment text")
            clean = sanitize_text(span.text[:TEXT_SCAN_LIMIT])
            fitted = fit_cells(clean, columns)
            text = fitted[:chars]
            clipped = cell_width(clean) > columns or len(fitted) > chars
            if text:
                if isinstance(span, CellSpan):
                    spans.append(
                        CellSpan(
                            text,
                            span.style,
                            fg_rgb=span.fg_rgb,
                            bg_rgb=span.bg_rgb,
                            bold=span.bold,
                            dim=span.dim,
                            italic=span.italic,
                            underline=span.underline,
                            role=span.role,
                        )
                    )
                else:
                    spans.append(StyledLine(text, span.style))
                columns -= cell_width(text)
                chars -= len(text)
            if clipped or not columns or not chars:
                break
        return CellLine.compose(*spans, style=line.style, key=line.key)
    raw = line.text[:TEXT_SCAN_LIMIT]
    text = fit_cells(raw, columns)[:chars]
    if text != raw and columns > 1:
        text = cut_at_word(raw, columns)[:chars]
    return StyledLine(text, line.style, line.key)


def cut_at_word(text: str, columns: int) -> str:
    """TEXT in COLUMNS cells, ending `…` at a word boundary (qjb7: `missing region colu`).

    A word longer than the room is cut inside it, still with `…`.
    """
    head = fit_cells(text, columns - 1)
    if cell_width(head) < cell_width(text) and text[len(head):len(head) + 1] not in (" ", ""):
        space = head.rfind(" ")
        if space > len(head) // 2:
            head = head[:space]
    return head.rstrip(" ·:,;") + "…"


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
        overflow_priority: tuple[int, ...] = (),
    ) -> ViewFrame:
        """Render to exact independent slot extents supplied by a surface adapter."""
        router = Router(layout.tiling, columns, regions)
        cursors = {cursor.channel: cursor.key for cursor in layout.cursors}
        slots: list[RenderedSlot] = []
        hidden: list[ViewMount] = []
        placements = router.plan(layout.mounts, overflow_priority=overflow_priority)
        for mount, placement in zip(layout.mounts, placements, strict=True):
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
            lines, frame_ir = self._render_source(mount, placement, source, selected)
        except Exception:  # noqa: BLE001 - isolate arbitrary plugin renderers
            # The fault belongs to this renderer invocation. Exception text can
            # contain unbounded input or private source data.
            line = _fit(
                StyledLine("View failed", Style.ERROR), placement.columns
            )
            return RenderedSlot(
                mount, placement, capture, (line,), source.health, SlotFault.VIEW_FAILED
            )
        keys = tuple(line.key for line in lines if line.key is not None)
        return RenderedSlot(
            mount,
            placement,
            capture,
            lines,
            source.health,
            selectable_keys=keys,
            frame_ir=frame_ir,
        )

    def _render_source(
        self, mount: ViewMount, placement: Placement, source: SourceSnapshot, selected: str | None
    ) -> tuple[tuple[StyledLine, ...], Mapping[str, Any] | None]:
        shown = source.shown if isinstance(source, ShownSnapshot) else None
        badge = health_badge(source.health, shown)
        style = _HEALTH_STYLE[source.health]
        # A runtime older than 0.0.7 sends no state, so the view still reads the result itself.
        retained = (_retained_result(mount, source.content) if shown is None
                    else shown.standing is Standing.FINISHED)
        if source.health is Health.ERROR and retained:
            badge = "Feed stopped · retained result"
        elif source.health is Health.UNAVAILABLE and retained:
            badge = "Retained result"
        elif source.health in (Health.UNAVAILABLE, Health.ERROR):
            return (_fit(StyledLine(badge, style), placement.columns),), None

        # A paired final result is durable after the observer disconnects.
        degraded = source.health != Health.CONNECTED and not (
            source.health is Health.STALE and retained
        )
        own_badge_row = degraded and placement.rows > 1
        rows = placement.rows - own_badge_row
        criterion = ()
        if mount.review_criterion and rows > 1 and placement.columns:
            wrapped = wrap_line(sanitize_text(f"Review criterion · {mount.review_criterion}"), placement.columns)
            # Preserve at least one row of producer evidence in a compact mount.
            if len(wrapped) < rows:
                criterion = tuple(StyledLine(line, Style.HEADING) for line in wrapped)
                rows -= len(criterion)
        if mount.tier_columns is None and mount.comparison is None and not (
            mount.review_criterion or mount.review_checks or mount.inspecting_comparison
        ):
            context = RenderContext(placement.density, placement.columns, rows, selected)
        else:
            context = TieredRenderContext(
                placement.density,
                placement.columns,
                rows,
                selected,
                max(mount.tier_columns or 0, placement.columns),
                mount.comparison,
                review_criterion=mount.review_criterion,
                review_checks=mount.review_checks,
                inspecting=mount.inspecting_comparison,
            )
        renderer = self._renderers.get(mount.view_id, render_content)
        frame_ir: Mapping[str, Any] | None = None
        # The uncut text of a one-line body, for a measurement card that must keep its source time.
        first_text: str | None = None
        if mount.comparison is not None:
            from .comparison import comparison_lines

            board = (dict(source.content.fact) | dict(source.content.live)
                     if isinstance(source.content, Payload) else getattr(source, "facts", {}))
            lines = comparison_lines(board, mount.comparison, context, inspect=mount.inspecting_comparison)
            body = tuple(_fit(line, placement.columns) for line in islice(lines, rows))
        elif source.content is None:
            body = (_fit(_NO_DATA, placement.columns),)
        elif (
            mount.full_rows is not None
            and placement.density is not Density.COMPACT
            and renderer is render_content
            and isinstance(source.content, LogTail)
            and len(source.content.lines) > rows
        ):
            visible = rows - 1
            omitted = len(source.content.lines) - visible
            body = tuple(
                _fit(StyledLine(line), placement.columns) for line in source.content.lines[:visible]
            ) + (_fit(StyledLine(f"… {omitted} more rows", Style.MUTED), placement.columns),)
        else:
            raw = renderer(source.content, context)
            if isinstance(raw, RenderedFrame):
                frame_ir = raw.frame_ir
                raw_lines: Iterable[StyledLine] = raw.lines
            else:
                raw_lines = raw
            shown = tuple(islice(raw_lines, rows))
            body = tuple(_fit(line, placement.columns) for line in shown)
            if len(shown) == 1 and isinstance(shown[0], StyledLine) and not isinstance(shown[0], CellLine):
                first_text = sanitize_text(shown[0].text[:MAX_LINE_CHARS])
            if not body:
                body = (_fit(_NO_DATA, placement.columns),)
        body = (*criterion, *body)
        if own_badge_row:
            return (_fit(StyledLine(badge, style), placement.columns), *body), frame_ir
        if degraded:
            line = body[0]
            text = line.text if first_text is None or criterion else first_text
            if cell_width(badged(badge, text)) > placement.columns:
                badge = health_badge(source.health)  # the value goes before the recorded time
            fitted = fit_measurement_line(badged(badge, text), placement.columns)
            return tuple(_fit(StyledLine(part, style, line.key), placement.columns) for part in fitted), frame_ir
        if first_text is not None and not criterion and _SOURCE_TIME in first_text:
            line = body[0]
            fitted = fit_measurement_line(first_text, placement.columns)
            return tuple(_fit(StyledLine(part, line.style, line.key), placement.columns) for part in fitted), frame_ir
        return body, frame_ir
