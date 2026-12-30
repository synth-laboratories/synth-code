"""One typed list of what a panel block can do, and the only code that changes its saved view.

Lua, the terminal, the command line, MCP and the Mac app all send a `Call` here. The Rust runtime owns
the rows; the surface graph stores the `View`. This module does no I/O. No call here can approve, spend,
send a message or change a trust label, because no such call exists.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final, NewType, TypeAlias, assert_never

from .block_columns import Cell, Column, ColumnMalformed, ColumnName, cell_order, cells, columns
from .block_memory import Memory, memory_text
from .block_methods import LABEL_BYTES, METHODS, Effect, MethodName, SortBy
from .limits import LIMITS
from .panel_pill import PillFace, PillMalformed, PillState, utc_time

__all__ = [
    "BLOCK_SCHEMA", "BLOCK_SURFACE_PREFIX", "BLOCK_WIDE_SCHEMA", "CALL_SCHEMA", "METHODS", "PANEL_WIDE_SCHEMA", "Answer", "AnswerKind", "Applied", "Block", "BlockCode", "BlockEvent",
    "BlockId", "BlockKind", "BlockRefused", "Call", "CallId", "ClearFilter", "ClearReason", "ClearSelection",
    "DataChanged", "DataRevision", "Draft", "DraftProposed", "DropDraft", "Effect", "EventName", "Filter",
    "MethodName", "Outcome", "Panel", "PanelRow", "Pill", "Refused", "Remember", "Request", "Reset", "Row", "RowId", "Select",
    "Selected", "SelectionCleared", "Sort", "SortBy", "Stage", "View", "ViewChanged", "answered", "apply", "changes",
    "decode_answer", "decode_call", "describe", "event_name", "event_payload", "misfit", "new_block", "project", "refresh",
    "topic", "undrafted", "visible",
]

BLOCK_SCHEMA = "synth.block.v1"
# A block with named columns or a script's memory. Every other block is still written as v1, byte for byte.
BLOCK_WIDE_SCHEMA = "synth.block.v2"
# Rows with named columns. The two-field form carries no schema.
PANEL_WIDE_SCHEMA = "synth.panel.v2"
# The panel of block `runs` is the surface `swift-runs`.
BLOCK_SURFACE_PREFIX = "swift-"
CALL_SCHEMA = "synth.block-call.v1"
_CALL_ID = re.compile(r"[0-9a-f]{16}")

BlockId = NewType("BlockId", str)
RowId = NewType("RowId", str)
DataRevision = NewType("DataRevision", str)
CallId = NewType("CallId", str)


class Stage(StrEnum):
    DECODE = "decode"
    RESTORE = "restore"
    FIND = "find"
    APPLY = "apply"
    STORE = "store"


class BlockCode(StrEnum):
    """Every reason a block can refuse. Two causes never share a code."""

    PANEL_MALFORMED = "block_panel_malformed"
    VIEW_CORRUPT = "block_view_corrupt"
    ANSWER_CORRUPT = "block_answer_corrupt"
    BLOCK_MISSING = "block_missing"
    BLOCK_REMOVED = "block_removed"
    CALL_NOT_JSON = "block_call_not_json"
    CALL_MALFORMED = "block_call_malformed"
    CALL_VERSION = "block_call_version"
    STALE = "block_stale"
    METHOD_UNKNOWN = "block_method_unknown"
    ARGS_UNKNOWN = "block_args_unknown"
    ARGS_MISSING = "block_args_missing"
    ARG_INVALID = "block_arg_invalid"
    FILTER_EMPTY = "block_filter_empty"
    FILTER_RANGE = "block_filter_range"
    ROW_MISSING = "block_row_missing"
    ROW_HIDDEN = "block_row_hidden"
    TEXT_SECRET = "block_text_secret"


class BlockRefused(ValueError):
    """One refusal: its code, the stage that refused, and what was wrong."""

    def __init__(self, code: BlockCode, stage: Stage, detail: str):
        super().__init__(detail)
        self.code, self.stage = code, stage

    def payload(self) -> dict[str, str]:
        return {"service": "blocks", "stage": self.stage.value, "code": self.code.value, "detail": str(self)}


class BlockKind(StrEnum):
    BARS = "synth.bars"
    METRICS = "synth.metrics"
    TABLE = "synth.table"


class EventName(StrEnum):
    SELECTED = "selected"
    SELECTION_CLEARED = "selection_cleared"
    VIEW_CHANGED = "view_changed"
    DATA_CHANGED = "data_changed"
    DRAFT_PROPOSED = "draft_proposed"


class ClearReason(StrEnum):
    BY_CALLER = "by_caller"
    HIDDEN_BY_FILTER = "hidden_by_filter"
    ROW_REMOVED = "row_removed"
    ROW_AMBIGUOUS = "row_ambiguous"


# What can take a choice away. The person's own clearing leaves nothing to say.
_LOST: Final = tuple(reason for reason in ClearReason if reason is not ClearReason.BY_CALLER)


@dataclass(frozen=True, slots=True)
class Filter:
    """At least one bound. A view that shows every row has no filter.

    With `column`, min, max and text read that column. Without it, min and max read the value.
    """

    label: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    column: ColumnName | None = None
    text: str | None = None

    def __post_init__(self) -> None:
        if self.text is not None and self.column is None:
            raise BlockRefused(BlockCode.ARGS_MISSING, Stage.DECODE, "filter.text needs column")
        if self.minimum is None and self.maximum is None and self.text is None and (
                self.label is None or self.column is not None):
            raise BlockRefused(BlockCode.FILTER_EMPTY, Stage.DECODE, "filter needs label, min or max, or column with text")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise BlockRefused(BlockCode.FILTER_RANGE, Stage.DECODE, "filter.min is above filter.max")

    def to_json(self) -> dict[str, object]:
        named = {} if self.column is None else {"column": self.column, "text": self.text}
        return {"label": self.label, "min": self.minimum, "max": self.maximum, **named}


@dataclass(frozen=True, slots=True)
class Sort:
    by: SortBy = SortBy.GIVEN
    descending: bool = False
    column: ColumnName | None = None

    def __post_init__(self) -> None:
        if self.by is SortBy.COLUMN and self.column is None:
            raise BlockRefused(BlockCode.ARGS_MISSING, Stage.DECODE, "sort.by column needs column")
        if self.by is not SortBy.COLUMN and self.column is not None:
            raise BlockRefused(BlockCode.ARG_INVALID, Stage.DECODE, "sort.column is for by column")

    def to_json(self) -> dict[str, object]:
        named = {} if self.column is None else {"column": self.column}
        return {"by": self.by.value, "descending": self.descending, **named}


@dataclass(frozen=True, slots=True)
class Select:
    row: RowId


@dataclass(frozen=True, slots=True)
class ClearFilter:
    pass


@dataclass(frozen=True, slots=True)
class ClearSelection:
    pass


@dataclass(frozen=True, slots=True)
class Reset:
    pass


@dataclass(frozen=True, slots=True)
class Draft:
    text: str


@dataclass(frozen=True, slots=True)
class DropDraft:
    pass


@dataclass(frozen=True, slots=True)
class Remember:
    """The whole object to keep, as text. `seen` is the revision the script read, when it cares."""

    text: str
    seen: int | None = None


@dataclass(frozen=True, slots=True)
class Pill:
    """What the panel's pill shows, and the rows it was said about."""

    face: PillFace
    about: DataRevision

    def to_json(self) -> dict[str, object]:
        return {"face": self.face.to_json(), "about": self.about}

    @classmethod
    def decode(cls, raw: object) -> Pill | None:
        """None when no face was saved. An unreadable one is dropped: the default face says enough."""
        try:
            match raw:
                case {"face": face, "about": str(about), **rest} if not rest:
                    return cls(PillFace.decode(face), DataRevision(about))
        except PillMalformed:
            pass
        return None


Call: TypeAlias = Filter | Sort | Select | ClearFilter | ClearSelection | Reset | Draft | DropDraft | Remember | Pill


@dataclass(frozen=True, slots=True)
class Request:
    """The envelope of one call. Its id lets the caller recognise the answer, even a refusal."""

    id: CallId
    data_revision: str
    method: str
    args: Mapping[str, object]

    @classmethod
    def decode(cls, raw: object) -> Request:
        if (not isinstance(raw, Mapping) or raw.keys() != {"schema", "call_id", "data_revision", "method", "args"}
                or type(raw["call_id"]) is not str or not _CALL_ID.fullmatch(raw["call_id"])
                or type(raw["data_revision"]) is not str or type(raw["method"]) is not str
                or not isinstance(raw["args"], Mapping)):
            raise BlockRefused(BlockCode.CALL_MALFORMED, Stage.DECODE,
                               "A call has schema, call_id, data_revision, method and args")
        if raw["schema"] != CALL_SCHEMA:
            raise BlockRefused(BlockCode.CALL_VERSION, Stage.DECODE, f"This build reads {CALL_SCHEMA}")
        return cls(CallId(raw["call_id"]), raw["data_revision"], raw["method"], raw["args"])


class AnswerKind(StrEnum):
    APPLIED = "applied"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class Applied:
    call: CallId

    def to_json(self) -> dict[str, object]:
        return {"call_id": self.call, "answer": AnswerKind.APPLIED.value}


@dataclass(frozen=True, slots=True)
class Refused:
    call: CallId
    code: BlockCode
    stage: Stage
    detail: str

    def to_json(self) -> dict[str, object]:
        return {"call_id": self.call, "answer": AnswerKind.REFUSED.value, "code": self.code.value,
                "stage": self.stage.value, "detail": self.detail}


Answer: TypeAlias = Applied | Refused


def decode_answer(raw: object) -> Answer:
    """Read back what `to_json` stored in the surface graph."""
    try:
        match raw:
            case {"call_id": str(call), "answer": AnswerKind.APPLIED.value, **rest} if not rest:
                return Applied(CallId(call))
            case {"call_id": str(call), "answer": AnswerKind.REFUSED.value, "code": str(code), "stage": str(stage),
                  "detail": str(detail), **rest} if not rest:
                return Refused(CallId(call), BlockCode(code), Stage(stage), detail)
    except ValueError as error:
        raise BlockRefused(BlockCode.ANSWER_CORRUPT, Stage.RESTORE, f"A saved answer: {error}") from error
    raise BlockRefused(BlockCode.ANSWER_CORRUPT, Stage.RESTORE, "A saved answer has the wrong fields")


@dataclass(frozen=True, slots=True)
class PanelRow:
    label: str
    value: float | int | str
    cells: tuple[Cell, ...] = ()


@dataclass(frozen=True, slots=True)
class Panel:
    """The rows and titles one panel shows, decoded once from the runtime's record."""

    title: str
    subtitle: str
    unit: str
    kind: BlockKind
    rows: tuple[PanelRow, ...]
    columns: tuple[Column, ...] = ()

    @classmethod
    def decode(cls, raw: object) -> Panel:
        names = {"title", "subtitle", "style", "unit", "rows"}
        wide = isinstance(raw, Mapping) and "schema" in raw
        if (not isinstance(raw, Mapping) or raw.keys() != (names | {"schema", "columns"} if wide else names)
                or wide and raw["schema"] != PANEL_WIDE_SCHEMA):
            raise BlockRefused(BlockCode.PANEL_MALFORMED, Stage.DECODE,
                               f"A panel has title, subtitle, style, unit and rows; {PANEL_WIDE_SCHEMA} also has columns")
        kind = next((item for item in BlockKind if item.value == f"synth.{raw['style']}"), None)
        texts = [raw["title"], raw["subtitle"], raw["unit"]]
        if (kind is None or any(type(text) is not str for text in texts) or not isinstance(raw["rows"], list)
                or wide and kind is not BlockKind.TABLE):
            raise BlockRefused(BlockCode.PANEL_MALFORMED, Stage.DECODE, "A panel field has the wrong type")
        try:
            named = columns(raw["columns"]) if wide else ()
            rows = tuple(cls._row(row, named) for row in raw["rows"])
        except ColumnMalformed as error:
            raise BlockRefused(BlockCode.PANEL_MALFORMED, Stage.DECODE, str(error)) from error
        return cls(raw["title"], raw["subtitle"], raw["unit"], kind, rows, named)

    @staticmethod
    def _row(row: object, named: tuple[Column, ...]) -> PanelRow:
        if (not isinstance(row, Mapping) or row.keys() != ({"label", "value", "fields"} if named else {"label", "value"})
                or type(row["label"]) is not str or type(row["value"]) not in (int, float, str)
                or type(row["value"]) is float and not math.isfinite(row["value"])):
            raise BlockRefused(BlockCode.PANEL_MALFORMED, Stage.DECODE, "A row has a label and a number or text")
        return PanelRow(row["label"], row["value"], cells(named, row["fields"]) if named else ())

    def revision(self) -> DataRevision:
        content = [self.title, self.subtitle, self.unit, self.kind.value, [[row.label, row.value] for row in self.rows]]
        if self.columns:
            content += [[column.to_json() for column in self.columns], [row.cells for row in self.rows]]
        return DataRevision(hashlib.sha256(json.dumps(content, separators=(",", ":")).encode()).hexdigest())


@dataclass(frozen=True, slots=True)
class Row:
    id: RowId
    label: str
    value: float | int | str
    fields: tuple[tuple[ColumnName, Cell], ...] = ()

    def cell(self, name: ColumnName) -> Cell:
        return next(cell for column, cell in self.fields if column == name)

    def to_json(self) -> dict[str, object]:
        named = {"fields": dict(self.fields)} if self.fields else {}
        return {"id": self.id, "label": self.label, "value": self.value, **named}


@dataclass(frozen=True, slots=True)
class View:
    filter: Filter | None = None
    sort: Sort = Sort()
    selected: RowId | None = None
    draft: str | None = None
    revision: int = 0
    # Why the last choice went away without the person clearing it. Said until they choose, filter or sort again.
    lost: ClearReason | None = None
    memory: Memory | None = None

    def to_json(self) -> dict[str, object]:
        lost = {} if self.lost is None else {"lost": self.lost.value}
        return {
            "filter": None if self.filter is None else self.filter.to_json(),
            "sort": self.sort.to_json(),
            "selected": self.selected, "draft": self.draft, "revision": self.revision,
            **lost, **({} if self.memory is None else {"memory": self.memory.to_json()}),
        }

    @classmethod
    def decode(cls, raw: object) -> View:
        """Read back what `to_json` stored in the surface graph."""
        if not isinstance(raw, Mapping) or raw.keys() - {"lost", "memory"} != {"filter", "sort", "selected", "draft", "revision"}:
            raise _corrupt("fields")
        kept, order = raw["filter"], raw["sort"]
        if kept is not None and (not isinstance(kept, Mapping)
                                 or kept.keys() - {"column", "text"} != {"label", "min", "max"}
                                 or ("column" in kept) != ("text" in kept) or kept.get("column", "") is None
                                 or not _params(MethodName.FILTER, {k: v for k, v in kept.items() if v is not None})):
            raise _corrupt("filter")
        if (not isinstance(order, Mapping) or order.keys() - {"column"} != {"by", "descending"}
                or not _params(MethodName.SORT, order)):
            raise _corrupt("sort")
        if raw["selected"] is not None and not _params(MethodName.SELECT, {"row": raw["selected"]}):
            raise _corrupt("selected")
        if raw["draft"] is not None and not _params(MethodName.DRAFT, {"text": raw["draft"]}):
            raise _corrupt("draft")
        if type(raw["revision"]) is not int or raw["revision"] < 0:
            raise _corrupt("revision")
        if "lost" in raw and raw["lost"] not in _LOST:
            raise _corrupt("lost")
        memory = Memory.decode(raw["memory"]) if "memory" in raw else None
        if "memory" in raw and memory is None:
            raise _corrupt("memory")
        try:
            wanted = None if kept is None else Filter(kept["label"], kept["min"], kept["max"],
                                                      kept.get("column"), kept.get("text"))
            ordered = Sort(SortBy(order["by"]), order["descending"], order.get("column"))
        except BlockRefused as error:
            raise _corrupt("filter or sort") from error
        return cls(wanted, ordered, raw["selected"], raw["draft"],
                   raw["revision"], None if "lost" not in raw else ClearReason(raw["lost"]), memory)


def _corrupt(field: str) -> BlockRefused:
    return BlockRefused(BlockCode.VIEW_CORRUPT, Stage.RESTORE, f"The saved view has a bad {field}")


def _params(name: MethodName, args: Mapping[str, object]) -> bool:
    params = {param.name: param for method in METHODS if method.name is name for param in method.params}
    return all(params[key].valid(value) for key, value in args.items())


@dataclass(frozen=True, slots=True)
class Block:
    id: BlockId
    kind: BlockKind
    title: str
    unit: str
    rows: tuple[Row, ...]
    data_revision: DataRevision
    view: View = View()
    answers: tuple[Answer, ...] = ()
    columns: tuple[Column, ...] = ()
    # Saved beside `block`, not inside it: `synth.block.v1` refuses a field it does not know.
    pill: Pill | None = None

    @property
    def schema(self) -> str:
        return BLOCK_WIDE_SCHEMA if self.columns or self.view.memory is not None else BLOCK_SCHEMA

    def column(self, name: ColumnName | None) -> Column | None:
        return next((column for column in self.columns if column.name == name), None)

    def row(self, row_id: RowId) -> Row | None:
        return next((row for row in self.rows if row.id == row_id), None)


def answered(block: Block, answer: Answer) -> Block:
    """Keep the newest answers, so a client that reads late still finds its own."""
    return replace(block, answers=(*block.answers, answer)[-LIMITS.block_answers_kept:])


@dataclass(frozen=True, slots=True)
class Selected:
    block: BlockId
    row: Row


@dataclass(frozen=True, slots=True)
class SelectionCleared:
    block: BlockId
    reason: ClearReason


@dataclass(frozen=True, slots=True)
class ViewChanged:
    block: BlockId
    filter: Filter | None
    sort: Sort


@dataclass(frozen=True, slots=True)
class DataChanged:
    block: BlockId
    data_revision: DataRevision


@dataclass(frozen=True, slots=True)
class DraftProposed:
    block: BlockId
    text: str


BlockEvent: TypeAlias = Selected | SelectionCleared | ViewChanged | DataChanged | DraftProposed


def event_name(event: BlockEvent) -> EventName:
    match event:
        case Selected():
            return EventName.SELECTED
        case SelectionCleared():
            return EventName.SELECTION_CLEARED
        case ViewChanged():
            return EventName.VIEW_CHANGED
        case DataChanged():
            return EventName.DATA_CHANGED
        case DraftProposed():
            return EventName.DRAFT_PROPOSED
        case _:
            assert_never(event)


def event_payload(event: BlockEvent) -> dict[str, object]:
    """The one encoder. What a Lua handler receives."""
    match event:
        case Selected(row=row):
            body: dict[str, object] = {"row": row.to_json()}
        case SelectionCleared(reason=reason):
            body = {"reason": reason.value}
        case ViewChanged(filter=wanted, sort=order):
            body = {"filter": None if wanted is None else wanted.to_json(),
                    "sort": order.to_json()}
        case DataChanged(data_revision=revision):
            body = {"data_revision": revision}
        case DraftProposed(text=text):
            body = {"text": text}
        case _:
            assert_never(event)
    return {"block": event.block, "event": event_name(event).value, **body}


def topic(block: BlockId, name: EventName) -> str:
    return f"block.{block}.{name.value}"


@dataclass(frozen=True, slots=True)
class Outcome:
    block: Block
    events: tuple[BlockEvent, ...] = ()


def new_block(block_id: BlockId, panel: Panel) -> Block:
    rows, seen = [], Counter()
    for row in panel.rows:
        seen[row.label] += 1
        digest = hashlib.sha256(f"{row.label}\0{seen[row.label]}".encode()).hexdigest()
        rows.append(Row(RowId(digest[:16]), row.label, row.value,
                        tuple(zip((column.name for column in panel.columns), row.cells, strict=True))))
    return Block(block_id, panel.kind, panel.title, panel.unit, tuple(rows), panel.revision(),
                 columns=panel.columns)


def decode_call(request: Request, *, data_revision: DataRevision) -> Call:
    """The one decoder for a call, whichever client sent it."""
    if request.data_revision != data_revision:
        raise BlockRefused(BlockCode.STALE, Stage.DECODE, "The block shows newer data")
    method = next((item for item in METHODS if item.name.value == request.method), None)
    if method is None:
        names = ", ".join(item.name for item in METHODS)
        raise BlockRefused(BlockCode.METHOD_UNKNOWN, Stage.DECODE, f"Methods: {names}")
    args, params = request.args, {param.name: param for param in method.params}
    unknown = sorted(str(name) for name in args.keys() - params.keys())
    if unknown:
        raise BlockRefused(BlockCode.ARGS_UNKNOWN, Stage.DECODE, f"{method.name} has no {unknown[0][:LABEL_BYTES]!a}")
    missing = sorted(name for name, param in params.items() if param.required and name not in args)
    if missing:
        raise BlockRefused(BlockCode.ARGS_MISSING, Stage.DECODE, f"{method.name} needs {', '.join(missing)}")
    for name, value in args.items():
        if not params[name].valid(value):
            raise BlockRefused(BlockCode.ARG_INVALID, Stage.DECODE, f"{method.name}.{name} takes {params[name].expected()}")
    match method.name:
        case MethodName.FILTER:
            return Filter(args.get("label"), args.get("min"), args.get("max"), args.get("column"), args.get("text"))
        case MethodName.SORT:
            return Sort(SortBy(args["by"]), args.get("descending", False), args.get("column"))
        case MethodName.SELECT:
            return Select(RowId(args["row"]))
        case MethodName.CLEAR_FILTER:
            return ClearFilter()
        case MethodName.CLEAR_SELECTION:
            return ClearSelection()
        case MethodName.RESET:
            return Reset()
        case MethodName.DRAFT:
            if args["text"].lstrip().startswith("/"):
                # In the message box it would be the person's own command, and only a person gives those.
                raise BlockRefused(BlockCode.ARG_INVALID, Stage.DECODE, "draft.text takes a message, not a command")
            return Draft(args["text"])
        case MethodName.DROP_DRAFT:
            return DropDraft()
        case MethodName.REMEMBER:
            text = memory_text(args["values"])
            assert text is not None  # `Param.valid` has just read it.
            return Remember(text, args.get("revision"))
        case MethodName.PILL:
            try:
                since = None if "since" not in args else utc_time(args["since"])
                face = PillFace(args["name"], PillState(args["state"]), args.get("value"), args.get("unit", ""), since)
            except PillMalformed as error:
                raise BlockRefused(BlockCode.ARG_INVALID, Stage.DECODE, str(error)) from error
            return Pill(face, data_revision)
        case _:
            assert_never(method.name)


def misfit(block: Block, wanted: Filter | Sort) -> str | None:
    """Why this block has no such column, or a column of another kind. None when the call fits."""
    if wanted.column is None:
        return None
    column = block.column(wanted.column)
    if column is None:
        return f"Columns: {', '.join(item.name for item in block.columns) or 'none'}"
    if isinstance(wanted, Sort):
        return None
    return column.refuses(text=wanted.text, bounds=wanted.minimum is not None or wanted.maximum is not None)


def _matches(row: Row, wanted: Filter, column: Column | None) -> bool:
    if wanted.label is not None and wanted.label.casefold() not in row.label.casefold():
        return False
    cell = row.value if column is None else row.cell(column.name)
    if column is not None and wanted.text is not None:
        return column.contains(cell, wanted.text)
    if wanted.minimum is None and wanted.maximum is None:
        return True
    # A text value such as "unavailable" is not a number, so no numeric range contains it.
    return (isinstance(cell, int | float)
            and (wanted.minimum is None or cell >= wanted.minimum)
            and (wanted.maximum is None or cell <= wanted.maximum))


def visible(block: Block) -> tuple[Row, ...]:
    """The rows this person sees, in order. A row without a value to order by comes last in either direction."""
    wanted = block.view.filter
    named = None if wanted is None else block.column(wanted.column)
    rows = [row for row in block.rows if wanted is None or _matches(row, wanted, named)]
    order = block.view.sort
    match order.by:
        case SortBy.GIVEN:
            return tuple(reversed(rows) if order.descending else rows)
        case SortBy.LABEL:
            return tuple(sorted(rows, key=lambda row: row.label.casefold(), reverse=order.descending))
        case SortBy.VALUE:
            numbers = [row for row in rows if not isinstance(row.value, str)]
            words = [row for row in rows if isinstance(row.value, str)]
            return (*sorted(numbers, key=lambda row: row.value, reverse=order.descending), *words)
        case SortBy.COLUMN:
            column = block.column(order.column)
            assert column is not None  # `misfit` refuses any other order before it is saved.
            known = [row for row in rows if row.cell(column.name) is not None]
            return (*sorted(known, key=lambda row: cell_order(column, row.cell(column.name)), reverse=order.descending),
                    *(row for row in rows if row.cell(column.name) is None))
        case _:
            assert_never(order.by)


def _changed(before: Block, view: View, *events: BlockEvent) -> Outcome:
    """BEFORE with VIEW. A proposed message is about the chosen row, so it ends when that choice does."""
    if view == before.view:
        return Outcome(before)
    if view.selected != before.view.selected:
        view = replace(view, draft=None)
    after = replace(before, view=replace(view, revision=before.view.revision + 1))
    if view.selected is not None and all(row.id != view.selected for row in visible(after)):
        after = replace(after, view=replace(after.view, selected=None, draft=None, lost=ClearReason.HIDDEN_BY_FILTER))
        events = (*events, SelectionCleared(before.id, ClearReason.HIDDEN_BY_FILTER))
    return Outcome(after, events)


def apply(block: Block, call: Call) -> Outcome:
    view = block.view
    seen = replace(view, lost=None)
    cleared = () if view.selected is None else (SelectionCleared(block.id, ClearReason.BY_CALLER),)
    if isinstance(call, Filter | Sort) and (wrong := misfit(block, call)) is not None:
        raise BlockRefused(BlockCode.ARG_INVALID, Stage.APPLY, wrong)
    match call:
        case Filter():
            return _changed(block, replace(seen, filter=call), ViewChanged(block.id, call, view.sort))
        case Sort():
            return _changed(block, replace(seen, sort=call), ViewChanged(block.id, view.filter, call))
        case Select(row=row_id):
            row = block.row(row_id)
            if row is None:
                raise BlockRefused(BlockCode.ROW_MISSING, Stage.APPLY, f"No row named {row_id}")
            if row not in visible(block):
                raise BlockRefused(BlockCode.ROW_HIDDEN, Stage.APPLY, f"The filter hides {row.label}")
            return _changed(block, replace(seen, selected=row_id), Selected(block.id, row))
        case ClearFilter():
            return _changed(block, replace(seen, filter=None), ViewChanged(block.id, None, view.sort))
        case ClearSelection():
            return _changed(block, replace(seen, selected=None), *cleared)
        case Reset():
            return _changed(block, View(draft=view.draft, revision=view.revision, memory=view.memory),
                            ViewChanged(block.id, None, Sort()), *cleared)
        case Draft(text=text):
            return _changed(block, replace(view, draft=text), DraftProposed(block.id, text))
        case DropDraft():
            return _changed(block, replace(view, draft=None))
        case Remember(text=text, seen=read):
            kept = view.memory or Memory("{}", 0)
            if read is not None and read != kept.revision:
                raise BlockRefused(BlockCode.STALE, Stage.APPLY, f"The saved values are at revision {kept.revision}")
            # No event: a script that listens to its own memory would only wake itself.
            return _changed(block, view if text == kept.text else replace(view, memory=Memory(text, kept.revision + 1)))
        case Pill():
            return Outcome(replace(block, pill=call))
        case _:
            assert_never(call)


def undrafted(block: Block) -> Block:
    """BLOCK after a refused `draft`. The message before it is not the one that was meant."""
    return _changed(block, replace(block.view, draft=None)).block


def _lost(before: Block, after: Block) -> ClearReason | None:
    """Why the selection cannot be carried onto `after`, whose view is already the saved one."""
    if before.view.selected is None:
        return None
    chosen, now = before.row(before.view.selected), after.row(before.view.selected)
    if chosen is None or now is None:
        return ClearReason.ROW_REMOVED
    if any(sum(row.label == chosen.label for row in block.rows) > 1 for block in (before, after)):
        return ClearReason.ROW_AMBIGUOUS
    return None if now in visible(after) else ClearReason.HIDDEN_BY_FILTER


def _fitting(view: View, after: Block) -> View:
    """VIEW without the filter or order that names a column the new rows do not have."""
    wanted, order = view.filter, view.sort
    if wanted is not None and misfit(after, wanted) is not None:
        wanted = None if wanted.label is None else Filter(wanted.label)
    return replace(view, filter=wanted, sort=order if misfit(after, order) is None else Sort())


def refresh(before: Block, after: Block) -> Outcome:
    """Carry the saved view onto new rows. A selection survives only if it still names one certain row."""
    if before.data_revision == after.data_revision:
        return Outcome(before)
    view = _fitting(before.view, after)
    carried = replace(after, view=replace(view, revision=before.view.revision + 1), answers=before.answers,
                      pill=before.pill)
    changed: tuple[BlockEvent, ...] = (DataChanged(after.id, after.data_revision),)
    if (view.filter, view.sort) != (before.view.filter, before.view.sort):
        changed = (*changed, ViewChanged(after.id, view.filter, view.sort))
    reason = _lost(before, carried)
    if reason is None:
        return Outcome(carried, changed)
    cleared = replace(carried, view=replace(carried.view, selected=None, draft=None, lost=reason))
    return Outcome(cleared, (*changed, SelectionCleared(after.id, reason)))


def changes(before: Block, after: Block) -> tuple[BlockEvent, ...]:
    """What happened between two readings of one block, for a client that follows the published document."""
    assert before.id == after.id
    events: list[BlockEvent] = []
    old, new = before.view, after.view
    if before.data_revision != after.data_revision:
        events.append(DataChanged(after.id, after.data_revision))
    if (old.filter, old.sort) != (new.filter, new.sort):
        events.append(ViewChanged(after.id, new.filter, new.sort))
    if old.selected != new.selected:
        row = None if new.selected is None else after.row(new.selected)
        events.append(SelectionCleared(after.id, new.lost or ClearReason.BY_CALLER) if row is None
                      else Selected(after.id, row))
    if new.draft is not None and new.draft != old.draft:
        events.append(DraftProposed(after.id, new.draft))
    return tuple(events)


def describe(block: Block) -> dict[str, object]:
    """Everything a caller may do with this block. The same answer for Lua, the terminal and an agent."""
    return {
        "schema": block.schema, "id": block.id, "type": block.kind.value,
        "title": block.title, "unit": block.unit, "data_revision": block.data_revision,
        "methods": [method.to_json() for method in METHODS], "events": [name.value for name in EventName],
        "view": block.view.to_json(), "rows": [row.to_json() for row in visible(block)], "rows_total": len(block.rows),
        **({"columns": [column.to_json() for column in block.columns]} if block.columns else {}),
    }


def project(block: Block) -> dict[str, object]:
    """What a renderer needs beside the rows it already has: their ids, the order to draw and the view."""
    return {
        "schema": block.schema, "id": block.id, "type": block.kind.value,
        "data_revision": block.data_revision, "row_ids": [row.id for row in block.rows],
        "visible": [row.id for row in visible(block)], "view": block.view.to_json(),
        "answers": [answer.to_json() for answer in block.answers],
    }
