"""The named columns a table may have beside its label and value: what each one holds, and how it orders.

This module does no I/O and knows no block. `blocks` turns `ColumnMalformed` into its own refusal.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, NewType, TypeAlias, assert_never

from .limits import LIMITS

__all__ = ["Cell", "Column", "ColumnKind", "ColumnMalformed", "ColumnName", "cell_order", "cells", "columns"]

ColumnName = NewType("ColumnName", str)
# None is a cell that nobody has given a value yet.
Cell: TypeAlias = str | int | float | None
_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")


class ColumnMalformed(ValueError):
    """A column or one of its cells does not have the shape its kind declares."""


class ColumnKind(StrEnum):
    TEXT = "text"
    NUMBER = "number"
    STATE = "state"


_OWN: Final = {ColumnKind.TEXT: set(), ColumnKind.NUMBER: {"unit"}, ColumnKind.STATE: {"states"}}


@dataclass(frozen=True, slots=True)
class Column:
    """`states` is the closed list of a state column. Its order is the order the column sorts in."""

    name: ColumnName
    title: str
    kind: ColumnKind
    unit: str = ""
    states: tuple[str, ...] = ()

    @property
    def heading(self) -> str:
        return f"{self.title} ({self.unit})" if self.unit else self.title

    def to_json(self) -> dict[str, object]:
        body: dict[str, object] = {"name": self.name, "title": self.title, "kind": self.kind.value}
        match self.kind:
            case ColumnKind.TEXT:
                return body
            case ColumnKind.NUMBER:
                return body | {"unit": self.unit}
            case ColumnKind.STATE:
                return body | {"states": list(self.states)}
            case _:
                assert_never(self.kind)

    @classmethod
    def decode(cls, raw: object) -> Column:
        if not isinstance(raw, Mapping):
            raise ColumnMalformed("A column is an object")
        kind = next((item for item in ColumnKind if item.value == raw.get("kind")), None)
        if kind is None or raw.keys() != {"name", "title", "kind"} | _OWN[kind]:
            raise ColumnMalformed("A column has name, title and kind; a number has unit, a state has states")
        name, unit, states = raw["name"], raw.get("unit", ""), raw.get("states", [])
        if type(name) is not str or not _NAME.fullmatch(name) or not _text(raw["title"], LIMITS.block_label_bytes_max):
            raise ColumnMalformed("A column has a lower-case name and a title")
        if unit != "" and not _text(unit, LIMITS.block_unit_bytes):
            raise ColumnMalformed(f"{name} has a bad unit")
        if kind is ColumnKind.STATE and (
                not isinstance(states, list) or not 1 <= len(states) <= LIMITS.block_column_states_max
                or not all(_text(state, LIMITS.block_label_bytes_max) for state in states)
                or len(set(states)) != len(states)):
            raise ColumnMalformed(f"{name} has 1 to {LIMITS.block_column_states_max} different states")
        return cls(ColumnName(name), raw["title"], kind, unit, tuple(states))

    def holds(self, cell: object) -> bool:
        if cell is None:
            return True
        match self.kind:
            case ColumnKind.TEXT:
                return _text(cell, LIMITS.block_cell_bytes)
            case ColumnKind.NUMBER:
                return type(cell) in (int, float) and abs(cell) <= LIMITS.block_cell_number_max
            case ColumnKind.STATE:
                return type(cell) is str and cell in self.states
            case _:
                assert_never(self.kind)

    def refuses(self, *, text: str | None, bounds: bool) -> str | None:
        """Why this column cannot be filtered so, or None."""
        match self.kind:
            case ColumnKind.NUMBER if text is not None:
                return f"{self.name} takes min and max"
            case ColumnKind.TEXT | ColumnKind.STATE if bounds:
                return f"{self.name} takes text"
            case ColumnKind.STATE if text not in self.states:
                return f"{self.name} is one of {', '.join(self.states)}"
        return None

    def contains(self, cell: Cell, text: str) -> bool:
        """A state is compared whole: `passed` must not match `not passed`."""
        if not isinstance(cell, str):
            return False
        return cell == text if self.kind is ColumnKind.STATE else text.casefold() in cell.casefold()


def _text(value: object, size: int) -> bool:
    return type(value) is str and value.strip() != "" and value.isprintable() and len(value.encode()) <= size


def columns(raw: object) -> tuple[Column, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= LIMITS.block_columns_max:
        raise ColumnMalformed(f"A table has 1 to {LIMITS.block_columns_max} named columns")
    found = tuple(map(Column.decode, raw))
    if len({column.name for column in found}) != len(found):
        raise ColumnMalformed("Two columns have one name")
    return found


def cells(wanted: Sequence[Column], raw: object) -> tuple[Cell, ...]:
    """One row's cells in the order of its columns. Each column has its cell, and null says it has no value."""
    if not isinstance(raw, Mapping) or raw.keys() != {column.name for column in wanted}:
        raise ColumnMalformed("A row has one field for each column")
    for column in wanted:
        if not column.holds(raw[column.name]):
            raise ColumnMalformed(f"{column.name} does not hold this {column.kind.value}")
    return tuple(raw[column.name] for column in wanted)


def cell_order(column: Column, cell: str | float) -> str | float:
    match column.kind:
        case ColumnKind.TEXT:
            return cell.casefold()
        case ColumnKind.NUMBER:
            return cell
        case ColumnKind.STATE:
            return column.states.index(cell)
        case _:
            assert_never(column.kind)
