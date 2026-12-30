"""One pill, as the terminal, Rex and the Mac app show it: an id and one line of text.

An agent's pill (the `ui` tool's action `pill`) is that and no more. A panel that the person keeps as a pill also has a
face, which is data: a name, a state of a closed list, and one number with its unit or one time. Its text says the same,
so a reader that knows only text shows it too. This module does no I/O.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final, TypeAlias

from .block_text import plain_line
from .cells import graphemes
from .limits import LIMITS

__all__ = [
    "OnScreen",
    "PillFace",
    "PillItem",
    "PillMalformed",
    "PillOf",
    "PillPlace",
    "PillState",
    "face_text",
    "place_from",
    "place_json",
    "place_text",
    "short_name",
    "utc_time",
]


class PillMalformed(ValueError):
    """A face or a place does not have the fields of its kind."""


class PillState(StrEnum):
    RUNNING = "running"
    WAITING = "waiting"
    NEEDS_YOU = "needs_you"
    DONE = "done"
    FAILED = "failed"
    STALE = "stale"


class PillOf(StrEnum):
    """What a kept pill stands for when that is no drawn panel. The Mac app has the same list."""

    VIEW = "view"
    AUTOMATION = "automation"
    PANEL = "panel"  # A comparison, question, search result or script panel (`companion/panels.py`).


# The Mac app has the same words (macos/SideAngel/PanelPill.swift).
_WORDS: Final = {
    PillState.RUNNING: "Running", PillState.WAITING: "Waiting", PillState.NEEDS_YOU: "Needs you",
    PillState.DONE: "Done", PillState.FAILED: "Failed", PillState.STALE: "Stale",
}


@dataclass(frozen=True, slots=True)
class PillFace:
    """`value` with its `unit`, or `since`, or neither. Never both."""

    name: str
    state: PillState
    value: float | int | None = None
    unit: str = ""
    since: datetime | None = None

    def __post_init__(self) -> None:
        if self.value is not None and self.since is not None:
            raise PillMalformed("pill shows value or since, not both")
        if self.unit and self.value is None:
            raise PillMalformed("pill.unit needs pill.value")

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "state": self.state.value, "value": self.value, "unit": self.unit,
                "since": None if self.since is None else self.since.isoformat().replace("+00:00", "Z")}

    @classmethod
    def decode(cls, raw: object) -> PillFace:
        """Read back what `to_json` stored."""
        match raw:
            case {"name": str(name), "state": str(state), "value": int() | float() | None as value, "unit": str(unit),
                  "since": str() | None as since, **rest} if not rest and type(value) is not bool:
                if (not _line(name, LIMITS.pill_name_bytes) or unit and not _line(unit, LIMITS.block_unit_bytes)
                        or value is not None and not abs(value) <= LIMITS.block_cell_number_max
                        or state not in tuple(PillState)):
                    raise PillMalformed("a saved pill has a bad field")
                return cls(name, PillState(state), value, unit, None if since is None else utc_time(since))
        raise PillMalformed("a saved pill has the wrong fields")


def _line(text: str, most: int) -> bool:
    return text.strip() != "" and plain_line(text) and len(text.encode()) <= most


def utc_time(text: str) -> datetime:
    """`2026-01-31T10:00:00Z`. A time without its zone is refused: it would be read as another moment elsewhere."""
    try:
        if text.endswith("Z"):
            return datetime.fromisoformat(text)
    except ValueError:
        pass
    raise PillMalformed("pill.since takes a UTC time such as 2026-01-31T10:00:00Z")


def short_name(title: str) -> str:
    """TITLE within the room of a name. It ends at a whole character."""
    if len(title.encode()) <= LIMITS.pill_name_bytes:
        return title
    kept, room = "", LIMITS.pill_name_bytes - len("…".encode())
    for piece, _ in graphemes(title):
        if len((kept + piece).encode()) > room:
            break
        kept += piece
    return kept.rstrip() + "…"


def _lasted(since: datetime, now: datetime) -> str:
    """How long ago, in the largest whole unit. The Mac app rounds the same way."""
    minutes = max(0, int((now - since).total_seconds()) // 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h" if minutes < 24 * 60 else f"{minutes // (24 * 60)} d"


def face_text(face: PillFace, now: datetime) -> str:
    """`Proof 3 · Running · 12 min`, as the terminal and Rex print it."""
    if face.value is not None:
        amount = f"{face.value:,.6g} {face.unit}".rstrip()
    else:
        amount = "" if face.since is None else _lasted(face.since, now)
    return " · ".join(filter(None, (face.name, _WORDS[face.state], amount)))


@dataclass(frozen=True, slots=True)
class OnScreen:
    """Over other apps. X and Y are the pill's upper left corner as a share of the room it can move in."""

    display: str
    x: float
    y: float

    def __post_init__(self) -> None:
        if not _line(self.display, LIMITS.pill_display_bytes):
            raise PillMalformed("a pill's display has a name")
        if not all(math.isfinite(at) and 0 <= at <= 1 for at in (self.x, self.y)):
            raise PillMalformed("a pill's place is a share from 0 to 1")


# None is the row in the app's window. The record keeps the display's name while that display is away.
PillPlace: TypeAlias = OnScreen | None


def place_json(place: OnScreen) -> dict[str, object]:
    return {"display": place.display, "x": place.x, "y": place.y}


def place_from(raw: object) -> PillPlace:
    match raw:
        case None:
            return None
        case {"display": str(display), "x": int() | float() as x, "y": int() | float() as y, **rest} if not rest:
            return OnScreen(display, float(x), float(y))
    raise PillMalformed("a pill's place has display, x and y")



def place_text(raw: object) -> PillPlace:
    """The place in the app's own message: JSON text, or nothing for the row in the window."""
    if raw is None:
        return None
    try:
        return place_from(json.loads(raw) if isinstance(raw, str) else raw)
    except json.JSONDecodeError as error:
        raise PillMalformed(f"a pill's place is not JSON: {error}") from error


@dataclass(frozen=True, slots=True)
class PillItem:
    """One entry of `pills` in the published document. `panel` is what a click opens: a surface, or with `of` one of
    those things, by its kind and id."""

    id: str
    text: str
    face: PillFace | None = None
    panel: str | None = None
    place: PillPlace = None
    of: PillOf | None = None

    def to_json(self) -> dict[str, object]:
        richer = {"face": None if self.face is None else self.face.to_json(), "panel": self.panel,
                  "place": None if self.place is None else place_json(self.place),
                  "of": None if self.of is None else self.of.value}
        return {"id": self.id, "text": self.text, **{name: value for name, value in richer.items() if value is not None}}

    @classmethod
    def decode(cls, raw: object) -> PillItem:
        match raw:
            case {"id": str(name), "text": str(text), **rest} if rest.keys() <= {"face", "panel", "place", "of"}:
                panel, of = rest.get("panel"), rest.get("of")
                if (panel is None or isinstance(panel, str)) and (of is None or of in tuple(PillOf) and panel):
                    return cls(name, text, PillFace.decode(rest["face"]) if "face" in rest else None, panel,
                               place_from(rest.get("place")), None if of is None else PillOf(of))
        raise PillMalformed("a pill has id and text, and may have face, panel, place and of")
