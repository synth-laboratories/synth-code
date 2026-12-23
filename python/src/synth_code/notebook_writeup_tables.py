"""The tables of a write-up, the same in the panel and in the paper (SUB-315).

A table is made from the sentences that stand on the page, so it never shows a value the text does
not carry. Its caption says what the numbers are, because a table is read before the text.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum

from .notebook_writeup_draft import ProofLine
from .notebook_writeup_measure import Measure

__all__ = ("CellStyle", "Table", "proof_table", "result_table")

_ARROWS = {"higher": "↑", "lower": "↓"}
_PROOF_STATES = {
    "no_hole": "no open step", "open": "open step", "rests_on_open": "rests on {}, which is open",
    "assumed": "assumed", "rests_on_assumed": "rests on {}, which is assumed",
}


class CellStyle(StrEnum):
    TEXT = "text"
    CODE = "code"
    NUMBER = "number"


@dataclass(frozen=True, slots=True)
class Table:
    name: str
    caption: str
    columns: tuple[tuple[str, CellStyle], ...]
    rows: tuple[tuple[str, ...], ...]

    def wire(self) -> dict[str, object]:
        return {**asdict(self), "columns": [{"title": title, "style": str(style)} for title, style in self.columns],
                "rows": [list(row) for row in self.rows]}


def result_table(measures: Sequence[Measure]) -> Table | None:
    if not measures:
        return None
    cells = [measure.cells() for measure in measures]
    counted = {measure.each for measure in measures if measure.rows}
    columns = [("Measure", CellStyle.TEXT), ("Observed", CellStyle.NUMBER)]
    keys = ["observed"]
    for key, title, present in (
        ("control", "Control", any(measure.control for measure in measures)),
        ("difference", "Difference", any(measure.difference for measure in measures)),
        ("floor", "Floor", any(measure.floor is not None for measure in measures)),
        ("rows", f"{next(iter(counted)).capitalize()}s" if len(counted) == 1 else "Rows", bool(counted)),
    ):
        if present:
            columns.append((title, CellStyle.NUMBER))
            keys.append(key)
    rows = tuple((f"{cell['name']} {_ARROWS[cell['better']]}", *(cell[key] for key in keys)) for cell in cells)
    return Table("results", _caption(measures, bool(counted)), tuple(columns), rows)


def _caption(measures: Sequence[Measure], counted: bool) -> str:
    says = ["Measured results."]
    paired = any(item.difference is not None and item.difference.error is not None for item in measures)
    if counted:
        says.append("Each value is a mean ± one standard error.")
    if any(item.difference for item in measures):
        says.append("The difference is observed minus control"
                    + (", with the standard error of the paired differences." if paired else "."))
    if any(not item.rows for item in measures):
        says.append("A value without an error has no repeated measurements in its file.")
    says.append("The arrow shows the better direction.")
    return " ".join(says)


def proof_table(lines: Sequence[ProofLine]) -> Table | None:
    if not lines:
        return None
    rows = tuple(
        (line.name, line.statement.removeprefix(line.name.rpartition(".")[2]).lstrip(" :") or line.name,
         f"checked by Lean {line.lean_version}, {line.rests_on}" if line.checked else
         _PROOF_STATES.get(line.state, "not readable").format(", ".join(f"`{name}`" for name in line.via) or "a step"))
        for line in lines
    )
    checked = sum(line.checked for line in lines)
    source = ("Lean checked each of them." if checked == len(lines) else
              "Lean checked those that say so; the others are read from the source." if checked else
              "They are read from the Lean source. No file was compiled.")
    return Table(
        "proofs", f"Statements and the state of their proofs. {source}",
        (("Declaration", CellStyle.CODE), ("Statement", CellStyle.CODE), ("Proof", CellStyle.TEXT)), rows,
    )
