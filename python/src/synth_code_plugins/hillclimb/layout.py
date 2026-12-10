"""Width-responsive layout for the v0.0.3 Hillclimb tables.

The shared table primitive splits a pane into equal columns, so a six-column
experiment table at 48 cells cuts every header ("Candida"). Each view here names
the columns it keeps per width tier (48/80/96, keyed on ``tier_width`` the way the
Glyph pack does) and the rows are laid out by content: every kept header is shown
whole, fixed columns take their natural width and the last column takes the rest.
"""

from __future__ import annotations

import textwrap
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import IntEnum

from synth_code.cells import cell_width, fit_cells
from synth_code.views import Card, Density, RenderContext, Style, StyledLine, Table, pair_selection
from synth_code.views.primitives import tier_width

__all__ = ["COLUMNS", "Tier", "fitted_table", "tier_of", "wrapped_card"]

_SEPARATOR = "  "
_ELLIPSIS = "…"
# A fixed column never grows past this; long text belongs in the flexible last column.
_FIXED_MAX = 24


class Tier(IntEnum):
    NARROW = 48
    STANDARD = 80
    WIDE = 96


def tier_of(context: RenderContext) -> Tier:
    columns = tier_width(context)
    if columns >= Tier.WIDE:
        return Tier.WIDE
    return Tier.STANDARD if columns >= Tier.STANDARD else Tier.NARROW


@dataclass(frozen=True, slots=True)
class Columns:
    """Indexes into a view's full ``Table`` headers, kept per tier, in display order."""

    narrow: tuple[int, ...]
    standard: tuple[int, ...]
    wide: tuple[int, ...]

    def at(self, tier: Tier) -> tuple[int, ...]:
        return {Tier.NARROW: self.narrow, Tier.STANDARD: self.standard, Tier.WIDE: self.wide}[tier]


# Headers: experiments (Candidate, Decision, Score, Parents, Frontier, Evidence);
# case compare (Case, left, right, Δ, Evaluator feedback); frontier (Frontier,
# Score, Parents, Iteration); AR lanes (Lane, State, Step, Score, Detail); AR
# swarm (Worker, Lanes, Latest, Best, Blocker · decision).
COLUMNS: Mapping[str, Columns] = {
    "hillclimb-experiments": Columns((0, 1, 2, 5), (0, 1, 2, 3, 5), (0, 1, 2, 3, 4, 5)),
    "hillclimb-case-compare": Columns((0, 1, 2, 3), (0, 1, 2, 3, 4), (0, 1, 2, 3, 4)),
    "hillclimb-gepa-ai-frontier": Columns((0, 1, 2, 3), (0, 1, 2, 3), (0, 1, 2, 3)),
    "hillclimb-ar-lanes": Columns((0, 1, 3, 4), (0, 1, 2, 3, 4), (0, 1, 2, 3, 4)),
    "hillclimb-ar-swarm": Columns((0, 2, 4), (0, 1, 2, 4), (0, 1, 2, 3, 4)),
}


def _cell(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return format(value, ".4g")
    return str(value)


def _widths(headers: tuple[str, ...], rows: list[tuple[str, ...]], columns: int) -> tuple[int, ...]:
    """Natural widths for fixed columns, the remainder for the last one.

    Columns are dropped from the right until every kept header fits whole.
    """
    count = len(headers)
    while count:
        natural = [
            max(cell_width(headers[index]), min(_FIXED_MAX, max((cell_width(row[index]) for row in rows), default=0)))
            for index in range(count - 1)
        ]
        remainder = columns - sum(natural) - len(_SEPARATOR) * (count - 1)
        if remainder >= cell_width(headers[count - 1]):
            return (*natural, remainder)
        count -= 1
    return ()


def _fit(text: str, width: int) -> str:
    if cell_width(text) <= width:
        return text
    return fit_cells(text, max(0, width - 1)) + _ELLIPSIS


def _line(cells: tuple[str, ...], widths: tuple[int, ...]) -> str:
    parts = []
    for text, width in zip(cells, widths):
        fitted = _fit(text, width)
        parts.append(fitted + " " * (width - cell_width(fitted)))
    return _SEPARATOR.join(parts).rstrip()


def fitted_table(view: str, table: Table, context: RenderContext) -> Iterator[StyledLine]:
    """Render ``table`` with the columns ``view`` keeps at this width, headers whole."""
    if not table.rows:
        yield StyledLine("No rows", Style.MUTED)
        return
    keep = COLUMNS[view].at(tier_of(context))
    headers = tuple(table.headers[index] for index in keep)
    rows = [tuple(_cell(row.values[index]) for index in keep) for row in table.rows]
    # Rows keep their own ids; a pair cursor (compare anchor) highlights its selected side.
    selected_key = pair_selection(context.selected_key)
    start = 0
    if selected_key is not None:
        for index, row in enumerate(table.rows):
            if row.key == selected_key:
                start = max(0, index - max(0, context.rows - 2))
                break
    if context.density is Density.COMPACT or context.rows == 1:
        yield StyledLine(_fit(" · ".join(rows[start]), context.columns), key=table.rows[start].key)
        return
    widths = _widths(headers, rows, context.columns)
    yield StyledLine(_line(headers, widths), Style.HEADING)
    for row, cells in zip(table.rows[start : start + context.rows - 1], rows[start : start + context.rows - 1]):
        selected = selected_key is not None and row.key == selected_key
        yield StyledLine(_line(cells, widths), Style.SELECTED if selected else Style.NORMAL, row.key)


def wrapped_card(card: Card, context: RenderContext) -> Iterator[StyledLine]:
    """A card whose body lines word-wrap to the pane instead of being cut at its edge."""
    yield StyledLine(_fit(card.title, context.columns), Style.HEADING)
    if context.density is Density.COMPACT:
        return
    budget = context.rows - 1
    for line in card.body:
        for piece in textwrap.wrap(line, context.columns, subsequent_indent="  ") or [""]:
            if budget <= 0:
                return
            yield StyledLine(_fit(piece, context.columns))
            budget -= 1
