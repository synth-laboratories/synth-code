"""Which requests a page served on this machine answers."""

from __future__ import annotations

from collections.abc import Collection
from typing import Final
from urllib.parse import urlsplit

__all__ = ("host_allowed",)

_LOOPBACK: Final = frozenset({"127.0.0.1", "localhost", "::1"})


def host_allowed(header: str | None, forwarded: Collection[str] = ()) -> bool:
    """True when the Host HEADER names this machine, or a forward this server opened.

    A page on another site can point its own name at 127.0.0.1; its requests carry that name.
    Any port is fine, because a Rex forward listens on its own.
    """
    if header is None:
        return False
    if header in forwarded:
        return True
    try:
        return urlsplit(f"//{header}").hostname in _LOOPBACK
    except ValueError:
        return False
