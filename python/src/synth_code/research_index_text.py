"""What a person reads about an Index Lite search, and about a source that cannot be shown.

"No match" means that nothing was found. "Changed" means that a found source was edited since, and
"Moved" that its text is still there on another line. Each needs a different next step.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from .index_target import SourceKind, shown_name

if TYPE_CHECKING:
    from .research_lite import EvidenceState, IndexHit

__all__ = ["NO_MATCH", "about_hits", "count", "exact_place", "hit_details", "mark", "not_shown", "place", "shows"]

NO_MATCH = ("No match", "No shared file has any of these words")
_ONLY_WEAK = "These sources share only a few words with the question"

_NOT_SHOWN: Mapping[str, str] = {
    "changed": "Edited after the search",
    "missing": "This source is no longer there",
    "withdrawn": "No longer shared with Index",
    "inaccessible": "This source cannot be opened",
}


def _file_line(ref: str, line: int) -> int:
    """LINE, or 0 for a record or a rollout: a person cannot go to a line of those."""
    return line if ref.startswith(f"{SourceKind.FILE}:") else 0


def place(ref: str, line: int) -> str:
    """Name a citation the way a person finds it: `notes/rl.md:12`."""
    return f"{shown_name(ref)}:{line}" if _file_line(ref, line) else shown_name(ref)


def exact_place(ref: str, line: int) -> str:
    """Name an opened source, and the line that its text starts at."""
    return f"{shown_name(ref)} · line {line}" if _file_line(ref, line) else shown_name(ref)


def not_shown(state: str, moved_to: int = 0) -> str:
    """Say why an opened source has no text. Every state but `verified` has a reason."""
    return f"The text that was found is now on line {moved_to}" if state == "moved" else _NOT_SHOWN[state]


def shows(part: str) -> str:
    """Name the part of a source that a text is from, so an idea does not read as a finding."""
    return f"Shows: {part}" if part else ""


def mark(hit: IndexHit, stale: Mapping[str, EvidenceState]) -> str:
    """What ends a result's line, one state at most: its file changed, or it shares little with the question. A hit is not an answer."""
    if hit.ref in stale:
        return stale[hit.ref].label
    return "Weak match" if hit.weak else ""


def about_hits(hits: Sequence[IndexHit]) -> str:
    """Say it once when no source is a good match. Index Lite notes it under the same condition."""
    return _ONLY_WEAK if hits and all(hit.weak for hit in hits) else ""


def hit_details(hit: IndexHit) -> tuple[str, ...]:
    """The text that was found, with its line in a file, the part it is from, and the words of the question that the source lacks."""
    excerpt = " ".join(hit.excerpt.split())
    at = f"Line {hit.line} · " if _file_line(hit.ref, hit.line) and excerpt else ""
    lacks = f"Not in this source: {', '.join(hit.missing)}" if hit.missing else ""
    return tuple(text for text in (f"{at}{excerpt}", shows(hit.shows), lacks) if text)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"
