"""Shared text sanitization and terminal cell geometry.

Widths are measured per grapheme cluster, the unit Rex and tmux paint into cells
(r4 evidence: ``docs/engine-v2/evidence/tui-review-20261206/r4/terminals``). The
segmenter below is a small subset of UAX #29 that covers combining marks, ZWJ
sequences, variation selectors, emoji modifiers, tags and regional-indicator pairs.
"""

from __future__ import annotations

import ctypes
import re
from collections.abc import Iterator
from unicodedata import category

__all__ = [
    "cell_width",
    "fit_cells",
    "graphemes",
    "render_char",
    "sanitize_text",
    "wrap_cells",
]

_ANSI_STRIP_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
)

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
    cleaned = cleaned.replace("\x1b", _REPLACEMENT)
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


def graphemes(text: str) -> Iterator[tuple[str, int]]:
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
    if limit <= 0:
        return ""
    out: list[str] = []
    used = 0
    for cluster, width in graphemes(sanitize_text(text)):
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


def cell_width(text: str) -> int:
    """Measure text already prepared for terminal painting."""
    return sum(width for _, width in graphemes(text))
