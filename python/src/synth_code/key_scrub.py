"""Takes a key out of what a service sends back, also where it lies across two pieces (SUB-1526).

It finds the key as it is, percent-encoded and in Base64 as a whole. A service that changes it in another way is
not caught. Each find is replaced by as many stars, so a length that was announced stays true.
"""

from __future__ import annotations

import base64
from typing import Final
from urllib.parse import quote

__all__ = ("Scrubber",)

_STAR: Final = b"*"


class Scrubber:
    def __init__(self, key: str) -> None:
        raw = key.encode()
        self._forms = tuple(dict.fromkeys((raw, quote(key, safe="").encode(), base64.b64encode(raw).rstrip(b"="))))
        self._held = b""

    def whole(self, text: str) -> str:
        """TEXT that is complete, such as a header."""
        return self._clean(text.encode("utf-8", "surrogateescape")).decode("utf-8", "surrogateescape")

    def next(self, block: bytes) -> bytes:
        """What can be passed on now. An end that may be the start of a key waits for the next piece."""
        text = self._clean(self._held + block)
        keep = max(self._start(text, form) for form in self._forms)
        self._held = text[len(text) - keep:]
        return text[:len(text) - keep]

    def rest(self) -> bytes:
        held, self._held = self._held, b""
        return held

    def _clean(self, text: bytes) -> bytes:
        for form in self._forms:
            text = text.replace(form, _STAR * len(form))
        return text

    @staticmethod
    def _start(text: bytes, form: bytes) -> int:
        longest = min(len(form) - 1, len(text))
        return next((size for size in range(longest, 0, -1) if text.endswith(form[:size])), 0)
