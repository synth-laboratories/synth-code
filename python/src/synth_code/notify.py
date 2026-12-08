"""Terminal notifications when a turn finishes or an approval starts waiting (SYN-6453).

``NotifyMode`` is a persisted view setting (``notify`` in the saved view), defaulting to
``DEFAULT_NOTIFY_MODE``. ``Notifier`` fires only on transitions, so a frame that repaints
the same state never notifies twice.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import Command


class NotifyMode(Enum):
    OFF = "off"
    BELL = "bell"
    OSC9 = "osc9"


DEFAULT_NOTIFY_MODE = NotifyMode.BELL


class NotifyEvent(Enum):
    TURN_FINISHED = "turn_finished"
    APPROVAL_WAITING = "approval_waiting"


_MESSAGES = {
    NotifyEvent.TURN_FINISHED: "Synth Code: turn finished",
    NotifyEvent.APPROVAL_WAITING: "Synth Code: approval waiting",
}
BEL = b"\x07"
# OSC 9 (iTerm2, WezTerm, Kitty, Windows Terminal): ESC ] 9 ; text ST.
OSC9_PREFIX = b"\x1b]9;"
OSC_TERMINATOR = b"\x1b\\"


def notify_mode(value: str) -> NotifyMode:
    """Decode the saved setting; an unknown value raises ``ValueError`` naming the choices."""
    try:
        return NotifyMode(value)
    except ValueError:
        choices = ", ".join(mode.value for mode in NotifyMode)
        raise ValueError(f"Expected notify {choices}; got {value!r}") from None


@dataclass(frozen=True, slots=True)
class NotifyChange:
    """``/notify MODE`` result: the terminal sets the notifier and saves the view."""

    mode: NotifyMode

    @property
    def status_line(self) -> str:
        return f"Notifications: {self.mode.value}"


def notify_command(rest: str) -> NotifyChange:
    """Parse ``/notify off|bell|osc9``; anything else raises ``ValueError`` naming the choices."""
    return NotifyChange(notify_mode(rest.strip()))


def notify_handler(command: Command, _client: object) -> NotifyChange:
    """Registry handler for ``/notify``."""
    return notify_command(command.rest)


def encode(mode: NotifyMode, event: NotifyEvent) -> bytes:
    if mode is NotifyMode.OFF:
        return b""
    if mode is NotifyMode.BELL:
        return BEL
    # Control characters inside the payload would end or corrupt the escape sequence.
    text = "".join(ch for ch in _MESSAGES[event] if ch.isprintable())
    return OSC9_PREFIX + text.encode("utf-8") + OSC_TERMINATOR


class Notifier:
    """Watches per-frame state and writes one notification per rising edge."""

    def __init__(self, mode: NotifyMode, write: Callable[[bytes], object]):
        self.mode = mode
        self._write = write
        self._turn_running = False
        self._approval_waiting = False

    def observe(self, *, turn_running: bool, approval_waiting: bool) -> tuple[NotifyEvent, ...]:
        """Record a frame; returns (and writes) the events that just began."""
        events = []
        if self._turn_running and not turn_running:
            events.append(NotifyEvent.TURN_FINISHED)
        if approval_waiting and not self._approval_waiting:
            events.append(NotifyEvent.APPROVAL_WAITING)
        self._turn_running, self._approval_waiting = turn_running, approval_waiting
        for event in events:
            if payload := encode(self.mode, event):
                self._write(payload)
        return tuple(events)
