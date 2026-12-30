"""What each kind of box reaches, and how strong the person takes it to be (SUB-1530).

A kind is where an action runs: Seatbelt or Bubblewrap for a command on this computer, Docker for a session in a box,
a remote host for a remote job. The facts are ours (`schema/box_kinds.json`). The strength has a default, and the
person may give another. A rating changes what cards say; no permission follows from it.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Final

from . import owner_file
from .off_limits import own_folders
from .plain_file import canonical, decode, read

__all__ = ("LIST", "BoxKind", "RatingRefused", "Strength", "card_line", "kinds", "listing", "of_commands", "rate")

LIST: Final = "box-ratings.json"
_SCHEMA: Final = "synth.box-kinds.v1"
_RATINGS: Final = "synth-box-ratings/v1"


class RatingRefused(ValueError):
    """The rating cannot be read or made."""


class Strength(StrEnum):
    WEAK = "weak"
    FAIR = "fair"
    STRONG = "strong"


@dataclass(frozen=True, slots=True)
class BoxKind:
    id: str
    name: str
    strength: Strength
    card: str  # what it reaches, in the one row that a card has for it
    files: str
    network: str
    keys: str
    source: str
    review_by: date
    rated: bool = False  # by the person

    @property
    def title(self) -> str:
        return f"{self.name} · {self.strength}" + (", as you rated it" if self.rated else "")


@cache
def _defaults() -> Mapping[str, BoxKind]:
    document = json.loads(files("synth_code").joinpath("schema/box_kinds.json").read_text("utf-8"))
    if document["schema"] != _SCHEMA:
        raise ValueError(f"box_kinds_schema: {document['schema']}")
    return {raw["id"]: BoxKind(**raw | {"strength": Strength(raw["strength"]), "review_by": date.fromisoformat(raw["review_by"])})
            for raw in document["kinds"]}


def _folder() -> Path:
    return own_folders(Path.home(), os.environ)[0]


def _parsed(raw: bytes | None) -> dict[str, Strength]:
    if raw is None:
        return {}
    try:
        document = decode(raw)
        if document["schema"] != _RATINGS or set(document) != {"schema", "ratings"} or not set(document["ratings"]) <= set(_defaults()):
            raise ValueError("fields")
        return {kind: Strength(strength) for kind, strength in document["ratings"].items()}
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise RatingRefused(f"Your ratings of boxes cannot be read · {_folder() / LIST}") from error


def kinds() -> Mapping[str, BoxKind]:
    """Every kind, with the person's rating where there is one. Raises RatingRefused."""
    own = _parsed(read(_folder() / LIST))
    return {id: replace(kind, strength=own[id], rated=True) if id in own else kind for id, kind in _defaults().items()}


def of_commands() -> str:
    """The kind that a command on this computer runs in."""
    return "seatbelt" if sys.platform == "darwin" else "bubblewrap"


def card_line(id: str, reach: str | None = None) -> str:
    """`Box: Mac sandbox · fair · reads …`, on the card of an action. REACH is said of an action that reaches less than its
    kind of box lets through. An unreadable rating counts as weak."""
    try:
        kind = kinds()[id]
        title = kind.title
    except (RatingRefused, OSError):
        kind = _defaults()[id]
        title = f"{kind.name} · weak, because your ratings cannot be read"
    return f"Box: {title} · {reach or kind.card}"


def listing() -> str:
    lines = []
    for kind in kinds().values():
        lines += [kind.title, f"  Files · {kind.files}", f"  Network · {kind.network}", f"  Keys · {kind.keys}"]
        if kind.review_by <= datetime.now(UTC).date():
            lines.append("  These facts are due for a new check")
    return "\n".join((*lines, "Rate one with /box rate KIND weak|fair|strong. Cards show it; it allows nothing by itself"))


def rate(id: str, strength: str) -> str:
    """Keep the person's rating of one kind."""
    if id not in _defaults() or strength not in tuple(Strength):
        raise RatingRefused(f"Usage: /box rate {'|'.join(_defaults())} {'|'.join(Strength)}")
    folder = _folder()
    with owner_file.exclusive(folder, LIST):
        before = read(folder / LIST)
        own = _parsed(before) | {id: Strength(strength)}
        if own[id] is _defaults()[id].strength:
            del own[id]
        owner_file.replace(folder / LIST, before, canonical({"schema": _RATINGS, "ratings": own}) if own else None)
    return kinds()[id].title
