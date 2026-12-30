"""The text form of a panel block. The command line and the terminal both print these lines."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from .block_columns import Cell, Column, ColumnKind
from .block_store import load
from .blocks import Block, BlockKind, BlockRefused, ClearReason, Filter, Row, Sort, SortBy, visible
from .cells import cell_width
from .fault_words import failed_line
from .limits import LIMITS
from .number_text import number_column
from .surface_graph import SurfaceRecord

__all__ = ["NO_VALUE", "SELECTED", "block_lines", "block_text", "card_lines", "heading", "lost_line"]

# The mark every list of the terminal gives its selected row.
SELECTED: Final = "›"
# What a panel holds for a field that nobody has given a value yet.
NO_VALUE: Final = "—"
_THIN: Final = "▏"
# The names the Mac app's sort menu has for them (macos/SideAngel/BlockContract.swift).
_SORT: Final = {SortBy.GIVEN: "Given order", SortBy.LABEL: "Label", SortBy.VALUE: "Value"}
# `LostChoice` has the same words (macos/SideAngel/BlockContract.swift).
_LOST: Final = {ClearReason.ROW_REMOVED: "Chosen row removed", ClearReason.ROW_AMBIGUOUS: "Chosen row no longer unique",
                ClearReason.HIDDEN_BY_FILTER: "Chosen row filtered out"}


def _values(rows: Sequence[Row]) -> list[str]:
    """The column as it is read: numbers share one count of decimals, and a text value stays as it was written."""
    numbers = iter(number_column([row.value for row in rows if not isinstance(row.value, str)]))
    return [row.value if isinstance(row.value, str) else next(numbers) for row in rows]


def heading(block: Block) -> str:
    """The name of the block, then the unit of its column. No row repeats the unit, and named columns have their own heads."""
    return f"{block.title} · {block.unit}" if block.unit and not block.columns else block.title


def _filter_words(wanted: Filter, column: Column | None) -> str:
    """`“held” · 0.4 or more`, and with a named column `Seconds 3 or more` or `Split “held out”`."""
    low, high = (None if bound is None else f"{bound:g}" for bound in (wanted.minimum, wanted.maximum))
    span = (f"{low} to {high}" if low is not None and high is not None
            else f"{low} or more" if low is not None else f"{high} or less" if high is not None else "")
    if wanted.text is not None:
        span = f"“{wanted.text}”"
    if column is not None:
        span = f"{column.title} {span}"
    return " · ".join(filter(None, ("" if wanted.label is None else f"“{wanted.label}”", span)))


def _order_name(block: Block, order: Sort) -> str:
    column = block.column(order.column)
    return _SORT[order.by] if column is None else column.title


def _shown_words(block: Block, shown: int) -> str:
    """`3 of 5 · “held” · Value ↓`: how these rows differ from the ones the panel was given."""
    wanted, order = block.view.filter, block.view.sort
    return " · ".join(filter(None, (
        f"{shown} of {len(block.rows)}" if shown < len(block.rows) else "",
        "" if wanted is None else _filter_words(wanted, block.column(wanted.column)),
        "" if order == Sort() else f"{_order_name(block, order)} {'↓' if order.descending else '↑'}")))


def _cell_texts(column: Column, cells: Sequence[Cell]) -> list[str]:
    """A column as it is read, under its heading. Numbers end at one edge, and a missing cell is a dash."""
    numbers = iter(number_column([cell for cell in cells if isinstance(cell, int | float)]))
    texts = [column.heading, *(NO_VALUE if cell is None else cell if isinstance(cell, str) else next(numbers)
                               for cell in cells)]
    width = max(map(cell_width, texts))
    pads = [" " * (width - cell_width(text)) for text in texts]
    return [pad + text if column.kind is ColumnKind.NUMBER else text + pad for pad, text in zip(pads, texts, strict=True)]


def _table_lines(block: Block, rows: Sequence[Row]) -> list[str]:
    """The heading of each column, then the rows. The label and the value come first on every screen."""
    labels = ["", *(row.label for row in rows)]
    values = [f"{_SORT[SortBy.VALUE]} ({block.unit})" if block.unit else _SORT[SortBy.VALUE], *_values(rows)]
    named = [_cell_texts(column, [row.cell(column.name) for row in rows]) for column in block.columns]
    left, right = (max(map(cell_width, texts)) for texts in (labels, values))
    marks = [" ", *(SELECTED if row.id == block.view.selected else " " for row in rows)]
    return ["  ".join((f"{mark} {label}{' ' * (left - cell_width(label))}", f"{' ' * (right - cell_width(value))}{value}",
                       *cells)).rstrip()
            for mark, label, value, *cells in zip(marks, labels, values, *named, strict=True)]


def _bar(cells: float) -> str:
    """A bar of this length. One that is shorter than half a cell is a thin line, so it does not read as nothing."""
    return "▰" * round(cells) if round(cells) else _THIN if cells else ""


def _bars(block: Block, rows: Sequence[Row]) -> list[str]:
    """The bar of each row, or nothing for a value that is no number. A filter changes no length, and per cent end at 100."""
    numbers = [row.value for row in block.rows if not isinstance(row.value, str)]
    peak = 100 if block.unit == "%" else max(map(abs, numbers), default=0)
    below = any(value < 0 for value in numbers)
    room = LIMITS.block_bar_cells // (2 if below else 1)

    def drawn(value: float | str) -> str:
        if isinstance(value, str) or not peak:
            return ""
        bar = _bar(min(1, abs(value) / peak) * room)
        return bar if not below else f"{bar:>{room}}│" if value < 0 else f"{'':>{room}}│{bar}"

    return [drawn(row.value) for row in rows]


def block_lines(block: Block) -> tuple[str, ...]:
    """What is shown, then each row the person sees, in drawing order, with a mark on the selected one."""
    if block.rows and not block.columns and all(row.value == NO_VALUE for row in block.rows):
        return ("  No data yet",)
    rows = visible(block)
    said = _shown_words(block, len(rows))
    if block.columns and rows:
        return (*((f"  {said}",) if said else ()), *_table_lines(block, rows))
    values = _values(rows)
    labels = max((cell_width(row.label) for row in rows), default=0)
    width = max((cell_width(value) for value in values), default=0)
    bars = _bars(block, rows) if block.kind is BlockKind.BARS else [""] * len(rows)
    lines = [
        f"{SELECTED if row.id == block.view.selected else ' '} {row.label}{' ' * (labels - cell_width(row.label))}"
        f"  {' ' * (width - cell_width(value))}{value}{'  ' if bar else ''}{bar}"
        for row, value, bar in zip(rows, values, bars, strict=True)]
    return (*((f"  {said}",) if said else ()), *(lines or ("  No matching rows",) if block.rows else ()))


def lost_line(block: Block) -> tuple[str, ...]:
    """What took the chosen row away, in one line, or nothing. The Mac panel says it in the same words."""
    return () if block.view.lost is None else (_LOST[block.view.lost],)


def block_text(block: Block) -> tuple[str, ...]:
    """The whole block for a reader without keys: its heading, its rows, and the message it proposes."""
    draft = () if block.view.draft is None else (f"Draft · {block.view.draft}",)
    return (heading(block), *block_lines(block), *(f"  {line}" for line in lost_line(block)), *draft)


def card_lines(record: SurfaceRecord) -> tuple[str, ...]:
    """A terminal card shows one unreadable block by its code, and still shows the other cards."""
    try:
        return block_text(load(record))[1:]
    except BlockRefused as refused:
        return (failed_line("Unavailable", refused.code.value),)
