"""One rule for the difference of two paired scores, for every page that counts gains, losses and ties."""

from __future__ import annotations

import math

__all__ = ("paired_delta",)


def paired_delta(candidate: float, baseline: float) -> float:
    """Zero when the two scores are neighbours in floating point: the same score, summed in another order."""
    delta = candidate - baseline
    return 0.0 if abs(delta) <= max(math.ulp(candidate), math.ulp(baseline)) else delta
