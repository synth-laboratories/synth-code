"""A request's path, read once and in one way only (SUB-1526).

The broker matches a path and the service serves it. If the two could read it differently, a path that looks
allowed could reach something else. So a path with an escaped slash, a second escape, `.` or `..`, an empty part,
a `;` or a control character is refused, and the service gets the path that was matched, written anew.
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import quote, unquote_to_bytes

from .key_refusal import KeyFault, KeyRefused

__all__ = ("parts_of", "written")

_ESCAPE: Final = re.compile(r"%(?![0-9A-Fa-f]{2})")
_QUERY: Final = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@/?%-]*")
_CLOSED: Final = frozenset("/\\%;?#")


def parts_of(target: str) -> tuple[tuple[str, ...], str]:
    """The decoded parts of TARGET's path, and its query as it is. Raises KeyRefused."""
    path, _, query = target.partition("?")
    if not path.startswith("/") or _ESCAPE.search(path) or _ESCAPE.search(query) or not _QUERY.fullmatch(query):
        raise KeyRefused(KeyFault.PATH_AMBIGUOUS)
    try:
        parts = tuple(unquote_to_bytes(part).decode("utf-8") for part in path[1:].split("/"))
    except UnicodeDecodeError:
        raise KeyRefused(KeyFault.PATH_AMBIGUOUS) from None
    if any(part in ("", ".", "..") or not part.isprintable() or _CLOSED & set(part) for part in parts):
        raise KeyRefused(KeyFault.PATH_AMBIGUOUS)
    return parts, query


def written(parts: tuple[str, ...], query: str) -> str:
    path = "/" + "/".join(quote(part, safe="") for part in parts)
    return f"{path}?{query}" if query else path
