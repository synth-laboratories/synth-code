"""The statement that an export for another kernel holds, as a digest.

Lean's verifier writes the statement it stored as rows. An export of the compiled module holds the
same statement in the rows of ``lean4export``. Both become one digest here, so equal digests mean
the same theorem name, universe parameters and type, whatever either program calls its variables.
"""

from __future__ import annotations

import hashlib
import json
import mmap
from array import array
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

__all__ = ("ExportError", "StoredStatement", "export_statement", "exporter_version", "stored_statement")


class ExportError(ValueError):
    """A file does not hold one readable statement."""


@dataclass(frozen=True, slots=True)
class StoredStatement:
    """A theorem's name in the kernel, and the digest of everything it states."""

    name: str
    sha256: str


class _Table(StrEnum):
    """The key that carries a row's number. Each table counts by itself."""

    NAME = "in"
    LEVEL = "il"
    EXPR = "ie"


@dataclass(frozen=True, slots=True)
class _Ref:
    table: _Table
    place: int


_Cell = str | _Ref
_ROOTS: Mapping[_Table, tuple[_Cell, ...]] = {_Table.NAME: ("anonymous",), _Table.LEVEL: ("zero",)}
_DECLARATIONS = (b'{"thm"', b'{"def"', b'{"axiom"', b'{"inductive"', b'{"opaque"', b'{"quot"', b'{"meta"')


def _digest(cells: Iterable[str | list[str]]) -> str:
    return hashlib.sha256(json.dumps(list(cells), separators=(",", ":")).encode()).hexdigest()


def stored_statement(file: Path) -> StoredStatement:
    """Read what the verifier wrote with ``--shape``."""
    try:
        data = json.loads(file.read_bytes())
        digests: list[str] = []
        for row in data["rows"]:
            cells: list[str | list[str]] = []
            for cell in row:
                if isinstance(cell, str):
                    cells.append(cell)
                elif 0 <= cell[0] < len(digests):
                    cells.append([digests[cell[0]]])
                else:
                    raise ExportError("a statement row names a later one")
            digests.append(_digest(cells))
        name = data["name"]
        if not isinstance(name, str) or data["rows"][-1][0] != "theorem":
            raise ExportError("the statement has no theorem")
    except (OSError, ValueError, LookupError, TypeError) as exc:
        raise ExportError(f"stated rows unreadable: {exc}") from exc
    return StoredStatement(name, digests[-1])


def _expr(name: Callable, level: Callable, expr: Callable) -> Mapping[str, Callable[..., tuple[_Cell, ...]]]:
    return {
        "bvar": lambda v: ("bvar", str(v)),
        "sort": lambda v: ("sort", level(v)),
        "const": lambda v: ("const", name(v["name"]), *map(level, v["us"])),
        "app": lambda v: ("app", expr(v["fn"]), expr(v["arg"])),
        "lam": lambda v: ("lam", expr(v["type"]), expr(v["body"])),
        "forallE": lambda v: ("forall", expr(v["type"]), expr(v["body"])),
        "letE": lambda v: ("let", expr(v["type"]), expr(v["value"]), expr(v["body"])),
        "proj": lambda v: ("proj", name(v["typeName"]), str(v["idx"]), expr(v["struct"])),
        "natVal": lambda v: ("nat", v),
        "strVal": lambda v: ("string", v),
    }


def _reference(table: _Table) -> Callable[[int], _Ref]:
    def refer(place: int) -> _Ref:
        if type(place) is not int or place < 0:
            raise ExportError(f"{place!r} is no row")
        return _Ref(table, place)

    return refer


_name, _level, _term = (_reference(table) for table in _Table)
_READ: Mapping[_Table, Mapping[str, Callable[..., tuple[_Cell, ...]]]] = {
    _Table.NAME: {
        "str": lambda v: ("str", _name(v["pre"]), v["str"]),
        "num": lambda v: ("num", _name(v["pre"]), str(v["i"])),
    },
    _Table.LEVEL: {
        "succ": lambda v: ("succ", _level(v)),
        "max": lambda v: ("max", *map(_level, v)),
        "imax": lambda v: ("imax", *map(_level, v)),
        "param": lambda v: ("param", _name(v)),
    },
    _Table.EXPR: _expr(_name, _level, _term),
}


class _Export:
    """Places of the rows of one export. Only the rows that a statement rests on are decoded."""

    def __init__(self, data: mmap.mmap) -> None:
        self.data = data
        self.starts = {table: array("Q") for table in _Table}
        self.last = 0
        start = 0
        for line in iter(data.readline, b""):
            if line.startswith(b'{"in"'):
                self.starts[_Table.NAME].append(start)
            elif line.startswith(b'{"il"'):
                self.starts[_Table.LEVEL].append(start)
            elif not line.startswith(_DECLARATIONS):
                self.starts[_Table.EXPR].append(start)
            self.last = start
            start += len(line)

    def row(self, start: int) -> dict:
        self.data.seek(start)
        row = json.loads(self.data.readline())
        if not isinstance(row, dict):
            raise ExportError("a row is no object")
        return row

    def cells(self, ref: _Ref) -> tuple[_Cell, ...]:
        """One row. Names and levels count from 1, because 0 is the anonymous name and level zero."""
        root = _ROOTS.get(ref.table)
        if root is not None and ref.place == 0:
            return root
        row = self.row(self.starts[ref.table][ref.place - (root is not None)])
        if row.pop(ref.table.value) != ref.place or len(row) != 1:
            raise ExportError(f"row {ref.table.value} {ref.place} is not in its place")
        ((kind, value),) = row.items()
        cells = _READ[ref.table][kind](value)
        if any(isinstance(cell, _Ref) and cell.table is ref.table and cell.place >= ref.place for cell in cells):
            raise ExportError(f"row {ref.table.value} {ref.place} names a later one")
        return cells

    def digest(self, theorem: tuple[_Cell, ...]) -> str:
        rows: dict[_Ref, tuple[_Cell, ...]] = {}
        waiting = [cell for cell in theorem if isinstance(cell, _Ref)]
        while waiting:
            ref = waiting.pop()
            if ref not in rows:
                rows[ref] = self.cells(ref)
                waiting += [cell for cell in rows[ref] if isinstance(cell, _Ref)]
        known: dict[_Ref, str] = {}

        def resolved(cells: tuple[_Cell, ...]) -> list[str | list[str]]:
            return [[known[cell]] if isinstance(cell, _Ref) else cell for cell in cells]

        # Names rest on names, levels on both, terms on all three, and each on earlier rows only.
        order = tuple(_Table)
        for ref in sorted(rows, key=lambda item: (order.index(item.table), item.place)):
            known[ref] = _digest(resolved(rows[ref]))
        return _digest(resolved(theorem))


def export_statement(file: Path) -> str:
    """Digest of the theorem that an export ends with: the one declaration that was asked for."""
    try:
        with file.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            export = _Export(data)
            theorem = export.row(export.last)["thm"]
            levels = map(_name, theorem["levelParams"])
            return export.digest(("theorem", _name(theorem["name"]), _term(theorem["type"]), *levels))
    except (OSError, ValueError, LookupError, TypeError) as exc:
        raise ExportError(f"export unreadable: {type(exc).__name__}: {exc}") from exc


def exporter_version(file: Path) -> str:
    """The exporter that an export says it comes from, such as ``lean4export 3.1.0``."""
    try:
        with file.open("rb") as stream:
            exporter = json.loads(stream.readline())["meta"]["exporter"]
        return f"{exporter['name']} {exporter['version']}"
    except (OSError, ValueError, LookupError, TypeError) as exc:
        raise ExportError(f"export has no heading: {type(exc).__name__}") from exc
