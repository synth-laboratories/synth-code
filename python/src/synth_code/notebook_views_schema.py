"""The ``synth.notebook-view.v1`` document: typed values and one strict decoder.

A view stores references, controls and layout. It holds no rows and no code, so reading
one can never run anything.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeAlias

__all__ = (
    "COLUMNS",
    "VIEW_SCHEMA",
    "ActionKind",
    "AskAction",
    "CheckLeanAction",
    "Column",
    "ColumnType",
    "ComparisonBlock",
    "Control",
    "ControlRef",
    "Filter",
    "FilterOp",
    "LeanBlock",
    "Limit",
    "Mark",
    "Measure",
    "MetricBlock",
    "PlotBlock",
    "RangeControl",
    "RunCellAction",
    "Scalar",
    "SelectControl",
    "Sort",
    "SortDirection",
    "Source",
    "SourceKind",
    "TableBlock",
    "TextBlock",
    "ToggleControl",
    "View",
    "ViewAction",
    "ViewBlock",
    "ViewError",
    "ViewErrorCode",
    "ViewStage",
    "bare_digest",
    "finite",
)

VIEW_SCHEMA = "synth.notebook-view.v1"

Scalar: TypeAlias = bool | int | float | str


class ViewErrorCode(StrEnum):
    INVALID = "view_invalid"
    TOO_LARGE = "view_too_large"
    MISSING = "view_missing"
    CHANGED = "view_project_changed"
    REFUSED = "view_source_refused"
    AGENT_REFUSED = "view_agent_refused"
    SOURCE_INVALID = "view_source_invalid"
    SOURCE_CHANGED = "view_source_changed"
    SOURCE_MISSING = "view_source_missing"
    STATE_INVALID = "view_state_invalid"
    STATE_CHANGED = "view_state_changed"
    SELECTION_EMPTY = "view_selection_empty"
    SELECTION_STALE = "view_selection_stale"
    SELECTION_TOO_LARGE = "view_selection_too_large"
    ROW_MISSING = "view_row_missing"
    APPROVAL_CHANGED = "view_approval_changed"
    ACTION_MISSING = "view_action_missing"
    ACTION_REFUSED = "view_action_refused"
    ACTION_NOT_STARTED = "view_action_not_started"
    REQUEST_MISSING = "view_request_missing"
    REQUEST_CLOSED = "view_request_closed"
    HAS_CHILDREN = "view_has_children"
    STORAGE = "view_storage_unavailable"
    STORAGE_FULL = "view_storage_full"
    UNKNOWN_ACTION = "view_operation_unknown"


class ViewStage(StrEnum):
    DECODE = "decode"
    RESOLVE = "resolve"
    EVALUATE = "evaluate"
    AUTHORIZE = "authorize"
    REVIEW = "review"
    STATE = "state"
    STORE = "store"
    SEND = "send"
    ACTION = "action"


class ViewError(ValueError):
    """A refusal that names its service, stage and cause."""

    service = "notebook_views"

    def __init__(
        self, code: ViewErrorCode, stage: ViewStage, detail: str, *, cause: str | None = None
    ) -> None:
        self.code = code
        self.stage = stage
        self.detail = detail
        self.cause = cause
        suffix = f" (cause: {cause})" if cause is not None else ""
        super().__init__(f"{code}: {self.service}/{stage}: {detail}{suffix}")


class SourceKind(StrEnum):
    COMPARISON = "comparison"
    CELL_OUTPUT = "cell_output"
    PARAMETERS = "parameters"
    LEAN = "lean"
    LEAN_OBLIGATIONS = "lean_obligations"


class ColumnType(StrEnum):
    NUMBER = "number"
    TEXT = "text"
    # A parameter value keeps the type it has on disk.
    ANY = "any"


class Column(StrEnum):
    TRIAL = "trial"
    WORLD = "world"
    SEED = "seed"
    BASELINE = "baseline"
    CANDIDATE = "candidate"
    DELTA = "delta"
    OUTCOME = "outcome"
    ROW = "row"
    X = "x"
    Y = "y"
    PARAMETER = "parameter"
    TYPE = "type"
    VALUE = "value"
    DECLARATION = "declaration"
    KIND = "kind"
    LINE = "line"
    STATEMENT = "statement"
    CHECK = "check"
    REVIEW = "review"
    OBLIGATION = "obligation"
    STATUS = "status"


COLUMNS: Mapping[SourceKind, Mapping[Column, ColumnType]] = {
    SourceKind.COMPARISON: {
        Column.TRIAL: ColumnType.TEXT,
        Column.WORLD: ColumnType.TEXT,
        Column.SEED: ColumnType.TEXT,
        Column.BASELINE: ColumnType.NUMBER,
        Column.CANDIDATE: ColumnType.NUMBER,
        Column.DELTA: ColumnType.NUMBER,
        Column.OUTCOME: ColumnType.TEXT,
    },
    SourceKind.CELL_OUTPUT: {
        Column.ROW: ColumnType.TEXT,
        Column.X: ColumnType.NUMBER,
        Column.Y: ColumnType.NUMBER,
    },
    SourceKind.PARAMETERS: {
        Column.PARAMETER: ColumnType.TEXT,
        Column.TYPE: ColumnType.TEXT,
        Column.VALUE: ColumnType.ANY,
    },
    SourceKind.LEAN: {
        # Display order: a long statement must not push the check state out of sight.
        Column.DECLARATION: ColumnType.TEXT,
        Column.CHECK: ColumnType.TEXT,
        Column.REVIEW: ColumnType.TEXT,
        Column.LINE: ColumnType.NUMBER,
        Column.KIND: ColumnType.TEXT,
        Column.STATEMENT: ColumnType.TEXT,
    },
    SourceKind.LEAN_OBLIGATIONS: {
        Column.OBLIGATION: ColumnType.TEXT,
        Column.STATUS: ColumnType.TEXT,
        Column.KIND: ColumnType.TEXT,
        Column.DECLARATION: ColumnType.TEXT,
        Column.LINE: ColumnType.NUMBER,
    },
}


@dataclass(frozen=True, slots=True)
class Source:
    """``locator`` is a project path, or a cell action ID for a cell output."""

    id: str
    kind: SourceKind
    locator: str
    digest: str


@dataclass(frozen=True, slots=True)
class SelectControl:
    """``default`` of ``None`` means All: a filter bound to this control is off."""

    id: str
    label: str
    options: tuple[Scalar, ...]
    default: Scalar | None


@dataclass(frozen=True, slots=True)
class RangeControl:
    id: str
    label: str
    minimum: int | float
    maximum: int | float
    step: int | float
    default: int | float


@dataclass(frozen=True, slots=True)
class ToggleControl:
    id: str
    label: str
    default: bool


Control: TypeAlias = SelectControl | RangeControl | ToggleControl


class FilterOp(StrEnum):
    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LE = "le"
    GT = "gt"
    GE = "ge"
    IN = "in"




@dataclass(frozen=True, slots=True)
class ControlRef:
    control: str


@dataclass(frozen=True, slots=True)
class Filter:
    column: Column
    op: FilterOp
    operand: Scalar | tuple[Scalar, ...] | ControlRef
    when: str | None


class SortDirection(StrEnum):
    ASC = "asc"
    DESC = "desc"


@dataclass(frozen=True, slots=True)
class Sort:
    column: Column
    direction: SortDirection


@dataclass(frozen=True, slots=True)
class Limit:
    rows: int | ControlRef


class Measure(StrEnum):
    COUNT = "count"
    MEAN = "mean"
    MEDIAN = "median"
    MIN = "min"
    MAX = "max"


class Mark(StrEnum):
    BAR = "bar"
    POINT = "point"


@dataclass(frozen=True, slots=True)
class TextBlock:
    text: str


@dataclass(frozen=True, slots=True)
class MetricBlock:
    source: str
    label: str
    measure: Measure
    column: Column | None
    where: tuple[Filter, ...]


@dataclass(frozen=True, slots=True)
class TableBlock:
    source: str
    columns: tuple[Column, ...]
    where: tuple[Filter, ...]
    sort: Sort | None
    limit: Limit | None


@dataclass(frozen=True, slots=True)
class PlotBlock:
    source: str
    mark: Mark
    x: Column
    y: Column
    where: tuple[Filter, ...]
    sort: Sort | None
    limit: Limit | None


@dataclass(frozen=True, slots=True)
class ComparisonBlock:
    source: str


@dataclass(frozen=True, slots=True)
class LeanBlock:
    source: str
    where: tuple[Filter, ...]


ViewBlock: TypeAlias = TextBlock | MetricBlock | TableBlock | PlotBlock | ComparisonBlock | LeanBlock


class ActionKind(StrEnum):
    RUN_CELL = "run_cell"
    CHECK_LEAN = "check_lean"
    ASK = "ask"


@dataclass(frozen=True, slots=True)
class RunCellAction:
    id: str
    label: str
    source: str
    inputs: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class CheckLeanAction:
    id: str
    label: str
    source: str
    declaration: str
    claim: str


@dataclass(frozen=True, slots=True)
class AskAction:
    id: str
    label: str
    source: str


ViewAction: TypeAlias = RunCellAction | CheckLeanAction | AskAction


@dataclass(frozen=True, slots=True)
class View:
    title: str
    sources: tuple[Source, ...]
    controls: tuple[Control, ...]
    blocks: tuple[ViewBlock, ...]
    actions: tuple[ViewAction, ...]

    def source(self, source_id: str) -> Source:
        for item in self.sources:
            if item.id == source_id:
                return item
        raise ViewError(ViewErrorCode.INVALID, ViewStage.DECODE, f"unknown source {source_id}")


def finite(value: object) -> bool:
    return type(value) in {int, float} and math.isfinite(value) and -1e12 <= value <= 1e12  # type: ignore[operator]


def bare_digest(digest: str) -> str:
    return digest.removeprefix("sha256:")
