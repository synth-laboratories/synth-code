"""Follow one run in a terminal or a Rex pane."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from synth_code.views.model import StyledLine

from .document import EvidenceDocument, stale
from .errors import ResearchCode, ResearchRefused, Stage
from .state import RunState
from .surfaces import terminal_lines
from .views import evidence_documents

__all__ = ("Follower",)


class Follower:
    """Each frame reads the record again, so nothing is subscribed and a reconnect needs no repair."""

    def __init__(self, read: Callable[[], RunState], session: str, run: str, view: str | None = None) -> None:
        self._read, self._session, self._run, self._view = read, session, run, view
        self._last: tuple[EvidenceDocument, ...] | None = None
        self.ended = False

    def documents(self, now: datetime) -> tuple[EvidenceDocument, ...]:
        """The evidence now. While the runtime is away it is the last evidence, and stale."""
        try:
            state = self._read()
        except OSError:
            if self._last is None:
                raise
            return tuple(stale(found) for found in self._last)
        found = tuple(item for item in evidence_documents(state, self._session, self._run, now)
                      if self._view in (None, item.view))
        if not found:
            raise ResearchRefused(ResearchCode.VIEW_MISSING, Stage.VIEW, f"the run has no view {self._view}")
        self._last, self.ended = found, state.finished
        return found

    def frame(self, now: datetime, width: int) -> tuple[StyledLine, ...]:
        lines: list[StyledLine] = []
        for found in self.documents(now):
            lines.extend((*terminal_lines(found, max(24, width)), StyledLine("")))
        return tuple(lines[:-1])
