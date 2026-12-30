"""What the person keeps as a pill and the saved graph has no panel for: a live view of the conversation, an automation,
and a comparison, question, search result or script panel.

The list stands in its own file beside the graph, so a client that does not know it leaves it as it is. It holds which
thing, the place, and the last name; what the pill shows is read from the thing itself each time.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from .cells import sanitize_text
from .limits import LIMITS
from .panel_pill import PillMalformed, PillOf, PillPlace, place_from, place_json, short_name
from .surface_graph import _atomic_write_json_0600, _read_regular_json

__all__ = ["FILE", "KeptPill", "change", "read", "write"]

_LOG = logging.getLogger(__name__)
FILE: Final = "kept_pills.json"
_SCHEMA: Final = "synth.kept-pills.v1"


@dataclass(frozen=True, slots=True)
class KeptPill:
    of: PillOf
    id: str
    name: str
    place: PillPlace = None

    def __post_init__(self) -> None:
        if not self.id or not self.id.isprintable() or len(self.id.encode()) > LIMITS.kept_pill_id_bytes:
            raise PillMalformed("a kept pill has the id of its thing")
        if not self.name or not self.name.isprintable() or len(self.name.encode()) > LIMITS.pill_name_bytes:
            raise PillMalformed(f"a kept pill has a name of 1 to {LIMITS.pill_name_bytes} bytes")

    @property
    def key(self) -> str:
        """The pill's id in the published document."""
        return f"{self.of.value}:{self.id}"

    def to_json(self) -> dict[str, object]:
        return {"of": self.of.value, "id": self.id, "name": self.name,
                "place": None if self.place is None else place_json(self.place)}

    @classmethod
    def decode(cls, raw: object) -> KeptPill:
        match raw:
            case {"of": str(of), "id": str(name), "name": str(title), "place": place, **rest} if (
                    not rest and of in tuple(PillOf)):
                return cls(PillOf(of), name, title, place_from(place))
        raise PillMalformed("a kept pill has of, id, name and place")


def read(root: Path) -> tuple[KeptPill, ...]:
    """The list, or nothing when it cannot be read: a damaged one must not take the session's panels with it."""
    match _read_regular_json(root / FILE):
        case None:
            return ()
        case {"schema": schema, "pills": list(pills), **rest} if schema == _SCHEMA and not rest:
            try:
                return tuple(map(KeptPill.decode, pills))
            except PillMalformed as error:
                _LOG.warning("%s could not be read: %s", FILE, error)
                return ()
    _LOG.warning("%s is not %s", FILE, _SCHEMA)
    return ()


def write(root: Path, pills: Iterable[KeptPill]) -> None:
    _atomic_write_json_0600(root / FILE, {"schema": _SCHEMA, "pills": [pill.to_json() for pill in pills]})


def change(pills: tuple[KeptPill, ...], request: Mapping[str, object]) -> tuple[KeptPill, ...]:
    """PILLS after the person's REQUEST: keep one at a place, move it, or hide it. A new one stands last."""
    match request:
        case {"of": str(of), "id": str(name), "hide": True, **rest} if not rest and of in tuple(PillOf):
            return tuple(pill for pill in pills if (pill.of, pill.id) != (PillOf(of), name))
        case {"of": _, "id": _, "name": str(name), "place": _, **rest} if not rest:
            line = short_name(" ".join(sanitize_text(name).split())) or "Pill"
            new = KeptPill.decode({**request, "name": line})
        case _:
            raise PillMalformed("a pill is kept with of, id, name and place, or hidden with of, id and hide")
    if any(pill.key == new.key for pill in pills):
        return tuple(replace(pill, place=new.place) if pill.key == new.key else pill for pill in pills)
    if len(pills) >= LIMITS.kept_pills_max:
        raise PillMalformed(f"{LIMITS.kept_pills_max} things are kept as pills already; hide one first")
    return (*pills, new)
