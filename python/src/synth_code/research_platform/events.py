"""Typed plugin event stream, deterministic projections, and bounded trigger routing.

Implements SUB-598:
- Versioned `PlatformEvent` envelope carrying `(source_id, schema_version, seq,
  cursor, dedup_key, provenance, kind, payload)`.
- Retained `EventJournal` tracking duplicates, sequence gaps, and out-of-order
  deliveries without silently corrupting cursors.
- Deterministic `EventProjection` rebuildable from retained events and verifiable
  as identical to live state at any cursor.
- Re-exports bounded `TriggerRouter` and `RuntimeGrantAuthority` from `_triggers`.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from ._triggers import (
    FilterClause,
    FilterOp,
    RuntimeGrantAuthority,
    TriggerRouter,
    TriggerRule,
    WakeDisposition,
    WakeReason,
    WakeReceipt,
)

__all__ = (
    "PLATFORM_EVENT_SCHEMA",
    "EventError",
    "EventIngestResult",
    "EventJournal",
    "EventProjection",
    "EventProvenance",
    "FilterClause",
    "FilterOp",
    "IngestStatus",
    "PlatformEvent",
    "PlatformEventKind",
    "ProjectionSnapshot",
    "RuntimeGrantAuthority",
    "TriggerRouter",
    "TriggerRule",
    "WakeDisposition",
    "WakeReason",
    "WakeReceipt",
    "canonical_digest",
)

PLATFORM_EVENT_SCHEMA: Final[str] = "synth.platform-event.v1"


class PlatformEventKind(StrEnum):
    """Typed stream kinds for runtime, tool, agent, job, source, and evaluation events."""

    RUNTIME_STATE = "runtime.state"
    TOOL_CALLED = "tool.called"
    TOOL_COMPLETED = "tool.completed"
    AGENT_STATE = "agent.state"
    AGENT_MESSAGE = "agent.message"
    JOB_STARTED = "job.started"
    JOB_COMPLETED = "job.completed"
    JOB_FAILED = "job.failed"
    EVALUATION_STARTED = "evaluation.started"
    EVALUATION_COMPLETED = "evaluation.completed"
    EVALUATION_FAILED = "evaluation.failed"
    SOURCE_DISCONNECTED = "source.disconnected"
    SOURCE_RECONNECTED = "source.reconnected"
    WORKFLOW_NODE_COMPLETED = "workflow.node_completed"


class IngestStatus(StrEnum):
    """Classification of each event entering the journal or projection."""

    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    GAP_DETECTED = "gap_detected"
    OUT_OF_ORDER = "out_of_order"


class EventError(ValueError):
    """Typed validation or contract error for plugin events and triggers."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _require_nonempty(value: object, field_name: str) -> str:
    if type(value) is not str or not value.strip() or "\x00" in value:
        raise EventError(f"invalid_{field_name}", f"{field_name} must be a non-empty string.")
    return value.strip()


def _require_nonneg_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise EventError(f"invalid_{field_name}", f"{field_name} must be a non-negative integer.")
    return value


def _require_finite(value: object, field_name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise EventError(f"invalid_{field_name}", f"{field_name} must be a finite number.")
    return float(value)


def _freeze_json(value: Any, path: str = "payload") -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EventError("non_finite_json", f"{path} contains non-finite float.")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for k, v in value.items():
            if type(k) is not str or "\x00" in k:
                raise EventError("invalid_json_key", f"{path} keys must be clean strings.")
            frozen[k] = _freeze_json(v, f"{path}.{k}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item, f"{path}[{idx}]") for idx, item in enumerate(value))
    raise EventError("unsupported_json_type", f"{path} has unsupported type {type(value).__name__}.")


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw_json(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(v) for v in value]
    return value


def canonical_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    raw = json.dumps(_thaw_json(payload), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EventProvenance:
    """Immutable provenance binding an event to its plugin, revision, session, and actor."""

    plugin_id: str
    plugin_revision: str
    session_id: str
    run_id: str
    actor_role: str
    emitted_at: float
    parent_event_id: str | None = None
    recursion_depth: int = 0

    def __post_init__(self) -> None:
        for attr in ("plugin_id", "plugin_revision", "session_id", "run_id", "actor_role"):
            object.__setattr__(self, attr, _require_nonempty(getattr(self, attr), attr))
        object.__setattr__(self, "emitted_at", _require_finite(self.emitted_at, "emitted_at"))
        if self.parent_event_id is not None:
            object.__setattr__(self, "parent_event_id", _require_nonempty(self.parent_event_id, "parent_event_id"))
        object.__setattr__(self, "recursion_depth", _require_nonneg_int(self.recursion_depth, "recursion_depth"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "plugin_revision": self.plugin_revision,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "actor_role": self.actor_role,
            "emitted_at": self.emitted_at,
            "parent_event_id": self.parent_event_id,
            "recursion_depth": self.recursion_depth,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EventProvenance:
        if not isinstance(raw, Mapping):
            raise EventError("invalid_provenance", "provenance must be a mapping.")
        allowed = {
            "plugin_id", "plugin_revision", "session_id", "run_id",
            "actor_role", "emitted_at", "parent_event_id", "recursion_depth",
        }
        extra = set(raw.keys()) - allowed
        if extra:
            raise EventError("unknown_provenance_fields", f"Unknown provenance fields: {sorted(extra)}.")
        required = {"plugin_id", "plugin_revision", "session_id", "run_id", "actor_role", "emitted_at"}
        missing = required - set(raw.keys())
        if missing:
            raise EventError("missing_provenance_fields", f"Missing provenance fields: {sorted(missing)}.")
        return cls(
            plugin_id=raw["plugin_id"],
            plugin_revision=raw["plugin_revision"],
            session_id=raw["session_id"],
            run_id=raw["run_id"],
            actor_role=raw["actor_role"],
            emitted_at=raw["emitted_at"],
            parent_event_id=raw.get("parent_event_id"),
            recursion_depth=raw.get("recursion_depth", 0),
        )


@dataclass(frozen=True, slots=True)
class PlatformEvent:
    """Typed versioned plugin event envelope."""

    source_id: str
    seq: int
    cursor: str
    dedup_key: str
    provenance: EventProvenance
    kind: PlatformEventKind
    payload: Mapping[str, Any] = field(default_factory=dict)
    schema_version: str = PLATFORM_EVENT_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_id", _require_nonempty(self.source_id, "source_id"))
        object.__setattr__(self, "seq", _require_nonneg_int(self.seq, "seq"))
        object.__setattr__(self, "cursor", _require_nonempty(self.cursor, "cursor"))
        object.__setattr__(self, "dedup_key", _require_nonempty(self.dedup_key, "dedup_key"))
        if not isinstance(self.provenance, EventProvenance):
            raise EventError("invalid_provenance", "provenance must be an EventProvenance instance.")
        kind = self.kind if isinstance(self.kind, PlatformEventKind) else PlatformEventKind(str(self.kind))
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "schema_version", _require_nonempty(self.schema_version, "schema_version"))
        if not isinstance(self.payload, Mapping):
            raise EventError("invalid_payload", "payload must be a mapping.")
        object.__setattr__(self, "payload", _freeze_json(self.payload))

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "schema_version": self.schema_version,
            "seq": self.seq,
            "cursor": self.cursor,
            "dedup_key": self.dedup_key,
            "provenance": self.provenance.to_dict(),
            "kind": self.kind.value,
            "payload": _thaw_json(self.payload),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PlatformEvent:
        if not isinstance(raw, Mapping):
            raise EventError("invalid_event", "PlatformEvent must be a mapping.")
        allowed = {"source_id", "schema_version", "seq", "cursor", "dedup_key", "provenance", "kind", "payload"}
        extra = set(raw.keys()) - allowed
        if extra:
            raise EventError("unknown_event_fields", f"Unknown PlatformEvent fields: {sorted(extra)}.")
        required = {"source_id", "seq", "cursor", "dedup_key", "provenance", "kind"}
        missing = required - set(raw.keys())
        if missing:
            raise EventError("missing_event_fields", f"Missing PlatformEvent fields: {sorted(missing)}.")
        return cls(
            source_id=raw["source_id"],
            schema_version=raw.get("schema_version", PLATFORM_EVENT_SCHEMA),
            seq=raw["seq"],
            cursor=raw["cursor"],
            dedup_key=raw["dedup_key"],
            provenance=EventProvenance.from_dict(raw["provenance"]),
            kind=raw["kind"],
            payload=raw.get("payload", {}),
        )


@dataclass(frozen=True, slots=True)
class EventIngestResult:
    """Outcome of appending an event to the journal / projection."""

    status: IngestStatus
    event: PlatformEvent
    expected_seq: int
    gap_range: tuple[int, int] | None = None


class EventJournal:
    """Append-only retained event log with duplicate, gap, and out-of-order tracking."""

    def __init__(self) -> None:
        self._retained: list[PlatformEvent] = []
        self._dedup_keys: set[str] = set()
        self._seen_source_seqs: set[tuple[str, int]] = set()
        self._last_seq_by_source: dict[str, int] = {}
        self._last_cursor_by_source: dict[str, str] = {}

    def append(self, event: PlatformEvent) -> EventIngestResult:
        source_seq = (event.source_id, event.seq)
        last_seq = self._last_seq_by_source.get(event.source_id)
        expected = 0 if last_seq is None else last_seq + 1

        if event.dedup_key in self._dedup_keys or source_seq in self._seen_source_seqs:
            return EventIngestResult(IngestStatus.DUPLICATE, event, expected)
        if last_seq is not None and event.seq < expected:
            self._dedup_keys.add(event.dedup_key)
            self._seen_source_seqs.add(source_seq)
            self._retained.append(event)
            return EventIngestResult(IngestStatus.OUT_OF_ORDER, event, expected)

        gap_range: tuple[int, int] | None = None
        status = IngestStatus.ACCEPTED
        if last_seq is not None and event.seq > expected:
            status = IngestStatus.GAP_DETECTED
            gap_range = (expected, event.seq - 1)

        self._dedup_keys.add(event.dedup_key)
        self._seen_source_seqs.add(source_seq)
        self._last_seq_by_source[event.source_id] = event.seq
        self._last_cursor_by_source[event.source_id] = event.cursor
        self._retained.append(event)
        return EventIngestResult(status, event, expected, gap_range)

    def retained_events(self, *, up_to_cursor: str | None = None) -> tuple[PlatformEvent, ...]:
        if up_to_cursor is None:
            return tuple(self._retained)
        out: list[PlatformEvent] = []
        for ev in self._retained:
            out.append(ev)
            if ev.cursor == up_to_cursor:
                break
        return tuple(out)

    def cursor_for(self, source_id: str) -> str | None:
        return self._last_cursor_by_source.get(source_id)


@dataclass(frozen=True, slots=True)
class ProjectionSnapshot:
    """Immutable point-in-time projection state verifiable across live vs rebuild."""

    last_cursor: str | None
    cursors_by_source: Mapping[str, str]
    last_seq_by_source: Mapping[str, int]
    applied_count: int
    duplicate_count: int
    gap_count: int
    out_of_order_count: int
    evaluations: Mapping[str, Mapping[str, Any]]
    jobs: Mapping[str, Mapping[str, Any]]
    agent_states: Mapping[str, Mapping[str, Any]]
    unreported_failures: Mapping[str, Mapping[str, Any]]
    reported_failure_ids: tuple[str, ...]
    state_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_cursor": self.last_cursor,
            "cursors_by_source": dict(self.cursors_by_source),
            "last_seq_by_source": dict(self.last_seq_by_source),
            "applied_count": self.applied_count,
            "duplicate_count": self.duplicate_count,
            "gap_count": self.gap_count,
            "out_of_order_count": self.out_of_order_count,
            "evaluations": _thaw_json(self.evaluations),
            "jobs": _thaw_json(self.jobs),
            "agent_states": _thaw_json(self.agent_states),
            "unreported_failures": _thaw_json(self.unreported_failures),
            "reported_failure_ids": list(self.reported_failure_ids),
            "state_digest": self.state_digest,
        }


class EventProjection:
    """Deterministic reducer over PlatformEvents; rebuild matches live state bit-for-bit."""

    def __init__(self) -> None:
        self._dedup_keys: set[str] = set()
        self._seen_source_seqs: set[tuple[str, int]] = set()
        self._last_cursor: str | None = None
        self._cursors_by_source: dict[str, str] = {}
        self._last_seq_by_source: dict[str, int] = {}
        self._applied_count = 0
        self._duplicate_count = 0
        self._gap_count = 0
        self._out_of_order_count = 0
        self._evaluations: dict[str, dict[str, Any]] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._agent_states: dict[str, dict[str, Any]] = {}
        self._unreported_failures: dict[str, dict[str, Any]] = {}
        self._reported_failure_ids: set[str] = set()

    def apply(self, event: PlatformEvent) -> EventIngestResult:
        source_seq = (event.source_id, event.seq)
        last_seq = self._last_seq_by_source.get(event.source_id)
        expected = 0 if last_seq is None else last_seq + 1

        if event.dedup_key in self._dedup_keys or source_seq in self._seen_source_seqs:
            self._duplicate_count += 1
            return EventIngestResult(IngestStatus.DUPLICATE, event, expected)
        if last_seq is not None and event.seq < expected:
            self._dedup_keys.add(event.dedup_key)
            self._seen_source_seqs.add(source_seq)
            self._out_of_order_count += 1
            return EventIngestResult(IngestStatus.OUT_OF_ORDER, event, expected)

        gap_range: tuple[int, int] | None = None
        status = IngestStatus.ACCEPTED
        if last_seq is not None and event.seq > expected:
            status = IngestStatus.GAP_DETECTED
            gap_range = (expected, event.seq - 1)
            self._gap_count += 1

        self._dedup_keys.add(event.dedup_key)
        self._seen_source_seqs.add(source_seq)
        self._last_seq_by_source[event.source_id] = event.seq
        self._cursors_by_source[event.source_id] = event.cursor
        self._last_cursor = event.cursor
        self._applied_count += 1
        self._reduce_domain(event, had_gap=(status is IngestStatus.GAP_DETECTED))
        return EventIngestResult(status, event, expected, gap_range)

    def _reduce_domain(self, event: PlatformEvent, *, had_gap: bool) -> None:
        data = _thaw_json(event.payload)
        kind = event.kind
        if kind in {
            PlatformEventKind.EVALUATION_STARTED,
            PlatformEventKind.EVALUATION_COMPLETED,
            PlatformEventKind.EVALUATION_FAILED,
        }:
            eval_id = str(data.get("evaluation_id") or event.dedup_key)
            self._evaluations[eval_id] = {
                "evaluation_id": eval_id,
                "kind": kind.value,
                "cursor": event.cursor,
                "seq": event.seq,
                "source_id": event.source_id,
                "had_gap": had_gap,
                "payload": data,
            }
            if kind is PlatformEventKind.EVALUATION_FAILED:
                fid = str(data.get("failure_id") or eval_id)
                if fid not in self._reported_failure_ids:
                    self._unreported_failures[fid] = {
                        "failure_id": fid,
                        "source_id": event.source_id,
                        "cursor": event.cursor,
                        "error": data.get("error"),
                    }
        elif kind in {PlatformEventKind.JOB_STARTED, PlatformEventKind.JOB_COMPLETED, PlatformEventKind.JOB_FAILED}:
            job_id = str(data.get("job_id") or event.dedup_key)
            self._jobs[job_id] = {
                "job_id": job_id,
                "kind": kind.value,
                "cursor": event.cursor,
                "seq": event.seq,
                "payload": data,
            }
            if kind is PlatformEventKind.JOB_FAILED:
                fid = str(data.get("failure_id") or job_id)
                if fid not in self._reported_failure_ids:
                    self._unreported_failures[fid] = {
                        "failure_id": fid,
                        "source_id": event.source_id,
                        "cursor": event.cursor,
                        "error": data.get("error"),
                    }
        elif kind is PlatformEventKind.AGENT_STATE:
            role = str(data.get("role") or event.provenance.actor_role)
            self._agent_states[role] = {"role": role, "state": data.get("state"), "cursor": event.cursor, "seq": event.seq}
        elif kind is PlatformEventKind.AGENT_MESSAGE:
            reported = data.get("reported_failure_id")
            if isinstance(reported, str) and reported and event.provenance.actor_role == "core":
                self._reported_failure_ids.add(reported)
                self._unreported_failures.pop(reported, None)

    def snapshot(self) -> ProjectionSnapshot:
        body = {
            "last_cursor": self._last_cursor,
            "cursors_by_source": dict(sorted(self._cursors_by_source.items())),
            "last_seq_by_source": dict(sorted(self._last_seq_by_source.items())),
            "applied_count": self._applied_count,
            "duplicate_count": self._duplicate_count,
            "gap_count": self._gap_count,
            "out_of_order_count": self._out_of_order_count,
            "evaluations": dict(sorted(self._evaluations.items())),
            "jobs": dict(sorted(self._jobs.items())),
            "agent_states": dict(sorted(self._agent_states.items())),
            "unreported_failures": dict(sorted(self._unreported_failures.items())),
            "reported_failure_ids": sorted(self._reported_failure_ids),
        }
        return ProjectionSnapshot(
            last_cursor=self._last_cursor,
            cursors_by_source=MappingProxyType(body["cursors_by_source"]),
            last_seq_by_source=MappingProxyType(body["last_seq_by_source"]),
            applied_count=self._applied_count,
            duplicate_count=self._duplicate_count,
            gap_count=self._gap_count,
            out_of_order_count=self._out_of_order_count,
            evaluations=_freeze_json(body["evaluations"]),
            jobs=_freeze_json(body["jobs"]),
            agent_states=_freeze_json(body["agent_states"]),
            unreported_failures=_freeze_json(body["unreported_failures"]),
            reported_failure_ids=tuple(body["reported_failure_ids"]),
            state_digest=canonical_digest(body),
        )

    @classmethod
    def rebuild(cls, events: Sequence[PlatformEvent], *, up_to_cursor: str | None = None) -> EventProjection:
        """Deterministically rebuild projection state from retained events up to a cursor."""
        proj = cls()
        for ev in events:
            proj.apply(ev)
            if up_to_cursor is not None and ev.cursor == up_to_cursor:
                break
        return proj
