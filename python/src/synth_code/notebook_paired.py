"""The rules of a paired change, for every page that shows one: the difference, its mean, its error and its interval."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import mean, stdev
from typing import Final

from .research_runs.statistics import paired_t_critical

__all__ = ("CONFIDENCE", "PairedChange", "paired_change", "paired_delta", "standard_error")

CONFIDENCE: Final = 0.95


@dataclass(frozen=True, slots=True)
class PairedChange:
    """One pair has no error estimate. Constant differences have zero observed error and no interval."""

    pairs: int
    mean: float
    standard_error: float | None
    lower: float | None
    upper: float | None

    def interval(self) -> dict[str, str | float] | None:
        if self.lower is None or self.upper is None:
            return None
        return {"lower": self.lower, "upper": self.upper, "confidence": CONFIDENCE, "method": "paired_t"}


def paired_delta(candidate: float, baseline: float) -> float:
    """Zero when the two scores are neighbours in floating point: the same score, summed in another order."""
    delta = candidate - baseline
    return 0.0 if abs(delta) <= max(math.ulp(candidate), math.ulp(baseline)) else delta


def standard_error(deltas: Sequence[float]) -> float | None:
    """The standard error of the mean, or None for fewer than two pairs."""
    return stdev(deltas) / math.sqrt(len(deltas)) if len(deltas) > 1 else None


def paired_change(deltas: Sequence[float]) -> PairedChange | None:
    """The mean change with its two-sided Student-t interval at `CONFIDENCE`, or None without pairs."""
    if not deltas:
        return None
    average, error = mean(deltas), standard_error(deltas)
    # Match the transcript. Equal observed changes give no estimate of variation in new worlds.
    if error is None or error == 0:
        return PairedChange(len(deltas), average, error, None, None)
    reach = paired_t_critical(len(deltas) - 1, CONFIDENCE) * error
    return PairedChange(len(deltas), average, error, average - reach, average + reach)
