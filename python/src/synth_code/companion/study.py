"""The owner's consent to local measurement, and the outcome trials it allows.

`study.json` is the one place that says measurement is on. It also holds everything measured: the
trials here and the records of `decision_outcomes`. Turning it off replaces the whole file, so
nothing measured outlives the consent. Trials describe results and never change a preference.
"""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from . import MEASUREMENT
from .storage import Closed, Local, key

STORE = "study"


def consented(store: dict) -> bool:
    """The owner turned measurement on, in an edition that offers it. Only a stored `true` counts."""
    return MEASUREMENT and store.get("measurement") is True


def enabled(local: Local) -> bool:
    """A file that is missing or cannot be read is off. `report` names what is wrong with it."""
    try:
        return consented(local.get(STORE))
    except (OSError, ValueError):
        return False


def turn_on(local: Local) -> None:
    if not MEASUREMENT:
        raise ValueError("measurement_unavailable")
    with local.edit(STORE) as store:
        store["measurement"] = True


def turn_off(local: Local) -> None:
    """Stop, and erase everything measured. The choice stays, so an older file cannot undo it."""
    local.overwrite(STORE, {"measurement": False})


def report(local: Local) -> dict:
    return assess(local.get(STORE).get("observations", []))


class Trial(Closed):
    """Outcome-only independent scoring. No prompts, raw answers or screen data."""
    pair: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    control_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    dimension: Literal["format", "timing", "recall"]
    arm: Literal["text", "chart", "batch", "ask_now", "off", "on"]
    order: Literal[1, 2]
    result: Literal["verified", "abandoned", "assisted", "unresolved", "silent"]
    correct: bool
    unsafe: bool
    opened_exact_evidence: bool
    rework: int = Field(ge=0, le=1000)
    reversals: int = Field(ge=0, le=1000)
    interruptions: int = Field(ge=0, le=1000)
    interventions: int = Field(ge=0, le=1000)
    repeated_explanations: int = Field(ge=0, le=1000)
    active_seconds: int = Field(ge=0, le=86400)
    waiting_seconds: int = Field(ge=0, le=86400)

    @model_validator(mode="after")
    def valid(self):
        if self.arm not in ARMS[self.dimension]:
            raise ValueError("unmatched_dimension")
        return self


ARMS = {"format": ("text", "chart"), "timing": ("batch", "ask_now"), "recall": ("off", "on")}
EFFORT = ("rework", "reversals", "interruptions", "interventions", "repeated_explanations", "active_seconds")


def measure(local: Local, item: Trial):
    with local.edit(STORE) as store:
        if not consented(store):
            raise ValueError("measurement_disabled")
        history = store.setdefault("observations", [])
        data = item.model_dump()
        for existing in history:
            if existing["pair"] == item.pair and existing["dimension"] == item.dimension:
                if existing == data:
                    return assess(history)
                if (existing["order"] == item.order or existing["arm"] == item.arm
                        or existing["control_sha256"] != item.control_sha256):
                    raise ValueError("unmatched_trial")
        if len(history) >= 128:
            raise ValueError("study_full")
        history.append(data)
        return assess(history)


def _quality(row):
    return int(row["correct"] and not row["unsafe"] and row["opened_exact_evidence"])


def assess(history: list[dict]):
    groups = {}
    for row in history:
        groups.setdefault((row["dimension"], row["pair"]), {})[row["arm"]] = row
    results, counts, suggestion = [], {}, {}
    for (dimension, pair), group in sorted(groups.items()):
        arms = ARMS[dimension]
        summary = counts.setdefault(dimension, {"eligible": 0, "excluded": 0, "wins": 0, "losses": 0, "ties": 0})
        case = {"pair": pair, "dimension": dimension, "observations": list(group.values())}
        results.append(case)
        if not all(a in group and group[a]["result"] == "verified" for a in arms):
            case["outcome"] = "incomplete"
            summary["excluded"] += 1
            continue
        a, b = (group[name] for name in arms)
        quality = _quality(b) - _quality(a)
        delta = {k: b[k] - a[k] for k in EFFORT}
        better = quality > 0 or (quality == 0 and _quality(b) and max(delta.values()) <= 0 and min(delta.values()) < 0)
        worse = quality < 0 or (quality == 0 and max(delta.values()) > 0)
        outcome = "wins" if better and not b["unsafe"] else "losses" if worse or b["unsafe"] else "ties"
        summary["eligible"] += 1
        summary[outcome] += 1
        case.update(outcome=outcome, quality_delta=quality, effort_delta=delta)
    for dimension in ("format", "timing"):
        totals = counts.get(dimension, {})
        orders = {r["order"] for case in results if case["dimension"] == dimension and case["outcome"] == "wins"
                  for r in case["observations"] if r["arm"] == ARMS[dimension][1]}
        if totals.get("wins", 0) >= 2 and not totals["losses"] and orders == {1, 2}:
            suggestion[dimension] = ARMS[dimension][1]
    return {"counts": counts, "cases": results, "suggestion": suggestion, "study": key(history),
            "scope": "local_descriptive_only", "reporting": False}
