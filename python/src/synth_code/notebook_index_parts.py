"""Which text of a note may leave this machine for Synth Index. The owner names it; nothing is chosen for them."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypeAlias

__all__ = (
    "IndexBridgeError", "IndexBridgeRefusalCode", "NotePart", "Paragraphs", "Passage", "WholeNote",
    "is_whole", "note_paragraphs", "part_text", "read_part", "redacted", "selected_parts",
)


class IndexBridgeRefusalCode(StrEnum):
    """Typed fail-closed refusal codes for the Notebook Index bridge."""

    WHOLE_NOTEBOOK_REFUSED = "index_bridge_whole_notebook_refused"
    OFFLINE_REFUSED = "index_bridge_offline_refused"
    AUDIENCE_INVALID = "index_bridge_audience_invalid"
    BLOCK_NOT_FOUND = "index_bridge_block_not_found"
    PART_INVALID = "index_bridge_part_invalid"
    NOTE_CHANGED = "index_bridge_note_changed"
    CITATION_INVALID = "index_bridge_citation_invalid"
    HOST_PATH_REFUSED = "index_bridge_host_path_refused"
    STORAGE_ERROR = "index_bridge_storage_error"


class IndexBridgeError(ValueError):
    """Typed refusal raised by the Notebook Index bridge without silent fallback."""

    def __init__(self, code: IndexBridgeRefusalCode, detail: str) -> None:
        self.code = code
        super().__init__(f"{code.value}: {detail}")


@dataclass(frozen=True, slots=True)
class WholeNote:
    block_id: str


@dataclass(frozen=True, slots=True)
class Paragraphs:
    """Paragraphs of one note, counted from 1 as ``note_paragraphs`` lists them."""

    block_id: str
    numbers: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Passage:
    """Words of one note, as the owner selected them. Line breaks do not count."""

    block_id: str
    text: str


NotePart: TypeAlias = WholeNote | Paragraphs | Passage

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_BLANK_LINES_RE = re.compile(r"\n[^\S\n]*(?:\n[^\S\n]*)+")
_WILDCARDS = frozenset({"*", "all", "ALL", "notebook", "project"})
_CHOICES = frozenset({"paragraphs", "passage", "whole_note"})


def _invalid(detail: str) -> IndexBridgeError:
    return IndexBridgeError(IndexBridgeRefusalCode.PART_INVALID, detail)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def redacted(text: str) -> str:
    return _BEARER_RE.sub("Bearer <redacted>", text)


def note_paragraphs(text: str) -> tuple[str, ...]:
    """The paragraphs of a note: blank lines part them."""
    return tuple(part.strip() for part in _BLANK_LINES_RE.split(text) if part.strip())


def part_text(text: str, part: NotePart) -> str:
    """The chosen text of a note. Raises ``IndexBridgeError`` when the note does not hold it.

    A credential is removed from the note first, so that a choice cannot cut it free of the words that mark it.
    """
    clean = redacted(text).strip()
    match part:
        case WholeNote():
            return clean
        case Paragraphs(block_id, numbers):
            found = note_paragraphs(clean)
            if not numbers or not all(1 <= number <= len(found) for number in numbers):
                raise _invalid(f"note {block_id!r} has paragraphs 1 to {len(found)}")
            return "\n\n".join(found[number - 1] for number in sorted(set(numbers)))
        case Passage(block_id, words):
            passage = _one_line(words)
            if not passage or passage not in _one_line(clean):
                raise _invalid(f"note {block_id!r} does not hold this text")
            return passage


def is_whole(text: str, part: NotePart) -> bool:
    """Whether the choice is the whole note, however it was named."""
    return _one_line(part_text(text, part)) == _one_line(redacted(text))


def selected_parts(selection: Sequence[str | NotePart]) -> tuple[NotePart, ...]:
    """One part for each named note, in order. A bare id is the whole note."""
    if isinstance(selection, (str, bytes)) or not selection:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED,
            "Explicit non-empty selection_block_ids are required; whole-notebook upload is refused",
        )
    parts: dict[str, NotePart] = {}
    for item in selection:
        part = WholeNote(item.strip()) if isinstance(item, str) else item
        if not isinstance(part, WholeNote | Paragraphs | Passage) or not part.block_id:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED, "Selection block IDs must be non-empty strings"
            )
        if part.block_id in _WILDCARDS:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED,
                f"Wildcard selection {part.block_id!r} refused; select specific blocks only",
            )
        if parts.setdefault(part.block_id, part) != part:
            raise _invalid(f"note {part.block_id!r} is named twice with different text")
    return tuple(parts.values())


def read_part(raw: object) -> NotePart:
    """One part from a page: a note and exactly one of its paragraphs, a passage, or ``whole_note: true``."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("block_id"), str):
        raise _invalid("a part names its note in block_id")
    chosen: dict[str, Any] = {key: value for key, value in raw.items() if key != "block_id"}
    if len(chosen) != 1 or not chosen.keys() <= _CHOICES:
        raise _invalid(f"a part has exactly one of {', '.join(sorted(_CHOICES))}")
    block_id = raw["block_id"].strip()
    match chosen:
        case {"whole_note": True}:
            return WholeNote(block_id)
        case {"passage": str(words)}:
            return Passage(block_id, words)
        case {"paragraphs": [*numbers]} if all(type(number) is int for number in numbers):
            return Paragraphs(block_id, tuple(numbers))
    raise _invalid("paragraphs is a list of numbers, passage is text, and whole_note is true")
