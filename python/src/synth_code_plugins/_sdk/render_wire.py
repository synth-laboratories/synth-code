"""Lossless JSON transport codec for StyledLine, CellLine.spans, and optional FrameIR v1."""

from __future__ import annotations

from collections.abc import Iterable
from itertools import islice
from typing import Any

from synth_code.views.model import (
    MAX_LINE_SPANS,
    RGB,
    VALID_SPAN_ROLES,
    CellLine,
    CellSpan,
    FrameIRValidationError,
    RenderedFrame,
    Style,
    StyledLine,
    validate_frame_ir,
)

from .backend_process import BackendRefused
from .surfaces import display_line

__all__ = [
    "MAX_LINE_KEY_CHARS",
    "MAX_LINE_TEXT_CHARS",
    "decode_render_reply",
    "encode_line",
    "encode_render_result",
    "encode_span",
]

MAX_LINE_TEXT_CHARS = 2048
MAX_LINE_KEY_CHARS = 128

_SPAN_ALLOWED_KEYS = frozenset(
    {"text", "style", "role", "fg_rgb", "bg_rgb", "bold", "dim", "italic", "underline"}
)
_SPAN_REQUIRED_KEYS = frozenset({"text", "style"})
_REPLY_ALLOWED_KEYS = frozenset({"lines", "frame_ir"})


def encode_span(span: StyledLine) -> dict[str, Any]:
    """Serialize one CellLine segment losslessly while omitting default optional fields."""
    if not isinstance(span, StyledLine) or not isinstance(span.style, Style):
        raise TypeError("renderer segment must be a StyledLine with a valid Style")
    if not isinstance(span.text, str):
        raise TypeError("renderer segment text must be str")
    if span.key is not None:
        raise ValueError("renderer segment must not carry a row key")
    payload: dict[str, Any] = {"text": span.text, "style": span.style.value}
    if isinstance(span, CellSpan):
        if span.role is not None:
            payload["role"] = span.role
        if span.fg_rgb is not None:
            payload["fg_rgb"] = list(span.fg_rgb)
        if span.bg_rgb is not None:
            payload["bg_rgb"] = list(span.bg_rgb)
        if span.bold:
            payload["bold"] = True
        if span.dim:
            payload["dim"] = True
        if span.italic:
            payload["italic"] = True
        if span.underline:
            payload["underline"] = True
    return payload


def encode_line(line: StyledLine) -> list[Any]:
    """Serialize a plain StyledLine (3-tuple) or segmented CellLine (4-tuple)."""
    if not isinstance(line, StyledLine) or not isinstance(line.style, Style):
        raise TypeError("renderer must yield StyledLine records with a valid Style")
    if not isinstance(line.text, str):
        raise TypeError("renderer line text must be str")
    if line.key is not None and not isinstance(line.key, str):
        raise TypeError("renderer line key must be str or None")
    if isinstance(line, CellLine):
        if len(line.spans) > MAX_LINE_SPANS:
            raise ValueError(
                f"CellLine has {len(line.spans)} spans, maximum {MAX_LINE_SPANS}"
            )
        joined = "".join(span.text for span in line.spans)
        if line.text != joined:
            raise ValueError("CellLine text disagrees with concatenated span text")
        return [
            line.text,
            line.style.value,
            line.key,
            [encode_span(span) for span in line.spans],
        ]
    return [line.text, line.style.value, line.key]


def encode_render_result(
    output: Iterable[StyledLine] | RenderedFrame, limit: int
) -> dict[str, Any]:
    """Encode worker render output into the v1 JSON result object."""
    if type(limit) is not int or limit < 0:
        raise ValueError(f"row limit must be a nonnegative int, got {limit!r}")
    frame_ir: dict[str, Any] | None = None
    if isinstance(output, RenderedFrame):
        lines_iter: Iterable[StyledLine] = output.lines
        if output.frame_ir is not None:
            frame_ir = validate_frame_ir(output.frame_ir)
    else:
        lines_iter = output
    result: dict[str, Any] = {
        "lines": [encode_line(line) for line in islice(lines_iter, limit)]
    }
    if frame_ir is not None:
        result["frame_ir"] = frame_ir
    return result


def _decode_style(raw: object) -> Style:
    if not isinstance(raw, str):
        raise BackendRefused("plugin_output_invalid", "render", "row_type")
    try:
        return Style(raw)
    except ValueError as error:
        raise BackendRefused("plugin_ui_refused", "render", "unknown_style") from error


def _decode_rgb(raw: object) -> RGB | None:
    if raw is None:
        return None
    if (
        not isinstance(raw, list)
        or len(raw) != 3
        or not all(type(channel) is int and 0 <= channel <= 255 for channel in raw)
    ):
        raise BackendRefused("plugin_output_invalid", "render", "span_rgb")
    return (raw[0], raw[1], raw[2])


def _decode_bool(raw: object) -> bool:
    if type(raw) is not bool:
        raise BackendRefused("plugin_output_invalid", "render", "span_attr")
    return raw


def _decode_role(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BackendRefused("plugin_output_invalid", "render", "span_type")
    if raw not in VALID_SPAN_ROLES:
        raise BackendRefused("plugin_ui_refused", "render", "unknown_role")
    return raw


def _decode_spans(raw_line_text: str, raw_spans: object) -> tuple[StyledLine, ...]:
    if not isinstance(raw_spans, list):
        raise BackendRefused("plugin_output_invalid", "render", "span_shape")
    if len(raw_spans) > MAX_LINE_SPANS:
        raise BackendRefused("plugin_output_invalid", "render", "span_limit")
    parsed: list[
        tuple[str, Style, str | None, RGB | None, RGB | None, bool, bool, bool, bool]
    ] = []
    raw_parts: list[str] = []
    for item in raw_spans:
        if not isinstance(item, dict):
            raise BackendRefused("plugin_output_invalid", "render", "span_shape")
        keys = set(item)
        if not keys >= _SPAN_REQUIRED_KEYS:
            raise BackendRefused("plugin_output_invalid", "render", "span_shape")
        if not keys <= _SPAN_ALLOWED_KEYS:
            raise BackendRefused("plugin_output_invalid", "render", "span_unknown_field")
        text = item["text"]
        if not isinstance(text, str):
            raise BackendRefused("plugin_output_invalid", "render", "span_type")
        style = _decode_style(item["style"])
        role = _decode_role(item.get("role"))
        fg_rgb = _decode_rgb(item.get("fg_rgb"))
        bg_rgb = _decode_rgb(item.get("bg_rgb"))
        bold = _decode_bool(item.get("bold", False))
        dim = _decode_bool(item.get("dim", False))
        italic = _decode_bool(item.get("italic", False))
        underline = _decode_bool(item.get("underline", False))
        raw_parts.append(text)
        parsed.append((text, style, role, fg_rgb, bg_rgb, bold, dim, italic, underline))

    if raw_line_text != "".join(raw_parts):
        raise BackendRefused("plugin_output_invalid", "render", "span_text_mismatch")

    decoded: list[StyledLine] = []
    remaining = MAX_LINE_TEXT_CHARS
    for text, style, role, fg_rgb, bg_rgb, bold, dim, italic, underline in parsed:
        clean = display_line(text)
        if remaining == 0 and clean:
            break
        bounded = clean[:remaining]
        remaining -= len(bounded)
        has_rich = (
            role is not None
            or fg_rgb is not None
            or bg_rgb is not None
            or bold
            or dim
            or italic
            or underline
        )
        if has_rich:
            decoded.append(
                CellSpan(
                    bounded,
                    style,
                    fg_rgb=fg_rgb,
                    bg_rgb=bg_rgb,
                    bold=bold,
                    dim=dim,
                    italic=italic,
                    underline=underline,
                    role=role,
                )
            )
        else:
            decoded.append(StyledLine(bounded, style))
    return tuple(decoded)


def decode_render_reply(reply: object, limit: int) -> RenderedFrame:
    """Strictly decode a worker render reply into StyledLine/CellLine rows and optional FrameIR."""
    if type(limit) is not int or limit < 0:
        raise BackendRefused("plugin_output_invalid", "render", "row_limit")
    if (
        not isinstance(reply, dict)
        or "lines" not in reply
        or not set(reply) <= _REPLY_ALLOWED_KEYS
    ):
        raise BackendRefused("plugin_ui_refused", "render", "protected_surface")
    rows = reply["lines"]
    if not isinstance(rows, list) or len(rows) > limit:
        raise BackendRefused("plugin_output_invalid", "render", "row_limit")
    lines: list[StyledLine] = []
    for row in rows:
        if not isinstance(row, list) or len(row) not in (3, 4):
            raise BackendRefused("plugin_output_invalid", "render", "row_shape")
        text, raw_style, key = row[0], row[1], row[2]
        if (
            not isinstance(text, str)
            or not isinstance(raw_style, str)
            or not (key is None or isinstance(key, str))
        ):
            raise BackendRefused("plugin_output_invalid", "render", "row_type")
        style = _decode_style(raw_style)
        sanitized_key = display_line(key)[:MAX_LINE_KEY_CHARS] if key else ""
        clean_key = sanitized_key or None
        if len(row) == 3:
            lines.append(
                StyledLine(display_line(text)[:MAX_LINE_TEXT_CHARS], style, clean_key)
            )
        else:
            spans = _decode_spans(text, row[3])
            lines.append(
                CellLine(
                    "".join(span.text for span in spans),
                    style,
                    clean_key,
                    spans=spans,
                )
            )
    raw_frame_ir = reply.get("frame_ir")
    try:
        return RenderedFrame(tuple(lines), raw_frame_ir)
    except FrameIRValidationError as error:
        raise BackendRefused("plugin_output_invalid", "render", error.cause) from error
