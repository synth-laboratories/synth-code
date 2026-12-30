"""The arguments of one tool call, read as the tool's own schema means them.

Some chat models cannot leave a field out. For an absent value they write the text "null", or they write the field
twice, once with its value and once with null. Both are read as absent, and only where the schema takes null.
Everything else goes on as it was written, so that the runtime refuses it by name: two filled fields, two different
values of one field, or "null" in a field that takes no null, such as the text of a file.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Final

__all__ = ["read_arguments"]

_NULL_TEXT: Final = "null"


class _Conflict(ValueError):
    """One field has two different values: which one is meant is not ours to choose."""


class _Pairs(tuple):
    """The fields of one object as written, repeated names and all."""


def _takes_null(schema: Mapping[str, object]) -> bool:
    kind = schema.get("type")
    if kind == "null" or (isinstance(kind, Sequence) and not isinstance(kind, str) and "null" in kind):
        return True
    branches = schema.get("anyOf")
    return isinstance(branches, list) and any(_takes_null(branch) for branch in branches if isinstance(branch, Mapping))


def _named(schema: Mapping[str, object], keyword: str) -> Mapping[str, object]:
    found = schema.get(keyword)
    return found if isinstance(found, Mapping) else {}


def _field(written: Sequence[object], schema: Mapping[str, object]) -> object:
    values = [_value(value, schema) for value in written]
    if _takes_null(schema):
        values = [value for value in values if value is not None] or [None]
    if any(json.dumps(value) != json.dumps(values[0]) for value in values[1:]):
        raise _Conflict
    return values[0]


def _value(written: object, schema: Mapping[str, object]) -> object:
    if isinstance(written, _Pairs):
        properties = _named(schema, "properties")
        fields: dict[str, list[object]] = {}
        for name, value in written:
            fields.setdefault(name, []).append(value)
        return {name: _field(values, _named(properties, name)) for name, values in fields.items()}
    if isinstance(written, list):
        return [_value(item, _named(schema, "items")) for item in written]
    return None if written == _NULL_TEXT and _takes_null(schema) else written


def read_arguments(written: object, schema: object) -> object:
    """WRITTEN with its absent values as null. The same text when there is nothing to repair, or no safe repair."""
    if not isinstance(written, str) or not isinstance(schema, Mapping):
        return written
    try:
        pairs = json.loads(written, object_pairs_hook=_Pairs)
        repaired = _value(pairs, schema)
        if json.dumps(repaired) == json.dumps(_as_written(pairs)):
            return written
    except (ValueError, RecursionError):  # not JSON, or two values of one field: the reader after us names it
        return written
    return json.dumps(repaired, ensure_ascii=False, separators=(",", ":"))


def _as_written(value: object) -> object:
    """VALUE for comparison only: an object that repeats a name never equals its repaired form."""
    if isinstance(value, _Pairs):
        plain = {name: _as_written(item) for name, item in value}
        return plain if len(plain) == len(value) else None
    return [_as_written(item) for item in value] if isinstance(value, list) else value
