"""The evidence a layout keeps: what the panels follow, and what a pinned panel stays on.

A layout file holds a reference, never the evidence. The evidence store decides again on every use whether
that reference still opens in this project, so a deleted or changed source shows nothing.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .companion import evidence, panels
from .companion.state import Session
from .companion.storage import canonical
from .limits import LIMITS

__all__ = ["Kept", "Shown", "decode_kept", "forget", "opens", "pin", "pins", "release", "select", "selected", "settle"]

_Scalar = str | int


@dataclass(frozen=True, slots=True)
class Kept:
    """One reference as the evidence store wrote it, and the case that was selected in it."""

    ref: tuple[tuple[str, _Scalar], ...]
    case: str | None = None

    @classmethod
    def of(cls, ref: Mapping[str, _Scalar], case: str | None) -> Kept:
        return cls(tuple(sorted(ref.items())), case)

    def to_json(self) -> dict[str, object]:
        return {"ref": dict(self.ref)} | ({} if self.case is None else {"case": self.case})


class Shown(StrEnum):
    """What applying a layout does about one reference it keeps."""

    NONE = "none"  # the layout keeps none
    ALREADY = "already"
    SHOW = "show"
    KEEP_OWN = "keep_own"  # the person chose other evidence, and keeps it
    UNAVAILABLE = "unavailable"  # deleted, changed, or of another project


def decode_kept(value: object) -> Kept:
    """Strict: a flat reference of short words and numbers. Raises ValueError with the reason."""
    if not isinstance(value, dict) or not {"ref"} <= set(value) <= {"ref", "case"}:
        raise ValueError("takes ref, and case")
    ref, case = value["ref"], value.get("case")
    if (not isinstance(ref, dict) or not ref or not all(type(v) in (str, int) for v in ref.values())
            or len(canonical(ref)) > LIMITS.rex_layout_ref_bytes):
        raise ValueError("ref is not a reference")
    if "case" in value and (type(case) is not str or not 0 < len(case) <= LIMITS.rex_action_value_chars):
        raise ValueError("case is not a case")
    return Kept.of(ref, case)


def _comparison(ref: object, case: str | None) -> Kept | None:
    """Only a comparison is kept: a search result belongs to its query, which a layout does not hold."""
    return Kept.of(ref, case) if isinstance(ref, dict) and ref.get("authority") == "comparison" else None


def selected(session: Session) -> Kept | None:
    """The comparison that following panels show in this turn."""
    head, data = session.snapshot()
    row = data.get("selected", {})
    return _comparison(row.get("ref"), data.get("case")) if row.get("epoch") == head.epoch else None


def pins(session: Session) -> dict[str, Kept]:
    _, data = session.snapshot()
    found = {name: _comparison(row["pin"].get("ref"), row["pin"].get("case"))
             for name, row in data.get("blocks", {}).items() if "pin" in row}
    return {name: kept for name, kept in found.items() if kept is not None}


def opens(session: Session, kept: Kept) -> bool:
    try:
        content = evidence.open_ref(session.local, dict(kept.ref))
    except (ValueError, OSError):
        return False
    return kept.case is None or any(row["id"] == kept.case for row in content["comparison"]["rows"])


def settle(session: Session, kept: Kept | None, now: Kept | None, made: Kept | None) -> Shown:
    """What to do about one reference. ``made`` is what a layout chose here before; anything else is the person's."""
    if kept is None:
        return Shown.NONE
    if now == kept:
        return Shown.ALREADY if opens(session, kept) else Shown.UNAVAILABLE
    if now is not None and now != made and opens(session, now):
        return Shown.KEEP_OWN
    return Shown.SHOW if opens(session, kept) else Shown.UNAVAILABLE


def _apply(session: Session, change) -> None:
    session.apply(change, expected=session.snapshot()[0].epoch)


def select(session: Session, kept: Kept) -> None:
    evidence.show(session, dict(kept.ref))
    if kept.case is not None:
        _apply(session, lambda data, _head, _now: data.update(case=kept.case))


def forget(session: Session, made: Kept) -> bool:
    """Take back a selection that a layout made. One the person changed since stays."""
    if selected(session) != made:
        return False

    def clear(data, _head, _now):
        del data["selected"]
        data.pop("case", None)
    _apply(session, clear)
    return True


def pin(session: Session, name: str, kept: Kept) -> None:
    panels.pin_on(session, name, dict(kept.ref), kept.case)


def release(session: Session, name: str, made: Kept) -> bool:
    """Let a panel follow again that a layout pinned. A pin the person changed since stays."""
    if pins(session).get(name) != made:
        return False

    def follow(data, _head, _now):
        del data["blocks"][name]["pin"]
    _apply(session, follow)
    return True
