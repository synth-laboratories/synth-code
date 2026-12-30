"""Where a painted transcript row came from, so a copy rebuilds the logical text.

A painted row is a slice of one logical line, shown after an optional gutter (a
speaker prefix or a tool preview's ``  │ `` rail). Rows that continue a soft wrap
join their predecessor without a newline; the gutter is never copied (SYN-6442).

The provenance rides on the row's content as :class:`SourcedText`, a ``str`` that
compares, hashes and paints exactly like the painted text, so rendering and the
golden snapshots never change. Content built any other way is :data:`UNSOURCED`:
it copies as painted, one row per line, as before.

Markdown rows (Rich lays them out) carry :class:`MarkdownRow` on a
:class:`SourcedSpans` tuple instead (SYN-6455): the row's index within one render
of a Markdown source. A selection covering every row of that render copies the
source itself; a partial one copies the whole source lines its rows were painted
from, found by aligning painted characters to the source in order at copy time
(never at paint time). Normalisations of a whole-render copy, documented once:

* leading and trailing blank lines of the source are dropped (they never paint);
* nothing else: fences, list markers, table pipes and inline markup copy as written.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Final, Self

from .cells import cell_width
from .limits import LIMITS

__all__ = [
    "UNSOURCED",
    "LineSource",
    "MarkdownRow",
    "MarkdownSource",
    "SourcedSpans",
    "SourcedText",
    "Unsourced",
    "copied_text",
    "painted_text",
    "source_of",
    "sourced_markdown",
    "without_marker",
]


@dataclass(frozen=True, slots=True)
class LineSource:
    """One painted row's share of a logical line."""

    # Index of the logical line within its block (stable across block renumbering).
    line: int
    # The original characters this row shows, without the gutter. The slices of one
    # logical line concatenate to that line exactly, soft-break blanks included.
    text: str
    # True when this row continues a soft wrap of the row above it.
    continues: bool
    # Cells painted before `text` on this row that are not part of the line.
    gutter: int


@dataclass(frozen=True, slots=True, eq=False)
class MarkdownSource:
    """One Markdown render: the source text and the plain text of every painted row.

    Compared by identity: two renders of equal text are still two renders.
    """

    text: str
    painted: tuple[str, ...]
    # Per row, the source of the display formula it is part of; empty when there is none.
    formulas: tuple[str | None, ...] = ()


@dataclass(frozen=True, slots=True)
class MarkdownRow:
    """One painted row of a Markdown render."""

    block: MarkdownSource
    index: int


@dataclass(frozen=True, slots=True)
class Unsourced:
    """Named absence: a row painted from text with no logical-line mapping."""


UNSOURCED: Final = Unsourced()


class SourcedText(str):
    """Painted row text that also knows the logical-line slice it shows."""

    source: LineSource | MarkdownRow

    def __new__(cls, painted: str, source: LineSource | MarkdownRow) -> Self:
        value = super().__new__(cls, painted)
        value.source = source
        return value


class SourcedSpans(tuple):
    """A Markdown row's styled spans that also know the render they belong to.

    Compares, hashes and paints exactly like the plain span tuple.
    """

    source: MarkdownRow

    def __new__(cls, spans: tuple, source: MarkdownRow) -> Self:
        value = super().__new__(cls, spans)
        value.source = source
        return value


def source_of(content: object) -> LineSource | MarkdownRow | Unsourced:
    return content.source if isinstance(content, (SourcedText, SourcedSpans)) else UNSOURCED


def _joined(spans: tuple) -> str:
    return "".join(span.text for span in spans)


def painted_text(content: str | tuple) -> str:
    """A row's painted characters as one string, keeping its provenance."""
    if isinstance(content, str):
        return content
    text = _joined(content)
    return SourcedText(text, content.source) if isinstance(content, SourcedSpans) else text


def sourced_markdown(
    text: str, rows: tuple[tuple, ...], formulas: tuple[str | None, ...] = (),
) -> tuple[SourcedSpans, ...]:
    """Tag every row of one Markdown render of `text` with its place in the render."""
    block = MarkdownSource(text, tuple(_joined(row) for row in rows), formulas)
    return tuple(SourcedSpans(row, MarkdownRow(block, index)) for index, row in enumerate(rows))


def without_marker(rows: tuple, marker: str) -> tuple:
    """Rows whose logical lines each start with a painted `marker` the copy must drop.

    `rows` are ``Row``-shaped ``(style, content)`` pairs; only the first row of each
    logical line can start with the marker, and only its source text loses it.
    """
    out = []
    for row in rows:
        style, content = row
        source = source_of(content)
        if isinstance(source, LineSource) and not source.continues and source.text.startswith(marker):
            source = LineSource(
                line=source.line,
                text=source.text.removeprefix(marker),
                continues=False,
                gutter=source.gutter + cell_width(marker),
            )
            row = type(row)(style, SourcedText(str(content), source))
        out.append(row)
    return tuple(out)


def copied_text(rows: tuple[str, ...]) -> str:
    """Selected painted rows as the text they were painted from."""
    parts: list[str] = []
    run: list[MarkdownRow] = []
    for index, row in enumerate(rows):
        source = source_of(row)
        if run and not (
            isinstance(source, MarkdownRow)
            and source.block is run[-1].block
            and source.index == run[-1].index + 1
        ):
            parts.append(_markdown_copy(run[0].block, run[0].index, run[-1].index))
            run = []
        if isinstance(source, MarkdownRow):
            if not run and index:
                parts.append("\n")
            run.append(source)
            continue
        if isinstance(source, LineSource):
            if index and not source.continues:
                parts.append("\n")
            parts.append(source.text)
            continue
        if index:
            parts.append("\n")
        parts.append(row)
    if run:
        parts.append(_markdown_copy(run[0].block, run[0].index, run[-1].index))
    return "".join(parts)


def _trim_blank_lines(text: str) -> str:
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _markdown_copy(block: MarkdownSource, first: int, last: int) -> str:
    """Rows `first..last` of one render as source: the source when every row is selected."""
    if first == 0 and last == len(block.painted) - 1:
        return _trim_blank_lines(block.text)
    spans = [span for span in _aligned(block)[first : last + 1] if span is not None]
    if not spans:
        # Only blank rows: they stand for blank source lines.
        return "\n" * (last - first)
    text = block.text
    start = text.rfind("\n", 0, min(start for start, _ in spans)) + 1
    end = text.find("\n", max(end for _, end in spans))
    return text[start : len(text) if end < 0 else end]


def _formula_span(text: str, source: str, start: int) -> tuple[int, int] | None:
    """Where a display formula stands in TEXT from START on, with its delimiters."""
    found = text.find(source, start)
    if found < 0:
        return None
    first, last = found, found + len(source)
    before, after = text[:found].rstrip(), text[last:].lstrip()
    if before.endswith(("$$", "\\[")) and after.startswith(("$$", "\\]")):
        first, last = len(before) - 2, len(text) - len(after) + 2
    return first, last


@lru_cache(maxsize=LIMITS.markdown_copy_alignments_cached_max)
def _aligned(block: MarkdownSource) -> tuple[tuple[int, int] | None, ...]:
    """Per painted row, the source span its visible characters were matched to, in order.

    A painted character with no source counterpart (a bullet, a table border, Rich's
    padding) is skipped; everything else advances through the source monotonically.
    """
    text = block.text
    cursor = 0
    spans: list[tuple[int, int] | None] = []
    formulas = block.formulas or (None,) * len(block.painted)
    formula: str | None = None
    for row, source in zip(block.painted, formulas, strict=True):
        if source is not None:
            # Every row of a display formula stands for the whole of it, never for loose letters.
            if source == formula:
                spans.append(spans[-1])
            else:
                spans.append(span := _formula_span(text, source, cursor))
                cursor = span[1] if span is not None else cursor
            formula = source
            continue
        formula = None
        first = last = -1
        for char in row:
            if char.isspace():
                continue
            found = text.find(char, cursor)
            if found < 0:
                continue
            if first < 0:
                first = found
            last = cursor = found + 1
        spans.append((first, last) if first >= 0 else None)
    return tuple(spans)
