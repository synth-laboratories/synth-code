"""Evaluate a view's blocks over resolved rows. Pure: no files, no clock, no execution."""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .notebook_views_schema import (
    COLUMNS,
    Column,
    ComparisonBlock,
    Control,
    ControlRef,
    Filter,
    FilterOp,
    LeanBlock,
    Limit,
    Measure,
    MetricBlock,
    PlotBlock,
    RangeControl,
    Scalar,
    SelectControl,
    Sort,
    SortDirection,
    TableBlock,
    TextBlock,
    ToggleControl,
    View,
    ViewBlock,
    ViewError,
    ViewErrorCode,
    ViewStage,
    finite,
)
from .notebook_views_sources import Absence, Claim, ClaimState, Resolved, Row

__all__ = ("Values", "decode_values", "encode_claim", "encode_row", "evaluate", "same")

Values = Mapping[str, "Scalar | None"]

_UNAVAILABLE = "source_unavailable"
_NO_VALUES = "no_values"
_UNPAIRED = "inconclusive"


def _state_invalid(detail: str) -> ViewError:
    return ViewError(ViewErrorCode.STATE_INVALID, ViewStage.STATE, detail)


def same(left: Scalar, right: Scalar) -> bool:
    """``True`` is not ``1`` and ``"1"`` is not ``1``."""
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if isinstance(left, str) or isinstance(right, str):
        return isinstance(left, str) and isinstance(right, str) and left == right
    return left == right


def decode_values(view: View, raw: object) -> dict[str, Scalar | None]:
    """Every control gets a value it allows. A missing entry takes the control's default."""
    if not isinstance(raw, dict):
        raise _state_invalid("control values must be an object")
    known = {control.id: control for control in view.controls}
    if not set(raw) <= set(known):
        raise _state_invalid("unknown control")
    return {name: _value(control, raw[name]) if name in raw else control.default for name, control in known.items()}


def _value(control: Control, value: object) -> Scalar | None:
    match control:
        case SelectControl():
            if value is None:
                if control.default is None:
                    return None
            else:
                for option in control.options:
                    if isinstance(value, (bool, int, float, str)) and same(value, option):
                        return option
        case RangeControl():
            if finite(value) and control.minimum <= value <= control.maximum:  # type: ignore[operator]
                return value  # type: ignore[return-value]
        case ToggleControl():
            if type(value) is bool:
                return value
    raise _state_invalid(f"value outside control {control.id}")


@dataclass(frozen=True, slots=True)
class _Picked:
    rows: tuple[Row, ...]
    matched: int
    # Left out only because a filtered column had no value to compare.
    undecided: int


def _compare(value: Scalar, op: FilterOp, operand: Scalar | tuple[Scalar, ...]) -> bool:
    if isinstance(operand, tuple):
        return any(same(value, option) for option in operand)
    if op is FilterOp.EQ:
        return same(value, operand)
    if op is FilterOp.NE:
        return not same(value, operand)
    if not finite(value) or not finite(operand):
        raise ViewError(ViewErrorCode.SOURCE_INVALID, ViewStage.EVALUATE, "a number column holds another type")
    return {
        FilterOp.LT: value < operand,  # type: ignore[operator]
        FilterOp.LE: value <= operand,  # type: ignore[operator]
        FilterOp.GT: value > operand,  # type: ignore[operator]
        FilterOp.GE: value >= operand,  # type: ignore[operator]
    }[op]


def _active(where: Sequence[Filter], values: Values) -> list[tuple[Column, FilterOp, Scalar | tuple[Scalar, ...]]]:
    active = []
    for item in where:
        if item.when is not None and values[item.when] is not True:
            continue
        operand = values[item.operand.control] if isinstance(item.operand, ControlRef) else item.operand
        if operand is not None:
            active.append((item.column, item.op, operand))
    return active


def _pick(rows: Sequence[Row], where: Sequence[Filter], sort: Sort | None, limit: Limit | None, values: Values) -> _Picked:
    active = _active(where, values)
    kept: list[Row] = []
    undecided = 0
    for row in rows:
        cells = [(row.cells[column], op, operand) for column, op, operand in active]
        if any(not isinstance(v, Absence) and not _compare(v, op, operand) for v, op, operand in cells):
            continue
        if any(isinstance(v, Absence) for v, _, _ in cells):
            undecided += 1
            continue
        kept.append(row)
    if sort is not None:
        kept = _sorted(kept, sort)
    matched = len(kept)
    if limit is not None:
        bound = values[limit.rows.control] if isinstance(limit.rows, ControlRef) else limit.rows
        assert type(bound) is int
        kept = kept[:bound]
    return _Picked(tuple(kept), matched, undecided)


def _order(value: Scalar) -> tuple[int, float, str]:
    if isinstance(value, str):
        return (2, 0.0, value)
    return (0 if type(value) is bool else 1, float(value), "")


def _sorted(rows: list[Row], sort: Sort) -> list[Row]:
    """Ties keep key order in both directions. A row with no value goes last in both."""
    present = [r for r in rows if not isinstance(r.cells[sort.column], Absence)]
    absent = [r for r in rows if isinstance(r.cells[sort.column], Absence)]
    present.sort(key=lambda r: r.key)
    present.sort(key=lambda r: _order(r.cells[sort.column]), reverse=sort.direction is SortDirection.DESC)  # type: ignore[arg-type]
    return [*present, *sorted(absent, key=lambda r: r.key)]


def encode_row(row: Row, columns: Sequence[Column]) -> dict[str, object]:
    return {
        "key": row.key,
        "cells": {
            str(column): {"absent": str(value)}
            if isinstance(value := row.cells[column], Absence)
            else {"value": value}
            for column in columns
        },
        "opens": None if row.opens is None else {"file": row.opens.file, "line": row.opens.line},
    }


def encode_claim(claim: Claim) -> dict[str, object]:
    return {
        "state": str(claim.state), "pairs": claim.pairs, "complete": claim.complete, "mean_delta": claim.mean_delta,
        "standard_error": claim.standard_error,
        **({"paired_interval": claim.paired_interval} if claim.paired_interval is not None else {}),
        **({"reported_ci": claim.reported_ci} if claim.reported_ci is not None else {}),
    }


def _counts(picked: _Picked, resolved: Resolved) -> dict[str, object]:
    assert resolved.rows is not None
    return {
        "shown": len(picked.rows), "matched": picked.matched, "total": len(resolved.rows),
        "undecided": picked.undecided, "split": resolved.split,
    }


def _metric(block: MetricBlock, resolved: Resolved, picked: _Picked) -> dict[str, object]:
    base = {"kind": "metric", "source": block.source, "label": block.label, **_counts(picked, resolved)}
    if block.measure is Measure.COUNT:
        return {**base, "value": len(picked.rows), "reason": None, "used": len(picked.rows)}
    assert block.column is not None
    cells = [row.cells[block.column] for row in picked.rows]
    present = [value for value in cells if finite(value)]
    unpaired = resolved.claim is not None and resolved.claim.state is ClaimState.INCONCLUSIVE
    if unpaired and block.column is Column.DELTA:
        # Averaging only the complete pairs would report a gain the comparison does not support.
        return {**base, "value": None, "reason": _UNPAIRED, "used": 0}
    if not present:
        return {**base, "value": None, "reason": _NO_VALUES, "used": 0}
    measure = {
        Measure.MEAN: statistics.fmean, Measure.MEDIAN: statistics.median, Measure.MIN: min, Measure.MAX: max,
    }[block.measure]
    return {**base, "value": measure(present), "reason": None, "used": len(present)}  # type: ignore[operator]


def _plot(block: PlotBlock, resolved: Resolved, picked: _Picked) -> dict[str, object]:
    rows = [encode_row(row, (block.x, block.y)) for row in picked.rows]
    absent = sum(any("absent" in cell for cell in row["cells"].values()) for row in rows)  # type: ignore[attr-defined]
    return {
        "kind": "plot", "source": block.source, "mark": str(block.mark), "x": str(block.x), "y": str(block.y),
        "rows": rows, "absent": absent, **_counts(picked, resolved),
    }


def _block(block: ViewBlock, sources: Mapping[str, Resolved], values: Values) -> dict[str, object]:
    if isinstance(block, TextBlock):
        return {"kind": "text", "text": block.text}
    resolved = sources[block.source]
    kind = {
        MetricBlock: "metric", TableBlock: "table", PlotBlock: "plot",
        ComparisonBlock: "comparison", LeanBlock: "lean",
    }[type(block)]
    if resolved.rows is None:
        return {"kind": kind, "source": block.source, "unavailable": _UNAVAILABLE}
    match block:
        case MetricBlock():
            return _metric(block, resolved, _pick(resolved.rows, block.where, None, None, values))
        case TableBlock():
            picked = _pick(resolved.rows, block.where, block.sort, block.limit, values)
            return {
                "kind": kind, "source": block.source, "columns": [str(c) for c in block.columns],
                "rows": [encode_row(row, block.columns) for row in picked.rows], **_counts(picked, resolved),
            }
        case PlotBlock():
            return _plot(block, resolved, _pick(resolved.rows, block.where, block.sort, block.limit, values))
        case LeanBlock():
            picked = _pick(resolved.rows, block.where, None, None, values)
            columns = tuple(COLUMNS[resolved.source.kind])
            return {
                "kind": kind, "source": block.source, "columns": [str(c) for c in columns],
                "rows": [encode_row(row, columns) for row in picked.rows], **_counts(picked, resolved),
            }
        case ComparisonBlock():
            assert resolved.claim is not None
            outcomes = [str(row.cells[Column.OUTCOME]) for row in resolved.rows]
            return {
                "kind": kind, "source": block.source, "split": resolved.split, "total": len(outcomes),
                "claim": encode_claim(resolved.claim),
                "outcomes": {name: outcomes.count(name) for name in ("improvement", "tie", "regression", "incomplete")},
            }


def evaluate(view: View, sources: Mapping[str, Resolved], values: Values) -> list[dict[str, object]]:
    return [_block(block, sources, values) for block in view.blocks]
