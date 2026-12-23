"""One measured result with the uncertainty its own file supports (SUB-315).

The record gives a value for each arm. When the cited file holds the rows behind those values, the
standard errors are computed here and decide how many digits are printed. Without rows there is no
error, and that is said as such.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

from .notebook_writeup_numbers import Fact, FactKind, display
from .result_walkthrough import MetricComparison

__all__ = ("Measure", "Quantity", "measure")

_MINUS_COLUMN = " minus "
_DASH = "–"
# Below this many standard errors a difference is not called better or worse.
_CLEAR = 2.0


@dataclass(frozen=True, slots=True)
class Quantity:
    value: float
    error: float | None = None


@dataclass(frozen=True, slots=True)
class Measure:
    """``rows`` and ``each`` say what the errors were computed over; both are empty without rows."""

    name: str
    unit: str
    higher_is_better: bool
    basis: str
    observed: Quantity
    control: Quantity | None
    difference: Quantity | None
    floor: float | None
    rows: int
    each: str

    @classmethod
    def from_wire(cls, raw: object) -> Measure:
        if not isinstance(raw, Mapping) or set(raw) != set(cls.__slots__):
            raise ValueError("measure fields")

        def quantity(value: object) -> Quantity | None:
            return None if value is None else Quantity(**value)  # type: ignore[arg-type]

        observed = quantity(raw["observed"])
        if observed is None:
            raise ValueError("measure without a value")
        return cls(**{**raw, "observed": observed, "control": quantity(raw["control"]),
                      "difference": quantity(raw["difference"])})

    def wire(self) -> dict[str, object]:
        return asdict(self)

    @property
    def label(self) -> str:
        return f"{self.name} ({self.unit})" if self.unit else self.name

    @property
    def places(self) -> int:
        """One number of decimals for the whole row: what the smallest standard error supports."""
        shown = [item for item in (self.observed, self.control, self.difference) if item is not None]
        errors = [item.error for item in shown if item.error]
        if errors:
            return max(_error_places(error) for error in errors)
        values = [item.value for item in shown[:2]] + ([] if self.floor is None else [self.floor])
        return max(len(display(value).partition(".")[2]) for value in values)

    def text(self, item: Quantity | float | None, *, signed: bool = False) -> str:
        """A value at the precision of its row, with its error if it has one."""
        if item is None:
            return _DASH
        quantity = item if isinstance(item, Quantity) else Quantity(item)
        size = f"{abs(quantity.value):,.{self.places}f}"
        zero = not size.strip("0.,")
        sign = "" if zero else "−" if quantity.value < 0 else "+" if signed else ""
        return sign + size + ("" if quantity.error is None else f" ± {quantity.error:,.{self.places}f}")

    def cells(self) -> dict[str, str]:
        """The row of a results table."""
        return {
            "name": self.label, "better": "higher" if self.higher_is_better else "lower",
            "observed": self.text(self.observed), "control": self.text(self.control),
            "difference": self.text(self.difference, signed=True), "floor": self.text(self.floor),
            "rows": str(self.rows) if self.rows else _DASH,
        }

    def sentence(self) -> str:
        unit = "" if not self.unit else self.unit if self.unit == "%" else f" {self.unit}"
        text = f"{self.name} was {self.text(self.observed)}{unit}"
        if self.control is not None and self.difference is not None:
            text += f", against {self.text(self.control)}{unit} for the control{self._verdict(self.difference)}"
        about = [self.basis.replace("_", " ")] if self.basis else []
        if self.rows:
            about += [f"{self.rows} {self.each}s", "± one standard error"]
        text += f" ({', '.join(about)})." if about else "."
        return text if self.floor is None else f"{text} The floor was {self.text(self.floor)}{unit}."

    def _verdict(self, difference: Quantity) -> str:
        if difference.value == 0:
            return ", the same"
        size = self.text(Quantity(abs(difference.value), difference.error))
        if difference.error is not None and abs(difference.value) < _CLEAR * difference.error:
            return f": a difference of {size}, less than twice its standard error"
        better = (difference.value > 0) == self.higher_is_better
        return f": {'better' if better else 'worse'} by {size}"


def _error_places(error: float) -> int:
    """Two digits of an error that starts with 1, else one digit: 0.0143 gives 3, 0.0068 gives 3."""
    exponent = math.floor(math.log10(error))
    leading = round(error / 10.0 ** exponent, 1)
    return max(0, -exponent + (1 if leading < 2 else 0))


def _agree(recorded: float, computed: float) -> bool:
    """The record may round. It rounds at the last place it prints."""
    places = len(repr(recorded).partition(".")[2]) if "e" not in repr(recorded) else 12
    return abs(recorded - computed) <= 0.5 * 10.0 ** -places + 1e-9 * abs(recorded)


def _columns(value: float, means: Sequence[Fact]) -> tuple[Fact, ...]:
    return tuple(fact for fact in means if _MINUS_COLUMN not in fact.column and _agree(value, fact.value))


def _arms(observed: float, control: float | None, means: Sequence[Fact]) -> tuple[Fact, Fact | None, Fact | None] | None:
    """The columns behind the recorded values. Two possible answers count as none."""
    own = _columns(observed, means)
    if control is None:
        return (own[0], None, None) if len(own) == 1 else None
    pairs = [
        (a, b, pair) for a in own for b in _columns(control, means) if a.path == b.path and a.column != b.column
        for pair in means
        if pair.path == a.path and pair.column == f"{a.column}{_MINUS_COLUMN}{b.column.rpartition('/*/')[2]}"
    ]
    return pairs[0] if len(pairs) == 1 else None


def measure(metric: MetricComparison, facts: Sequence[Fact]) -> Measure:
    """``metric`` with an observed value, and the errors that the rows of ``facts`` give it."""
    observed, control, floor = metric.observed.value, metric.control.value, metric.floor.value
    if observed is None:
        raise ValueError("no observed value")
    means = [fact for fact in facts if fact.kind is FactKind.MEAN and fact.column]
    errors = {(fact.path, fact.column): fact.value for fact in facts if fact.kind is FactKind.ERROR}
    arms = _arms(observed, control, means)

    def error(fact: Fact | None) -> float | None:
        return None if fact is None else errors.get((fact.path, fact.column))

    own, other, pair = arms or (None, None, None)
    rows = own.rows if own is not None and error(own) is not None else 0
    each = next((fact.where.rpartition(", one per ")[2] for fact in facts
                 if rows and own is not None and fact.kind is FactKind.COUNT and fact.path == own.path
                 and ", one per " in fact.where and own.column.startswith(
                     fact.where.removeprefix("length of ").partition(", one per ")[0].rstrip("/") + "/*/")),
                "row" if rows else "")
    name = metric.name.replace("_", " ").replace("held out", "held-out")
    return Measure(
        name[:1].upper() + name[1:], metric.unit, metric.higher_is_better, metric.basis,
        Quantity(observed, error(own)), None if control is None else Quantity(control, error(other)),
        None if control is None else Quantity(observed - control, error(pair)), floor, rows, each,
    )
