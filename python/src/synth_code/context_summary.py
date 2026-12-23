"""The two answers docked above the composer: `/status` and `/context`.

`/status` says what is known of the session; `/context` how full the model's window is, what fills
it and what the agent reads.
`/context details` lists every source, role and plugin (`context_panel.render`).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .cells import clip_words
from .context_panel import (
    CATEGORY_MARK,
    INSTRUCTIONS_FILE,
    ContextModel,
    InstructionFile,
    Line,
    Segment,
    slices,
    total_tokens,
)
from .instruction_history import CHANGE_WORDS
from .session_status import ContextFill, SessionStatus
from .transcript_wrap import wrap_text

__all__ = ["render_status", "render_summary"]

_BAR_CELLS = 40
_LABEL_CELLS = 15
_STATUS_LABEL_CELLS = 13


def _bar(model: ContextModel, fill: ContextFill, cells: int) -> Line | None:
    """One row for the whole window; a request over the limit fills it to the end and no further."""
    parts = slices(model)
    if fill.tokens is None or not parts or not total_tokens(model):
        return None
    # The line above names `fill.tokens` of the window. The parts share out those cells, so the two agree.
    filled = min(cells, max(1, round(cells * fill.tokens / fill.window))) if fill.window else cells
    counted = sum(tokens for _, _, tokens in parts)
    segments: list[Segment] = []
    before = painted = 0
    for _, style, tokens in parts:
        before += tokens
        edge = round(filled * before / counted)
        if edge > painted:
            segments.append(Segment("█" * (edge - painted), style))
            painted = edge
    room = cells - filled
    return (*segments, Segment("░" * room, "muted")) if room else tuple(segments)


def _shares(model: ContextModel) -> list[Line]:
    """What fills the last request. The shares are of that request, so none is above 100 percent."""
    parts = slices(model)
    whole = max(sum(tokens for _, _, tokens in parts), 1)
    lines: list[Line] = []
    for label, style, tokens in parts:
        share = 100 * tokens / whole
        percent = "under 1%" if share < 1 else f"{share:.0f}%"
        lines.append((Segment(f"{CATEGORY_MARK} ", style), Segment(label.ljust(_LABEL_CELLS)), Segment(percent, "muted")))
    return lines


def _files(model: ContextModel) -> list[InstructionFile]:
    return [file for file in model.instruction_files if file.loaded or not model.core_turn_recorded]


def _place(file: InstructionFile) -> Path:
    """The file from this folder, or from the home folder where it lies outside."""
    return Path(file.workspace_path or file.path)


def _changed(model: ContextModel, width: int) -> list[Line]:
    """What is new in the files the agent reads: each file by its name, on as many rows as it takes."""
    return [
        (Segment(piece),)
        for change, word in CHANGE_WORDS.items()
        if (names := ", ".join(str(_place(file)) for file in _files(model) if file.change is change))
        for piece in wrap_text(f"{word.label} {word.rest} · {names}", width)
    ]


def _reads(model: ContextModel) -> Sequence[tuple[str, str]]:
    servers = [server.name for server in model.mcp_servers if server.enabled]
    folders = (_place(file).parent for file in _files(model))
    return (
        (INSTRUCTIONS_FILE, ", ".join("This folder" if folder == Path() else str(folder) for folder in folders)),
        ("Skills", ", ".join(model.skills_pinned)),
        ("MCP servers", ", ".join(servers)),
        ("Memory", "On" if model.memory is not None else "Off"),
    )


def render_summary(model: ContextModel, fill: ContextFill, width: int) -> list[Line]:
    """The dock for a pane WIDTH cells wide."""
    width = max(24, width)
    full = clip_words(fill.label.removeprefix("–  "), width - 10)
    lines: list[Line] = [(Segment("Context", bold=True), Segment(f" · {full}", "error" if fill.over else "muted")),
                         *_changed(model, width)]
    if (bar := _bar(model, fill, min(_BAR_CELLS, width))) is not None:
        lines += [bar, (), *_shares(model)]
    lines += [(), (Segment("The agent reads", bold=True),)]
    lines += [
        (Segment("  " + label.ljust(_LABEL_CELLS)), Segment(clip_words(value, width - _LABEL_CELLS - 2), "muted"))
        for label, value in _reads(model) if value
    ]
    return lines



def render_status(status: SessionStatus, width: int) -> list[Line]:
    """The `/status` dock for a pane WIDTH cells wide; a long value goes on below its own start."""
    width = max(24, width)
    lines: list[Line] = [(Segment("Status", bold=True),)]
    for label, value in status.rows():
        for number, piece in enumerate(wrap_text(value, width - _STATUS_LABEL_CELLS)):
            lines.append((Segment(("" if number else label).ljust(_STATUS_LABEL_CELLS)), Segment(piece, "muted")))
    return lines
