"""The arguments a model may send to a notebook tool: one shape, used to offer and to decode.

Shapes derive from the tool signatures in ``notebook_mcp``, so MCP hosts and notebook turns
cannot drift apart.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypeAlias

from .limits import LIMITS
from .notebook_limited import cut_text

__all__ = ("ArgumentsInvalid", "JsonKind", "JsonValue", "Shape", "arguments_shape")

JsonValue: TypeAlias = "str | bool | int | float | None | list[JsonValue] | dict[str, JsonValue]"


class JsonKind(StrEnum):
    STRING = "string"
    BOOLEAN = "boolean"
    OBJECT = "object"
    ARRAY = "array"


_PYTHON_KIND: Mapping[JsonKind, type] = {
    JsonKind.STRING: str,
    JsonKind.BOOLEAN: bool,
    JsonKind.OBJECT: dict,
    JsonKind.ARRAY: list,
}


class ArgumentsInvalid(ValueError):
    """Model arguments do not fit the offered shape."""


@dataclass(frozen=True, slots=True)
class Shape:
    """One strict JSON value. ``optional`` accepts null, which means the tool's own default."""

    kind: JsonKind
    optional: bool = False
    choices: tuple[str, ...] = ()
    items: Shape | None = None
    properties: tuple[tuple[str, Shape], ...] = ()

    def __post_init__(self) -> None:
        if (self.kind is JsonKind.ARRAY) != (self.items is not None):
            raise ValueError("an array shape, and only that, has items")

    def wire(self) -> dict[str, JsonValue]:
        """The strict JSON Schema. Strict providers require every property to be listed."""
        kind: JsonValue = [str(self.kind), "null"] if self.optional else str(self.kind)
        schema: dict[str, JsonValue] = {"type": kind}
        if self.choices:
            schema["enum"] = list(self.choices)
        if self.items is not None:
            schema["items"] = self.items.wire()
        if self.kind is JsonKind.OBJECT:
            schema["properties"] = {name: shape.wire() for name, shape in self.properties}
            schema["required"] = [name for name, _ in self.properties]
            schema["additionalProperties"] = False
        return schema

    def decode(self, value: JsonValue, where: str) -> JsonValue:
        """Return the value with omitted options dropped, or refuse it by name."""
        if type(value) is not _PYTHON_KIND[self.kind]:
            raise ArgumentsInvalid(f"{where} must be {self.kind}")
        if self.choices and value not in self.choices:
            raise ArgumentsInvalid(f"{where} must be one of {', '.join(self.choices)}")
        if isinstance(value, list) and self.items is not None:
            return [self.items.decode(item, where) for item in value]
        if isinstance(value, dict):
            return self.decode_object(value)
        return value

    def decode_object(self, value: JsonValue) -> dict[str, JsonValue]:
        """Decode an object shape. A tool's arguments are always one."""
        if type(value) is not dict:
            raise ArgumentsInvalid("arguments must be an object")
        shapes = dict(self.properties)
        if unknown := set(value) - set(shapes):
            raise ArgumentsInvalid(f"unknown argument {cut_text(min(unknown), LIMITS.notebook_label_chars)}")
        decoded: dict[str, JsonValue] = {}
        for name, shape in self.properties:
            item = value.get(name)
            if item is None and shape.optional:
                continue
            decoded[name] = shape.decode(item, name)
        return decoded


_TEXT = Shape(JsonKind.STRING)
# What a model says about an edit. The host adds digests, citations and authorship.
_EDIT = Shape(
    JsonKind.OBJECT,
    properties=(
        ("kind", Shape(JsonKind.STRING, choices=("block", "file"))),
        ("target", _TEXT),
        ("after", _TEXT),
    ),
)
_EDIT_GROUPS = Shape(
    JsonKind.ARRAY,
    items=Shape(
        JsonKind.OBJECT,
        properties=(("id", _TEXT), ("edits", Shape(JsonKind.ARRAY, items=_EDIT))),
    ),
)


def _parameter_shape(parameter: inspect.Parameter) -> Shape:
    optional = parameter.default is not inspect.Parameter.empty
    hint = parameter.annotation
    if hint in (str, str | None):
        return Shape(JsonKind.STRING, optional=optional)
    if hint is bool:
        return Shape(JsonKind.BOOLEAN, optional=optional)
    if hint == list[dict[str, Any]] and parameter.name == "groups":
        return _EDIT_GROUPS
    raise TypeError(f"no model-facing shape for tool parameter {parameter.name}: {hint!r}")


def arguments_shape(tool: Callable[..., object], *, host_owned: frozenset[str]) -> Shape:
    """Read a tool's signature. ``host_owned`` names the values a model is never asked for."""
    parameters = inspect.signature(tool, eval_str=True).parameters
    if missing := host_owned - set(parameters):
        raise TypeError(f"tool has no parameter {min(missing)}")
    return Shape(
        JsonKind.OBJECT,
        properties=tuple(
            (name, _parameter_shape(parameter))
            for name, parameter in parameters.items()
            if name not in host_owned
        ),
    )
