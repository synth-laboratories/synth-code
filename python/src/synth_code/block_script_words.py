"""What a person reads when a panel script fails: the line of the script, then the cause.

The code stays in the report that `synth-code blocks check --json` prints. A panel never shows it.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from .block_lua_api import ScriptCode
from .blocks import BlockCode

__all__ = ["MARK", "failure_note"]

# Every note of a script starts with this, so the next run of the scripts can find and replace it.
MARK: Final = "Script "
_OWN_SCRIPT: Final = "panels.lua"

_CAUSES: Final[Mapping[ScriptCode | BlockCode, str]] = {
    ScriptCode.INTERPRETER_MISSING: "This build cannot run scripts",
    ScriptCode.HOST_UNTRUSTED: "The script runner is not the one this build shipped",
    ScriptCode.SANDBOX_UNAVAILABLE: "This computer cannot run scripts safely",
    ScriptCode.FUEL: "Stopped after too many steps",
    ScriptCode.MEMORY: "Used too much memory",
    ScriptCode.TIMEOUT: "Took too long",
    ScriptCode.REPORT_CORRUPT: "The last result cannot be read",
}
_NIL: Final = re.compile(r"attempt to (?:index|call) a nil value \((?:global|field|method|local|upvalue) '([^']+)'\)")


def _cause(code: ScriptCode | BlockCode, detail: str) -> str:
    if (known := _CAUSES.get(code)) is not None:
        return known
    if code is ScriptCode.KEY_RESERVED:
        return f"{detail.title()} belongs to the terminal"
    if code is ScriptCode.KEY_UNSUPPORTED:
        return f"{detail.title() or 'An empty key'} cannot be bound, only Alt with a letter or digit"
    if (absent := _NIL.fullmatch(detail)) is not None:
        return f"There is no {absent[1]} in a script"
    return detail


def failure_note(script: str, line: int | None, code: ScriptCode | BlockCode, detail: str) -> str:
    """One line: the script when it is not the person's own, its line, and the cause."""
    named = "" if script == _OWN_SCRIPT else script
    where = " ".join(part for part in (named, "" if line is None else f"line {line}") if part)
    return f"{MARK}{where} · {_cause(code, detail)}" if where else f"{MARK}· {_cause(code, detail)}"
