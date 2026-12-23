"""Pure projection of a bounded paired evaluation export."""
from __future__ import annotations

import math
import sys
from statistics import mean

from synth_code.limits import LIMITS


def _finite_number(value: object) -> bool:
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _paired_result(result: dict | None) -> dict | None:
    if result is None or not isinstance(result.get("held_out"), dict):
        return None
    held = result["held_out"]
    pairs = held["pairs"]
    if not 1 <= len(pairs) <= LIMITS.hillclimb_glyph_heldout_pairs_max or len({row["world"] for row in pairs}) != len(pairs):
        raise ValueError("Held-out result requires bounded distinct worlds")
    interval = held.get("paired_ci_95")
    if held["mean_delta"] is None:
        if (interval is not None or held.get("ci_low") is not None or held.get("ci_high") is not None
                or all(row["delta"] is not None for row in pairs)):
            raise ValueError("Incomplete held-out result contains a completed measurement")
        return None
    deltas = [float(row["delta"]) for row in pairs]
    delta = float(held["mean_delta"])
    if not all(math.isfinite(value) for value in deltas) or not math.isclose(
        mean(deltas), delta, abs_tol=1e-12
    ):
        raise ValueError("Held-out mean disagrees with bound paired world scores")
    low, high = held.get("ci_low"), held.get("ci_high")
    method = held.get("ci_method")
    if interval is not None:
        if (not isinstance(interval, dict)
                or interval.get("method") != "paired_t_95_gepa_live_v1"
                or type(interval.get("n")) is not int or interval["n"] != len(pairs) or len(pairs) < 2
                or any(type(interval.get(k)) not in (int, float) for k in ("lower", "upper"))
                or not interval["lower"] <= delta <= interval["upper"]):
            raise ValueError("Invalid native paired confidence interval")
        if ((low is not None or high is not None) and (low, high) != (interval["lower"], interval["upper"])
                or method is not None and method != interval["method"]):
            raise ValueError("Conflicting confidence interval representations")
        low, high, method = interval["lower"], interval["upper"], interval["method"]
    if (low is None) != (high is None) or (
        low is not None and (type(low) not in (int, float) or type(high) not in (int, float)
            or not math.isfinite(low) or not math.isfinite(high) or low > high
            or (method == "paired_t_95_gepa_live_v1" and (len(pairs) < 2 or not low <= delta <= high)))
    ):
        raise ValueError("Invalid confidence interval in Hillclimb results")
    raw_champions = [row.get("champion") for row in pairs]
    score: float | None = None
    if any(value is not None for value in raw_champions):
        if any(value is not None and not _finite_number(value) for value in raw_champions):
            raise ValueError("Held-out champion score must be a finite number")
        if all(value is not None for value in raw_champions):
            computed = mean(float(value) for value in raw_champions)
            if not math.isfinite(computed):
                raise ValueError("Held-out champion mean must be finite")
            score = computed
    projected = {
        "mean_delta": delta,
        "pairs": len(deltas),
        "ci_low": low,
        "ci_high": high,
        "ci_method": method if low is not None else None,
    }
    if score is not None:
        projected["score"] = score
    return projected
