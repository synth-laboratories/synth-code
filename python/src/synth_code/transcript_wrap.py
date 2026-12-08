"""Word-wrap transcript text into terminal rows measured per grapheme cluster.

A row never exceeds the width and a cluster (``👍🏽``, ``⚠️``, a ZWJ family, a base
with its combining marks) is never split across rows (SYN-6445).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from unicodedata import category

from .cells import cell_width, graphemes, sanitize_text
from .row_provenance import LineSource, SourcedText

__all__ = ["wrap_line", "wrap_sourced", "wrap_text"]

# Tab stops every four cells, as the transcript has always laid out indentation.
_TAB_STOP = 4
_WORDS = re.compile(r"[^ \t]+|[ \t]+")
# Code points that must never reach the painter raw: they stand in as U+FFFD.
_UNPAINTABLE = frozenset({"Cc", "Cs", "Zl", "Zp"})
_REPLACEMENT = "\N{REPLACEMENT CHARACTER}"


def _clusters(word: str) -> list[tuple[str, int]]:
    """``(cluster, cells)`` for one non-blank word."""
    if word.isascii() and word.isprintable():
        return [(char, 1) for char in word]
    safe = "".join(_REPLACEMENT if category(char) in _UNPAINTABLE else char for char in word)
    return list(graphemes(safe))


def wrap_line(line: str, width: int) -> list[str]:
    """Wrap one sanitized line (no newline) into rows of at most ``width`` cells."""
    return [row for row, _ in _wrap_spans(line, width)]


def _wrap_spans(line: str, width: int) -> list[tuple[str, int]]:
    """``(row, start)`` per row: ``start`` indexes ``line`` where the row's share begins.

    The shares ``line[start_i:start_i+1]`` partition the line; blanks swallowed at a
    soft break belong to the row they end.
    """
    rows: list[tuple[str, int]] = []
    row: list[str] = []
    used = 0
    start = 0

    def place(cluster: str, cells: int, at: int) -> None:
        nonlocal row, used, start
        if used + cells > width:
            if row:
                rows.append(("".join(row), start))
                start = at
            row, used = [], 0
        if cells > width:
            cluster, cells = _REPLACEMENT, 1
        row.append(cluster)
        used += cells

    for match in _WORDS.finditer(line):
        word, at = match.group(), match.start()
        if word[0] in " \t":
            blanks = 0
            for char in word:
                blanks += _TAB_STOP - (used + blanks) % _TAB_STOP if char == "\t" else 1
            if row and used + blanks > width:
                # Blanks at a soft wrap are the break itself: they never start the next row.
                rows.append(("".join(row), start))
                row, used, start = [], 0, match.end()
                continue
            for _ in range(blanks):
                place(" ", 1, at)
            continue
        clusters = _clusters(word)
        span = sum(cells for _, cells in clusters)
        # A word that overflows the row starts a fresh one even when it is wider than
        # the width: splitting it from the current row would re-flow a settled row once
        # a streamed word grows past the width (SYN-6450).
        if row and used + span > width:
            rows.append(("".join(row), start))
            row, used, start = [], 0, at
        for cluster, cells in clusters:
            place(cluster, cells, at)
            # A cluster paints one character per source character.
            at += len(cluster)
    rows.append(("".join(row), start))
    return rows


def wrap_text(text: str, width: int) -> Iterator[str]:
    """Preserve explicit line breaks and indentation while wrapping to cells."""
    for line in sanitize_text(text, expand_tabs=False).split("\n"):
        yield from wrap_line(line, width)


def wrap_sourced(text: str, width: int, gutter: str = "") -> Iterator[SourcedText]:
    """`wrap_text(gutter + text)` rows, each carrying its logical-line slice.

    ``gutter`` paints at the start of the first row only and is never copied.
    """
    lines = sanitize_text(gutter + text, expand_tabs=False).split("\n")
    skip = len(sanitize_text(gutter, expand_tabs=False)) if gutter else 0
    for number, line in enumerate(lines):
        spans = _wrap_spans(line, width)
        ends = [start for _, start in spans[1:]] + [len(line)]
        for index, ((row, start), end) in enumerate(zip(spans, ends)):
            cut = max(start, skip) if number == 0 else start
            source = LineSource(
                line=number,
                text=line[cut:max(cut, end)],
                continues=index > 0,
                # A row that is all gutter paints only gutter; blanks it swallowed never paint.
                gutter=0 if cut == start else cell_width(row if cut >= end else line[start:cut]),
            )
            yield SourcedText(row, source)
