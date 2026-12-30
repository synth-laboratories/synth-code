"""The message that names a thread: the first one that a person wrote to an agent of it."""

from __future__ import annotations

from collections.abc import Collection, Mapping

from ..history_wire import shown_input
from ..limits import LIMITS

__all__ = ("OPENING_KIND", "opening_text", "opens")

OPENING_KIND = "input.received"


def opens(payload: Mapping, recipients: Collection[str]) -> bool:
    """Whether an `OPENING_KIND` event with PAYLOAD names its thread. A side message of an agent never does."""
    return payload.get("from") == "owner" and payload.get("target") in recipients


def opening_text(payload: Mapping) -> str:
    return shown_input(payload)[:LIMITS.thread_opening_chars_max]
