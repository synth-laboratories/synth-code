"""How a reply's Markdown is laid out in the terminal: Rich's renderer with the transcript's own shapes.

The terminal has one type size, so weight carries hierarchy: headings are bold and start at the
left edge, code is indented, and one blank row separates blocks. Formulas read as Unicode
(`math_text`); Markdown never sees inside them, so `a_t = \\sum_t` keeps its underscores.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import ClassVar

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token
from rich import box
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import CodeBlock, Heading, ListElement, ListItem, Markdown, TableElement, TextElement
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from .limits import LIMITS
from .math_layout import lay_out_math
from .math_macros import (
    NO_MACROS,
    Definition,
    Expansion,
    Owner,
    Scope,
    definition_line,
    expand,
    may_define,
    opens_definition,
)
from .math_text import AsWritten, one_line, read_math

__all__ = [
    "CODE_INDENT", "FORMULA_META", "MATH_BLOCK", "THEME", "TranscriptMarkdown", "definitions_in", "held_back",
    "inline_formulas", "one_line_formulas", "parser",
]

CODE_INDENT = "  "
# The token of a display formula, and the style metadata that carries its source to a copy.
MATH_BLOCK = "math_block"
FORMULA_META = "formula"
_MATH_INLINE = "math_inline"
# Lines that only define macros, and what shows them as they were written.
_DEFINITIONS = "macro_definitions"
_DEFINITION_STYLE = "markdown.definition"

THEME = Theme({
    "markdown.code": Style(meta={"code": True}),
    _DEFINITION_STYLE: Style(dim=True),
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
_ENVIRONMENT_START = re.compile(r"\\begin\{((?:align|equation|gather|flalign|multline)\*?)\}")
_INLINE_DISPLAY = re.compile(r"\$\$(.+?)\$\$|\\\[(.+?)\\\]", re.DOTALL)


_ANY_FORMULA = re.compile(f"(`+)(?:.+?)\\1|{_INLINE_DISPLAY.pattern}|{_PAREN.pattern}|{_DOLLAR.pattern}", re.DOTALL)


def one_line_formulas(text: str) -> str:
    """TEXT for a place that has one line and no typesetting: each formula read, or `…` when it cannot be."""
    return _with_formulas(text, unread="…")


def inline_formulas(text: str, scope: Scope = NO_MACROS) -> str:
    """TEXT for a place without typesetting that wraps: each formula read, or left as it was written."""
    return _with_formulas(text, unread=None, scope=scope)


def _with_formulas(text: str, *, unread: str | None, scope: Scope = NO_MACROS) -> str:
    if may_define(text):
        # Definitions on lines of their own hold here too; the ones in a formula are met with it.
        scope = scope.with_all(definitions_in(text), Owner.AGENT)

    def read(match: re.Match[str]) -> str:
        source = next((group for group in match.groups()[1:] if group is not None), None)
        if source is None or (match[5] is not None and (_FORMULA_SIGN.search(source) is None or _SHELL_PATH.match(text, match.start()))):
            return match[0]
        expansion = expand(source, scope)
        shown = read_math(expansion.tex)
        if isinstance(shown, AsWritten) or expansion.fault or expansion.only_defines:
            return match[0] if unread is None else unread
        return one_line(shown.lines)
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
            token = state.push(_MATH_INLINE, "", 0)
            token.content = match[0]
            token.meta = {FORMULA_META: source}
        state.pos = match.end()
        return True
    return False


def _display_math(state: StateBlock, start_line: int, end_line: int, silent: bool) -> bool:
    if state.is_code_block(start_line):
        return False
    first = state.src[state.bMarks[start_line] + state.tShift[start_line]:state.eMarks[start_line]].strip()
    # An environment that is a display formula by itself keeps its own delimiters.
    environment = _ENVIRONMENT_START.match(first)
    closing = f"\\end{{{environment[1]}}}" if environment else {"$$": "$$", "\\[": "\\]"}.get(first[:2])
    if closing is None:
        return False
    parts, line = [first if environment else first[2:]], start_line
    while not parts[-1].rstrip().endswith(closing):
        line += 1
        if line >= end_line or state.sCount[line] < state.blkIndent:
            return False
        parts.append(state.src[state.bMarks[line]:state.eMarks[line]])
    source = "\n".join(parts).strip()
    if environment is None:
        source = source.removesuffix(closing).strip()
        if not source or closing in source:
            return False
    if silent:
        return True
    state.line = line + 1
    token = state.push(MATH_BLOCK, "", 0)
    token.content = source
    token.map = [start_line, state.line]
    return True


def _definition_lines(state: StateBlock, start_line: int, end_line: int, silent: bool) -> bool:
    if state.level or state.is_code_block(start_line):
        return False
    line = start_line
    while line < end_line and (found := definition_line(state.src, state.bMarks[line])) is not None:
        while line < end_line and state.bMarks[line] < found[1]:
            line += 1
    if line == start_line:
        return False
    if not silent:
        state.line = line
        token = state.push(_DEFINITIONS, "", 0)
        token.content = state.src[state.bMarks[start_line]:state.eMarks[line - 1]]
        token.map = [start_line, line]
    return True


def _resolved(tokens: list[Token], scope: Scope) -> tuple[Definition, ...]:
    """Read every formula of TOKENS with the macros that hold where it stands; what the text defines, in its order."""
    defined: list[Definition] = []

    def read(source: str) -> Expansion:
        nonlocal scope
        expansion = expand(source, scope)
        defined.extend(expansion.definitions)
        scope = scope.with_all(expansion.definitions, Owner.AGENT)
        return expansion

    for token in tokens:
        if token.type == _DEFINITIONS:
            at = 0
            while (found := definition_line(token.content, at)) is not None and found[1] > at:
                defined.extend(found[0])
                scope, at = scope.with_all(found[0], Owner.AGENT), found[1]
        elif token.type == MATH_BLOCK:
            expansion = read(token.content)
            token.meta = {FORMULA_META: expansion}
            if expansion.only_defines:
                token.type = _DEFINITIONS
        for child in token.children or ():
            if child.type != _MATH_INLINE:
                continue
            expansion = read(child.meta[FORMULA_META])
            if expansion.only_defines:
                child.tag = "definition"
                continue
            child.type = "text"
            shown = read_math(expansion.tex)
            if expansion.fault is None and not isinstance(shown, AsWritten):
                child.content = one_line(shown.lines)
    return tuple(defined)


@lru_cache(maxsize=LIMITS.formulas_cached_max)
def definitions_in(text: str) -> tuple[Definition, ...]:
    """The macros that TEXT defines in its formulas and on lines of their own, outside code."""
    return _resolved(_GRAMMAR.parse(text), NO_MACROS) if may_define(text) else ()


def parser() -> MarkdownIt:
    """The one Markdown grammar of the transcript: tables, strikethrough and formulas."""
    grammar = MarkdownIt().enable("strikethrough").enable("table")
    grammar.inline.ruler.before("escape", "math_inline", _inline_math)
    grammar.block.ruler.before("fence", "math_block", _display_math, {"alt": ["paragraph", "blockquote", "list"]})
    grammar.block.ruler.before("fence", "macro_definitions", _definition_lines, {"alt": ["paragraph"]})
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


class _DisplayMath(TextElement):
    """A display formula, laid out at the width it has here; one that cannot be read stays as written."""

    def __init__(self, expansion: Expansion) -> None:
        self.expansion = expansion

    @classmethod
    def create(cls, markdown: Markdown, token: Token) -> _DisplayMath:
        return cls(token.meta[FORMULA_META])

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        source = str(self.text)
        width = max(1, options.max_width - len(CODE_INDENT))
        read = AsWritten(source) if self.expansion.fault else lay_out_math(self.expansion.tex, width)
        # Every row knows its formula, so a copy of any of them gives the source back.
        style = Style(meta={FORMULA_META: source})
        if isinstance(read, AsWritten):
            text = Text(source, overflow="fold", tab_size=4)
            lines = [
                "".join(segment.text for segment in line).rstrip()
                for line in console.render_lines(text, options.update(width=width), pad=False)
            ]
        else:
            lines = list(read.lines)
        for line in lines:
            yield Segment(CODE_INDENT + line, style)
            yield Segment.line()


class _Definitions(TextElement):
    """What a text defines, as it was written: set back, so it is neither prose nor a formula."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        source = str(self.text)
        style = console.get_style(_DEFINITION_STYLE) + Style(meta={FORMULA_META: source})
        text = Text(source, overflow="fold", tab_size=4)
        width = max(1, options.max_width - len(CODE_INDENT))
        for line in console.render_lines(text, options.update(width=width), pad=False):
            yield Segment(CODE_INDENT + "".join(segment.text for segment in line).rstrip(), style)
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
        MATH_BLOCK: _DisplayMath,
        _DEFINITIONS: _Definitions,
        "table_open": _TableElement,
        "bullet_list_open": ListElement,
        "ordered_list_open": ListElement,
        "list_item_open": _ListItem,
    }

    inlines: ClassVar = {*Markdown.inlines, "definition"}

    def __init__(self, markup: str, scope: Scope = NO_MACROS) -> None:
        # Rich's own constructor builds a second grammar and parses with it, on every delta.
        self.markup = markup
        self.parsed = _GRAMMAR.parse(markup)
        _resolved(self.parsed, scope)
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
_COMMAND_LINE = re.compile(r"^ {0,3}(?=\\)", re.MULTILINE)
_TABLE_RULE = re.compile(r"[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*")


def _open_formula(tail: str) -> int | None:
    """Where a formula that has not closed yet starts."""
    starts = [tail.rfind("$$")] if tail.count("$$") % 2 else []
    starts += [tail.rfind(opening) for opening, closing in (("\\(", "\\)"), ("\\[", "\\]"))
               if tail.rfind(opening) > tail.rfind(closing)]
    if (matches := tuple(_ENVIRONMENT_START.finditer(tail))) and f"\\end{{{matches[-1][1]}}}" not in tail[matches[-1].end():]:
        starts.append(matches[-1].start())
    if (match := _OPEN_DOLLAR.search(tail)) is not None:
        starts.append(match.start())
    return min(starts, default=None)


_FENCE_LINE = re.compile(r"^ {0,3}(?:```|~~~)", re.MULTILINE)


def _open_definition(tail: str) -> int | None:
    """Where the last line starts that may yet define a macro."""
    last = None
    for match in _COMMAND_LINE.finditer(tail):
        last = match.start()
    if last is None or len(_FENCE_LINE.findall(tail, 0, last)) % 2:
        return None
    return last if opens_definition(tail, last) else None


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
    if (start := _open_definition(tail)) is not None:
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
