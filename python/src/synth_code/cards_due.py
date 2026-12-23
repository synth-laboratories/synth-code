"""Proposals whose card is still being read: the talk waits for the card and shows no row in its place."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .renderer_events import EventKind


def changes_cards(kind: str) -> bool:
    """Every effect lifecycle step re-syncs the card queue, not just proposals and decisions.

    A sync that lands between `approve` and `execute` still sees the effect pending (phase
    `approved`); only a later lifecycle event (dispatching/succeeded/settled/...) or the turn's
    end can retract that card, so those must re-sync too.
    """
    return kind.startswith(("effect.", "approval.")) or kind == "turn.finished"


@dataclass(slots=True)
class CardsDue:
    """The proposals to wait for. The next complete reading of the cards, or its failure, ends the wait."""

    effects: frozenset[str] = frozenset()

    def expect(self, events: Iterable[Mapping[str, object]]) -> None:
        for event in events:
            data = event.get("payload")
            effect = data.get("effect") if isinstance(data, Mapping) else None
            if event.get("kind") == EventKind.EFFECT_PROPOSED and isinstance(effect, str):
                self.effects |= {effect}
