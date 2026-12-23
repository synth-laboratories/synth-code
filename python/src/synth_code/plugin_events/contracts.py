"""One event as a package sees it, and one projection's state at a cursor."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from ..plugin_sdk.contracts import JsonObject

__all__ = ("EventCode", "EventRefused", "JournalEvent", "ProjectionState")


class EventCode(StrEnum):
    PACKAGE_OFF = "plugin_events_package_off"
    NOT_GRANTED = "plugin_events_not_granted"
    PROJECTION_UNKNOWN = "plugin_events_projection_unknown"
    PACKAGE_CHANGED = "plugin_events_package_changed"
    EVENT_INVALID = "plugin_events_event_invalid"
    GAP = "plugin_events_gap"
    HANDLER_FAILED = "plugin_events_handler_failed"
    STATE_INVALID = "plugin_events_state_invalid"


class EventRefused(RuntimeError):
    """The projection stays where it was. ``cursor`` is the last event it has applied."""

    def __init__(self, code: EventCode, package: str, cursor: int, detail: str) -> None:
        self.code, self.package, self.cursor, self.detail = code, package, cursor, detail
        super().__init__(f"{code.value}: {package} at {cursor}: {detail}")


@dataclass(frozen=True, slots=True)
class JournalEvent:
    """``id`` names the event for good: the run it came from and its place in that run's journal."""

    id: str
    source: str
    seq: int
    kind: str
    schema_version: int
    at: str
    actor: str
    payload: JsonObject

    @classmethod
    def decode(cls, raw: Mapping[str, object]) -> JournalEvent:
        """The runtime's own frame. Anything but its exact types is refused, not repaired."""
        identity, seq, kind = raw["event_id"], raw["seq"], raw["kind"]
        version, at, actor, payload = raw["kind_version"], raw["committed_at"], raw["actor"], raw["payload"]
        if not (
            isinstance(identity, str) and type(seq) is int and isinstance(kind, str) and type(version) is int
            and isinstance(at, str) and isinstance(actor, str) and isinstance(payload, dict)
        ):
            raise ValueError("the event frame has a field of another type")
        source, _, place = identity.rpartition("/")
        if not source or place != str(seq):
            raise ValueError("the event's name is not its run and place")
        return cls(identity, source, seq, kind, version, at, actor, payload)

    def wire(self) -> JsonObject:
        return {
            "id": self.id, "source": self.source, "seq": self.seq, "kind": self.kind,
            "schema_version": self.schema_version, "at": self.at, "actor": self.actor, "payload": self.payload,
        }


@dataclass(frozen=True, slots=True)
class ProjectionState:
    """``state`` is None until the first event the projection asked for."""

    package: str
    revision: str
    projection: str
    source: str
    cursor: int
    state: JsonObject | None

    @property
    def digest(self) -> str:
        """Equal for two states that agree at one cursor, however each was reached."""
        body = json.dumps(
            [self.revision, self.projection, self.source, self.cursor, self.state], sort_keys=True, allow_nan=False
        )
        return hashlib.sha256(body.encode()).hexdigest()
