"""Streaming Markdown state carried forward between deltas (SYN-6443).

A live reply only grows, so re-splitting and re-wrapping the whole text on every
delta made an open code fence O(n²): 226 ms per delta at 10k lines
(``docs/engine-v2/evidence/tui-review-20261206/r4/perf``). `LiveMarkdown` keeps the
settled boundary and the wrapped rows of completed lines, and re-reads only the
tail. Every answer equals the full computation (`settled_markdown`, `wrap_text`);
when the text stops being a plain extension of what was seen, it recomputes in full.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

from markdown_it import MarkdownIt

from .cells import sanitize_text
from .render_types import Row
from .transcript_wrap import wrap_sourced

__all__ = ["MARKDOWN_PARSER", "LiveMarkdown", "TailPart", "settled_markdown"]

_BLANK_LINE = re.compile(r"^[ \t]*\n", re.MULTILINE)
MARKDOWN_PARSER = MarkdownIt().enable("strikethrough").enable("table")
_FENCE_MARKERS = ("```", "~~~")
# Longest fence marker minus one: a marker split across deltas is still found.
_MARKER_OVERLAP = max(map(len, _FENCE_MARKERS)) - 1
# Characters `sanitize_text(..., expand_tabs=False)` rewrites; text without them is
# already sanitized, so its sanitized form grows exactly as the raw text does.
_UNSANITIZED = re.compile(r"[\x1b\r]")


def settled_markdown(text: str) -> tuple[str, str]:
    """Split after the last completed blank line outside a CommonMark fence."""
    text = sanitize_text(text, expand_tabs=False)
    boundary = _settled_boundary(text)
    return text[:boundary], text[boundary:]


def _settled_boundary(text: str) -> int:
    return _settle_scan(text)[0]


class TailPart(Enum):
    """Which width a live tail wraps to: prose is capped, code uses the whole pane."""

    PROSE = "prose"
    CODE = "code"


def _settle_scan(text: str) -> tuple[int, bool, int]:
    """The settled boundary, whether the text ends inside an open top-level fence,
    and where that fence's opening line starts (0 when there is no open fence).

    A top-level fence with no fence marker after its opening line runs to the end
    of the text: only a closing marker ends it, as no container encloses it.
    """
    blank_lines = tuple(_BLANK_LINE.finditer(text))
    if not _has_fence_marker(text):
        return (blank_lines[-1].end() if blank_lines else 0), False, 0
    # The parser knows the enclosing list/quote indentation and opener length.
    # A blank line inside a fence belongs to its token's source range.
    tokens = [
        token
        for token in MARKDOWN_PARSER.parse(text)
        if token.type == "fence" and token.map is not None
    ]
    fences = [token.map for token in tokens]
    open_fence = False
    fence_start = 0
    if tokens and tokens[-1].level == 0:
        opener_line = tokens[-1].map[0]
        opener_end = _line_end(text, opener_line)
        open_fence = opener_end <= len(text) and not _has_fence_marker(text, opener_end)
        fence_start = _line_end(text, opener_line - 1) if open_fence and opener_line else 0
    line_number = 0
    last_offset = 0
    boundary = 0
    fence_index = 0
    for blank in blank_lines:
        line_number += text.count("\n", last_offset, blank.start())
        last_offset = blank.start()
        while fence_index < len(fences) and fences[fence_index][1] <= line_number:
            fence_index += 1
        if fence_index == len(fences) or line_number < fences[fence_index][0]:
            boundary = blank.end()
    return boundary, open_fence, fence_start


def _line_end(text: str, line: int) -> int:
    """Offset just past the newline that ends 0-based `line`, or past the text."""
    offset = 0
    for _ in range(line + 1):
        newline = text.find("\n", offset)
        if newline < 0:
            return len(text) + 1
        offset = newline + 1
    return offset


def _has_fence_marker(text: str, start: int = 0) -> bool:
    return any(marker in text[start:] for marker in _FENCE_MARKERS)


@dataclass(slots=True)
class _WrappedLines:
    """Rows for the completed lines of one wrapped source, reused while it grows."""

    style: str
    width: int
    done: str = ""
    rows: tuple[Row, ...] = ()

    def wrap(self, text: str, gutter: str = "") -> tuple[Row, ...]:
        # `done` is sanitized; a text that extends it with clean characters is too.
        if not text.startswith(self.done) or _UNSANITIZED.search(text, len(self.done)):
            text = sanitize_text(text, expand_tabs=False)
            if not text.startswith(self.done):
                self.done, self.rows = "", ()
        end = text.rfind("\n") + 1
        if end > len(self.done):
            self.rows += self._rows(text, len(self.done), end - 1, gutter)
            self.done = text[:end]
        return self.rows + self._rows(text, end, len(text), gutter)

    def _rows(self, text: str, start: int, end: int, gutter: str) -> tuple[Row, ...]:
        """Rows of `text[start:end]`; `gutter` leads the whole text and is never copied."""
        if start == 0 and gutter and text.startswith(gutter):
            rows = wrap_sourced(text[len(gutter) : end], self.width, gutter)
        else:
            rows = wrap_sourced(text[start:end], self.width)
        return tuple(Row(self.style, line) for line in rows)


@dataclass(slots=True)
class LiveMarkdown:
    """Settled/tail split and wrapped tail rows for one live block at one pane width.

    `width` wraps prose; `code_width` wraps the code of an open fence (the pane).
    """

    width: int
    code_width: int
    raw: str = ""
    sanitized: bool = True
    has_fence: bool = False
    boundary: int = 0
    # The text ends inside an open top-level fence: blank lines and table-like lines
    # that follow are code until a fence marker arrives (SYN-6443 wave 4).
    open_fence: bool = False
    # Offset of the open fence's opening line in the sanitized text (with `open_fence`).
    fence_start: int = 0
    _wrapped: dict[tuple[str, TailPart], _WrappedLines] = field(default_factory=dict)

    def settle(self, raw: str) -> tuple[str, str]:
        """Equal to `settled_markdown(raw)`, re-reading only what grew."""
        previous = self.raw
        if not (self.sanitized and raw.startswith(previous)):
            return self._reset(raw)
        if _UNSANITIZED.search(raw, len(previous)):
            return self._reset(raw)
        scan = raw.rfind("\n", 0, len(previous)) + 1
        marker = _has_fence_marker(raw, max(0, len(previous) - _MARKER_OVERLAP))
        self.has_fence = self.has_fence or marker
        self.raw = raw
        if self.open_fence and not marker:
            # Still inside the open fence: nothing after its opener can settle.
            return raw[: self.boundary], raw[self.boundary :]
        fresh = tuple(_BLANK_LINE.finditer(raw, scan))
        if self.has_fence and (fresh or marker):
            self.boundary, self.open_fence, self.fence_start = _settle_scan(raw)
        elif fresh:
            self.boundary = fresh[-1].end()
        return raw[: self.boundary], raw[self.boundary :]

    def _reset(self, raw: str) -> tuple[str, str]:
        self.raw = raw
        self.sanitized = _UNSANITIZED.search(raw) is None
        self.has_fence = _has_fence_marker(raw)
        text = sanitize_text(raw, expand_tabs=False)
        self.boundary, self.open_fence, self.fence_start = _settle_scan(text)
        return text[: self.boundary], text[self.boundary :]

    def wrap(
        self, style: str, text: str, part: TailPart = TailPart.PROSE, *, gutter: str = "",
    ) -> tuple[Row, ...]:
        """Equal to ``Row(style, line)`` for each line of `wrap_text(text, width)`,
        at `width` for prose and `code_width` for code. `text` starts with `gutter`
        (a speaker prefix), which paints but is never copied (SYN-6455)."""
        lines = self._wrapped.get((style, part))
        if lines is None:
            width = self.code_width if part is TailPart.CODE else self.width
            lines = self._wrapped[style, part] = _WrappedLines(style, width)
        return lines.wrap(text, gutter)
