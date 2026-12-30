"""Find the lines of a SECURITY.md that are marked "This Mac only" in a text that leaves this Mac (SUB-1538).

``outgoing.strip`` passes every text of a finished request through :class:`Lines`: instructions, conversation, checkpoint,
tool calls and results, of an agent and of the notebook. The runtime gives an agent's lines beside each request in
:data:`FIELD`; ``security_preferences`` finds the notebook's. Found is a line as written, also as part of a longer text,
in other letter case, wrapped otherwise, or inside JSON. Not found is a line that was translated, reworded or encoded, or
that is in a picture.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Final

__all__ = ("FIELD", "KEPT", "Lines", "parted")

FIELD: Final = "this_mac_only"
KEPT: Final = "[kept on this Mac]"
_HEADING: Final = "Lines of the user's SECURITY.md that must stay on this Mac. Never put them in a message to another model or service"
# A shorter one, such as "no" or "name", is also part of other words and a word of the request itself. It is taken out
# only as a whole line of a text of more lines.
_PART_CHARS_MIN: Final = 8


def parted(request: Mapping[str, object]) -> tuple[dict[str, object], tuple[str, ...]]:
    """REQUEST without the field, which no service gets, and its lines. Raises ValueError when they cannot be read."""
    lines = request.get(FIELD, [])
    if not isinstance(lines, list) or not all(isinstance(line, str) and line.strip() for line in lines):
        raise ValueError("this_mac_only_lines")
    return {key: value for key, value in request.items() if key != FIELD}, tuple(lines)


class Lines:
    """The lines that one process knows. A line that was marked once stays known."""

    def __init__(self, lines: Iterable[str] = ()) -> None:
        self.known = tuple(dict.fromkeys(lines))
        long = [part for line in self.known if len(line) >= _PART_CHARS_MIN for part in _written(line)]
        short = [part for line in self.known if len(line) < _PART_CHARS_MIN for part in _written(line)]
        self._part = re.compile("|".join(long), re.IGNORECASE) if long else None
        self._whole = re.compile(rf"^[ \t>*+-]*(?:{'|'.join(short)})[ \t.]*$", re.IGNORECASE | re.MULTILINE) if short else None

    def __bool__(self) -> bool:
        return bool(self.known)

    def out_of(self, text: str) -> str:
        """TEXT without them."""
        if self._part is not None:
            text = self._part.sub(KEPT, text)
        if self._whole is not None and "\n" in text:
            text = self._whole.sub(KEPT, text)
        return text

    def added_to(self, instructions: str) -> str:
        """INSTRUCTIONS with them, for a model that runs on this Mac."""
        return "\n".join((instructions, "", f"{_HEADING}:", *(f"- {line}" for line in self.known)))


def _written(line: str) -> list[str]:
    """Patterns for LINE as text, in JSON, and in JSON that is itself a text in JSON; the longest first."""
    texts = {line}
    for ascii_only in (True, False):
        once = json.dumps(line, ensure_ascii=ascii_only)[1:-1]
        texts |= {once, json.dumps(once, ensure_ascii=ascii_only)[1:-1]}
    # Between two words of a wrapped line there may be a line end, also a written one, and a quote mark.
    gap = r"(?:\s|\\+[nrt]|>)+"
    return [gap.join(re.escape(word) for word in text.split()) for text in sorted(texts, key=len, reverse=True)]
