"""Text that a read would carry to a server elsewhere.

A read runs without a card, but its arguments leave this computer. A search takes a few words, so a
key or a long text in a read goes on an approval card, like a write.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

from ..limits import LIMITS
from ..redact import redact as secrets_masked
from .refusal import Code, McpRefusal, Stage
from .registry import ServerDef, ToolClass

__all__ = ["check_read_text"]


def _texts(value: object, *, keys: bool = True) -> Iterator[str]:
    match value:
        case str():
            yield value
        case dict():
            for name, item in value.items():
                if keys:
                    yield str(name)
                yield from _texts(item, keys=keys)
        case list():
            for item in value:
                yield from _texts(item, keys=keys)


def check_read_text(server: ServerDef, tool: str, claimed: str, arguments: dict[str, object]) -> None:
    """Refuse a read that needs the person's word. A program on this computer is not a server elsewhere."""
    if claimed != ToolClass.READ or server.bundled or server.transport == "stdio":
        return
    wire = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    if len(json.dumps(arguments).encode()) > LIMITS.mcp_read_text_bytes_max:
        why = f"more than {LIMITS.mcp_read_text_bytes_max} bytes of text"
    elif (secrets_masked(wire)[1] or any(secrets_masked(text)[1] for text in _texts(arguments))
          or secrets_masked("".join(_texts(arguments, keys=False)))[1]):
        why = "text that looks like a key or a password"
    else:
        return
    # The text itself stays out of the refusal: it is written to the journal.
    raise McpRefusal(Code.TEXT_NEEDS_APPROVAL, Stage.GRANT,
                     f"{tool!r} would send {why} to {server.id}; mcp_call asks the person first")
