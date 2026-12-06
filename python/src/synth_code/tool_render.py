"""Terminal rows for typed tool receipts and bounded previews."""

from __future__ import annotations

from rich.segment import Segment
from rich.style import Style

from .view import fit_cells, render_char, sanitize_text

__all__ = ["tool_rows", "width_cells"]

TOOL_PREVIEW_ROWS = 4


def tool_rows(tool, width, sequence, files=()):
    state = tool["state"]
    verb = {
        "running": "Running",
        "incomplete": "Incomplete",
        "completed": "Ran" if tool["exit_code"] is not None else "Completed",
        "failed": "Failed",
        "declined": "Declined",
        "cancelled": "Cancelled",
    }.get(state, "?")
    details = []
    if tool["exit_code"] not in (None, 0):
        details.append(f"exit {tool['exit_code']}")
    if tool["duration_ms"] is not None:
        duration = tool["duration_ms"]
        details.append(f"{duration} ms" if duration < 1000 else f"{duration / 1000:.1f}s")
    target = tool["target"]
    if target == "synth_agents/delegate_subagents":
        target = "subagents"
        if state == "running":
            verb = "Launching"
        elif state == "completed":
            verb = "Queued"
    prefix = f"• {verb} "
    suffix = " · " + " · ".join(details) if details else ""
    prefix = _fit_ellipsis(prefix, width)
    available = width - width_cells(prefix)
    # Keep the details when they fit, while leaving a cell for the target.
    target = _fit_ellipsis(target, min(available, max(1, available - width_cells(suffix))))
    suffix = _fit_ellipsis(suffix, width - width_cells(prefix) - width_cells(target))
    rows = [
        (
            "error" if state == "failed" else "tool",
            (
                Segment(prefix, Style(bold=True)),
                Segment(target, Style(meta={"code": True})),
                Segment(suffix),
            ),
        )
    ]
    preview = tool["preview"]
    preview_prefix = fit_cells("  │ ", width)
    preview_room = width - width_cells(preview_prefix)
    for line in preview[:TOOL_PREVIEW_ROWS]:
        fitted = _fit_ellipsis(line, preview_room)
        rows.append(("muted", preview_prefix + fitted))
    remaining = len(preview) - TOOL_PREVIEW_ROWS
    if remaining > 0:
        rows.append(
            ("muted", _fit_ellipsis(f"  · {remaining} more lines · /event {sequence}", width))
        )
    if omitted := tool["omitted_lines"]:
        rows.append(("muted", _fit_ellipsis(f"  · {omitted} output lines trimmed", width)))
    for path in files:
        rows.append(("muted", _fit_ellipsis(f"  └ {path}", width)))
    return rows


def width_cells(text: str) -> int:
    if text.isascii() and text.isprintable():
        return len(text)
    return sum(render_char(char)[1] for char in text)


def _fit_ellipsis(text: str, width: int) -> str:
    """Fit text to `width` cells, marking a cut with an ellipsis."""
    if width <= 0:
        return ""
    cleaned = sanitize_text(text)
    if width_cells(cleaned) <= width:
        return cleaned
    return fit_cells(cleaned, width - 1) + "…"
