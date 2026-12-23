"""The Side Angel card that an overlay shows, and its keys.

The terminal owns the frame. This follows the monitor of the overlay in force, so a card that is
hidden or replaced is never counted as seen and never takes Enter.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import Protocol

from .commands import FillDraft, Overlay, StatusRow

__all__ = ("CardMonitor", "CompanionCard")

REFRESH_MS = 1000


class CardMonitor(Protocol):
    text: str

    @property
    def hint(self) -> str: ...
    def render(self, width: int, height: int, *, keys: bool = True) -> str: ...
    def flush(self, rows: Sequence[tuple]) -> None: ...
    def hide(self) -> None: ...
    def act(self) -> FillDraft | StatusRow | None: ...
    def press(self, key: int | str, suspend: Callable[[], AbstractContextManager[None]]) -> StatusRow | None: ...


class CompanionCard:
    def __init__(self) -> None:
        self._monitor: CardMonitor | None = None

    def show(self, overlay: Overlay) -> None:
        self._close()
        self._monitor = getattr(overlay, "monitor", None)

    def project(self, overlay: str, command: str, width: int, height: int, *, keys: bool) -> tuple[str, str]:
        """The overlay and its command for this frame; a card draws itself again for its size. KEYS: they are the card's now."""
        if self._monitor is None:
            return overlay, command
        if overlay != self._monitor.text:
            self._close()
            return overlay, command
        return self._monitor.render(width, height, keys=keys), ""

    def flush(self, rows: Sequence[tuple]) -> None:
        if self._monitor is not None:
            self._monitor.flush(rows)

    @property
    def refresh_ms(self) -> int | None:
        return None if self._monitor is None else REFRESH_MS

    @property
    def hint(self) -> str:
        """The keys and their actions' own names, as the agent panels write theirs."""
        return "" if self._monitor is None else self._monitor.hint

    def enter(self) -> FillDraft | StatusRow | None:
        return None if self._monitor is None else self._monitor.act()

    def press(self, key: int | str, suspend: Callable[[], AbstractContextManager[None]]) -> StatusRow | None:
        """A key of the card itself. None: the key is not the card's, so it writes in the message as always."""
        return None if self._monitor is None else self._monitor.press(key, suspend)

    def _close(self) -> None:
        if self._monitor is not None:
            self._monitor.hide()
            self._monitor = None
