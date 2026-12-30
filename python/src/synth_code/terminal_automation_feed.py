"""Keeps the terminal's automations drawer current and sends the owner's controls."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from typing import Final

from .automation_model import AutomationAction, Snapshot
from .automation_session import READ_ERRORS, RuntimeClient, TemperSessionController
from .automation_view import AutomationsView, DetailView
from .automation_wire import AutomationError
from .automation_words import ControlRefusal, control_error_code, control_refusal
from .limits import LIMITS

__all__ = ["AutomationFeed"]

_READ_SECONDS: Final = LIMITS.journal_poll_seconds
_LOG: Final = logging.getLogger(__name__)


class AutomationFeed:
    """Reads off the frame loop: one read in flight, then the next a second later.

    A run without automations is read again only after a new journal event, because each automation
    begins with one. An idle terminal so keeps no timer. An event about an automation is read for at once: the
    list on screen would else deny for a second what the talk above it just said.
    """

    def __init__(
        self, client: RuntimeClient, submit: Callable[[Callable[[], AutomationsView]], Future[AutomationsView]],
        show: Callable[[AutomationsView], None], clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = TemperSessionController(client) if client.viewer is None else None
        self._submit = submit
        self._show = show
        self._clock = clock
        self._reading: Future[AutomationsView] | None = None
        self._shown: tuple[DetailView, ...] | None = None
        # The last view that was read, and the journal event that it has seen.
        self.latest: tuple[AutomationsView, int] | None = None
        self._next_read = clock()
        self._cursor = self._reading_at = 0
        self._changed = self._changed_read = 0  # The newest event about an automation, and the one last read for.
        self._empty_at: int | None = None  # The journal event up to which a read found no automation.

    def snapshot(self) -> Snapshot | None:
        return None if self._session is None else self._session.latest

    def refresh(self) -> None:
        """Read at the next `poll`, without waiting out the interval."""
        self._next_read = self._clock()
        self._empty_at = None

    def name_panels(self, names: Mapping[str, str]) -> None:
        if self._session is not None and self._session.name_panels(names):
            self.refresh()

    def poll(self, cursor: int = 0, changed: int = 0) -> None:
        """Show a finished read, and start the next when it is due.

        ``cursor`` is the newest journal event here and ``changed`` the newest one about an automation.
        """
        if self._session is None:
            return
        self._cursor, self._changed = cursor, changed
        if self._reading is not None and self._reading.done():
            finished, self._reading = self._reading, None
            self._next_read = self._clock() + _READ_SECONDS
            try:
                view = finished.result()
                self.latest = view, self._reading_at
                self._empty_at = None if view.details else self._reading_at
                self._present(view)
            except READ_ERRORS as error:
                # The drawer keeps its last rows; the diagnostics log says why (qjd39).
                _LOG.warning("automations not read: code=%s error=%s: %s",
                             control_error_code(error), type(error).__name__, error)
        due = self._empty_at != cursor and self._clock() >= self._next_read
        if self._reading is None and (due or self._changed != self._changed_read):
            self._reading_at, self._changed_read = cursor, changed
            self._reading = self._submit(self._session.projection)

    def _present(self, view: AutomationsView) -> None:
        """Redraw only for a change the owner can see; the read's own time is not one."""
        if view.details != self._shown:
            self._shown = view.details
            self._show(view)

    def timeout_ms(self) -> int | None:
        """How long the frame loop may sleep before the next read is due."""
        if self._session is None or self._reading is not None or self._empty_at == self._cursor:
            return None
        return max(0, round((self._next_read - self._clock()) * 1000))

    def control(self, automation_id: str, action: AutomationAction) -> ControlRefusal | None:
        """Send a control and show its effect. Returns the words when it was not simply applied."""
        if self._session is None:
            return self._refused(automation_id, action, AutomationError(
                "automation_owner_required", "a viewer cannot control automations"))
        try:
            self._session.perform_action(automation_id, action)
        except (AutomationError, *READ_ERRORS) as error:
            return self._refused(automation_id, action, error)
        try:
            self._present(self._session.projection())
        except READ_ERRORS as error:
            return self._refused(automation_id, action, AutomationError("automation_list_unread", str(error)))
        return None

    def _refused(self, automation_id: str, action: AutomationAction, error: Exception) -> ControlRefusal:
        """Every control without a result leaves its typed code in the diagnostics log (qjd39)."""
        refusal = control_refusal(action, error)
        _LOG.warning("owner control not applied: action=%s automation=%s code=%s error=%s: %s",
                     action.value, automation_id, refusal.code, type(error).__name__, error)
        self.refresh()
        return refusal
