"""What a person agrees to with the card of a swarm, in lines: the same in the terminal and in the app.

It reads the card alone and needs none of the modules that run swarms.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

__all__ = ("NO_TERMS", "swarm_card", "swarm_terms")

NO_TERMS = "This card does not say who pays or how much. It starts nothing."


def swarm_card(content: str) -> Mapping[str, Any] | None:
    """The swarm's card in the content of a `swarm_launch` request; None unless it names every term."""
    try:
        card = json.loads(content)["card"]
        swarm_terms(card)
    except (json.JSONDecodeError, KeyError, RecursionError, TypeError, ValueError):
        return None
    return card


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError("a term of the card is no text")
    return value


def _count(value: object) -> str:
    if type(value) is not int or value < 1:
        raise TypeError("a term of the card is no number")
    return str(value)


def _row(name: str, words: str) -> list[str]:
    first, *more = words.splitlines()
    return [f"{name:14s}{first}", *(f"{'':14s}{line}" for line in more)]


def swarm_terms(card: Mapping[str, Any]) -> list[str]:
    """The lines of CARD, whole: nothing that it binds and a person would want to know is cut."""
    caps, reach, seconds = card["caps"], card["reach"], card["caps"]["wall_seconds"]
    if type(seconds) not in (int, float) or not seconds > 0:
        raise TypeError("the longest time is no number")
    longest = f"{seconds / 60:g} min" if seconds >= 60 else f"{seconds:g} s"
    parts = [_text(part) for part in (*card["tasks"], *card["strategies"])]
    rows = [
        ("Account", _text(card["payer"]["label"])),
        ("Model", _text(card["model"])),
        ("Workers", _count(caps["workers"])),
        ("Most calls", _count(caps["calls"])),
        ("Longest time", longest),
        ("Highest price", _text(card["highest_price"])),
        ("Harness", _text(card["harness"])),
        ("Goal", _text(card["goal"])),
        *(("Part", part) for part in parts),
        ("Reads", _text(reach["reads"])),
        ("Writes", _text(reach["writes"])),
        ("Network", _text(reach["network"])),
        ("Questions", _text(card["questions"])),
    ]
    return [line for name, words in rows for line in _row(name, words)]
