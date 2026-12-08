"""Terminal rows for typed tool receipts and bounded previews."""

from __future__ import annotations

from unicodedata import category

from rich.segment import Segment
from rich.style import Style

from .cells import cell_width
from .limits import LIMITS
from .row_provenance import LineSource, SourcedText, source_of
from .transcript_wrap import wrap_sourced
from .view import fit_cells, sanitize_text

__all__ = ["tool_rows", "width_cells"]

TOOL_PREVIEW_ROWS = LIMITS.tool_preview_rows


_REDUNDANT_RECEIPTS = frozenset({"Workspace call completed"})


def _trim_redundant_preview(state: str, preview, omitted_lines: int):
    """Drop boilerplate-only receipts on a completed call; the header already says Completed."""
    if state != "completed" or omitted_lines:
        return preview
    non_empty = [line.strip() for line in preview if line.strip()]
    if non_empty and all(line in _REDUNDANT_RECEIPTS for line in non_empty):
        return ()
    return preview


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
    if target in ("hillclimb_launch", "glyph_mount", "enable_pack"):
        target = (
            "Hillclimb launch"
            if target == "hillclimb_launch"
            else "Glyph panel"
            if target == "glyph_mount"
            else "Enable pack"
        )
        if state == "running":
            # The step stays open during owner approval. The tool start cannot prove dispatch.
            verb = "Requested"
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
    preview = _trim_redundant_preview(state, tool["preview"], tool["omitted_lines"])
    preview_prefix = fit_cells("  │ ", width)
    preview_room = width - width_cells(preview_prefix)
    # A failed tool's output is the diagnosis: it is expanded by default.
    shown = len(preview) if state == "failed" else TOOL_PREVIEW_ROWS
    # Continuation rows hang under the text, so a wrapped line reads (and copies) as one.
    continuation = " " * width_cells(preview_prefix)
    for line in preview[:shown]:
        # Long lines wrap onto continuation rows; a preview line is never cut.
        # Tabs expand as the receipt row expands them; a pane too narrow for text keeps the gutter.
        parts = wrap_sourced(sanitize_text(line), preview_room) if preview_room > 0 else ("",)
        for index, part in enumerate(parts):
            gutter = continuation if index else preview_prefix
            # The rail and the hanging indent paint, but only the preview text copies.
            source = source_of(part)
            rows.append(("muted", SourcedText(gutter + part, LineSource(
                line=source.line, text=source.text, continues=source.continues,
                gutter=width_cells(gutter),
            )) if isinstance(source, LineSource) else gutter + part))
    remaining = len(preview) - shown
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
    return cell_width(text)


def _fit_ellipsis(text: str, width: int) -> str:
    """Fit text to `width` cells, marking a cut with an ellipsis."""
    if width <= 0:
        return ""
    # Controls that survive escape stripping (a lone ESC, BEL, NUL) paint as U+FFFD,
    # as `conversation._wrapped` does, so they never reach the terminal raw.
    cleaned = "".join(
        "\N{REPLACEMENT CHARACTER}" if category(char) == "Cc" else char
        for char in sanitize_text(text)
    )
    if width_cells(cleaned) <= width:
        return cleaned
    return fit_cells(cleaned, width - 1) + "…"
