"""How a reply's Markdown is laid out in the terminal: Rich's renderer with the transcript's own shapes.

The terminal has one type size, so weight carries hierarchy: headings are bold and start at the
left edge, code is indented, and one blank row separates blocks. Formulas read as Unicode
(`math_text`); Markdown never sees inside them, so `a_t = \\sum_t` keeps its underscores.
"""

from __future__ import annotations

import re
from typing import ClassVar

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from rich import box
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import CodeBlock, Heading, ListElement, ListItem, Markdown, TableElement
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from .math_text import AsWritten, read_math

__all__ = ["CODE_INDENT", "THEME", "TranscriptMarkdown", "held_back", "one_line_formulas", "parser"]

CODE_INDENT = "  "

THEME = Theme({
    "markdown.code": Style(meta={"code": True}),
    "markdown.table.header": Style(bold=True),
    "markdown.item.number": Style(),
    "markdown.item.bullet": Style(),
    "markdown.block_quote": Style(italic=True),
    **{f"markdown.h{level}": Style(bold=True) for level in range(1, 7)},
})


# `$5 and $10` is money: a dollar formula has no space inside its delimiters, no digit after
# them, and something a price does not have. `$MY_HOME/$USER` is a shell path, and a dollar whose
# partner sits in a code span is neither.
_DOLLAR = re.compile(r"\$(?![\s$])((?:\\.|[^$\\\n`]|\n(?!\s*\n))+?)(?<!\s)\$(?!\d)")
_FORMULA_SIGN = re.compile(r"[\\^_=<>]|^[A-Za-z]$")
_SHELL_PATH = re.compile(r"\$[A-Za-z_]{2}[^$]*\$[A-Za-z_]")
_PAREN = re.compile(r"\\\((.+?)\\\)", re.DOTALL)
_INLINE_DISPLAY = re.compile(r"\$\$(.+?)\$\$|\\\[(.+?)\\\]", re.DOTALL)


_ANY_FORMULA = re.compile(f"(`+)(?:.+?)\\1|{_INLINE_DISPLAY.pattern}|{_PAREN.pattern}|{_DOLLAR.pattern}", re.DOTALL)


def one_line_formulas(text: str) -> str:
    """TEXT for a place that has one line and no typesetting: each formula read, or `…` when it cannot be."""
    def read(match: re.Match[str]) -> str:
        source = next((group for group in match.groups()[1:] if group is not None), None)
        if source is None or (match[5] is not None and (_FORMULA_SIGN.search(source) is None or _SHELL_PATH.match(text, match.start()))):
            return match[0]
        shown = read_math(source)
        return "…" if isinstance(shown, AsWritten) else " ".join(shown.lines)
    return _ANY_FORMULA.sub(read, text)


def _inline_math(state: StateInline, silent: bool) -> bool:
    start = state.src[state.pos]
    if start not in "$\\":
        return False
    for pattern in (_INLINE_DISPLAY, _PAREN, _DOLLAR):
        match = pattern.match(state.src, state.pos, state.posMax)
        if match is None:
            continue
        source = next(group for group in match.groups() if group is not None)
        if pattern is _DOLLAR and (
            _FORMULA_SIGN.search(source) is None or _SHELL_PATH.match(state.src, state.pos, state.posMax)
        ):
            continue
        if not silent:
            read = read_math(source)
            token = state.push("text", "", 0)
            token.content = match[0] if isinstance(read, AsWritten) else " ".join(read.lines)
        state.pos = match.end()
        return True
    return False


def _display_math(state: StateBlock, start_line: int, end_line: int, silent: bool) -> bool:
    if state.is_code_block(start_line):
        return False
    first = state.src[state.bMarks[start_line] + state.tShift[start_line]:state.eMarks[start_line]].strip()
    closing = {"$$": "$$", "\\[": "\\]"}.get(first[:2])
    if closing is None:
        return False
    parts, line = [first[2:]], start_line
    while not parts[-1].rstrip().endswith(closing):
        line += 1
        if line >= end_line or state.sCount[line] < state.blkIndent:
            return False
        parts.append(state.src[state.bMarks[line]:state.eMarks[line]])
    source = "\n".join(parts).rstrip().removesuffix(closing).strip()
    if not source or closing in source:
        return False
    if silent:
        return True
    state.line = line + 1
    read = read_math(source)
    token = state.push("fence", "code", 0)
    token.content = source if isinstance(read, AsWritten) else "\n".join(read.lines)
    token.map = [start_line, state.line]
    token.meta = {"formula": True}
    return True


def parser() -> MarkdownIt:
    """The one Markdown grammar of the transcript: tables, strikethrough and formulas."""
    grammar = MarkdownIt().enable("strikethrough").enable("table")
    grammar.inline.ruler.before("escape", "math_inline", _inline_math)
    grammar.block.ruler.before("fence", "math_block", _display_math, {"alt": ["paragraph", "blockquote", "list"]})
    return grammar


_GRAMMAR = parser()


class _Heading(Heading):
    LEVEL_ALIGN = dict.fromkeys(Heading.LEVEL_ALIGN, "left")


class _CodeBlock(CodeBlock):
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        indent = Segment(CODE_INDENT)
        code = Text(str(self.text).rstrip(), style=self.style, overflow="fold", tab_size=4)
        inner = options.update(width=max(1, options.max_width - len(CODE_INDENT)))
        for line in console.render_lines(code, inner, pad=False):
            yield indent
            yield from line
            yield Segment.line()


class _TableElement(TableElement):
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        table = Table(box=box.SIMPLE, pad_edge=False, show_edge=False, collapse_padding=True,
                      style="markdown.table.border")
        if self.header is not None and self.header.row is not None:
            for column in self.header.row.cells:
                heading = column.content.copy()
                heading.stylize("markdown.table.header")
                table.add_column(heading, justify=column.justify if column.justify != "default" else "left")
        if self.body is not None:
            for row in self.body.rows:
                table.add_row(*(element.content for element in row.cells))
        yield table


class _ListItem(ListItem):
    """Items start at the left edge: `• text` and `1. text`, wrapped under the text."""

    def _marked(self, console: Console, options: ConsoleOptions, marker: str) -> RenderResult:
        width = max(1, options.max_width - len(marker))
        lines = console.render_lines(self.elements, options.update(width=width), style=self.style)
        for index, line in enumerate(lines):
            yield Segment(marker if index == 0 else " " * len(marker))
            yield from line
            yield Segment.line()

    def render_bullet(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield from self._marked(console, options, "• ")

    def render_number(
        self, console: Console, options: ConsoleOptions, number: int, last_number: int
    ) -> RenderResult:
        yield from self._marked(console, options, f"{number}.".rjust(len(str(last_number - 1)) + 1) + " ")


class TranscriptMarkdown(Markdown):
    elements: ClassVar = {
        **Markdown.elements,
        "heading_open": _Heading,
        "fence": _CodeBlock,
        "code_block": _CodeBlock,
        "table_open": _TableElement,
        "bullet_list_open": ListElement,
        "ordered_list_open": ListElement,
        "list_item_open": _ListItem,
    }

    def __init__(self, markup: str) -> None:
        # Rich's own constructor builds a second grammar and parses with it, on every delta.
        self.markup = markup
        self.parsed = _GRAMMAR.parse(markup)
        self.code_theme = self.inline_code_theme = "monokai"
        self.justify = self.inline_code_lexer = None
        self.style = "none"
        self.hyperlinks = False


# A lone list, heading, quote or rule marker at the end: it paints as something else once the
# next characters arrive (`text` then `-` is a heading until the `- item` is complete).
_OPEN_MARKER = re.compile(r"(?:^|\n)[ \t]*(?:[-*+_=]+|#{1,6}|>+|\d{1,9}[.)]?)[ \t]*$")
# A dollar formula that has reached its first command; `$5` alone is money and stays.
_OPEN_DOLLAR = re.compile(r"(?<![\\$])\$(?![\s$\d])[^$\n]*\\[^$\n]*$")
# A link paints as its name only once its address has closed.
_OPEN_LINK = re.compile(r"\[[^\]\n]*(?:\](?:\([^)\n]*)?)?$")
_TABLE_RULE = re.compile(r"[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*")


def _open_formula(tail: str) -> int | None:
    """Where a formula that has not closed yet starts."""
    starts = [tail.rfind("$$")] if tail.count("$$") % 2 else []
    starts += [tail.rfind(opening) for opening, closing in (("\\(", "\\)"), ("\\[", "\\]"))
               if tail.rfind(opening) > tail.rfind(closing)]
    if (match := _OPEN_DOLLAR.search(tail)) is not None:
        starts.append(match.start())
    return min(starts, default=None)


def _open_table(tail: str) -> int | None:
    """Where the first row of a table starts, until the row of dashes that makes it one is whole."""
    lines = tail.rstrip("\n").split("\n")
    first = len(lines)
    while first and lines[first - 1].lstrip().startswith("|"):
        first -= 1
    rows = lines[first:]
    ruled = len(rows) > 2 or (len(rows) == 2 and tail.endswith("\n"))
    if not rows or (ruled and _TABLE_RULE.fullmatch(rows[1])):
        return None
    return sum(len(line) + 1 for line in lines[:first])


def _visible_table_tail(tail: str) -> str:
    """Hold the unfinished data row of a recognized streaming Markdown table."""
    complete, newline, last = tail.rpartition("\n")
    if not newline or not last or "|" not in complete or "-" not in complete:
        return tail
    last_line = complete.count("\n") + 1
    for token in _GRAMMAR.parse(tail):
        if token.type == "table_open" and token.map:
            start, end = token.map
            if start + 2 <= last_line < end:
                return complete + newline
    return tail


def held_back(tail: str) -> str:
    """TAIL without an end that has not yet become what it will be."""
    tail = _visible_table_tail(tail)
    if (start := _open_formula(tail)) is not None:
        tail = tail[:start]
    if (start := _open_table(tail)) is not None:
        tail = tail[:start]
    for pattern in (_OPEN_LINK, _OPEN_MARKER):
        if (match := pattern.search(tail)) is not None:
            tail = tail[:match.start()]
    for marker in ("**", "`"):
        if tail.count(marker) % 2:
            head, _, rest = tail.rpartition(marker)
            tail = head + marker + rest.rstrip() + marker if rest.strip() else head
    return tail
