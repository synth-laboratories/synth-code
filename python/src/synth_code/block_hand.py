"""What a person types or presses to filter and order the rows of a block, as the calls that every client sends.

This module does no I/O. `blocks` decodes the calls, so a wrong column or range is refused in one place.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from .block_columns import Column, ColumnKind
from .block_methods import MethodName, SortBy
from .blocks import Block, Sort

__all__ = ["KEYS_LINE", "filter_call", "next_order"]

KEYS_LINE: Final = "/ filter · s sort · r reverse"
_NUMBER: Final = r"[-\u2212+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_BOUND: Final = re.compile(rf"(>=|<=|≥|≤)\s*({_NUMBER})")
_SPAN: Final = re.compile(rf"({_NUMBER})\s*\.\.\s*({_NUMBER})")


def _number(text: str) -> float:
    return float(text.replace("\u2212", "-"))


def _bounds(text: str) -> dict[str, float] | None:
    if (found := _SPAN.fullmatch(text)) is not None:
        return {"min": _number(found[1]), "max": _number(found[2])}
    if (found := _BOUND.fullmatch(text)) is not None:
        return {"min" if found[1] in (">=", "≥") else "max": _number(found[2])}
    return None


def _named(block: Block, text: str) -> tuple[Column, str] | None:
    """`Split: held out` and `seconds >= 3` begin with the title or the name of a column."""
    for column in sorted(block.columns, key=lambda item: -len(item.title)):
        for name in (column.title, column.name):
            rest = text[len(name):].lstrip()
            if text.casefold().startswith(name.casefold()) and rest[:1] in tuple(":=<>≤≥"):
                return column, rest.lstrip(":=").strip()
    return None


def filter_call(block: Block, typed: str) -> tuple[MethodName, Mapping[str, object]]:
    """`held out` reads the label, `>= 0.4` and `0.4 .. 0.6` the value, and `Split: train` a column. Nothing shows every row."""
    text = typed.strip()
    if not text:
        return MethodName.CLEAR_FILTER, {}
    if (bounds := _bounds(text)) is not None:
        return MethodName.FILTER, bounds
    if (named := _named(block, text)) is not None and named[1]:
        column, wanted = named
        return MethodName.FILTER, {"column": column.name, **(_bounds(wanted) or {"text": wanted})}
    return MethodName.FILTER, {"label": text}


def _orders(block: Block) -> tuple[Sort, ...]:
    """Numbers begin with the largest, words with A."""
    return (Sort(), Sort(SortBy.LABEL), Sort(SortBy.VALUE, True),
            *(Sort(SortBy.COLUMN, column.kind is ColumnKind.NUMBER, column.name) for column in block.columns))


def next_order(block: Block, *, reverse: bool) -> Mapping[str, object]:
    """The arguments of `sort`: the other direction of this order, or the order after it."""
    now = block.view.sort
    if reverse:
        wanted = Sort(now.by, not now.descending, now.column)
    else:
        orders = _orders(block)
        at = next(place for place, item in enumerate(orders) if (item.by, item.column) == (now.by, now.column))
        wanted = orders[(at + 1) % len(orders)]
    named = {} if wanted.column is None else {"column": wanted.column}
    return {"by": wanted.by.value, "descending": wanted.descending, **named}
