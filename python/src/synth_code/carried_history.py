"""The rows of a forked thread that come from the thread it was forked from."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

__all__ = ["CarriedRow", "carried_row", "forked_words"]


class _Speaker(StrEnum):
    OWNER = "owner"
    WAKE = "wake"
    EVENT = "event"
    CORE = "core"


class CarriedRow(NamedTuple):
    style: str
    speaker: str
    text: str


def carried_row(payload: Mapping[str, object]) -> CarriedRow | None:
    """What a person reads of one carried side; `None` for an engine event, which has no words of its own."""
    speaker, text = _Speaker(payload["speaker"]), payload.get("text")
    if speaker is _Speaker.EVENT:
        return None
    if speaker is _Speaker.CORE:
        if isinstance(text, str):
            return CarriedRow("core", "Agent", text)
        return CarriedRow("status", "", "Stopped" if payload["outcome"] == "cancelled" else "No answer")
    if not isinstance(text, str):
        raise TypeError("carried_question_without_text")
    return CarriedRow("user", "You", text) if speaker is _Speaker.OWNER else CarriedRow("status", "Wake", text)


def forked_words(payload: Mapping[str, object]) -> str:
    """The line below the carried part."""
    transfer = payload.get("transfer")
    if isinstance(transfer, Mapping):
        return f"Moved from {Path(transfer['workspace']).name} · {payload['source']}"
    stayed = " · the running answer stayed there" if payload["unfinished"] else ""
    return f"Forked from {payload['source']}{stayed}"
