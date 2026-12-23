"""One stop signal shared by a provider request and whoever may end it."""

from __future__ import annotations

import threading

__all__ = ("CancellationToken",)


class CancellationToken:
    """A thread-safe stop signal with the reason it was given."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason = ""

    def cancel(self, reason: str = "user_cancelled") -> None:
        self._reason = reason
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason
