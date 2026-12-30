"""The keys a panel script may bind: Alt with one letter or digit that the terminal does not use itself.

A plain key would take what the person types, and Control and function keys belong to the terminal. An Alt
key arrives as one chord, so text that is pasted can never press it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from .block_lua_api import ScriptCode

__all__ = ["SCRIPT_STROKES", "TERMINAL_STROKES", "BoundKey", "chord", "refusal"]

_SHAPE: Final = re.compile(r"alt\+([a-z0-9])")
# Both notebook widgets and the terminal need these bindings before a script runs.
# Alt+B, Alt+F and Alt+D move by a word and delete one in the message box.
TERMINAL_STROKES: Final = frozenset("bdf")
SCRIPT_STROKES: Final = frozenset("abcdefghijklmnopqrstuvwxyz0123456789") - TERMINAL_STROKES


@dataclass(frozen=True, slots=True)
class BoundKey:
    """One key a script bound, and its short label."""

    keys: str
    title: str

    def to_json(self) -> dict[str, object]:
        return {"keys": self.keys, "title": self.title}

    @classmethod
    def decode(cls, raw: object) -> BoundKey:
        match raw:
            case {"keys": str(keys), "title": str(title), **rest} if not rest and refusal(keys) is None:
                return cls(keys, title)
        raise ValueError("a bound key has the wrong fields")

    def text(self) -> str:
        return f"{self.keys.title()} {self.title}".rstrip()


def chord(stroke: str) -> str:
    return f"alt+{stroke}"


def refusal(keys: str) -> ScriptCode | None:
    """Why a script cannot have these keys, or None."""
    found = _SHAPE.fullmatch(keys)
    if found is not None and found[1] not in TERMINAL_STROKES:
        return None
    from .block_lua_api import ScriptCode

    if found is None:
        return ScriptCode.KEY_UNSUPPORTED
    return ScriptCode.KEY_RESERVED
