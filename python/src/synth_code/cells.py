"""Shared text sanitization and terminal cell geometry.

Widths are measured per grapheme cluster, the unit Rex and tmux paint into cells
(r4 evidence: ``docs/engine-v2/evidence/tui-review-20261206/r4/terminals``). The
segmenter below is a small subset of UAX #29 that covers combining marks, ZWJ
sequences, variation selectors, emoji modifiers, tags and regional-indicator pairs.
"""

from __future__ import annotations

import ctypes
import re
from collections.abc import Iterable, Iterator, Sequence
from unicodedata import category

__all__ = [
    "cell_width",
    "clip_words",
    "fit_cells",
    "fit_cells_at",
    "fold_cells",
    "graphemes",
    "render_char",
    "sanitize_text",
    "wrap_cells",
]

_ANSI_STRIP_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)|\x1b[@-_]"
)

# ESC, and the 8-bit controls that some terminals obey as they do ESC sequences.
_STRAY_CONTROL_RE = re.compile(r"[\x1b\x80-\x9f]")

_LIBC = ctypes.CDLL(None)
_LIBC.wcwidth.argtypes = [ctypes.c_wchar]
_LIBC.wcwidth.restype = ctypes.c_int

_ZWJ = "‍"
_VS16 = "️"
_REPLACEMENT = "\N{REPLACEMENT CHARACTER}"
# Format characters that still occupy a visible cell: soft hyphen and the
# Arabic/Syriac prepended concatenation marks.
_VISIBLE_FORMAT = frozenset("­؀؁؂؃؄؅۝܏࣢")
# Keycap and copyright bases that VS16 widens despite being narrow by default.
_VS16_NARROW_BASES = frozenset("#*0123456789©®")


def sanitize_text(text: str, *, expand_tabs: bool = True) -> str:
    # Strip to a fixed point: removing one sequence can join an ESC to the bytes
    # after it and form a new one (``"\x1b\x1b[m[m"``).
    cleaned = text
    while True:
        stripped = _ANSI_STRIP_RE.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped
    # An ESC that starts no complete sequence (a lone or truncated introducer) is
    # still a terminal control: it paints as U+FFFD like any other stray control.
    # Rich would pass it through raw when a ZWJ follows (SYN-6448).
    cleaned = _STRAY_CONTROL_RE.sub(_REPLACEMENT, cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return cleaned.replace("\t", "  ") if expand_tabs else cleaned


def _is_bidi_control(code: int) -> bool:
    return 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069


def _is_regional(code: int) -> bool:
    return 0x1F1E6 <= code <= 0x1F1FF


def _is_modifier(code: int) -> bool:
    return 0x1F3FB <= code <= 0x1F3FF


def render_char(ch: str) -> tuple[str, int]:
    """Paint one code point on its own; zero-width format characters stay zero."""
    code = ord(ch)
    if _is_bidi_control(code):
        return " ", 1
    if category(ch) == "Cf" and ch not in _VISIBLE_FORMAT:
        return ch, 0
    if not ch.isprintable():
        return " ", 1
    width = _LIBC.wcwidth(ch)
    if width < 0:
        return " ", 1
    return ch, width


def graphemes(text: Iterable[str]) -> Iterator[tuple[str, int]]:
    """Yield ``(rendered, cells)`` per grapheme cluster of already-sanitized text.

    A cluster with no base (zero-width text at the very start) yields width 0.
    """
    rendered: list[str] = []
    width = 0
    base = ""
    regionals = 0
    joined = False
    for ch in text:
        code = ord(ch)
        painted, cells = render_char(ch)
        extends = bool(rendered) and (
            joined
            or (cells == 0 and painted == ch)
            or (_is_modifier(code) and width == 2)
            or (_is_regional(code) and regionals == 1)
        )
        if extends:
            rendered.append(painted)
            joined = ch == _ZWJ
            if _is_regional(code):
                regionals += 1
                width = 2
            elif ch == _VS16 and (ord(base) >= 0x2000 or base in _VS16_NARROW_BASES):
                width = 2
            continue
        if rendered:
            yield "".join(rendered), width
        rendered, width, base = [painted], cells, painted
        regionals = 1 if _is_regional(code) else 0
        joined = ch == _ZWJ
        if regionals:
            width = 2
    if rendered:
        yield "".join(rendered), width


def fit_cells(text: str, limit: int) -> str:
    return _fit(graphemes(sanitize_text(text)), limit)


def fit_cells_at(text: str, start: int, limit: int) -> str:
    """The row of LIMIT cells that begins at START, reading no further than that row.

    TEXT is already sanitized. Wrapping a long line row by row stays linear this way.
    """
    return _fit(graphemes(text[index] for index in range(start, len(text))), limit)


def _fit(clusters: Iterator[tuple[str, int]], limit: int) -> str:
    if limit <= 0:
        return ""
    out: list[str] = []
    used = 0
    for cluster, width in clusters:
        if width == 0 and not out:
            continue  # nothing to attach to
        if used + width > limit:
            break
        out.append(cluster)
        used += width
    return "".join(out)


def wrap_cells(line: str, limit: int) -> list[str]:
    """Hard-wrap ``line`` into rows of at most ``limit`` cells.

    A cluster wider than the whole row paints as one U+FFFD cell; a non-positive
    limit holds nothing and yields no rows.
    """
    if limit <= 0:
        return []
    cleaned = sanitize_text(line)
    pieces: list[str] = []
    current: list[str] = []
    used = 0
    for cluster, width in graphemes(cleaned):
        if width == 0 and not current and not pieces:
            continue  # nothing to attach to
        if width > limit:
            cluster, width = _REPLACEMENT, 1
        if used + width > limit and current:
            pieces.append("".join(current))
            current, used = [], 0
        current.append(cluster)
        used += width
    if current:
        pieces.append("".join(current))
    return pieces


def fold_cells(line: str, limit: int) -> list[str]:
    """`wrap_cells`, but a row ends between words where it can. No character is dropped.

    A word that is wider than a row is broken after a path separator in it, else at the edge.
    """
    if limit <= 0:
        return []
    cells = [(cluster, width) if width <= limit else (_REPLACEMENT, 1) for cluster, width in graphemes(sanitize_text(line))]
    if cells and cells[0][1] == 0:
        del cells[0]  # nothing to attach to
    rows: list[str] = []
    start = 0
    while start < len(cells):
        end, used = start, 0
        while end < len(cells) and used + cells[end][1] <= limit:
            used += cells[end][1]
            end += 1
        if end < len(cells):
            end = _fold_at(cells, start, end, limit)
        rows.append("".join(cluster for cluster, _ in cells[start:end]))
        start = end
    return rows


def _fold_at(cells: Sequence[tuple[str, int]], start: int, end: int, limit: int) -> int:
    """Where the row from START ends when END is the first cell that does not fit."""
    if " " in (cells[end - 1][0], cells[end][0]):
        return end
    word = next((at + 1 for at in range(end - 1, start - 1, -1) if cells[at][0] == " "), start)
    # No further than one row: a word that has not ended by then does not fit one.
    ahead = range(end, min(word + limit + 1, len(cells)))
    after = next((at for at in ahead if cells[at][0] == " "), ahead.stop)
    fits = sum(width for _, width in cells[word:after]) <= limit
    if fits and any(cluster != " " for cluster, _ in cells[start:word]):
        return word
    return next((at + 1 for at in range(end - 1, word, -1) if cells[at][0] == "/"), end)


def cell_width(text: str) -> int:
    """Measure text already prepared for terminal painting."""
    return sum(width for _, width in graphemes(text))


def clip_words(text: str, width: int) -> str:
    """One line of TEXT, cut after a whole word with an ellipsis."""
    line = " ".join(text.split())
    if cell_width(line) <= width or width <= 1:
        return fit_cells(line, max(0, width))
    words = line.split(" ")
    for end in range(len(words) - 1, 0, -1):
        cut = " ".join(words[:end]).removesuffix(" ·").rstrip(" ,;:")
        if cell_width(cut) + 1 <= width:
            return cut + "…"
    return fit_cells(line, width - 1) + "…"
