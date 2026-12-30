"""Whose act a notebook record is. The app is the owner's own hand; a command says only what it was told.

Nothing that a command can see proves that a person runs it: a program can open a terminal of its own.
So a release and the address of a key are confirmed in the app, and a name given to a command stays unverified.
"""

from __future__ import annotations

__all__ = ("NOT_RECORDED", "OWNER", "is_owner", "is_unverified", "recorded_name", "unverified")

OWNER, NOT_RECORDED = "Owner", "Not recorded"
_UNVERIFIED = " (unverified)"


def is_owner(name: str) -> bool:
    return name.strip().casefold() == OWNER.casefold()


def unverified(given: object) -> object:
    """The name to record for a command that was told GIVEN. A value that is no name is left for its own check."""
    if given is None:
        return NOT_RECORDED
    return f"{given.strip().removesuffix(_UNVERIFIED)}{_UNVERIFIED}" if isinstance(given, str) and given.strip() else given


def is_unverified(name: str) -> bool:
    return name == NOT_RECORDED or name.endswith(_UNVERIFIED)


def recorded_name(given: object) -> str:
    """The name of an act in the app. Only a command says that nobody was recorded; no other name is taken."""
    return NOT_RECORDED if given == NOT_RECORDED else OWNER
