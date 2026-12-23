"""The value a paused panel stopped at, from the run's journal."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from functools import partial
from typing import Final

from .automation_model import AutomationState, HistoryEvent, PanelDefinition, Snapshot
from .automation_session import READ_ERRORS, RuntimeClient
from .automation_wire import decode_snapshot
from .limits import LIMITS
from .source_measurement import SourceMeasurement
from .temper.errors import sha256_digest
from .ui_worker import WorkerBusy

PANEL_POLL_MS = LIMITS.paused_measurement_panel_poll_ms
_PAGE_EVENTS: Final = 50
_WINDOW_EVENTS: Final = 256
_WINDOW_GROWTH: Final = 8
_LOG: Final = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PausedMeasurement:
    journal_seq: int
    measurement: SourceMeasurement | None

    def rows(self) -> tuple[tuple[str, str | int | float], ...]:
        measurement = self.measurement
        if measurement is None:
            return (("Last committed value", "Unavailable"),)
        return (
            ("Project", measurement.project),
            ("Last committed value", measurement.value),
            ("Source cursor", measurement.source_cursor),
        )


def paused_row_text(measurement: SourceMeasurement | None) -> str:
    """The one row a paused owner panel paints.

    The panel's name leads, like its live siblings (`Intake · Last value 11`); the paused
    state stays verbatim at the end (qft39 showed a bare, unnamed `Paused · Last 4 · Cursor 4`).
    """
    if measurement is None:
        return "Paused · Last committed value unavailable"
    return f"{measurement.project} · Paused · Last {measurement.value} · Cursor {measurement.source_cursor}"


def resumed_row_text(measurement: SourceMeasurement) -> str:
    """The row a just-resumed panel paints until its next tick: `Open reviews · Resumed · Last 4 · Cursor 4`."""
    return f"{measurement.project} · Resumed · Last {measurement.value} · Cursor {measurement.source_cursor}"


_PANEL_MONITOR = re.compile(r"panel\.(?P<panel>.+)\.(?:stale|shape)")
_PANEL_HASH = re.compile(r"(?:^live-)|(?:[-_][0-9a-f]{8,64}$)")


def owner_removed_panel(event: Mapping) -> str | None:
    """The panel whose checks the owner's Remove ended, from `monitor.removed` / `monitor.control`.

    The panel stays mounted by design (1eaa8a35a); its row must stop looking live.
    """
    data = event.get("payload") or {}
    if data.get("actor") != "owner":
        return None
    if event.get("kind") == "monitor.removed":
        identity = data.get("identity")
        monitor = identity.get("monitor_id") if isinstance(identity, Mapping) else None
    elif event.get("kind") == "monitor.control" and data.get("action") == "remove":
        monitor = data.get("monitor_id")
    else:
        return None
    match = _PANEL_MONITOR.fullmatch(monitor) if isinstance(monitor, str) else None
    return match["panel"] if match else None


def removed_row_text(panel: str, project: str | None = None) -> str:
    """The one row a panel whose automation the owner removed paints: `Open reviews · Removed`."""
    words = project or _PANEL_HASH.sub("", panel).replace("-", " ").replace("_", " ").strip()
    return f"{words[:1].upper() + words[1:] if words else 'Panel'} · Removed"


def registration_digest(registration: dict) -> str | None:
    if registration.get("transport") == "push" and "state" in (registration.get("facts") or {}):
        return sha256_digest(registration)
    return None


class SnapshotReader:
    """The run's automations, read again after `PANEL_POLL_MS`. For a client with no drawer of its own."""

    def __init__(self, client: RuntimeClient, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self._clock = clock
        self._last: Snapshot | None = None
        self._read_at: float | None = None

    def __call__(self) -> Snapshot | None:
        now = self._clock()
        if self._client.viewer is None and (self._read_at is None or now - self._read_at >= PANEL_POLL_MS / 1000):
            self._read_at = now
            try:
                self._last = decode_snapshot(self._client.send("automation.list"), self._client.run)
            except READ_ERRORS as error:
                # The panel keeps the state it last knew; the drawer reports the fault.
                _LOG.warning("automations not read for a panel: error=%s: %s", type(error).__name__, error)
        return self._last


class PausedMeasurements:
    """What each paused panel showed when its automation was paused."""

    def __init__(
        self, client: RuntimeClient, automations: Callable[[], Snapshot | None],
        submit: Callable[[Callable[[], PausedMeasurement]], Future[PausedMeasurement]],
    ) -> None:
        self._client = client
        self._automations = automations
        self._submit = submit
        self._values: dict[tuple[str, int], Future[PausedMeasurement]] = {}

    def get(self, panel: str, source: str, view: str) -> PausedMeasurement | None:
        """The paused value of this mounted panel; `None` while it is live, or not read yet."""
        paused_at = self._paused_at(panel, source, view)
        if paused_at is None:
            return None
        key = panel, paused_at
        value = self._values.get(key)
        if value is None:
            try:
                value = self._submit(partial(last_measurement, self._client, source, view, paused_at))
            except WorkerBusy:
                return None  # asked again on the next frame
            self._values = {**{old: kept for old, kept in self._values.items() if old[0] != panel}, key: value}
        if not value.done():
            return None
        try:
            return value.result()
        except (*READ_ERRORS, KeyError, TypeError, ValueError) as error:
            _LOG.warning("paused value not read: panel=%s error=%s: %s", panel, type(error).__name__, error)
            return PausedMeasurement(0, None)

    def _paused_at(self, panel: str, source: str, view: str) -> int | None:
        snapshot = self._automations()
        rows = () if snapshot is None else snapshot.automations
        for row in rows:
            if (
                row.state is AutomationState.PAUSED
                and isinstance(row.definition, PanelDefinition)
                and (row.definition.panel_id, row.definition.source, row.definition.view) == (panel, source, view)
            ):
                return next((entry.seq for entry in row.history if entry.event is HistoryEvent.PAUSED), None)
        return None


def inline(read: Callable[[], PausedMeasurement]) -> Future[PausedMeasurement]:
    """Run a read on the caller's own thread, for a client that has no frame loop to hold up."""
    done: Future[PausedMeasurement] = Future()
    try:
        done.set_result(read())
    except (*READ_ERRORS, KeyError, TypeError, ValueError) as error:
        done.set_exception(error)
    return done


def last_measurement(client: RuntimeClient, source: str, view: str, through: int) -> PausedMeasurement:
    """The source's newest state fact committed at or before `through`, read back from the journal."""
    window = _WINDOW_EVENTS
    head = _page(client, source, view, after=0, limit=1)["head"]
    upper = min(through, head)
    while True:
        after = max(0, upper - window)
        found: PausedMeasurement | None = None
        cursor = after
        while cursor < upper:
            page = _page(client, source, view, after=cursor, limit=_PAGE_EVENTS)
            for event in page["events"]:
                fact = event["payload"]
                if event["seq"] <= upper and event["kind"] == "source.fact" and fact["kind"] == "state":
                    found = PausedMeasurement(
                        event["seq"], SourceMeasurement.from_fact(fact["payload"].get("measurement")))
            if page["cursor"] <= cursor:
                break
            cursor = page["cursor"]
        if found is not None or after == 0:
            return found or PausedMeasurement(0, None)
        window *= _WINDOW_GROWTH


def _page(client: RuntimeClient, source: str, view: str, *, after: int, limit: int) -> dict:
    page = client.send("source.events", source=source, view_id=view, after=after, limit=limit)
    if not isinstance(page, dict) or page.get("run") != client.run:
        raise ValueError("source_page_invalid")
    return page
