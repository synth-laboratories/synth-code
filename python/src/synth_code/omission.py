"""Visible omission: cut content to a cap and say how much was cut (SYN-6457).

Every cap that keeps part of some text or list goes through here, so the reader
always sees an omission marker instead of a silent cut. The marker is carved out
of the cap's own budget: the result never exceeds the cap.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TypeVar

T = TypeVar("T")


def _marker(omitted: int, unit: str) -> str:
    return f"… [+{omitted} {unit} omitted]"


def clip_chars(text: str, limit: int) -> str:
    """Return ``text`` if it fits ``limit`` chars, else a head plus an omission marker."""
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(_marker(len(text), "chars")))
    return text[:keep] + _marker(len(text) - keep, "chars")


def clip_bytes(text: str, limit: int) -> str:
    """Byte-capped ``clip_chars``: the UTF-8 result is at most ``limit`` bytes."""
    data = text.encode()
    if len(data) <= limit:
        return text
    keep = max(0, limit - len(_marker(len(data), "bytes").encode()))
    head = data[:keep].decode("utf-8", errors="ignore")
    return head + _marker(len(data) - len(head.encode()), "bytes")


def more_marker(omitted: int, unit: str = "more") -> str:
    """The row text that stands in for ``omitted`` hidden rows."""
    return f"+{omitted} {unit}"


def fit_rows(items: Sequence[T], room: int) -> tuple[list[T], int]:
    """Keep the first items that fit ``room`` rows, reserving one row for "+N more".

    Returns the kept items and how many were omitted (0 when everything fits).
    """
    if len(items) <= room:
        return list(items), 0
    keep = max(0, room - 1)
    return list(items[:keep]), len(items) - keep


def fit_tail(items: Sequence[T], room: int) -> tuple[list[T], int]:
    """``fit_rows`` for newest-last lists: keeps the newest items."""
    if len(items) <= room:
        return list(items), 0
    keep = max(0, room - 1)
    return (list(items[-keep:]) if keep else []), len(items) - keep
