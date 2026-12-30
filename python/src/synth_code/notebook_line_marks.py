"""What a line of the outline says about itself, in the text form that Roam uses: a box, `#tags` and `key::`.

One strict parser. The text is never rewritten here, so an import and an export give back what was written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

__all__ = ["LineTask", "NameSpan", "TaskState", "in_code", "line_task", "name_spans"]


class TaskState(StrEnum):
    TODO = "TODO"
    DONE = "DONE"


@dataclass(frozen=True, slots=True)
class LineTask:
    state: TaskState
    # Where the words of the line start.
    end: int


@dataclass(frozen=True, slots=True)
class NameSpan:
    """A page name that stands without brackets: the word after `#`, or the words before `::`."""

    start: int
    end: int


_TASK = re.compile(r"\{\{\[\[(TODO|DONE)\]\]\}\} ?")
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]+`", re.DOTALL)
_ADDRESS = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://\S+|\]\([^()\n]*\)")
# A number alone is the number of an issue, not a tag.
_TAG = re.compile(r"(?<![^\s(\"',;*])#((?!\d+(?![\w/.-]))\w+(?:[/.-]\w+)*)")
# `std::vector` and `x :: xs` are code: the colons follow the key at once, and a space or the end follows them.
_KEY = re.compile(r"([^\s:`\[\]{}#|$\\](?:[^\n:`\[\]{}#|$\\]{0,1022}[^\s:`\[\]{}#|$\\])?)::(?=\s|\Z)")
_KEY_LETTER = re.compile(r"[^\W\d_]")


def line_task(text: str) -> LineTask | None:
    """The box of a line. It stands before everything else, and any other spelling is text."""
    match = _TASK.match(text)
    return None if match is None else LineTask(TaskState(match.group(1)), match.end())


def in_code(text: str, position: int) -> bool:
    return any(match.start() <= position < match.end() for match in _CODE.finditer(text))


def name_spans(text: str) -> tuple[NameSpan, ...]:
    """The names of a line that lead to a page and have no brackets, in the order they stand."""
    spans = []
    if "::" in text[:1026] and (key := _KEY.match(text)) is not None and _KEY_LETTER.search(key.group(1)) is not None:
        spans.append(NameSpan(*key.span(1)))
    if "#" in text:
        closed = [match.span() for form in (_CODE, _ADDRESS) for match in form.finditer(text)]
        spans += [
            NameSpan(*match.span(1))
            for match in _TAG.finditer(text)
            if not any(start <= match.start() < end for start, end in closed)
        ]
    return tuple(spans)
