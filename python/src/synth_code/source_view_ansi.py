"""Opt-in synchronized ANSI truecolor / 256-color / plain-text renderer for source views."""

from __future__ import annotations

import importlib.util
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, TextIO

from .view import fit_cells
from .views.model import CellSpan, Style, StyledLine

if TYPE_CHECKING:
    from .source_view import RenderedSourceFrame

__all__ = [
    "AnsiRenderResult",
    "RenderMode",
    "StudioFrameLike",
    "paint_ansi_frame",
    "paint_studio_frame",
    "resolve_render_mode",
    "write_ansi_frame",
]

_THEME_ALIASES: Mapping[str, str] = {
    "light": "neutral-light",
    "dark": "neutral-dark",
    "high-contrast": "neutral-dark",
}


class RenderMode(StrEnum):
    """Explicit terminal presentation target for source views."""

    CURSES = "curses"
    ANSI_TRUECOLOR = "ansi_truecolor"
    ANSI_256 = "ansi_256"
    PLAIN_TEXT = "plain_text"


@dataclass(frozen=True, slots=True)
class AnsiRenderResult:
    """Output of one synchronized ANSI or plain-text source-view render pass."""

    payload: str
    buffer: Any
    changed_cells: int
    mode: RenderMode


class StudioFrameLike(Protocol):
    """Minimal structural contract satisfied by Studio frames and unavailable sentinels."""

    status: str


def resolve_render_mode(
    *,
    explicit: RenderMode | str | None = None,
    has_frame_ir: bool = False,
    is_tty: bool = False,
    environ: Mapping[str, str] = os.environ,
) -> RenderMode:
    """Select an explicit rendering target without silent fallback chains."""
    if explicit is not None:
        return explicit if isinstance(explicit, RenderMode) else RenderMode(explicit)
    configured = environ.get("SYNTH_CODE_RENDER_MODE", "").strip()
    if configured:
        return RenderMode(configured)
    if not has_frame_ir:
        return RenderMode.CURSES
    if not is_tty or "NO_COLOR" in environ or environ.get("TERM", "") == "dumb":
        return RenderMode.PLAIN_TEXT
    colorterm = environ.get("COLORTERM", "").lower()
    term = environ.get("TERM", "").lower()
    if (
        "truecolor" in colorterm
        or "24bit" in colorterm
        or "ghostty" in term
        or "kitty" in term
    ):
        return RenderMode.ANSI_TRUECOLOR
    if "256color" in term:
        return RenderMode.ANSI_256
    return RenderMode.PLAIN_TEXT


def _resolve_studio_theme(
    get_theme: Callable[[str], Any],
    *,
    theme_name: str | None,
    default_theme: str | None,
    environ: Mapping[str, str],
) -> Any:
    if theme_name is not None:
        return get_theme(_THEME_ALIASES.get(theme_name, theme_name))
    env_theme = environ.get("SYNTH_CODE_THEME", "").strip().casefold()
    if env_theme and env_theme != "auto":
        return get_theme(_THEME_ALIASES.get(env_theme, env_theme))
    if default_theme is not None:
        return get_theme(default_theme)
    background = environ.get("COLORFGBG", "").split(";")[-1]
    return get_theme("neutral-light" if background in {"7", "15"} else "neutral-dark")


def _paint_lines_buffer(
    frame: RenderedSourceFrame,
    width: int,
    height: int,
    theme: Any,
    error: str,
    *,
    selection_marker: str,
    scope_spans: Callable[[StyledLine], tuple[StyledLine, ...]],
    cell_buffer_cls: Any,
    semantic_role: Any,
    max_width: int,
    max_height: int,
) -> Any:
    buf_w = max(1, min(max_width, width - 1 if width > 1 else 1))
    buf_h = max(1, min(max_height, height))
    bg = theme.color(semantic_role.BG)
    ink = theme.color(semantic_role.INK)
    buf = cell_buffer_cls(buf_w, buf_h, ink, bg)
    style_roles = {
        Style.NORMAL: semantic_role.INK,
        Style.MUTED: semantic_role.MUTED,
        Style.HEADING: semantic_role.ACCENT,
        Style.WARNING: semantic_role.WARN,
        Style.ERROR: semantic_role.CRIT,
        Style.ADDED: semantic_role.GOOD,
        Style.SELECTED: semantic_role.ACCENT,
    }
    header_roles = {
        "brand": semantic_role.ACCENT,
        "warning": semantic_role.WARN,
        "error": semantic_role.CRIT,
        "muted": semantic_role.MUTED,
    }
    columns = max(0, buf_w - 1)
    if columns and buf_h >= 2:
        header_fg = theme.color(header_roles.get(frame.header_style, semantic_role.ACCENT))
        buf.put_text(
            1,
            0,
            fit_cells(frame.header_text, columns),
            header_fg,
            bg,
            bold=True,
            max_w=columns,
        )
        for row, line in enumerate(frame.visible_lines, 1):
            if row >= buf_h - 1:
                break
            col = 1
            remaining = columns
            for span in scope_spans(line):
                if remaining <= 0:
                    break
                fitted = fit_cells(span.text, remaining)
                if not fitted:
                    continue
                if span.style is Style.SELECTED:
                    span_fg = bg
                    span_bg = theme.color(semantic_role.ACCENT)
                else:
                    span_fg = theme.color(style_roles[span.style])
                    span_bg = bg
                bold = span.style in (Style.HEADING, Style.SELECTED, Style.ERROR)
                if isinstance(span, CellSpan):
                    if span.fg_rgb is not None:
                        span_fg = span.fg_rgb
                    elif span.dim:
                        span_fg = theme.mix(semantic_role.BG, span_fg, 0.65)
                    if span.bg_rgb is not None:
                        span_bg = span.bg_rgb
                    bold = bold or span.bold
                written = buf.put_text(
                    col, row, fitted, span_fg, span_bg, bold=bold, max_w=remaining
                )
                col += written
                remaining -= written
        if (
            frame.marked_row is not None
            and frame.marked_row < len(frame.visible_lines)
            and frame.marked_row + 1 < buf_h - 1
        ):
            buf.put_text(
                0,
                frame.marked_row + 1,
                selection_marker,
                bg,
                theme.color(semantic_role.ACCENT),
                bold=True,
                max_w=1,
            )
        if error:
            buf.put_text(
                1,
                buf_h - 1,
                fit_cells(error, columns),
                theme.color(semantic_role.CRIT),
                bg,
                bold=True,
                max_w=columns,
            )
        elif len(frame.all_lines) > frame.body_rows and frame.body_rows > 0:
            end_row = frame.scroll_offset + len(frame.visible_lines)
            indicator = f"Rows {frame.scroll_offset + 1}-{end_row}/{len(frame.all_lines)}"
            buf.put_text(
                1,
                buf_h - 1,
                fit_cells(indicator, columns),
                theme.color(semantic_role.MUTED),
                bg,
                max_w=columns,
            )
    return buf


def paint_ansi_frame(
    frame: RenderedSourceFrame,
    width: int,
    height: int,
    *,
    selection_marker: str,
    scope_spans: Callable[[StyledLine], tuple[StyledLine, ...]],
    mode: RenderMode | str = RenderMode.ANSI_TRUECOLOR,
    prev_buf: Any | None = None,
    theme_name: str | None = None,
    environ: Mapping[str, str] = os.environ,
    cache: dict[str, Any] | None = None,
    error: str = "",
) -> AnsiRenderResult:
    """Render via ``synth_glyph.studio`` ``paint_buffer`` and ``diff_ansi``."""
    resolved = mode if isinstance(mode, RenderMode) else RenderMode(mode)
    if resolved is RenderMode.CURSES:
        raise ValueError("render_ansi_frame requires an ANSI or plain_text RenderMode")
    if type(width) is not int or type(height) is not int or width < 1 or height < 1:
        raise ValueError(
            f"terminal dimensions must be positive ints, got {width}x{height}"
        )
    if importlib.util.find_spec("synth_glyph.studio") is None:
        raise RuntimeError(
            "synth_glyph.studio is required for synchronized ANSI/FrameIR rendering"
        )
    from synth_glyph.studio import (
        CellBuffer,
        SemanticRole,
        diff_ansi,
        get_theme,
        paint_buffer,
        scene_from_json,
    )
    from synth_glyph.studio.limits import MAX_HEIGHT, MAX_WIDTH

    if frame.frame_ir is not None:
        scene = scene_from_json(json.dumps(frame.frame_ir, allow_nan=False))
        theme = _resolve_studio_theme(
            get_theme,
            theme_name=theme_name,
            default_theme=scene.cursor.theme,
            environ=environ,
        )
        buf, _, _ = paint_buffer(scene, width, height, theme, cache=cache)
    else:
        theme = _resolve_studio_theme(
            get_theme,
            theme_name=theme_name,
            default_theme=None,
            environ=environ,
        )
        buf = _paint_lines_buffer(
            frame,
            width,
            height,
            theme,
            error,
            selection_marker=selection_marker,
            scope_spans=scope_spans,
            cell_buffer_cls=CellBuffer,
            semantic_role=SemanticRole,
            max_width=MAX_WIDTH,
            max_height=MAX_HEIGHT,
        )

    if resolved is RenderMode.PLAIN_TEXT:
        payload = "\n".join(buf.to_plain_lines()) + "\n"
        return AnsiRenderResult(payload, buf, buf.w * buf.h, resolved)
    payload, changed = diff_ansi(
        prev_buf, buf, truecolor=(resolved is RenderMode.ANSI_TRUECOLOR)
    )
    return AnsiRenderResult(payload, buf, changed, resolved)


def _studio_unavailable_label(studio_frame: Any, fallback_reason: str) -> str:
    raw_kind = getattr(studio_frame, "kind", "studio")
    label = str(getattr(raw_kind, "value", raw_kind) or "studio")
    reason = str(getattr(studio_frame, "reason", "") or fallback_reason)
    return f"unavailable ({reason}) | {label}"


def paint_studio_frame(
    studio_frame: StudioFrameLike,
    width: int,
    height: int,
    *,
    mode: RenderMode | str = RenderMode.ANSI_TRUECOLOR,
    prev_buf: Any | None = None,
    theme_name: str | None = None,
    environ: Mapping[str, str] = os.environ,
    cache: dict[str, Any] | None = None,
) -> AnsiRenderResult:
    """Paint a ``StudioViewFrame`` or concise ``StudioUnavailable`` sentinel within cell bounds."""
    resolved = mode if isinstance(mode, RenderMode) else RenderMode(mode)
    if resolved is RenderMode.CURSES:
        raise ValueError("paint_studio_frame requires an ANSI or plain_text RenderMode")
    if type(width) is not int or type(height) is not int or width < 1 or height < 1:
        raise ValueError(
            f"terminal dimensions must be positive ints, got {width}x{height}"
        )
    has_studio = importlib.util.find_spec("synth_glyph.studio") is not None
    is_unavailable = getattr(studio_frame, "status", None) == "studio_unavailable"
    if not has_studio:
        fitted = fit_cells(_studio_unavailable_label(studio_frame, "studio_unavailable"), width)
        return AnsiRenderResult(fitted + "\n", None, len(fitted), RenderMode.PLAIN_TEXT)

    from synth_glyph.studio import (
        CellBuffer,
        SemanticRole,
        diff_ansi,
        get_theme,
        paint_buffer,
        scene_from_json,
    )
    from synth_glyph.studio.limits import MAX_HEIGHT, MAX_WIDTH

    paint_w = max(1, min(MAX_WIDTH, width))
    paint_h = max(1, min(MAX_HEIGHT, height))
    if is_unavailable:
        theme = _resolve_studio_theme(
            get_theme,
            theme_name=theme_name,
            default_theme=None,
            environ=environ,
        )
        bg = theme.color(SemanticRole.BG)
        buf = CellBuffer(paint_w, paint_h, theme.color(SemanticRole.INK), bg)
        fitted = fit_cells(_studio_unavailable_label(studio_frame, "studio_unavailable"), paint_w)
        buf.put_text(0, 0, fitted, theme.color(SemanticRole.WARN), bg, max_w=paint_w)
    else:
        scene_json = getattr(studio_frame, "scene_json", None)
        if not isinstance(scene_json, str) or not scene_json:
            frame_ir = getattr(studio_frame, "frame_ir", None)
            if frame_ir is None:
                raise ValueError("studio_frame requires scene_json or frame_ir")
            scene_json = json.dumps(frame_ir, allow_nan=False)
        scene = scene_from_json(scene_json)
        theme = _resolve_studio_theme(
            get_theme,
            theme_name=theme_name,
            default_theme=scene.cursor.theme,
            environ=environ,
        )
        buf, _, _ = paint_buffer(scene, paint_w, paint_h, theme, cache=cache)

    if resolved is RenderMode.PLAIN_TEXT:
        payload = "\n".join(fit_cells(line, paint_w) for line in buf.to_plain_lines()) + "\n"
        return AnsiRenderResult(payload, buf, buf.w * buf.h, resolved)
    payload, changed = diff_ansi(
        prev_buf, buf, truecolor=(resolved is RenderMode.ANSI_TRUECOLOR)
    )
    return AnsiRenderResult(payload, buf, changed, resolved)


def write_ansi_frame(stream: TextIO, result: AnsiRenderResult) -> int:
    """Write a non-empty synchronized ANSI frame payload and flush once."""
    if not result.payload:
        return 0
    written = stream.write(result.payload)
    stream.flush()
    return written
