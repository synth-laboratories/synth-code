"""What a block of a page holds beside words: code, a table or an image, in ordinary Markdown.

The one reader of these forms. The text is never rewritten here. A view gets places in the text, so what it draws is what
was typed, and a part that is cut says how much there is.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from itertools import accumulate, pairwise
from typing import Any, Final
from urllib.parse import unquote

from .limits import LIMITS

__all__ = (
    "Align", "Code", "Fence", "Image", "ImageRefusal", "Part", "PartKind", "Span", "Table", "Words", "code_spans",
    "holds_blocks", "in_fence", "is_table_start", "open_fence", "page_parts", "parts_wire", "refused_path",
)


class PartKind(StrEnum):
    WORDS = "words"
    CODE = "code"
    TABLE = "table"
    IMAGE = "image"


class Align(StrEnum):
    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"


class ImageRefusal(StrEnum):
    """Why an image is not drawn, in the words a person reads in its place."""

    REMOTE = "Remote image not loaded"
    OUTSIDE = "Outside the project"
    UNAVAILABLE = "File not available"
    FORMAT = "Not a PNG or JPEG image"
    BYTES = f"Larger than {LIMITS.notebook_page_blocks_image_bytes // 1_000_000} MB"
    PIXELS = f"More than {LIMITS.notebook_page_blocks_image_pixels // 1_000_000} megapixels"


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int

    def of(self, text: str) -> str:
        return text[self.start : self.end]


@dataclass(frozen=True, slots=True)
class Words:
    span: Span


@dataclass(frozen=True, slots=True)
class Code:
    span: Span
    language: str
    # The code alone, without its fences.
    code: Span


@dataclass(frozen=True, slots=True)
class Table:
    span: Span
    align: tuple[Align, ...]
    # The first row is the head. Every row has as many cells as `align`.
    rows: tuple[tuple[Span, ...], ...]


@dataclass(frozen=True, slots=True)
class Image:
    span: Span
    alt: str
    path: str
    # Known from the words alone. The file is looked at only when it is drawn.
    refusal: ImageRefusal | None


Part = Words | Code | Table | Image


@dataclass(frozen=True, slots=True)
class Fence:
    mark: str
    size: int
    language: str

    def closed_at(self, line: str) -> int | None:
        """Where the closing fence starts in LINE. Roam puts it right after the last line of the code."""
        body = line.rstrip()
        start = len(body.rstrip(self.mark))
        if len(body) - start < self.size:
            return None
        if not body[:start].strip():
            return 0
        return start if self.mark == "`" and "`" not in body[:start] else None


_FENCE: Final = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*(.*)")
_RULE: Final = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*")
_IMAGE: Final = re.compile(r"\s{0,3}!\[([^\]\n]*)\]\(\s*(?:<([^<>\n]+)>|([^()<>\n]+?))(?:\s+\"[^\"\n]*\")?\s*\)\s*")
# A bar in `[[Title|id]]` belongs to the link, and one after a backslash to the words.
_BAR: Final = re.compile(r"\\.|\[\[[^\[\]\n]*\]\]|(\|)")
_SCHEME: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:|//")


def open_fence(line: str) -> Fence | None:
    match = _FENCE.fullmatch(line)
    if match is None or match[1][0] == "`" and "`" in match[2]:
        return None
    language = match[2].split()
    return Fence(match[1][0], len(match[1]), language[0] if language else "")


def _cells(line: str, start: int) -> tuple[Span, ...]:
    bars = [match.start() for match in _BAR.finditer(line) if match[1]]
    first, last = len(line) - len(line.lstrip()), len(line.rstrip())
    edges = [first - 1, *bars, last]
    if bars and bars[0] == first:
        edges.pop(0)
    if len(bars) > 1 and bars[-1] == last - 1:
        edges.pop()
    cells = []
    for left, right in pairwise(edges):
        words = line[left + 1 : right]
        begin = left + 1 + len(words) - len(words.lstrip())
        cells.append(Span(start + begin, start + begin + len(words.strip())))
    return tuple(cells)


def is_table_start(head: str, rule: str) -> bool:
    return (
        "|" in head and "|" in rule and _RULE.fullmatch(rule) is not None
        and len(_cells(head, 0)) == len(_cells(rule, 0))
    )


def _align(cell: str) -> Align:
    if cell.endswith(":"):
        return Align.CENTER if cell.startswith(":") else Align.RIGHT
    return Align.LEFT


def refused_path(path: str) -> ImageRefusal | None:
    """Why an image cannot be at PATH, by its words alone."""
    if _SCHEME.match(path):
        return ImageRefusal.OUTSIDE if path.lower().startswith("file:") else ImageRefusal.REMOTE
    if path.startswith(("/", "~")) or "\\" in path or ".." in path.split("/") or not path.isprintable():
        return ImageRefusal.OUTSIDE
    return None


def _image(match: re.Match[str], span: Span) -> Image:
    path = unquote((match[2] or match[3]).strip()).removeprefix("./")
    return Image(span, match[1], path, refused_path(path))


def _blocks(text: str) -> Iterator[Code | Table | Image]:
    if "```" not in text and "~~~" not in text and "|" not in text and "![" not in text:
        return
    lines = text.split("\n")
    starts = [0, *accumulate(len(line) + 1 for line in lines)]
    at = 0
    while at < len(lines):
        line, start, first = lines[at], starts[at], at
        at += 1
        if (fence := open_fence(line)) is not None:
            code = Span(min(starts[at], len(text)), len(text))
            end = len(text)
            while at < len(lines):
                closed = fence.closed_at(lines[at])
                at += 1
                if closed is not None:
                    # The line end before a closing fence is not part of the code.
                    code = Span(code.start, max(code.start, starts[at - 1] + (closed or -1)))
                    end = starts[at] - 1
                    break
            yield Code(Span(start, end), fence.language, code)
        elif at < len(lines) and is_table_start(line, lines[at]):
            align = [_align(cell.of(text)) for cell in _cells(lines[at], starts[at])]
            rows = [_cells(line, start)]
            at += 1
            while at < len(lines) and "|" in lines[at] and open_fence(lines[at]) is None:
                rows.append(_cells(lines[at], starts[at]))
                at += 1
            # A row that is longer than the head keeps its last cells: nothing that was typed is left out.
            width = max(map(len, rows))
            align += [Align.LEFT] * (width - len(align))
            full = tuple((*row, *[Span(row[-1].end, row[-1].end)] * (width - len(row))) for row in rows)
            yield Table(Span(start, starts[at] - 1), tuple(align), full)
        elif (match := _IMAGE.fullmatch(line)) is not None:
            yield _image(match, Span(start, starts[first + 1] - 1))


def page_parts(text: str) -> tuple[Part, ...]:
    """TEXT in the order it is read. The line end between two parts belongs to neither."""
    parts: list[Part] = []
    at = 0
    for block in _blocks(text):
        if text[at : block.span.start].strip():
            parts.append(Words(Span(at, block.span.start - 1)))
        parts.append(block)
        at = block.span.end + 1
    if at < len(text) and text[at:].strip() or not parts:
        parts.append(Words(Span(at, len(text))))
    return tuple(parts)


def holds_blocks(text: str) -> bool:
    return next(_blocks(text), None) is not None


def code_spans(text: str) -> tuple[Span, ...]:
    """The fenced code of TEXT, where a link or a tag is only a piece of code."""
    if "```" not in text and "~~~" not in text:
        return ()
    return tuple(block.code for block in _blocks(text) if isinstance(block, Code))


def in_fence(spans: tuple[Span, ...], position: int) -> bool:
    return any(span.start <= position < span.end for span in spans)


def _cut(text: str, span: Span) -> tuple[int, int, int]:
    """The end of the lines that are drawn, how many those are, and how many there are."""
    lines = span.of(text).split("\n")
    shown = min(len(lines), LIMITS.notebook_page_blocks_code_lines)
    return span.start + sum(map(len, lines[:shown])) + shown - 1, shown, len(lines)


def _limited(shown: int, total: int, unit: str) -> dict[str, str]:
    return {"limited": f"{shown:,} of {total:,} {unit}"} if shown < total else {}


def _wire(text: str, part: Part) -> dict[str, Any]:
    if isinstance(part, Words):
        return {"kind": PartKind.WORDS}
    if isinstance(part, Code):
        end, shown, total = _cut(text, part.code)
        return {
            "kind": PartKind.CODE, "language": part.language, "from": part.code.start, "to": end,
            **_limited(shown, total, "lines"),
        }
    if isinstance(part, Image):
        return {
            "kind": PartKind.IMAGE, "alt": part.alt, "path": part.path,
            "refusal": None if part.refusal is None else part.refusal.value,
        }
    rows = part.rows[: LIMITS.notebook_page_blocks_table_rows + 1]
    return {
        "kind": PartKind.TABLE, "align": list(part.align),
        "rows": [[[cell.start, cell.end] for cell in row] for row in rows],
        **_limited(len(rows) - 1, len(part.rows) - 1, "rows"),
    }


def parts_wire(text: str) -> list[dict[str, Any]] | None:
    """The parts of TEXT for a view, which counts characters in UTF-16. None when it holds words only."""
    if not holds_blocks(text):
        return None
    sizes = (1 if ord(character) < 0x10000 else 2 for character in text)
    place = range(len(text) + 1) if text.isascii() else [0, *accumulate(sizes)]
    rows = []
    for part in page_parts(text):
        row = {**_wire(text, part), "start": place[part.span.start], "end": place[part.span.end]}
        if isinstance(part, Code):
            row |= {"from": place[row["from"]], "to": place[row["to"]]}
        if isinstance(part, Table):
            row["rows"] = [[[place[start], place[end]] for start, end in cells] for cells in row["rows"]]
        rows.append(row)
    return rows
