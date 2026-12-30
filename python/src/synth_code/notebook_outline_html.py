"""The levels of a list that was copied as HTML.

A browser, Google Docs and Word put the words of a list on the clipboard as plain text, often on one level. The levels are
in the HTML beside it: in lists inside lists, or only in an attribute, a class or a style of each line. Only words and
levels are read here. Nothing of the HTML itself reaches a page.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Final

from .notebook_outline_paste import MAX_DEPTH, leading_indent, push_indent, strip_paste_control_chars
from .notebook_page_blocks import holds_blocks

__all__ = ("with_html_levels",)

_LISTS: Final = frozenset({"ul", "ol", "menu", "dir"})
# Each of these starts a line of its own, and ends the one before it.
_LINES: Final = _LISTS | {
    "address", "article", "blockquote", "dd", "div", "dl", "dt", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "main", "nav", "p", "pre", "section", "table", "tr",
}
_CELLS: Final = frozenset({"td", "th"})
_UNSEEN: Final = frozenset({"head", "script", "style", "template", "title"})
_VOID: Final = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
})
# How many elements may be open at once. A level of a list takes a few: the list, its item, and what marks up the words.
_DEEPEST: Final = MAX_DEPTH * 8
# Word: `mso-list:l0 level2 lfo1`. The bullet it draws is `mso-list:Ignore`.
_WORD_LEVEL: Final = re.compile(r"mso-list:[^;]*\blevel(\d{1,2})\b", re.IGNORECASE)
_WORD_BULLET: Final = re.compile(r"mso-list:\s*ignore", re.IGNORECASE)
# Word's own list styles, and the class that the Quill editor gives an indented line, which counts from nought.
_WORD_CLASS: Final = re.compile(r"\bMsoList(?:Bullet|Number)([2-5])?(?:CxSp\w+)?(?![\w-])")
_NUMBER: Final = re.compile(r"[0-9]{1,2}")
_QUILL_CLASS: Final = re.compile(r"\bql-indent-(\d{1,2})\b")


def with_html_levels(text: str, html: str | None) -> str:
    """TEXT, or the list in HTML when that has more levels. Text that has its levels itself keeps its own marks."""
    # Only the plain text has the indentation of code and the lines of a table.
    if not html or "<pre" in html.lower() or holds_blocks(text):
        return text
    reader = _ListReader()
    try:
        reader.feed(strip_paste_control_chars(html))
        reader.close()
    except _TooDeep:
        return text
    reader.end_line()
    stack: list[int] = []
    rows = [(push_indent(stack, level), words) for level, words in reader.rows]
    if max((depth for depth, _ in rows), default=0) <= _depth(text):
        return text
    # The mark is taken off again when the text is read, so a line that starts with one keeps its own.
    return "\n".join("\t" * min(depth, MAX_DEPTH) + "- " + words for depth, words in rows)


def _depth(text: str) -> int:
    stack: list[int] = []
    lines = strip_paste_control_chars(text).split("\n")
    return max((push_indent(stack, leading_indent(line)[0]) for line in lines if line.strip()), default=0)


@dataclass(frozen=True, slots=True)
class _Open:
    """An element that has not ended, and what its words inherit from it."""

    tag: str = ""
    level: int = 0
    seen: bool = True
    pre: bool = False


class _TooDeep(Exception):
    """No list that a person copies is this deep."""


@dataclass
class _ListReader(HTMLParser):
    rows: list[tuple[int, str]] = field(default_factory=list)
    _open: list[_Open] = field(default_factory=lambda: [_Open()])
    _words: list[str] = field(default_factory=list)
    _level: int = 0

    def __post_init__(self) -> None:
        super().__init__(convert_charrefs=True)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br" and self._words:
            self._words.append("\n" if self._open[-1].pre else " ")
        if tag in _LINES:
            self.end_line()
            # HTML may leave out these ends: a line ends the paragraph before it, and an item the one before it.
            self._close("p", within=_LISTS | {"li"})
        if tag == "li":
            self._close("li", within=_LISTS)
        if tag in _CELLS and self._words:
            self._words.append(" | ")
        if tag in _VOID:
            return
        if len(self._open) > _DEEPEST:
            raise _TooDeep
        named = {name: value or "" for name, value in attrs}
        around = self._open[-1]
        level = _own_level(tag, named)
        if level is None:
            level = around.level + (tag in _LISTS)
        seen = around.seen and tag not in _UNSEEN and not _WORD_BULLET.search(named.get("style", ""))
        self._open.append(_Open(tag, level, seen, around.pre or tag == "pre"))

    def handle_endtag(self, tag: str) -> None:
        if tag in _LINES:
            self.end_line()
        # An end without a start, inside a list, does not end the list.
        self._close(tag, within=frozenset() if tag in _LISTS else _LISTS)

    def handle_data(self, data: str) -> None:
        around = self._open[-1]
        if not around.seen or not self._words and data.isspace():
            return
        if not self._words:
            self._level = around.level
        self._words.append(data if around.pre else data.replace("\n", " "))

    def end_line(self) -> None:
        """What was read since the last line is a line, if there are words in it."""
        text, self._words = "".join(self._words), []
        for line in text.split("\n"):
            if words := " ".join(line.split()):
                # Words before and after a list stand on its first level.
                self.rows.append((max(1, self._level), words))

    def _close(self, tag: str, *, within: frozenset[str]) -> None:
        for place in range(len(self._open) - 1, 0, -1):
            if self._open[place].tag == tag:
                del self._open[place:]
                return
            if self._open[place].tag in within:
                return


def _own_level(tag: str, named: Mapping[str, str]) -> int | None:
    """The level that an element says it has, where one is the first."""
    if found := _WORD_LEVEL.search(named.get("style", "")):
        return int(found[1])
    if tag == "li":
        for name in ("aria-level", "data-aria-level"):
            if found := _NUMBER.fullmatch(named.get(name, "").strip()):
                return int(found[0])
    if tag in {"li", "p"}:
        if found := _QUILL_CLASS.search(named.get("class", "")):
            return int(found[1]) + 1
        if found := _WORD_CLASS.search(named.get("class", "")):
            return int(found[1] or 1)
    return None
