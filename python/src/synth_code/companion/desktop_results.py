"""The cards of connected tools on the desktop wire: each on the row of the call that made it."""
from __future__ import annotations

from collections.abc import Collection, Mapping

from ..client import Client
from ..result_cards import ResultCards, StepKey, perform, read_cards
from .desktop_inline import Item, stand_on

__all__ = ["act", "attach_results"]


def attach_results(client: Client, items: list[Item], calls: Mapping[StepKey, Item], live: Collection[Item]) -> None:
    """Put `results` on the rows of CALLS that are among ITEMS. A client that cannot read them shows the rows alone."""
    if not items:
        return
    placed: ResultCards = read_cards(client) or {}
    for row, card in stand_on(items, {key: [(card.seq, card) for card in cards] for key, cards in placed.items()}, calls, live):
        row.setdefault("results", []).append(card.to_wire())


def act(client: Client, args: Mapping[str, object]) -> dict[str, object]:
    match args:
        case {"epoch": _, "card": str(card), "act": str(name), **rest} if not rest:
            return {"card": card, "act": name, "sent": perform(client, card, name)}
    raise ValueError("invalid_arguments")
