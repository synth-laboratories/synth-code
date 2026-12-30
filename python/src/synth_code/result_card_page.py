"""`/results`: the cards of connected tools by number, one of them whole, and what a person can do on it."""
from __future__ import annotations

from collections.abc import Sequence

from .client import Client
from .result_cards import Card, Fields, Items, Table, Words, perform, read_cards

__all__ = ["page"]

_EXPECTED = "Expected /results [NUMBER [open SOURCE|cancel|check|read|price]]"


def page(client: Client, words: Sequence[str]) -> str:
    if client.viewer is not None:
        raise ValueError("Results require the owner terminal")
    placed = read_cards(client)
    if placed is None:
        raise ValueError("The results of this run could not be read")
    cards = sorted((card for held in placed.values() for card in held), key=lambda card: card.seq or 0)
    match words:
        case []:
            lines = [f"{at} · {_first(card)}" for at, card in enumerate(cards, 1)]
            return "\n".join([f"Results · {len(cards)}", *lines])
        case [at]:
            return _whole(_chosen(cards, at))
        case [at, "open", mark]:
            return _open(client, _chosen(cards, at), mark)
        case [at, act]:
            return _act(client, _chosen(cards, at), act)
    raise ValueError(_EXPECTED)


def _chosen(cards: Sequence[Card], at: str) -> Card:
    if not (at.isascii() and at.isdigit() and len(at) <= 3):
        raise ValueError(_EXPECTED)
    if not 1 <= int(at) <= len(cards):
        raise ValueError(f"No result {at}: there are {len(cards)}")
    return cards[int(at) - 1]


def _first(card: Card) -> str:
    return " · ".join(filter(None, (card.name, card.word, *card.facts)))


def _open(client: Client, card: Card, mark: str) -> str:
    """The text of a source. What was read already opens at once; anything else waits on its approval card."""
    item = next((one for block in card.blocks if isinstance(block, Items) for one in block.items if one.mark == mark), None)
    if item is None:
        raise ValueError(f"No source {mark} on this result")
    if item.body:
        return f"[{item.mark}] {item.title} · {item.note}\n\n{item.body}"
    if item.act is None:
        return f"[{item.mark}] {item.title} · {item.note or 'No text'}"
    return _act(client, card, item.act.id)


def _act(client: Client, card: Card, act: str) -> str:
    offered = card.find(act)
    if offered is None:
        raise ValueError(f"This result has no {act}")
    return offered.label if perform(client, card.id, act) else f"{offered.label} · Waiting for your approval"


def _whole(card: Card) -> str:
    lines = [_first(card)]
    for block in card.blocks:
        lines.append("")
        match block:
            case Words(text, _):
                lines.append(text)
            case Fields(rows, more):
                lines += [f"{name} · {value}" for name, value in rows] + ([f"{more} more"] if more else [])
            case Table(columns, rows, more, more_columns):
                lines += [" · ".join(columns), *(" · ".join(row) for row in rows)]
                lines += [f"{more} more"] * bool(more) + [f"{more_columns} more columns"] * bool(more_columns)
            case Items(title, items, more):
                lines.append(title)
                for item in items:
                    lines.append(" · ".join(filter(None, (f"[{item.mark}] {item.title}", item.note, item.act.label if item.act else ""))))
                    lines += [item.passage] if item.passage.strip() else []
                lines += [f"{more} more"] if more else []
    if card.acts:
        lines += ["", " · ".join(act.label for act in card.acts)]
    return "\n".join(lines)
