"""One column of numbers as a person reads it: the same decimals in every row and a true minus."""
from __future__ import annotations

import math
import sys
from collections.abc import Sequence
from decimal import Decimal
from typing import Final

__all__ = ["MINUS", "estimate", "number_column"]

MINUS: Final = "\N{MINUS SIGN}"
# A number with more digits than a double holds on either side of the point keeps its exponent.
_DIGITS: Final = sys.float_info.dig


def _places(value: float) -> int:
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {value}")
    number = Decimal(str(value)).normalize()
    digits = number.as_tuple().digits
    exponent = number.adjusted() - len(digits) + 1
    return max(0, -exponent) if len(digits) + abs(exponent) <= 2 * _DIGITS and abs(exponent) <= _DIGITS else -1


def _signed(text: str, positive: bool) -> str:
    return ("+" if positive else "") + text.replace("-", MINUS, 1)


def number_column(values: Sequence[float], *, signed: bool = False) -> list[str]:
    """VALUES with one shared count of decimals. A signed column marks a gain with `+`."""
    places = [_places(value) for value in values]
    shared = -1 if -1 in places else max(places, default=0)
    return [_signed(str(value) if shared < 0 else f"{Decimal(str(value)):.{shared}f}", signed and value > 0)
            for value in values]


def estimate(mean: float, error: float | None) -> str:
    """`+0.04 ± 0.08`: the error decides the decimals, as on the notebook's Experiment page."""
    if error is None or error <= 0:
        return number_column([float(f"{mean:.4g}")], signed=True)[0]
    power = math.floor(math.log10(error))
    # An error that starts with 1 shows one more place, so `± 0.012` does not read as `± 0.01`.
    places = max(0, (1 if round(error / 10**power, 1) < 2 else 0) - power)
    return f"{_signed(f'{mean:.{places}f}', mean > 0)} ± {error:.{places}f}"
