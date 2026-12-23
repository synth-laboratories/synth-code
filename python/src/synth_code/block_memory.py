"""The small object a panel script keeps with its block.

It is kept as text, so a block stays a plain value. Only the script reads it: no code decides anything
from it, so a script that writes `trust_state` here has written a word and nothing else.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from .limits import LIMITS

__all__ = ["Memory", "memory_text"]


@dataclass(frozen=True, slots=True)
class Memory:
    """`revision` counts the changes, so a script can refuse to write over a value it has not read."""

    text: str
    revision: int

    def to_json(self) -> dict[str, object]:
        return {"revision": self.revision, "values": json.loads(self.text)}

    @classmethod
    def decode(cls, raw: object) -> Memory | None:
        """None when this is not what `to_json` writes."""
        if (not isinstance(raw, Mapping) or raw.keys() != {"revision", "values"}
                or type(raw["revision"]) is not int or raw["revision"] < 1):
            return None
        text = memory_text(raw["values"])
        return None if text is None else cls(text, raw["revision"])


def memory_text(raw: object) -> str | None:
    """The one text of an object that may be kept, or None. Its size, depth and value types are bounded."""
    if not isinstance(raw, Mapping) or not _plain(raw, LIMITS.block_memory_depth):
        return None
    text = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text if len(text.encode()) <= LIMITS.block_memory_bytes else None


def _plain(value: object, depth: int) -> bool:
    """No null: Lua cannot hold one, so a script would read back something else than was kept."""
    if type(value) in (bool, int, float):
        return abs(value) <= LIMITS.block_cell_number_max
    if type(value) is str:
        return value == "" or value.isprintable()
    if depth == 0:
        return False
    if isinstance(value, Mapping):
        return all(type(key) is str and key.strip() != "" and key.isprintable() and _plain(item, depth - 1)
                   for key, item in value.items())
    return isinstance(value, list) and all(_plain(item, depth - 1) for item in value)
