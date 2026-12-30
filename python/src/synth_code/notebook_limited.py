"""What a limit left out, said where it cuts: to a person as `limited`, to a model as a sentence."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar

__all__ = ("Limited", "Part", "cut_lines", "cut_text", "first", "last", "limited_wire")

_T = TypeVar("_T")


class Part(StrEnum):
    """What there was more of. The value is also its name in a sentence for a model."""

    ASSUMPTIONS = "assumptions"
    CONTEXT_ITEMS = "context items"
    EARLIER_TURNS = "earlier turns"
    ERRORS = "errors"
    EVIDENCE = "evidence pins"
    GRANTS = "grants"
    LINKED_NOTES = "linked notes"
    LINKS = "links"
    NOTES = "notes"
    ORPHANS = "orphans"
    PROJECT_FILES = "project files"
    RESULTS = "results"
    SECTIONS = "sections"
    STALE_ITEMS = "stale items"
    THREADS = "threads"
    UNBACKED_CLAIMS = "unbacked claims"
    VALUES = "values"


@dataclass(frozen=True, slots=True)
class Limited:
    part: Part
    shown: int
    total: int

    def wire(self) -> dict[str, str | int]:
        return {"part": self.part.value, "shown": self.shown, "total": self.total}

    def sentence(self) -> str:
        return f"[Only {self.shown} of {self.total} {self.part.value} are included.]"


def first(items: Sequence[_T], maximum: int, part: Part) -> tuple[Sequence[_T], Limited | None]:
    return items[:maximum], Limited(part, maximum, len(items)) if len(items) > maximum else None


def last(items: Sequence[_T], maximum: int, part: Part) -> tuple[Sequence[_T], Limited | None]:
    return items[-maximum:], Limited(part, maximum, len(items)) if len(items) > maximum else None


def limited_wire(found: Iterable[Limited | None]) -> list[dict[str, str | int]]:
    return [limited.wire() for limited in dict.fromkeys(found) if limited is not None]


def cut_lines(lines: Sequence[str], maximum: int) -> list[str]:
    """The first lines; the last of them counts the ones that are missing."""
    return list(lines) if len(lines) <= maximum else [*lines[: maximum - 1], f"… {len(lines) - maximum + 1} more lines"]


def cut_text(text: str, maximum: int) -> str:
    """A label or a record. Its last character is an ellipsis when something is missing."""
    return text if len(text) <= maximum else text[: maximum - 1].rstrip() + "…"
