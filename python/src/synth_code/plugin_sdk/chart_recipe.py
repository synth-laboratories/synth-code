"""The optional reward chart owner. All currency inputs stay in integer microdollars."""

from __future__ import annotations

import math
from typing import Any

from .lineage import title

__all__ = (
    "COST",
    "STEP",
    "contract",
    "definition",
    "plot",
    "price",
    "steps",
    "validate",
)

STEP = {"field": "step", "title": "Step"}
COST = {
    "field": "cumulative_cost_usd_micros",
    "title": "Cumulative cost",
    "scale": 0.000001,
    "format": "currency_usd",
    "missing": "omit_and_report",
}
Document = dict[str, Any]


def contract() -> Document:
    return {
        "input": "metric_point.v1[]",
        "output": "point_selection",
        "fields": {
            "run_id": "text",
            "attempt_id": "text",
            "revision": "integer",
            "step": "integer",
            "cumulative_cost_usd_micros": "optional_integer",
            "reward": "optional_number",
        },
    }


def definition(*, updated: bool = False) -> Document:
    return {
        "kind": "reward",
        "title": "Reward by checkpoint" if updated else "Reward over time",
        "x": dict(STEP),
        "y": {"field": "reward", "title": "Reward"},
        "series": ["run_id", "attempt_id", "revision"],
        "marker": "square" if updated else "circle",
    }


def validate(source: Document) -> None:
    expected = definition()
    if (
        source.keys() != expected.keys()
        or source["kind"] != "reward"
        or source["series"] != expected["series"]
        or source["y"] != expected["y"]
        or source["x"] not in (COST, STEP)
        or source["marker"] not in ("circle", "square")
    ):
        raise ValueError("Unsupported encoding")
    title(source["title"])


def _count(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError("Expected an exact nonnegative integer")
    return value


def _text(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or not 1 <= len(value) <= 128
    ):
        raise ValueError("Invalid run or attempt")
    return value


def price(micros: int) -> str:
    if type(micros) is not int or not 0 <= micros < 1 << 53:
        raise ValueError("Expected nonnegative integer microdollars")
    dollars, fraction = divmod(micros, 1_000_000)
    decimals = f"{fraction:06d}".rstrip("0").ljust(2, "0")
    return f"${dollars}.{decimals}"


def steps(pair: list[Document]) -> list[Document]:
    return [
        {
            "run_id": r["id"],
            "attempt_id": r["attempt"],
            "revision": r["revision"],
            "step": idx,
            "reward": score,
            "cumulative_cost_usd_micros": None,
        }
        for r in pair
        for idx, score in enumerate(r["series"], start=1)
    ]


def plot(source: Document, records: list[Document]) -> Document:
    validate(source)
    if not isinstance(records, list) or len(records) > 512:
        raise ValueError("Expected a bounded chart")
    fields = contract()["fields"]
    cost_axis = source["x"] == COST
    series: dict[tuple[str, str, int], list[Document]] = {}
    for row in records:
        if not isinstance(row, dict) or row.keys() != fields.keys():
            raise ValueError("Unknown metric fields")
        revision = _count(row["revision"])
        if not revision:
            raise ValueError("Expected a record revision")
        _count(row["step"])
        amount = row["cumulative_cost_usd_micros"]
        if amount is not None:
            _count(amount)
        score = row["reward"]
        if score is not None and (
            type(score) not in (float, int) or not math.isfinite(score)
        ):
            raise ValueError("Invalid score")
        ref = (_text(row["run_id"]), _text(row["attempt_id"]), revision)
        series.setdefault(ref, []).append(row)
    points = []
    excluded = []
    for (run, attempt, version), group in series.items():
        previous = spent = -1
        section = 0
        for row in sorted(group, key=lambda item: item["step"]):
            amount = row["cumulative_cost_usd_micros"]
            step = row["step"]
            if step <= previous or (amount is not None and amount < spent):
                raise ValueError("Duplicate checkpoint or decreasing cumulative cost")
            previous = step
            if amount is not None:
                spent = amount
            item = {"run": run, "attempt": attempt, "revision": version, "step": step}
            if row["reward"] is None or (cost_axis and amount is None):
                reason = "missing reward" if row["reward"] is None else "missing cost"
                excluded.append({**item, "reason": reason})
                section += 1
                continue
            points.append(
                {
                    **item,
                    "part": section,
                    "x": amount if cost_axis else step,
                    "label": price(amount) if cost_axis else str(step),
                    "reward": row["reward"],
                }
            )
    return {
        "title": source["title"],
        "axis": source["x"]["title"],
        "marker": source["marker"],
        "points": points,
        "unavailable": excluded,
    }
