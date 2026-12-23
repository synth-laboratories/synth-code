"""Draw one evidence document on each text surface. Nothing here reads anything but the document.

The desktop app draws the same document from its JSON; `document.py` is its contract.
"""

from __future__ import annotations

import json
import textwrap
from collections.abc import Mapping

from synth_code.views.model import (
    CellLine,
    CellSpan,
    Style,
    StyledLine,
    validate_frame_ir,
)

from .document import EvidenceDocument, EvidenceState, Row, row_heading

__all__ = ("glyph_scene", "pill_line", "terminal_lines", "text_lines")

_STYLE: Mapping[EvidenceState, Style] = {
    EvidenceState.WAITING: Style.MUTED, EvidenceState.LIVE: Style.HEADING, EvidenceState.STALLED: Style.WARNING,
    EvidenceState.PARTIAL: Style.WARNING, EvidenceState.FINAL: Style.MUTED, EvidenceState.FAILED: Style.ERROR,
}
_ROLE: Mapping[EvidenceState, str] = {
    EvidenceState.WAITING: "muted", EvidenceState.LIVE: "accent", EvidenceState.STALLED: "warn",
    EvidenceState.PARTIAL: "warn", EvidenceState.FINAL: "muted", EvidenceState.FAILED: "crit",
}
_GAP, _MARK = "  ", "› "


def _cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def _notes(found: EvidenceDocument) -> tuple[str, ...]:
    lost = () if found.dropped is None else (found.dropped.words,)
    failed = () if found.failure is None else (found.failure,)
    when = found.origin if found.measured_at is None else f"{found.origin}, {found.measured_at}"
    return (found.summary, *failed, *lost, when)


def _table(found: EvidenceDocument) -> tuple[str, list[str], int]:
    """The heading, one line for each row, and the width that both need."""
    names = max(len(row_heading(found.view)), *(len(row.label) for row in found.rows)) if found.rows else 0
    heads = [f"{column.label} ({column.unit})" for column in found.columns]
    sizes = [max(len(head), *(len(row.readings[at].text) for row in found.rows)) if found.rows else len(head)
             for at, head in enumerate(heads)]

    def line(name: str, cells: list[str]) -> str:
        return _GAP.join((name.ljust(names), *(cell.rjust(size) for cell, size in zip(cells, sizes, strict=True))))

    rows = [line(row.label, [reading.text for reading in row.readings]) for row in found.rows]
    return line(row_heading(found.view) if found.rows else "", heads), rows, len(_MARK) + names + sum(sizes) + len(_GAP) * len(sizes)


def _stacked(found: EvidenceDocument, row: Row) -> str:
    cells = (f"{column.label} {reading.text}" for column, reading in zip(found.columns, row.readings, strict=True))
    return f"{row.label}: " + ", ".join(cells)


def terminal_lines(found: EvidenceDocument, width: int) -> tuple[StyledLine, ...]:
    """The terminal and Rex. A table when it fits, else one wrapped line for each row."""
    state = CellSpan(found.state_label, _STYLE[found.state])
    title = CellSpan(_cut(found.title, max(1, width - len(found.state_label) - len(_GAP))) + _GAP, bold=True)
    lines: list[StyledLine] = [CellLine.compose(title, state)]
    head, rows, needed = _table(found)
    if found.rows and needed <= width:
        lines.append(StyledLine(" " * len(_MARK) + head, Style.MUTED))
        bodies = [(row, [text]) for row, text in zip(found.rows, rows, strict=True)]
    else:
        bodies = [(row, textwrap.wrap(_stacked(found, row), max(8, width - len(_MARK)))) for row in found.rows]
    for row, parts in bodies:
        chosen = row.id == found.selected
        for at, part in enumerate(parts):
            mark = _MARK if chosen and at == 0 else " " * len(_MARK)
            lines.append(StyledLine(mark + part, Style.SELECTED if chosen else Style.NORMAL, key=row.id))
    for note in _notes(found):
        style = Style.ERROR if note == found.failure else Style.MUTED
        lines.extend(StyledLine(part, style) for part in textwrap.wrap(note, max(8, width)))
    return tuple(lines)


def text_lines(found: EvidenceDocument) -> tuple[str, ...]:
    """Plain text for a pipe or a screen reader: every row in the words the document gives it."""
    chosen = () if found.selected is None else (f"Selected: {found.selected}",)
    return (found.spoken, *(row.spoken for row in found.rows), *chosen, *_notes(found)[1:])


def pill_line(found: EvidenceDocument) -> StyledLine:
    return StyledLine(f"{found.pill.label}{_GAP}{found.pill.text}", _STYLE[found.state], key=found.pill.opens)


def glyph_scene(found: EvidenceDocument) -> Mapping[str, object]:
    """A `synth.glyph-frame-ir.v1` scene, checked by the decoder that Glyph itself uses."""
    from synth_glyph.studio.ir import (
        ColNode,
        CursorState,
        LinesNode,
        Scene,
        SectionNode,
        SemanticRole,
        TextSpan,
        scene_to_json,
    )

    head, rows, _ = _table(found)
    body = [(TextSpan(" " * len(_MARK) + head, SemanticRole.MUTED),)]
    for row, text in zip(found.rows, rows, strict=True):
        chosen = row.id == found.selected
        role = SemanticRole.ACCENT if chosen else SemanticRole.INK
        body.append((TextSpan((_MARK if chosen else " " * len(_MARK)) + text, role, bold=chosen),))
    notes = tuple((TextSpan(note, SemanticRole.CRIT if note == found.failure else SemanticRole.MUTED),)
                  for note in _notes(found))
    scene = Scene(
        title=found.title, tabs=((found.view, found.title),), active_tab=found.view, badge=found.state_label,
        root=ColNode((
            SectionNode(found.title, found.state_label, LinesNode(tuple(body)), SemanticRole(_ROLE[found.state])),
            LinesNode(notes),
        )),
        footer_left=found.origin, footer_right=found.measured_at or "",
        cursor=CursorState(run=found.binding.run, trial=found.selected or "", source="evidence"),
    )
    return validate_frame_ir(json.loads(scene_to_json(scene)))
