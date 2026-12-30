"""The approval card of a security change that Core asked for: what code worked out, then the agent's own words.

`src/security_change.rs` writes the body, and `security_ask.py` drew its title and text from the real change.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final

from .approval_marks import visible

__all__ = ("SecurityProposal", "security_proposal")

_FIELDS: Final = frozenset({"change", "card", "reason", "refused_before"})
_CARD: Final = frozenset({"words", "title", "text", "shown"})


@dataclass(frozen=True, slots=True)
class SecurityProposal:
    title: str
    text: str
    reason: str
    refused_before: bool

    def lines(self) -> list[str]:
        """What becomes allowed comes first; the agent's words come last and are named as such."""
        before = ["You said no to this before"] if self.refused_before else []
        said = " ".join(self.reason.split()) or "no reason"
        return [visible(line) for line in (*self.text.split("\n"), *before, "Core asked for this change",
                                           f"Core's own words · {said}")]


def security_proposal(content: str) -> SecurityProposal | None:
    """Decode a card's body; None when it is not the shape the runtime writes."""
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict) or body.keys() != _FIELDS or type(body["refused_before"]) is not bool:
        return None
    card, reason = body["card"], body["reason"]
    if not isinstance(card, dict) or card.keys() != _CARD or not all(isinstance(text, str) for text in (*card.values(), reason)):
        return None
    if not card["title"] or not card["text"]:
        return None
    return SecurityProposal(visible(card["title"]), card["text"], reason, body["refused_before"])
