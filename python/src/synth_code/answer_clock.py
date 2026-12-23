"""When Core gave its latest answer, so a panel can mark a reading taken after it.

q6149c19 04B: Core answered that no fresher reading existed. One arrived 0.6 s later, and the
panel under that answer read `Fresh 5` with nothing to say which came first.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

__all__ = ["AnswerClock"]


def _epoch_ms(stamp: object) -> int | None:
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return round(moment.timestamp() * 1000) if moment.tzinfo is not None else None


@dataclass(slots=True)
class AnswerClock:
    """``answered_ms`` is None until Core answers, and again while it works on the next answer."""

    answered_ms: int | None = None

    def observe(self, event: Mapping[str, object]) -> bool:
        """Fold one durable event, live or from history; True when the answer time changed."""
        payload = event.get("payload")
        if not isinstance(payload, Mapping) or payload.get("role") != "core":
            return False
        before = self.answered_ms
        match event.get("kind"):
            case "message.completed" if payload.get("phase") == "final":
                self.answered_ms = _epoch_ms(event.get("at"))
            case "turn.reserved":
                self.answered_ms = None
        return self.answered_ms != before

    def precedes(self, moment_ms: int) -> bool:
        """The latest answer was already given at MOMENT_MS."""
        return self.answered_ms is not None and self.answered_ms < moment_ms
