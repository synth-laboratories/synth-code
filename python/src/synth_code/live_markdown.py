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
from dataclasses import dataclass, field, replace
from enum import Enum

from .cells import cell_width, sanitize_text
from .render_types import Row
from .row_provenance import LineSource, SourcedText
from .transcript_markdown import CODE_INDENT, MATH_BLOCK, parser
from .transcript_wrap import wrap_sourced

__all__ = ["MARKDOWN_PARSER", "LiveMarkdown", "TailPart", "settled_markdown"]

_BLANK_LINE = re.compile(r"^[ \t]*\n", re.MULTILINE)
MARKDOWN_PARSER = parser()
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
        if token.type in {"fence", MATH_BLOCK} and token.map is not None
    ]
    fences = [token.map for token in tokens]
    open_fence = False
    fence_start = 0
    if tokens and tokens[-1].level == 0 and tokens[-1].type == "fence":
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


_INLINE_PAIRS = (re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*"), re.compile(r"`([^`\n]+)`"))
_INLINE_MARKERS = re.compile(r"\*\*|`")


_LINK = re.compile(r"\[([^\[\]\n]*)\]\(([^()\s]*)\)")
# A link still arriving: `[label`, `[label]` or `[label](target` at the end of the tail.
_OPEN_LINK = re.compile(r"\[[^\[\]\n]*(?:\](?:\([^()\s]*)?)?$")


_LINES = re.compile(r"L(\d+)(?:-L?(\d+))?")


def short_target(target: str) -> str | None:
    """A workspace-file link's target as the owner reads it: `segments.csv#L2-L5` → `segments.csv:2-5`.

    None for anything that is not a workspace file (a URL, a mail address, a bare anchor).
    """
    if not target or "://" in target or target.startswith(("#", "mailto:")):
        return None
    path, _, fragment = target.partition("#")
    if not path:
        return None
    lines = _LINES.fullmatch(fragment) if fragment else None
    if lines is None:
        return target  # a heading anchor or other fragment is part of where it goes
    start, stop = lines.group(1), lines.group(2)
    return f"{path}:{start}" + (f"-{stop}" if stop and stop != start else "")


def cited_files(text: str) -> set[str]:
    """The workspace files TEXT links to, by path: `[rows 2-5](segments.csv#L2-L5)` → `segments.csv`."""
    return {
        target.partition("#")[0].removeprefix("./")
        for _, target in _LINK.findall(text)
        if short_target(target) is not None
    }


def names_the_file(label: str, target: str) -> bool:
    """True when LABEL already names TARGET's file by its path (`segments.csv, rows 2-5` →
    `segments.csv#L2-L5`); `rollout.md` does not name `docs/rollout.md`."""
    path, _, fragment = target.partition("#")
    if short_target(target) is None or (fragment and not _LINES.fullmatch(fragment)):
        return False
    path = path.removeprefix("./")
    return bool(path) and path in label


def link_text(label: str, target: str) -> str:
    """One rule for a link everywhere: the label alone when it is the target or already names the
    workspace file it points at (03B: `segments.csv, rows 2–5 (segments.csv)`); else the label and
    the short target once, `label (segments.csv:2-5)`."""
    if not target or target == label or names_the_file(label, target):
        return label
    return f"{label} ({short_target(target) or target})"


def plain_inline(text: str) -> str:
    """A streaming tail's prose without inline markdown markers.

    Closed ``**bold**`` and code-span pairs show their text and a closed link reads as the final
    render does (`link_text`); an unclosed marker or link is held back until it closes and the
    paragraph settles into the final markdown render (qhb23: `[invoices.csv](invoices.csv)` raw).
    """
    if "[" in text:
        text = _LINK.sub(lambda match: link_text(match.group(1), match.group(2)), text)
        text = _OPEN_LINK.sub("", text)
    if "*" not in text and "`" not in text:
        return text
    for pattern in _INLINE_PAIRS:
        text = pattern.sub(r"\1", text)
    return _INLINE_MARKERS.sub("", text)


def _has_fence_marker(text: str, start: int = 0) -> bool:
    return any(marker in text[start:] for marker in _FENCE_MARKERS)


@dataclass(slots=True)
class _WrappedLines:
    """Rows for the completed lines of one wrapped source, reused while it grows."""

    style: str
    width: int
    indent: str = ""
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
        width = max(1, self.width - cell_width(self.indent))
        if start == 0 and gutter and text.startswith(gutter):
            rows = wrap_sourced(text[len(gutter) : end], width, gutter)
        else:
            rows = wrap_sourced(text[start:end], width)
        return tuple(Row(self.style, _indented(line, self.indent) if self.indent else line) for line in rows)


def _indented(row: SourcedText, indent: str) -> SourcedText:
    """ROW moved right by INDENT, which paints but is never copied."""
    source = row.source
    if not isinstance(source, LineSource):
        raise TypeError("only a wrapped source line can be indented")
    return SourcedText(indent + row, replace(source, gutter=source.gutter + cell_width(indent)))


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
        # From the start of the line that grew: a fence opener seen before its newline arrived
        # becomes an open fence only once that line ends (```` ``` ```` then `python\n`).
        marker = _has_fence_marker(raw, min(scan, max(0, len(previous) - _MARKER_OVERLAP)))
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
            code = part is TailPart.CODE
            width, indent = (self.code_width, CODE_INDENT) if code else (self.width, "")
            lines = self._wrapped[style, part] = _WrappedLines(style, width, indent)
        return lines.wrap(text, gutter)

    def code(self, style: str, fence: str) -> tuple[Row, ...]:
        """The code of an open fence, indented as the finished block is; its opening line never paints."""
        _, opened, code = fence.partition("\n")
        return self.wrap(style, code.removesuffix("\n"), TailPart.CODE) if opened and code.strip() else ()
