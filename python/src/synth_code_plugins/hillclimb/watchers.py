"""Derive the Temper watcher strip for one Hillclimb AR run directory (SYN-6492).

Hillclimb's Temper Boxes (``stall_watchdog`` and friends) live in the gateway or in the
Hillclimb TUI process; the AR runner persists none of them into the run directory. This
module therefore *derives* two read-only watchers from the files the runner does write and
labels them ``derived`` in the owner column:

- ``stall``: armed while the run is active; fires when the Temper machine records no
  dispatch or settle progress (``temper_transition`` events) for ``stall_seconds``.
- ``lane-failure``: fires on every ``lane_failed`` event.

Each row mirrors the ``TemperBoxSnapshot`` field names (``box_id``, ``template``,
``owner_kind``/``owner_id``, ``phase``, ``fire_count``, ``last_fired_at``, ``last_output``)
and carries the exact ``events.jsonl#L<n>`` line that drove it. Rows hold no ages or
wall-clock readings, so a repeated delivery of the same files yields the same payload; only
crossing the stall threshold changes it. Row order is fixed, so a selected row stays
selected when a watcher fires.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from synth_code.views import Table, TableRow

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.records import COUNT, record, sequence, text

from .ar_run import ArInputCode, ArInputError, read_numbered_jsonl

__all__ = [
    "EVENTS_FILE",
    "STALL_SECONDS",
    "WATCHERS_SCHEMA",
    "WATCHER_RECORD",
    "WatcherId",
    "WatcherPhase",
    "derive_watchers",
    "follow",
    "present",
    "read_watchers",
]

EVENTS_FILE = "events.jsonl"
STALL_SECONDS = 120.0
_OWNER_KIND = "derived"
_OWNER_ID = "hillclimb-ar"
_REASON_CHARS = 120
_TERMINAL = frozenset({"completed", "cancelled", "failed"})


class WatcherId(StrEnum):
    STALL = "stall"
    LANE_FAILURE = "lane-failure"


class WatcherPhase(StrEnum):
    """Mirrors Temper Box phases, plus the two honest absences."""

    ARMED = "armed"
    FIRED = "fired"
    COMPLETED = "completed"
    UNAVAILABLE = "unavailable"


WATCHER_RECORD = record(
    ("box_id", "phase"),
    box_id=text(32),
    template=text(32),
    watching=text(96),
    owner_kind=text(16),
    owner_id=text(32),
    phase=text(16),
    fire_count=COUNT,
    last_fired_at=text(32),
    last_output=text(_REASON_CHARS),
    evidence=text(64),
)
WATCHERS_SCHEMA = record(
    ("run", "status"),
    run=text(128),
    status=text(32),
    watchers=sequence(WATCHER_RECORD, 4),
)
_POLL_SECONDS = 1.0


def _timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _row(watcher: WatcherId, template: str, watching: str, phase: WatcherPhase, **fields: object) -> dict:
    row = {
        "box_id": watcher.value,
        "template": template,
        "watching": watching,
        "owner_kind": _OWNER_KIND,
        "owner_id": _OWNER_ID,
        "phase": phase.value,
        "fire_count": 0,
    }
    row.update({key: value for key, value in fields.items() if value is not None})
    return row


def _ref(line: int) -> str:
    return f"{EVENTS_FILE}#L{line}"


def _stall(events: list[tuple[int, dict]], now: datetime, stall_seconds: float) -> dict:
    watching = f"Temper dispatch/settle progress ({stall_seconds:g}s)"
    terminal = any(
        event.get("kind") == "completed" and event.get("status") in _TERMINAL for _, event in events
    )
    progress: tuple[int, datetime, tuple[object, object]] | None = None
    for line, event in events:
        if event.get("kind") != "temper_transition":
            continue
        counts = (event.get("dispatched"), event.get("settled"))
        at = _timestamp(event.get("timestamp_utc"))
        if at is not None and (progress is None or counts != progress[2]):
            progress = (line, at, counts)
    if terminal:
        return _row(WatcherId.STALL, "stall_watchdog", watching, WatcherPhase.COMPLETED,
                    evidence=_ref(progress[0]) if progress else None)
    if progress is None:
        return _row(WatcherId.STALL, "stall_watchdog", watching, WatcherPhase.ARMED,
                    last_output="no Temper progress recorded yet")
    line, at, (dispatched, settled) = progress
    if (now - at).total_seconds() < stall_seconds:
        return _row(WatcherId.STALL, "stall_watchdog", watching, WatcherPhase.ARMED, evidence=_ref(line))
    return _row(
        WatcherId.STALL, "stall_watchdog", watching, WatcherPhase.FIRED,
        fire_count=1,
        last_fired_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        last_output=f"no progress since {dispatched} dispatched / {settled} settled"[:_REASON_CHARS],
        evidence=_ref(line),
    )


def _lane_failure(events: list[tuple[int, dict]]) -> dict:
    watching = "lane_failed events"
    failures = [(line, event) for line, event in events if event.get("kind") == "lane_failed"]
    if not failures:
        return _row(WatcherId.LANE_FAILURE, "lane_failure", watching, WatcherPhase.ARMED)
    line, event = failures[-1]
    lane = event.get("tag", event.get("slot_tag", event.get("lane_id")))
    at = _timestamp(event.get("timestamp_utc"))
    return _row(
        WatcherId.LANE_FAILURE, "lane_failure", watching, WatcherPhase.FIRED,
        fire_count=len(failures),
        last_fired_at=at.strftime("%Y-%m-%dT%H:%M:%SZ") if at else None,
        last_output=f"{lane} {event.get('error_type', 'error')}: {event.get('error', '')}"[:_REASON_CHARS],
        evidence=_ref(line),
    )


def derive_watchers(
    events: list[tuple[int, dict]] | None, *, now: datetime, stall_seconds: float = STALL_SECONDS
) -> list[dict]:
    """The derived watcher rows from ``(line, event)`` pairs, stall first.

    ``events`` is ``None`` when the run has no readable ``events.jsonl``; both rows then read
    ``unavailable`` rather than a healthy ``armed``.
    """
    if events is None:
        return [
            _row(WatcherId.STALL, "stall_watchdog", "Temper progress", WatcherPhase.UNAVAILABLE,
                 last_output=f"{EVENTS_FILE} is not readable"),
            _row(WatcherId.LANE_FAILURE, "lane_failure", "lane_failed events", WatcherPhase.UNAVAILABLE,
                 last_output=f"{EVENTS_FILE} is not readable"),
        ]
    return [_stall(events, now, stall_seconds), _lane_failure(events)]


def _fired(row: dict) -> str:
    at = row.get("last_fired_at")
    return at[11:19] + "Z" if isinstance(at, str) and len(at) >= 19 else "—"


def present(data: dict, selected: str | None) -> Table:
    """The compact strip: one keyed row per watcher, in a fixed order.

    Four columns so the 48-column tier stays legible: the owner rides with the watcher id,
    the fire time with the state, and the evidence line closes the row.
    """
    rows = data.get("watchers")
    headers = ("Watcher", "State", "Reason", "Evidence")
    if rows is None:
        return Table(headers, (TableRow(("watchers", "unavailable", "run exposes no watcher state", "—"), "none"),))
    return Table(
        headers,
        tuple(
            TableRow(
                (
                    f"{row['box_id']} ({row['owner_kind']})",
                    row["phase"]
                    + (f"×{row['fire_count']}" if row.get("fire_count", 0) > 1 else "")
                    + (f" {_fired(row)}" if row.get("last_fired_at") else ""),
                    row.get("last_output") or row.get("watching") or "",
                    row.get("evidence") or "—",
                ),
                row["box_id"],
            )
            for row in rows
        ),
    )

def read_watchers(path: Path, *, now: datetime) -> dict:
    """The ``hillclimb-ar-watchers-state`` payload of one AR run directory."""
    if not path.is_dir():
        raise ArInputError(ArInputCode.NOT_RUN_DIRECTORY, str(path))
    events = read_numbered_jsonl(path / EVENTS_FILE)
    runs = {event["run_id"] for _, event in events or () if isinstance(event.get("run_id"), str)}
    if len(runs) > 1:
        raise ArInputError(ArInputCode.RUN_IDENTITY_CHANGED, ", ".join(sorted(runs)))
    status = next(
        (event["status"] for _, event in reversed(events or ())
         if event.get("kind") == "completed" and event.get("status") in _TERMINAL),
        "running",
    )
    return {
        "run": next(iter(runs), path.name)[:128],
        "status": status,
        "watchers": derive_watchers(events, now=now),
    }


def follow(source, endpoint: str | None) -> None:
    """Publish the strip when it changes; a repeated identical read publishes nothing."""
    if not endpoint:
        raise ValueError(f"{source.spec.id} requires a run directory endpoint")
    path = Path(endpoint).resolve(strict=True)
    previous: dict | None = None
    while True:
        payload = read_watchers(path, now=datetime.now(UTC))
        if previous is None:
            source.bind_job(payload["run"], {"run": payload["run"]})
            source.health(Health.CONNECTED)
        elif previous["run"] != payload["run"]:
            raise ArInputError(ArInputCode.RUN_IDENTITY_CHANGED, f"{previous['run']} -> {payload['run']}")
        if payload != previous:
            source.update(payload)
            previous = payload
        if payload["status"] in _TERMINAL:
            return
        time.sleep(_POLL_SECONDS)
