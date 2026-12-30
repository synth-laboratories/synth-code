"""The approval card of a write to an outside service (SUB-1527): what code worked out, then the agent's own words.

`src/outside_write.rs` writes the body. `outside_push` and `outside_post` drew its title and text from the real content.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final

from .approval_marks import visible

__all__ = ("OutsideWrite", "outside_write")

_FIELDS: Final = frozenset({"workspace", "exact", "title", "text", "reason"})


@dataclass(frozen=True, slots=True)
class OutsideWrite:
    title: str
    text: str
    reason: str

    def lines(self) -> list[str]:
        said = " ".join(self.reason.split()) or "no reason"
        return [visible(line) for line in (*self.text.split("\n"), f"Core's own words · {said}")]


def outside_write(content: str) -> OutsideWrite | None:
    """Decode a card's body; None when it is not the shape the runtime writes."""
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict) or body.keys() != _FIELDS or not isinstance(body["exact"], dict):
        return None
    title, text, reason = body["title"], body["text"], body["reason"]
    if not all(isinstance(part, str) for part in (title, text, reason)) or not title or not text:
        return None
    return OutsideWrite(visible(title), text, reason)
