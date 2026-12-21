"""Read the committed measurement for one verifiably paused native panel stream."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .limits import LIMITS
from .client import bound_workspace
from .source_measurement import SourceMeasurement
from .temper import sha256_digest

_STORE_BYTES_MAX = LIMITS.paused_measurement_store_bytes_max
PANEL_POLL_MS = LIMITS.paused_measurement_panel_poll_ms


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


def owner_workspace(client) -> Path | None:
    if getattr(client, "viewer", None) is not None:
        return None
    try:
        workspace = bound_workspace(client)
    except (AttributeError, EOFError, KeyError, OSError, TypeError, ValueError):
        return None
    return workspace if workspace.is_absolute() else None


class PausedMeasurements:
    def __init__(self, workspace: Path | str | None, run: str) -> None:
        self._path = _store_path(workspace)
        self._run = run
        self._stamp: tuple[int, int, int, int] | None = None
        self._streams: tuple[dict, ...] = ()

    def _read(self) -> tuple[dict, ...]:
        if self._path is None:
            return ()
        try:
            observed = self._path.lstat()
            stamp = _file_stamp(observed)
            if not stat.S_ISREG(observed.st_mode) or not 0 < observed.st_size <= _STORE_BYTES_MAX:
                return ()
            if stamp == self._stamp:
                return self._streams
            with os.fdopen(os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
                if _file_stamp(os.fstat(file.fileno())) != stamp:
                    return ()
                raw = file.read(_STORE_BYTES_MAX + 1)
                if len(raw) != observed.st_size or _file_stamp(os.fstat(file.fileno())) != stamp:
                    return ()
                from .companion.storage import decode

                data = decode(raw)
        except (OSError, ValueError):
            return ()
        from .companion.temper_store_codec import TEMPER_STORE_SCHEMA

        streams = data.get("streams")
        if data.get("schema_version") != TEMPER_STORE_SCHEMA or not isinstance(streams, list):
            return ()
        self._stamp = stamp
        self._streams = tuple(stream for stream in streams if isinstance(stream, dict))
        return self._streams

    def get(self, panel: str, source: str, view: str, digest: str | None) -> PausedMeasurement | None:
        if digest is None:
            return None
        candidates = []
        for stream in self._read():
            binding = stream.get("native_binding")
            if isinstance(binding, dict) and all(binding.get(key) == value for key, value in (
                ("run", self._run), ("panel", panel), ("source", source), ("view", view),
                ("registration_sha256", digest),
            )):
                candidates.append((stream, binding))
        if len(candidates) != 1:
            return None
        stream, binding = candidates[0]
        return _project(stream, binding, self._run, panel, source)


def _store_path(workspace: Path | str | None) -> Path | None:
    """The workspace Temper store; none when the release scope leaves the companion package out."""
    if workspace is None:
        return None
    try:
        from .companion.temper_store_codec import workspace_temper_store_path
    except ModuleNotFoundError as error:
        if error.name != f"{__package__}.companion":
            raise
        return None
    return workspace_temper_store_path(Path(workspace))


def _file_stamp(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _project(stream: dict, binding: dict, run: str, panel: str, source: str) -> PausedMeasurement | None:
    spec, link, cursor = stream.get("spec"), binding.get("monitor_link"), stream.get("last_committed_cursor")
    if (
        stream.get("lifecycle") != "paused"
        or not isinstance(spec, dict)
        or spec.get("linked_panels") != [panel]
        or spec.get("sink_kind") != "panel"
        or spec.get("sink_target") != panel
        or spec.get("source_id") != source
        or spec.get("source_kind") != "journal_events"
        or spec.get("owner_role") != "owner"
        or not isinstance(link, dict)
        or not _still_paused(link.get("pending"))
        or type(cursor) is not int
        or cursor < 0
    ):
        return None
    receipt = link.get("receipt")
    if not isinstance(receipt, dict) or receipt.get("action") != "pause":
        return None
    from .companion.temper_monitor_link import validate as validate_monitor_link
    from .companion.temper_native_stream import validate_binding

    try:
        validate_binding(binding)
        validate_monitor_link(link, spec.get("subscription_id"), run, "paused")
    except ValueError:
        return None
    if cursor > binding["after"] or cursor >= receipt["seq"]:
        return None
    projection_cursor = binding.get("projection_cursor", cursor)
    if type(projection_cursor) is not int or not 0 <= projection_cursor <= cursor:
        return None
    filtered = binding.get("filtered_since_projection")
    if projection_cursor < cursor:
        if (
            not isinstance(filtered, dict)
            or filtered.keys() != {"count", "through"}
            or type(filtered["through"]) is not int
            or filtered["through"] != cursor
            or type(filtered["count"]) is not int
            or not 0 < filtered["count"] <= cursor - projection_cursor
        ):
            return PausedMeasurement(0, None)
    elif filtered is not None:
        return PausedMeasurement(0, None)
    measurement = _committed_value(binding, run, projection_cursor)
    return PausedMeasurement(projection_cursor if measurement is not None else 0, measurement)


def _still_paused(pending: object) -> bool:
    """A Resume that has not landed (refused or still in flight) leaves the stream paused: the row
    keeps saying Paused, as the drawer does (qha39: it fell back to `View out of date`)."""
    return pending is None or (isinstance(pending, dict) and pending.get("action") == "resume")


def _committed_value(binding: dict, run: str, cursor: int) -> SourceMeasurement | None:
    exact = None
    for entry in binding["receipts"]:
        item = entry.get("item") if isinstance(entry, dict) else None
        seq = item.get("cursor") if isinstance(item, dict) else None
        if type(seq) is not int:
            return None
        if seq == cursor:
            if entry.get("outcome") != "committed" or exact is not None:
                return None
            exact = item
        elif seq > cursor and entry.get("outcome") != "filtered":
            return None
    retained = binding.get("last_committed_item") if "projection_cursor" in binding else exact
    if exact is not None and exact != retained:
        return None
    if (
        cursor == 0
        or not isinstance(retained, dict)
        or type(retained.get("cursor")) is not int
        or retained["cursor"] != cursor
        or retained.get("event_kind") != "state"
    ):
        return None
    envelope = retained.get("payload")
    if (
        not isinstance(envelope, dict)
        or envelope.get("native_event_id") != f"{run}/{cursor}"
        or not isinstance(envelope.get("fact_id"), str)
        or not envelope["fact_id"]
        or not isinstance(envelope.get("body"), dict)
    ):
        return None
    try:
        return SourceMeasurement.from_fact(envelope["body"].get("measurement"))
    except ValueError:
        return None
