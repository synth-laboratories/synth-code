"""Shared text sanitization and terminal cell geometry."""

import ctypes
import re

__all__ = ["cell_width", "fit_cells", "render_char", "sanitize_text", "wrap_cells"]

_ANSI_STRIP_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
)

_LIBC = ctypes.CDLL(None)
_LIBC.wcwidth.argtypes = [ctypes.c_wchar]
_LIBC.wcwidth.restype = ctypes.c_int


def sanitize_text(text: str, *, expand_tabs: bool = True) -> str:
    cleaned = _ANSI_STRIP_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return cleaned.replace("\t", "  ") if expand_tabs else cleaned


def render_char(ch: str) -> tuple[str, int]:
    if (
        not ch.isprintable()
        or (0x202A <= ord(ch) <= 0x202E)
        or (0x2066 <= ord(ch) <= 0x2069)
    ):
        return " ", 1
    width = _LIBC.wcwidth(ch)
    if width < 0:
        return " ", 1
    return ch, width


def fit_cells(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    out: list[str] = []
    used = 0
    for ch in sanitize_text(text):
        rendered, width = render_char(ch)
        if width == 0:
            if not out or used >= limit:
                continue
            out.append(rendered)
            continue
        if used + width > limit:
            break
        out.append(rendered)
        used += width
    return "".join(out)


def wrap_cells(line: str, limit: int) -> list[str]:
    cap = max(8, limit)
    cleaned = sanitize_text(line)
    if not cleaned:
        return []
    pieces: list[str] = []
    current: list[str] = []
    used = 0
    for ch in cleaned:
        rendered, width = render_char(ch)
        if width == 0:
            if current:
                current.append(rendered)
            continue
        if used + width > cap and current:
            pieces.append("".join(current))
            current = [rendered]
            used = width
        else:
            current.append(rendered)
            used += width
    if current:
        pieces.append("".join(current))
    return pieces


def cell_width(text: str) -> int:
    """Measure text already prepared for terminal painting."""
    return sum(render_char(char)[1] for char in text)
