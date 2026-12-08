"""Terminal modes the TUI turns on, recorded so every exit path turns exactly those off.

``_run_curses`` enables bracketed paste, optionally mouse reporting, and in Rex remaps a
few indexed palette slots. ``EnabledModes`` records each one as it is enabled; ``restore``
disables them in reverse order, once. SIGTERM and SIGHUP would otherwise kill the process
without running the ``finally`` block (P1-17, SYN-6445), so ``signal_restore`` installs
handlers that restore the terminal and then re-deliver the signal with its default action.
"""
from __future__ import annotations

import os
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum, auto

__all__ = ["RESTORE_SIGNALS", "EnabledModes", "TtyMode", "signal_restore"]

BRACKETED_PASTE_ENABLE = b"\x1b[?2004h"
BRACKETED_PASTE_DISABLE = b"\x1b[?2004l"
# X10 button reports plus SGR encoding (so wheel columns past 223 survive).
MOUSE_ENABLE = b"\x1b[?1000h\x1b[?1006h"
MOUSE_DISABLE = b"\x1b[?1006l\x1b[?1000l"
# The signals a terminal session ends with besides a clean return or Ctrl+C.
RESTORE_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


class TtyMode(Enum):
    BRACKETED_PASTE = auto()
    MOUSE = auto()
    PALETTE = auto()  # indexed colour slots remapped with ``curses.init_color``


@dataclass(slots=True)
class EnabledModes:
    """Ordered record of enabled modes; ``restore`` undoes them last-in, first-out."""

    fd: int
    enabled: list[TtyMode] = field(default_factory=list)
    palette_slots: tuple[int, ...] = ()
    # Restores that are not escape bytes (curses/termios), run after the modes are off.
    teardown: list[Callable[[], None]] = field(default_factory=list)

    def enable(self, mode: TtyMode, *, palette_slots: tuple[int, ...] = ()) -> None:
        if mode is TtyMode.PALETTE:
            # The slots are already remapped by curses; only record them for the reset.
            self.palette_slots = palette_slots
        else:
            os.write(self.fd, _ENABLE[mode])
        self.enabled.append(mode)

    def restore(self) -> None:
        """Disable every enabled mode in reverse order, then run teardowns; idempotent."""
        while self.enabled:
            os.write(self.fd, self._disable_bytes(self.enabled.pop()))
        while self.teardown:
            self.teardown.pop()()

    def _disable_bytes(self, mode: TtyMode) -> bytes:
        if mode is TtyMode.PALETTE:
            slots = ";".join(map(str, self.palette_slots))
            return f"\x1b]104;{slots}\x1b\\".encode("ascii")
        return _DISABLE[mode]


_ENABLE = {TtyMode.BRACKETED_PASTE: BRACKETED_PASTE_ENABLE, TtyMode.MOUSE: MOUSE_ENABLE}
_DISABLE = {TtyMode.BRACKETED_PASTE: BRACKETED_PASTE_DISABLE, TtyMode.MOUSE: MOUSE_DISABLE}


@contextmanager
def signal_restore(modes: EnabledModes) -> Iterator[None]:
    """While active, SIGTERM/SIGHUP restore ``modes`` and then terminate as the signal would."""

    def on_signal(signum: int, _frame: object) -> None:
        modes.restore()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    previous = {signum: signal.signal(signum, on_signal) for signum in RESTORE_SIGNALS}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
