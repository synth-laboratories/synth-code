"""One strict decoder and one encoder for ``synth.notebook-view.v1``."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar

from .limits import LIMITS
from .notebook_views_schema import (
    COLUMNS,
    VIEW_SCHEMA,
    ActionKind,
    AskAction,
    CheckLeanAction,
    Column,
    ColumnType,
    ComparisonBlock,
    Control,
    ControlRef,
    Filter,
    FilterOp,
    LeanBlock,
    Limit,
    Mark,
    Measure,
    MetricBlock,
    PlotBlock,
    RangeControl,
    RunCellAction,
    Scalar,
    SelectControl,
    Sort,
    SortDirection,
    Source,
    SourceKind,
    TableBlock,
    TextBlock,
    ToggleControl,
    View,
    ViewAction,
    ViewBlock,
    ViewError,
    ViewErrorCode,
    ViewStage,
    finite,
)

__all__ = ("decode_view", "encode_view", "view_revision")

_SOURCES_MAX = LIMITS.notebook_views_codec_sources_max
_CONTROLS_MAX = LIMITS.notebook_views_codec_controls_max
_BLOCKS_MAX = LIMITS.notebook_views_codec_blocks_max
_ACTIONS_MAX = LIMITS.notebook_views_codec_actions_max
_FILTERS_MAX = LIMITS.notebook_views_codec_filters_max
_OPTIONS_MAX = LIMITS.notebook_views_codec_options_max
_LIMIT_MAX = LIMITS.notebook_views_codec_limit_max
_TEXT_MAX = LIMITS.notebook_views_codec_text_max
_TITLE_MAX = LIMITS.notebook_views_codec_title_max
_LABEL_MAX = LIMITS.notebook_views_codec_label_max
_VIEW_BYTES_MAX = LIMITS.notebook_views_codec_view_bytes_max
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_LOCATOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_ORDERED = frozenset({FilterOp.LT, FilterOp.LE, FilterOp.GT, FilterOp.GE})


_PATH_SUFFIX = {
    SourceKind.COMPARISON: ".json",
    SourceKind.PARAMETERS: ".json",
    SourceKind.LEAN: ".lean",
    SourceKind.LEAN_OBLIGATIONS: ".lean",
}


def _invalid(detail: str) -> ViewError:
    return ViewError(ViewErrorCode.INVALID, ViewStage.DECODE, detail)


def _object(value: object, label: str, required: set[str], optional: frozenset[str] = frozenset()) -> Mapping[str, object]:
    if not isinstance(value, dict) or not required <= set(value) <= required | optional:
        expected = ", ".join(sorted(required | optional))
        raise _invalid(f"{label} fields must be {expected}")
    return value


def _array(value: object, label: str, maximum: int, minimum: int = 0) -> list[object]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise _invalid(f"{label} must hold {minimum} to {maximum} entries")
    return value


def _text(value: object, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\0" in value:
        raise _invalid(f"{label} must be text of 1 to {maximum} characters")
    return value


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise _invalid(f"{label} must be an identifier")
    return value


_E = TypeVar("_E", bound=StrEnum)


def _choice(kind: type[_E], value: object, label: str) -> _E:
    if not isinstance(value, str) or value not in {str(item) for item in kind}:
        raise _invalid(f"unknown {label}; it is one of {', '.join(kind)}")
    return kind(value)


def _scalar(value: object, label: str) -> Scalar:
    if type(value) is bool or finite(value):
        return value  # type: ignore[return-value]
    if isinstance(value, str) and len(value) <= 512 and "\0" not in value:
        return value
    raise _invalid(f"{label} must be text, a finite number or a boolean")


def _number(value: object, label: str) -> int | float:
    if not finite(value):
        raise _invalid(f"{label} must be a finite number")
    return value  # type: ignore[return-value]


def _path(value: object, suffix: str) -> str:
    path = _text(value, "source path", 1024)
    parts = path.split("/")
    if (
        any(not part or part.startswith(".") for part in parts)
        or any(mark in path for mark in "\\:")
        or not path.endswith(suffix)
    ):
        raise _invalid(f"source path must be a project-relative {suffix} file")
    return path


def _source(raw: object) -> Source:
    if not isinstance(raw, dict):
        raise _invalid("source must be an object")
    kind = _choice(SourceKind, raw.get("kind"), "source kind")
    locator_field = "action_id" if kind is SourceKind.CELL_OUTPUT else "path"
    item = _object(raw, "source", {"id", "kind", locator_field, "digest"})
    digest = item["digest"]
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise _invalid("source digest must be sha256:<64 hex>")
    if kind is SourceKind.CELL_OUTPUT:
        locator = item["action_id"]
        if not isinstance(locator, str) or _LOCATOR.fullmatch(locator) is None:
            raise _invalid("source action_id must be an identifier")
    else:
        locator = _path(item["path"], _PATH_SUFFIX[kind])
    return Source(_identifier(item["id"], "source id"), kind, locator, digest)


def _control(raw: object) -> Control:
    if not isinstance(raw, dict):
        raise _invalid("control must be an object")
    fields = {
        "select": {"id", "kind", "label", "options", "default"},
        "range": {"id", "kind", "label", "min", "max", "step", "default"},
        "toggle": {"id", "kind", "label", "default"},
    }
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in fields:
        raise _invalid("unknown control kind")
    item = _object(raw, "control", fields[kind])
    identifier = _identifier(item["id"], "control id")
    label = _text(item["label"], "control label", _LABEL_MAX)
    if kind == "select":
        options = tuple(_scalar(o, "option") for o in _array(item["options"], "options", _OPTIONS_MAX, 1))
        if len({(type(o), o) for o in options}) != len(options):
            raise _invalid("select options must be distinct")
        default = None if item["default"] is None else _scalar(item["default"], "select default")
        if default is not None and not _among(default, options):
            raise _invalid("select default must be an option or null")
        return SelectControl(identifier, label, options, default)
    if kind == "range":
        low, high = _number(item["min"], "range min"), _number(item["max"], "range max")
        step, start = _number(item["step"], "range step"), _number(item["default"], "range default")
        if low >= high or step <= 0 or not low <= start <= high:
            raise _invalid("range needs min < max, a positive step and a default inside it")
        return RangeControl(identifier, label, low, high, step, start)
    if type(item["default"]) is not bool:
        raise _invalid("toggle default must be a boolean")
    return ToggleControl(identifier, label, item["default"])


def _among(value: Scalar, options: tuple[Scalar, ...]) -> bool:
    """``1``, ``1.0`` and ``True`` are different options."""
    return any(type(value) is type(option) and value == option for option in options)


@dataclass(frozen=True, slots=True)
class _Scope:
    """What a block may refer to."""

    sources: Mapping[str, Source]
    controls: Mapping[str, Control]

    def source(self, value: object, *kinds: SourceKind) -> Source:
        source = self.sources.get(value) if isinstance(value, str) else None
        if source is None:
            raise _invalid("block refers to an unknown source")
        if kinds and source.kind not in kinds:
            raise _invalid(f"block needs a {' or '.join(kinds)} source")
        return source

    def control(self, value: object, *kinds: type[Control]) -> str:
        control = self.controls.get(value) if isinstance(value, str) else None
        if control is None or not isinstance(control, kinds):
            raise _invalid("unknown control or wrong control kind")
        return control.id


def _column(value: object, source: Source) -> Column:
    column = _choice(Column, value, "column")
    if column not in COLUMNS[source.kind]:
        raise _invalid(f"a {source.kind} source has no {column} column")
    return column


def _filter(raw: object, source: Source, scope: _Scope) -> Filter:
    if not isinstance(raw, dict):
        raise _invalid("filter must be an object")
    operand_field = "control" if "control" in raw else "value"
    item = _object(raw, "filter", {"column", "op", operand_field}, frozenset({"when"}))
    column = _column(item["column"], source)
    op = _choice(FilterOp, item["op"], "filter op")
    kind = COLUMNS[source.kind][column]
    if op in _ORDERED and kind is not ColumnType.NUMBER:
        raise _invalid(f"{op} needs a number column")
    when = scope.control(item["when"], ToggleControl) if "when" in item else None
    if operand_field == "control":
        if op is FilterOp.IN:
            raise _invalid("in needs a list of values")
        bound = scope.control(item["control"], SelectControl, RangeControl)
        control = scope.controls[bound]
        for candidate in control.options if isinstance(control, SelectControl) else (control.default,):
            _typed_operand(candidate, kind)
        return Filter(column, op, ControlRef(bound), when)
    if op is FilterOp.IN:
        values = tuple(_scalar(v, "filter value") for v in _array(item["value"], "filter values", _OPTIONS_MAX, 1))
        for value in values:
            _typed_operand(value, kind)
        return Filter(column, op, values, when)
    value = _scalar(item["value"], "filter value")
    _typed_operand(value, kind)
    return Filter(column, op, value, when)


def _typed_operand(value: Scalar, kind: ColumnType) -> None:
    """A filter that could never match is a mistake in the view, not an empty result."""
    if kind is ColumnType.NUMBER and not finite(value):
        raise _invalid("filter value must be a number for a number column")
    if kind is ColumnType.TEXT and not isinstance(value, str):
        raise _invalid("filter value must be text for a text column")


def _where(raw: Mapping[str, object], source: Source, scope: _Scope) -> tuple[Filter, ...]:
    if "where" not in raw:
        return ()
    return tuple(_filter(item, source, scope) for item in _array(raw["where"], "where", _FILTERS_MAX))


def _sort(raw: Mapping[str, object], source: Source) -> Sort | None:
    if "sort" not in raw:
        return None
    item = _object(raw["sort"], "sort", {"column", "direction"})
    return Sort(_column(item["column"], source), _choice(SortDirection, item["direction"], "sort direction"))


def _limit(raw: Mapping[str, object], scope: _Scope) -> Limit | None:
    if "limit" not in raw:
        return None
    value = raw["limit"]
    if isinstance(value, dict):
        item = _object(value, "limit", {"control"})
        bound = scope.control(item["control"], RangeControl)
        control = scope.controls[bound]
        assert isinstance(control, RangeControl)
        whole = (control.minimum, control.maximum, control.step, control.default)
        if any(type(part) is not int for part in whole) or not 1 <= control.minimum <= control.maximum <= _LIMIT_MAX:
            raise _invalid("a limit control must be a whole-number range from 1")
        return Limit(ControlRef(bound))
    if type(value) is not int or not 1 <= value <= _LIMIT_MAX:
        raise _invalid(f"limit must be a whole number from 1 to {_LIMIT_MAX}")
    return Limit(value)


_ROWS = frozenset({"where", "sort", "limit"})


def _text_block(raw: object, _scope: _Scope) -> TextBlock:
    return TextBlock(_text(_object(raw, "text block", {"kind", "text"})["text"], "text", _TEXT_MAX))


def _metric_block(raw: object, scope: _Scope) -> MetricBlock:
    item = _object(raw, "metric block", {"kind", "source", "label", "measure"}, frozenset({"column", "where"}))
    source = scope.source(item["source"])
    measure = _choice(Measure, item["measure"], "measure")
    if (measure is Measure.COUNT) == ("column" in item):
        raise _invalid("count takes no column; every other measure needs one")
    column = None if measure is Measure.COUNT else _column(item["column"], source)
    if column is not None and COLUMNS[source.kind][column] is not ColumnType.NUMBER:
        raise _invalid(f"{measure} needs a number column")
    return MetricBlock(
        source.id, _text(item["label"], "metric label", _LABEL_MAX), measure, column, _where(item, source, scope)
    )


def _table_block(raw: object, scope: _Scope) -> TableBlock:
    item = _object(raw, "table block", {"kind", "source", "columns"}, _ROWS)
    source = scope.source(item["source"])
    columns = tuple(_column(c, source) for c in _array(item["columns"], "columns", len(Column), 1))
    if len(set(columns)) != len(columns):
        raise _invalid("table columns must be distinct")
    return TableBlock(source.id, columns, _where(item, source, scope), _sort(item, source), _limit(item, scope))


def _plot_block(raw: object, scope: _Scope) -> PlotBlock:
    item = _object(raw, "plot block", {"kind", "source", "mark", "x", "y"}, _ROWS)
    source = scope.source(item["source"])
    y = _column(item["y"], source)
    if COLUMNS[source.kind][y] is not ColumnType.NUMBER:
        raise _invalid("plot y must be a number column")
    return PlotBlock(
        source.id, _choice(Mark, item["mark"], "plot mark"), _column(item["x"], source), y,
        _where(item, source, scope), _sort(item, source), _limit(item, scope),
    )


def _comparison_block(raw: object, scope: _Scope) -> ComparisonBlock:
    item = _object(raw, "comparison block", {"kind", "source"})
    return ComparisonBlock(scope.source(item["source"], SourceKind.COMPARISON).id)


def _lean_block(raw: object, scope: _Scope) -> LeanBlock:
    item = _object(raw, "lean block", {"kind", "source"}, frozenset({"where"}))
    source = scope.source(item["source"], SourceKind.LEAN, SourceKind.LEAN_OBLIGATIONS)
    return LeanBlock(source.id, _where(item, source, scope))


_BLOCKS: Mapping[str, Callable[[object, _Scope], ViewBlock]] = {
    "text": _text_block,
    "metric": _metric_block,
    "table": _table_block,
    "plot": _plot_block,
    "comparison": _comparison_block,
    "lean": _lean_block,
}


def _block(raw: object, scope: _Scope) -> ViewBlock:
    kind = raw.get("kind") if isinstance(raw, dict) else None
    if not isinstance(kind, str) or kind not in _BLOCKS:
        raise _invalid("unknown block kind")
    return _BLOCKS[kind](raw, scope)


def _action(raw: object, scope: _Scope) -> ViewAction:
    kind = _choice(ActionKind, raw.get("kind") if isinstance(raw, dict) else None, "action kind")
    extra = {
        ActionKind.RUN_CELL: {"inputs"},
        ActionKind.CHECK_LEAN: {"declaration", "claim"},
        ActionKind.ASK: set(),
    }[kind]
    item = _object(raw, "action", {"id", "label", "kind", "source"} | extra)
    identifier = _identifier(item["id"], "action id")
    label = _text(item["label"], "action label", _LABEL_MAX)
    if kind is ActionKind.CHECK_LEAN:
        claim = item["claim"]
        if not isinstance(claim, str) or _LOCATOR.fullmatch(claim) is None:
            raise _invalid("action claim must be a block ID")
        return CheckLeanAction(
            identifier, label, scope.source(item["source"], SourceKind.LEAN).id,
            _text(item["declaration"], "action declaration", 512), claim,
        )
    if kind is ActionKind.ASK:
        return AskAction(identifier, label, scope.source(item["source"]).id)
    inputs = item["inputs"]
    if not isinstance(inputs, dict) or len(inputs) > _CONTROLS_MAX:
        raise _invalid("action inputs must map parameters to controls")
    bound = tuple(
        (_text(name, "parameter name", 128), scope.control(ref, SelectControl, RangeControl, ToggleControl))
        for name, ref in sorted(inputs.items())
    )
    for _, control_id in bound:
        control = scope.controls[control_id]
        if isinstance(control, SelectControl) and control.default is None:
            raise _invalid("a parameter control needs a default value")
    return RunCellAction(identifier, label, scope.source(item["source"], SourceKind.CELL_OUTPUT).id, bound)


def _distinct(identifiers: list[str], label: str) -> None:
    if len(set(identifiers)) != len(identifiers):
        raise _invalid(f"duplicate {label} id")


def decode_view(raw: object) -> View:
    """The only way a wire object becomes a view. Unknown fields and values refuse."""
    item = _object(raw, "view", {"schema", "title", "sources", "controls", "blocks"}, frozenset({"actions"}))
    if item["schema"] != VIEW_SCHEMA:
        raise _invalid("unsupported view schema")
    title = _text(item["title"], "title", _TITLE_MAX)
    sources = tuple(_source(s) for s in _array(item["sources"], "sources", _SOURCES_MAX))
    controls = tuple(_control(c) for c in _array(item["controls"], "controls", _CONTROLS_MAX))
    _distinct([s.id for s in sources], "source")
    _distinct([c.id for c in controls], "control")
    scope = _Scope({s.id: s for s in sources}, {c.id: c for c in controls})
    blocks = tuple(_block(b, scope) for b in _array(item["blocks"], "blocks", _BLOCKS_MAX, 1))
    actions = tuple(_action(a, scope) for a in _array(item.get("actions", []), "actions", _ACTIONS_MAX))
    _distinct([a.id for a in actions], "action")
    view = View(title, sources, controls, blocks, actions)
    if len(_canonical(encode_view(view))) > _VIEW_BYTES_MAX:
        raise ViewError(ViewErrorCode.TOO_LARGE, ViewStage.DECODE, f"a view may hold {_VIEW_BYTES_MAX} bytes")
    return view


def _encode_source(source: Source) -> dict[str, object]:
    field = "action_id" if source.kind is SourceKind.CELL_OUTPUT else "path"
    return {"id": source.id, "kind": str(source.kind), field: source.locator, "digest": source.digest}


def _encode_control(control: Control) -> dict[str, object]:
    base: dict[str, object] = {"id": control.id, "label": control.label, "default": control.default}
    match control:
        case SelectControl():
            return {**base, "kind": "select", "options": list(control.options)}
        case RangeControl():
            return {**base, "kind": "range", "min": control.minimum, "max": control.maximum, "step": control.step}
        case ToggleControl():
            return {**base, "kind": "toggle"}


def _encode_filter(item: Filter) -> dict[str, object]:
    raw: dict[str, object] = {"column": str(item.column), "op": str(item.op)}
    match item.operand:
        case ControlRef(control=control):
            raw["control"] = control
        case tuple():
            raw["value"] = list(item.operand)
        case _:
            raw["value"] = item.operand
    if item.when is not None:
        raw["when"] = item.when
    return raw


def _encode_rows(where: tuple[Filter, ...], sort: Sort | None, limit: Limit | None) -> dict[str, object]:
    raw: dict[str, object] = {}
    if where:
        raw["where"] = [_encode_filter(f) for f in where]
    if sort is not None:
        raw["sort"] = {"column": str(sort.column), "direction": str(sort.direction)}
    if limit is not None:
        raw["limit"] = {"control": limit.rows.control} if isinstance(limit.rows, ControlRef) else limit.rows
    return raw


def _encode_block(block: ViewBlock) -> dict[str, object]:
    match block:
        case TextBlock():
            return {"kind": "text", "text": block.text}
        case MetricBlock():
            column = {} if block.column is None else {"column": str(block.column)}
            return {
                "kind": "metric", "source": block.source, "label": block.label,
                "measure": str(block.measure), **column, **_encode_rows(block.where, None, None),
            }
        case TableBlock():
            return {
                "kind": "table", "source": block.source, "columns": [str(c) for c in block.columns],
                **_encode_rows(block.where, block.sort, block.limit),
            }
        case PlotBlock():
            return {
                "kind": "plot", "source": block.source, "mark": str(block.mark), "x": str(block.x),
                "y": str(block.y), **_encode_rows(block.where, block.sort, block.limit),
            }
        case ComparisonBlock():
            return {"kind": "comparison", "source": block.source}
        case LeanBlock():
            return {"kind": "lean", "source": block.source, **_encode_rows(block.where, None, None)}


def _encode_action(action: ViewAction) -> dict[str, object]:
    base: dict[str, object] = {"id": action.id, "label": action.label, "source": action.source}
    match action:
        case RunCellAction():
            return {**base, "kind": "run_cell", "inputs": dict(action.inputs)}
        case CheckLeanAction():
            return {**base, "kind": "check_lean", "declaration": action.declaration, "claim": action.claim}
        case AskAction():
            return {**base, "kind": "ask"}


def encode_view(view: View) -> dict[str, object]:
    raw: dict[str, object] = {
        "schema": VIEW_SCHEMA,
        "title": view.title,
        "sources": [_encode_source(s) for s in view.sources],
        "controls": [_encode_control(c) for c in view.controls],
        "blocks": [_encode_block(b) for b in view.blocks],
    }
    if view.actions:
        raw["actions"] = [_encode_action(a) for a in view.actions]
    return raw


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def view_revision(view: View) -> str:
    return hashlib.sha256(_canonical(encode_view(view))).hexdigest()
