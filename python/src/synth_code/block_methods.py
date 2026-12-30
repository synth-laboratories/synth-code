"""The one typed list of what a panel block can do. Clients read it as `blocks.METHODS`.

No method here can approve, spend, send a message, change rows or change a trust label.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from .block_memory import memory_text
from .block_text import plain_line
from .limits import LIMITS
from .panel_pill import PillState

__all__ = ["LABEL_BYTES", "METHODS", "Effect", "Method", "MethodName", "Param", "ParamKind", "SortBy"]

LABEL_BYTES: Final = LIMITS.block_label_bytes_max


class Effect(StrEnum):
    """`local_view` changes only what this person sees. `propose` waits for the person to accept."""

    LOCAL_VIEW = "local_view"
    PROPOSE = "propose"


class MethodName(StrEnum):
    FILTER = "filter"
    SORT = "sort"
    SELECT = "select"
    CLEAR_FILTER = "clear_filter"
    CLEAR_SELECTION = "clear_selection"
    RESET = "reset"
    DRAFT = "draft"
    DROP_DRAFT = "drop_draft"
    REMEMBER = "remember"
    PILL = "pill"


class SortBy(StrEnum):
    GIVEN = "given"
    LABEL = "label"
    VALUE = "value"
    COLUMN = "column"


class ParamKind(StrEnum):
    TEXT = "string"
    NUMBER = "number"
    FLAG = "boolean"
    COUNT = "integer"
    OBJECT = "object"


@dataclass(frozen=True, slots=True)
class Param:
    name: str
    title: str
    kind: ParamKind
    required: bool = False
    choices: tuple[str, ...] = ()
    max_bytes: int | None = None

    def schema(self) -> dict[str, object]:
        body: dict[str, object] = {"type": self.kind.value, "description": self.title}
        if self.choices:
            body["enum"] = list(self.choices)
        if self.max_bytes is not None:
            body["maxLength"] = self.max_bytes
        return body

    def expected(self) -> str:
        """What this argument takes, for a refusal."""
        if self.choices:
            return ", ".join(self.choices)
        return self.kind.value if self.max_bytes is None else f"{self.kind.value} of 1 to {self.max_bytes} bytes"

    def valid(self, value: object) -> bool:
        if self.kind is ParamKind.FLAG:
            return type(value) is bool
        if self.kind is ParamKind.COUNT:
            return type(value) is int and value >= 0
        if self.kind is ParamKind.OBJECT:
            return memory_text(value) is not None
        if self.kind is ParamKind.NUMBER:
            return type(value) in (int, float) and abs(value) <= sys.float_info.max
        return (type(value) is str and value.strip() != "" and plain_line(value)
                and (self.max_bytes is None or len(value.encode()) <= self.max_bytes)
                and (not self.choices or value in self.choices))


@dataclass(frozen=True, slots=True)
class Method:
    name: MethodName
    title: str
    effect: Effect
    params: tuple[Param, ...] = ()

    def to_json(self) -> dict[str, object]:
        return {
            "name": self.name.value, "title": self.title, "effect": self.effect.value,
            "args": {
                "type": "object", "additionalProperties": False,
                "properties": {p.name: p.schema() for p in self.params},
                "required": [p.name for p in self.params if p.required],
            },
        }


METHODS: tuple[Method, ...] = (
    Method(MethodName.FILTER, "Show matching rows", Effect.LOCAL_VIEW, (
        Param("label", "Text in the label", ParamKind.TEXT, max_bytes=LABEL_BYTES),
        Param("min", "Lowest value", ParamKind.NUMBER),
        Param("max", "Highest value", ParamKind.NUMBER),
        Param("column", "Column that min, max or text reads", ParamKind.TEXT, max_bytes=LABEL_BYTES),
        Param("text", "Text in the column, or its state", ParamKind.TEXT, max_bytes=LABEL_BYTES),
    )),
    Method(MethodName.SORT, "Order rows", Effect.LOCAL_VIEW, (
        Param("by", "Order by", ParamKind.TEXT, required=True, choices=tuple(SortBy)),
        Param("descending", "Largest first", ParamKind.FLAG),
        Param("column", "Column to order by", ParamKind.TEXT, max_bytes=LABEL_BYTES),
    )),
    Method(MethodName.SELECT, "Select a row", Effect.LOCAL_VIEW, (
        Param("row", "Row id", ParamKind.TEXT, required=True, max_bytes=16),
    )),
    Method(MethodName.CLEAR_FILTER, "Show every row", Effect.LOCAL_VIEW),
    Method(MethodName.CLEAR_SELECTION, "Select nothing", Effect.LOCAL_VIEW),
    Method(MethodName.RESET, "Clear the filter, order and selection", Effect.LOCAL_VIEW),
    Method(MethodName.DRAFT, "Propose a message", Effect.PROPOSE, (
        Param("text", "Message", ParamKind.TEXT, required=True, max_bytes=LIMITS.block_draft_bytes),
    )),
    Method(MethodName.DROP_DRAFT, "Remove the proposed message", Effect.LOCAL_VIEW),
    Method(MethodName.REMEMBER, "Keep a script's values with the view", Effect.LOCAL_VIEW, (
        Param("values", "Every value to keep", ParamKind.OBJECT, required=True),
        Param("revision", "Revision the script read", ParamKind.COUNT),
    )),
    # It only says what the panel's pill shows. Keeping a panel as a pill, and where, is the person's own action.
    Method(MethodName.PILL, "Say what the panel's pill shows", Effect.LOCAL_VIEW, (
        Param("name", "Short name", ParamKind.TEXT, required=True, max_bytes=LIMITS.pill_name_bytes),
        Param("state", "State", ParamKind.TEXT, required=True, choices=tuple(PillState)),
        Param("value", "One number", ParamKind.NUMBER),
        Param("unit", "Unit of the number", ParamKind.TEXT, max_bytes=LIMITS.block_unit_bytes),
        Param("since", "UTC time, shown as how long ago, in place of the number", ParamKind.TEXT, max_bytes=40),
    )),
)
