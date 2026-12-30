"""Shared text sanitization and terminal cell geometry.

Widths are measured per grapheme cluster, the unit Rex and tmux paint into cells
(r4 evidence: ``docs/engine-v2/evidence/tui-review-20261206/r4/terminals``). The
segmenter below is a small subset of UAX #29 that covers combining marks, ZWJ
sequences, variation selectors, emoji modifiers, tags and regional-indicator pairs.
"""

from __future__ import annotations

import ctypes
import locale
import re
from collections.abc import Iterable, Iterator, Sequence
from functools import lru_cache
from unicodedata import category

__all__ = [
    "cell_width",
    "clean_line",
    "clip_words",
    "fit_cells",
    "fit_cells_at",
    "fold_cells",
    "graphemes",
    "in_screen_cells",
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


# Common single-cell UI punctuation and box-drawing glyphs verified against
# render_char() at import time so locale-dependent wcwidth stays authoritative.
_SINGLE_CELL_UI_CANDIDATES = "·•│─…›—–‘’“”✓✗┌┐└┘├┤┬┴┼╭╮╰╯●○◆◇▸▾▪▫"


def sanitize_text(text: str, *, expand_tabs: bool = True) -> str:
    if text.isprintable():
        return text
    if text.isascii() and "\x1b" not in text:
        cleaned = text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text
        return cleaned.replace("\t", "  ") if (expand_tabs and "\t" in cleaned) else cleaned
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


def _is_zwj_pictograph(ch: str) -> bool:
    code = ord(ch)
    if code >= 0x1F000:
        return code <= 0x1FAFF
    if 0x2600 <= code <= 0x27BF:
        return True
    if 0x2194 <= code <= 0x21AA or 0x2300 <= code <= 0x23FF or 0x2B00 <= code <= 0x2BFF:
        return True
    return code in (
        0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x24C2, 0x25AA, 0x25AB,
        0x25B6, 0x25C0, 0x25FB, 0x25FC, 0x25FD, 0x25FE, 0x2934, 0x2935, 0x3030, 0x303D, 0x3297, 0x3299,
    )


def _current_ctype() -> str:
    return locale.setlocale(locale.LC_CTYPE)


@lru_cache(maxsize=1024)
def _render_non_ascii_for_locale(ctype: str, ch: str) -> tuple[str, int]:
    del ctype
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


def _render_non_ascii(ch: str) -> tuple[str, int]:
    return _render_non_ascii_for_locale(_current_ctype(), ch)


def render_char(ch: str) -> tuple[str, int]:
    """Paint one code point on its own; zero-width format characters stay zero."""
    code = ord(ch)
    if 32 <= code <= 126:
        return ch, 1
    if code < 128:
        return " ", 1
    return _render_non_ascii(ch)


@lru_cache(maxsize=8)
def _plain_ui_fullmatch_for_locale(ctype: str):
    safe = "".join(
        ch
        for ch in _SINGLE_CELL_UI_CANDIDATES
        if ch.isprintable()
        and ch not in (_ZWJ, _VS16)
        and not _is_regional(ord(ch))
        and not _is_modifier(ord(ch))
        and _render_non_ascii_for_locale(ctype, ch) == (ch, 1)
    )
    if not safe:
        return None
    return re.compile(rf"[\x20-\x7e{re.escape(safe)}]*").fullmatch


def _plain_ui_fullmatch():
    return _plain_ui_fullmatch_for_locale(_current_ctype())


def _is_plain_cells(text: str) -> bool:
    """True when every code point is already sanitized and paints as its own 1-cell cluster."""
    if text.isascii():
        return text.isprintable()
    matcher = _plain_ui_fullmatch()
    return matcher is not None and matcher(text) is not None


def clean_line(text: str) -> str:
    """TEXT as one line without anything a terminal obeys or a reader cannot see: for a display that draws it as it is."""
    if _is_plain_cells(text):
        return text
    return "".join(render_char(char)[0] for char in sanitize_text(text))


def graphemes(text: Iterable[str]) -> Iterator[tuple[str, int]]:
    """Yield ``(rendered, cells)`` per grapheme cluster of already-sanitized text.

    A cluster with no base (zero-width text at the very start) yields width 0.
    """
    if isinstance(text, str):
        if text.isascii():
            if text.isprintable():
                for ch in text:
                    yield ch, 1
                return
            for ch in text:
                yield (ch, 1) if 32 <= ord(ch) <= 126 else (" ", 1)
            return
        matcher = _plain_ui_fullmatch()
        if matcher is not None and matcher(text) is not None:
            for ch in text:
                yield ch, 1
            return
    rendered: list[str] = []
    width = 0
    base = ""
    base_pictographic = False
    regionals = 0
    joined = False
    for ch in text:
        code = ord(ch)
        painted, cells = render_char(ch)
        extends = bool(rendered) and (
            (joined and _is_zwj_pictograph(ch))
            or (cells == 0 and painted == ch)
            or (_is_modifier(code) and base_pictographic)
            or (_is_regional(code) and regionals == 1)
        )
        if extends:
            rendered.append(painted)
            joined = ch == _ZWJ and base_pictographic
            if _is_regional(code):
                regionals += 1
                width = 2
            elif _is_modifier(code) or (ch == _VS16 and (ord(base) >= 0x2000 or base in _VS16_NARROW_BASES)):
                width = 2
            continue
        if rendered:
            yield "".join(rendered), width
        rendered, width, base = [painted], cells, painted
        base_pictographic = width > 0 and _is_zwj_pictograph(ch) and not _is_modifier(code) and not _is_regional(code)
        regionals = 1 if _is_regional(code) else 0
        joined = False
        if regionals:
            width = 2
    if rendered:
        yield "".join(rendered), width


def in_screen_cells(text: str) -> str:
    """TEXT for curses, which keeps a cell for each part of a joined emoji: the parts past its width go.

    Curses would give the four people of a family eight cells, and the next words would be drawn over the ones after it.
    """
    if text.isascii() and text.isprintable():
        return text
    if not text.isascii():
        matcher = _plain_ui_fullmatch()
        if matcher is not None and matcher(text) is not None:
            return text
    kept: list[str] = []
    for cluster, width in graphemes(text):
        if len(cluster) == 1:
            kept.append(cluster)
            continue
        used = 0
        for at, sign in enumerate(cluster):
            used += render_char(sign)[1]
            if used > width:
                cluster = cluster[:at].rstrip(_ZWJ)
                break
        kept.append(cluster)
    return "".join(kept)


def fit_cells(text: str, limit: int) -> str:
    # Only plain single-cell text is already sanitized and one cell per code point.
    if _is_plain_cells(text):
        return text[:max(0, limit)]
    return _fit(graphemes(sanitize_text(text)), limit)


def fit_cells_at(text: str, start: int, limit: int) -> str:
    """The row of LIMIT cells that begins at START, reading no further than that row.

    TEXT is already sanitized. Wrapping a long line row by row stays linear this way.
    """
    if limit <= 0:
        return ""
    if start >= 0:
        if text.isascii():
            row = text[start:start + limit]
            if row.isprintable():
                return row
        elif (matcher := _plain_ui_fullmatch()) is not None and matcher(text) is not None:
            return text[start:start + limit]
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
    if _is_plain_cells(line):
        if not line:
            return []
        if len(line) <= limit:
            return [line]
        return [line[index:index + limit] for index in range(0, len(line), limit)]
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
    if _is_plain_cells(line):
        if not line:
            return []
        length = len(line)
        if length <= limit:
            return [line]
        rows: list[str] = []
        start = 0
        while start < length:
            end = min(start + limit, length)
            if end < length:
                end = _fold_plain_at(line, start, end, limit)
            rows.append(line[start:end])
            start = end
        return rows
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


def _fold_plain_at(line: str, start: int, end: int, limit: int) -> int:
    """Where the row from START ends for plain 1-cell text when END is the first cell that does not fit."""
    if line[end - 1] == " " or line[end] == " ":
        return end
    space = line.rfind(" ", start, end)
    word = space + 1 if space >= 0 else start
    stop = min(word + limit + 1, len(line))
    after = line.find(" ", end, stop)
    if after < 0:
        after = stop
    if after - word <= limit and line[start:word].strip(" "):
        return word
    slash = line.rfind("/", word + 1, end)
    return slash + 1 if slash >= 0 else end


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
    if text.isascii():
        return len(text)
    matcher = _plain_ui_fullmatch()
    if matcher is not None and matcher(text) is not None:
        return len(text)
    return sum(width for _, width in graphemes(text))


def clip_words(text: str, width: int) -> str:
    """One line of TEXT, cut after a whole word with an ellipsis."""
    line = " ".join(clean_line(text).split())
    if cell_width(line) <= width or width <= 1:
        return fit_cells(line, max(0, width))
    words = line.split(" ")
    for end in range(len(words) - 1, 0, -1):
        cut = " ".join(words[:end]).removesuffix(" ·").rstrip(" ,;:")
        if cell_width(cut) + 1 <= width:
            return cut + "…"
    return fit_cells(line, width - 1) + "…"
