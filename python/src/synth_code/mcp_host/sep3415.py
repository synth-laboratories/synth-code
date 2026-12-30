"""SEP-3415 MCP Events Extension client, durable subscription store, push & poll engines.

Implements the finalized SEP-3415 specification (`io.modelcontextprotocol/events`):
- Capability negotiation (`capabilities.extensions["io.modelcontextprotocol/events"]`)
- Discovery (`events/list` with pagination, `inputSchema` / `payloadSchema`, `delivery` modes,
  and `x-mcp-header` annotation validation)
- Streamable HTTP routing headers (`Mcp-Method`, `Mcp-Name`, `Mcp-Param-*`, `-32020` refresh/retry)
- Poll delivery (`events/poll`, `cursor`, `maxAgeMs`, `maxEvents`, `hasMore` drain, `nextPollMs`
  with 1000 ms floor, `truncated: true` gap reporting)
- Push delivery (`events/stream` SSE over Streamable HTTP, `notifications/events/active`,
  `notifications/events/event`, `notifications/events/heartbeat`, `notifications/events/error`,
  `notifications/events/terminated`, `StreamEventsResult`, `3 * heartbeatMs` liveness watchdog,
  and jittered cursor reconnect on clean server drop)
- Automatic `-32026` (`Unsupported`) delivery-mode refresh & failover (`push <-> poll`)
- Client-owned durable subscription registry (`0600` JSON under `~/.synth-code/mcp/state/`) with
  subscription-scoped `eventId` deduplication.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import random
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import anyio
import httpx

from ..limits import LIMITS
from ..versioning import HOST_RELEASE
from . import policy
from .auth import Mode, environment_headers, has_tokens, provider
from .events import (
    McpEvent,
    McpEventKind,
    normalize_sep3415_list_changed,
    normalize_sep3415_occurrence,
    normalize_sep3415_terminated,
    normalize_sep3415_truncated,
)
from .refusal import Code, McpRefusal, Stage, redact, redact_error_data
from .registry import Home, ServerDef

__all__ = [
    "ERR_CALLBACK_ENDPOINT",
    "ERR_FORBIDDEN",
    "ERR_HEADER_MISMATCH",
    "ERR_INVALID_PARAMS",
    "ERR_METHOD_NOT_FOUND",
    "ERR_NOT_FOUND",
    "ERR_RESOURCE_EXHAUSTED",
    "ERR_UNSUPPORTED",
    "EVENTS_EXTENSION_ID",
    "POLL_FLOOR_MS",
    "SUBSCRIPTION_ID_META_KEY",
    "EventTypeDescriptor",
    "PollOutcome",
    "Sep3415Client",
    "Sep3415Error",
    "StreamOutcome",
    "SubscriptionRecord",
    "SubscriptionStatus",
    "SubscriptionStore",
    "WatchOutcome",
    "ack_subscription",
    "derive_subscription_id",
    "encode_mcp_header_value",
    "poll_subscription",
    "stream_subscription",
    "subscribe_event",
    "watch_subscription",
]

EVENTS_EXTENSION_ID: Final = "io.modelcontextprotocol/events"
SUBSCRIPTION_ID_META_KEY: Final = "io.modelcontextprotocol/subscriptionId"
PROTOCOL_VERSION: Final = "2025-11-25"

ERR_HEADER_MISMATCH: Final = -32020
ERR_NOT_FOUND: Final = -32023
ERR_FORBIDDEN: Final = -32024
ERR_RESOURCE_EXHAUSTED: Final = -32025
ERR_UNSUPPORTED: Final = -32026
ERR_CALLBACK_ENDPOINT: Final = -32027
ERR_METHOD_NOT_FOUND: Final = -32601
ERR_INVALID_PARAMS: Final = -32602

POLL_FLOOR_MS: Final = 1000
DEFAULT_HEARTBEAT_MS: Final = 15000
DEFAULT_POLL_MS: Final = 5000
MAX_SEEN_EVENT_IDS: Final = 256
MAX_PENDING_EVENTS: Final = 256
MAX_POLL_PAGES: Final = 32
MAX_LIST_PAGES: Final = 32
MAX_HTTP_RESPONSE_BYTES: Final = max(LIMITS.mcp_host_stdout_bytes_max, 1024 * 1024)
MAX_ERROR_DATA_BYTES: Final = 4096
SUBSCRIPTIONS_FILE_MODE: Final = 0o600
_VALID_DELIVERY_MODES: Final = frozenset({"poll", "push", "webhook"})
_CLIENT_MODES: Final = ("push", "poll")
_HEADER_NAME_RE: Final = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
_SAFE_ASCII_HEADER_RE: Final = re.compile(r"^[\x21-\x7e]+$")


class SubscriptionStatus(StrEnum):
    ACTIVE = "active"
    RECONNECTING = "reconnecting"
    PAUSED = "paused"
    COMPLETED = "completed"
    REVOKED = "revoked"
    TERMINATED = "terminated"
    ERROR = "error"


class Sep3415Error(Exception):
    """Structured JSON-RPC error returned by a SEP-3415 MCP server."""

    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        self.code = int(code)
        self.message = redact(str(message)).encode()[: LIMITS.mcp_event_payload_bytes_max].decode(errors="ignore")
        self.data = redact_error_data(data, bytes_max=MAX_ERROR_DATA_BYTES)
        super().__init__(f"JSON-RPC {self.code} {self.message}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": redact(self.message)}
        if self.data:
            out["data"] = self.data
        return out


@dataclass(frozen=True, slots=True)
class EventTypeDescriptor:
    """One event type entry returned by `events/list`."""

    name: str
    description: str
    delivery: tuple[str, ...]
    input_schema: dict[str, Any] = field(default_factory=dict)
    payload_schema: dict[str, Any] = field(default_factory=dict)
    header_params: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] | None = None

    @property
    def supports_push(self) -> bool:
        return "push" in self.delivery

    @property
    def supports_poll(self) -> bool:
        return "poll" in self.delivery

    @property
    def webhook_only(self) -> bool:
        return bool(self.delivery) and not self.supports_push and not self.supports_poll

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "delivery": list(self.delivery),
            "inputSchema": self.input_schema,
            "payloadSchema": self.payload_schema,
        }
        if self.header_params:
            out["header_params"] = dict(self.header_params)
        return out


@dataclass(slots=True)
class SubscriptionRecord:
    """Client-owned durable SEP-3415 subscription state."""

    id: str
    server: str
    name: str
    arguments: dict[str, Any]
    mode: str  # "push" | "poll"
    preferred_mode: str | None = None  # explicit user preference ("push" | "poll") or None for auto
    cursor: str | None = None
    supports_replay: bool = True
    status: str = SubscriptionStatus.ACTIVE.value
    truncated_count: int = 0
    events_received: int = 0
    last_event_id: str | None = None
    last_event_at: str | None = None
    last_error: dict[str, Any] | None = None
    next_poll_ms: int = DEFAULT_POLL_MS
    heartbeat_ms: int | None = None
    seen_event_ids: list[str] = field(default_factory=list)
    pending_events: list[dict[str, Any]] = field(default_factory=list)
    pending_cursor: str | None = None
    pending_cursor_present: bool = False
    pending_truncated: bool = False
    pending_has_more: bool = False
    pending: list[dict[str, Any]] = field(default_factory=list)
    destination: str | None = None
    revision: str | None = None
    fingerprints: dict[str, str] = field(default_factory=dict)
    updated_at: str = field(default_factory=lambda: _utc_now())

    def remember(self, event: McpEvent) -> bool:
        payload = event.to_wire()
        for name in ("cursor", "observed_at", "method"):
            payload.pop(name, None)
        key = event.event_id
        signature = hashlib.sha256(_canonical_json(payload).encode()).hexdigest()
        if key in self.fingerprints and self.fingerprints[key] != signature:
            raise ValueError("mcp_event_conflict")
        if not self.remember_event(key):
            return False
        self.fingerprints[key] = signature
        if len(self.fingerprints) > MAX_SEEN_EVENT_IDS:
            keys = set(self.seen_event_ids)
            self.fingerprints = {k: v for k, v in self.fingerprints.items() if k in keys}
        return True

    def has_seen_event(self, event_id: str) -> bool:
        """Return True if `event_id` was already delivered & committed for this subscription."""
        return event_id in self.seen_event_ids

    def has_pending_event(self, event_id: str) -> bool:
        """Return True if `event_id` is already staged awaiting downstream acknowledgement."""
        return any(item.get("event_id") == event_id for item in self.pending_events)

    def remember_event(self, event_id: str) -> bool:
        """Record `event_id` for subscription-scoped dedup; return True if new, False if duplicate."""
        if event_id in self.seen_event_ids:
            return False
        self.seen_event_ids.append(event_id)
        if len(self.seen_event_ids) > MAX_SEEN_EVENT_IDS:
            del self.seen_event_ids[: len(self.seen_event_ids) - MAX_SEEN_EVENT_IDS]
        self.events_received += 1
        self.last_event_id = event_id
        self.last_event_at = _utc_now()
        self.updated_at = self.last_event_at
        return True

    def stage_pending(
        self,
        events: Iterable[McpEvent],
        *,
        cursor: Any = None,
        cursor_present: bool = False,
        truncated: bool = False,
        has_more: bool | None = None,
    ) -> list[McpEvent]:
        """Stage bounded normalized events and next cursor together without advancing committed `cursor`."""
        staged: list[McpEvent] = []
        pending_ids = {str(item.get("event_id")) for item in self.pending_events}
        for ev in events:
            if ev.event_id in self.seen_event_ids or ev.event_id in pending_ids:
                continue
            if len(self.pending_events) >= MAX_PENDING_EVENTS:
                break
            self.pending_events.append(ev.to_wire())
            pending_ids.add(ev.event_id)
            staged.append(ev)
        if cursor_present:
            self.pending_cursor = cursor if isinstance(cursor, str) and cursor != "" else None
            self.pending_cursor_present = True
        if truncated:
            self.pending_truncated = True
        if has_more is not None:
            self.pending_has_more = bool(has_more)
        self.updated_at = _utc_now()
        return staged

    def commit_pending(self, *, event_ids: Iterable[str] | None = None) -> int:
        """Acknowledge staged events and advance committed `cursor` once pending events drain."""
        acked = 0
        if event_ids is None:
            to_ack = list(self.pending_events)
            self.pending_events = []
        else:
            ack_set = {str(eid) for eid in event_ids}
            to_ack = []
            remaining: list[dict[str, Any]] = []
            for item in self.pending_events:
                eid = str(item.get("event_id") or "")
                if eid in ack_set:
                    to_ack.append(item)
                else:
                    remaining.append(item)
            self.pending_events = remaining

        for item in to_ack:
            eid = str(item.get("event_id") or "")
            if eid:
                self.remember_event(eid)
                acked += 1

        if not self.pending_events:
            if self.pending_cursor_present:
                self.advance_cursor(self.pending_cursor, present=True)
            self.pending_cursor = None
            self.pending_cursor_present = False
            self.pending_truncated = False
            self.pending_has_more = False

        self.updated_at = _utc_now()
        return acked

    def advance_cursor(self, cursor: Any, *, present: bool = True) -> None:
        """Apply SEP-3415 cursor lifecycle rules: absent/null means non-replayable."""
        if not present or cursor is None:
            self.supports_replay = False
            self.cursor = None
        elif isinstance(cursor, str) and 0 < len(cursor.encode()) <= 512:
            self.supports_replay = True
            self.cursor = cursor
        else:
            raise ValueError("invalid_event_cursor")
        self.updated_at = _utc_now()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "server": self.server,
            "name": self.name,
            "arguments": self.arguments,
            "mode": self.mode,
            "preferred_mode": self.preferred_mode,
            "cursor": self.cursor,
            "supports_replay": self.supports_replay,
            "status": self.status,
            "truncated_count": self.truncated_count,
            "events_received": self.events_received,
            "last_event_id": self.last_event_id,
            "last_event_at": self.last_event_at,
            "last_error": self.last_error,
            "next_poll_ms": self.next_poll_ms,
            "heartbeat_ms": self.heartbeat_ms,
            "seen_event_ids": list(self.seen_event_ids),
            "pending_events": [dict(item) for item in self.pending_events],
            "pending_cursor": self.pending_cursor,
            "pending_cursor_present": self.pending_cursor_present,
            "pending_truncated": self.pending_truncated,
            "pending_has_more": self.pending_has_more,
            "pending": self.pending,
            "destination": self.destination,
            "revision": self.revision,
            "fingerprints": self.fingerprints,
            "updated_at": self.updated_at,
        }

    def public_summary(self) -> dict[str, Any]:
        """Concise wire/UI representation omitting internal seen-id ring."""
        return {
            "id": self.id,
            "server": self.server,
            "name": self.name,
            "arguments": self.arguments,
            "mode": self.mode,
            "preferred_mode": self.preferred_mode,
            "cursor": self.cursor,
            "supports_replay": self.supports_replay,
            "status": self.status,
            "truncated_count": self.truncated_count,
            "events_received": self.events_received,
            "last_event_id": self.last_event_id,
            "last_event_at": self.last_event_at,
            "last_error": self.last_error,
            "next_poll_ms": self.next_poll_ms,
            "heartbeat_ms": self.heartbeat_ms,
            "pending_count": len(self.pending_events),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SubscriptionRecord:
        seen = raw.get("seen_event_ids")
        pending_raw = raw.get("pending_events")
        pending = (
            [dict(item) for item in pending_raw if isinstance(item, Mapping)][:MAX_PENDING_EVENTS]
            if isinstance(pending_raw, list)
            else []
        )
        return cls(
            id=str(raw["id"]),
            server=str(raw["server"]),
            name=str(raw["name"]),
            arguments=dict(raw.get("arguments") or {}),
            mode=str(raw.get("mode") or "push"),
            preferred_mode=raw.get("preferred_mode"),
            cursor=raw.get("cursor"),
            supports_replay=bool(raw.get("supports_replay", True)),
            status=str(raw.get("status") or SubscriptionStatus.ACTIVE.value),
            truncated_count=int(raw.get("truncated_count", 0)),
            events_received=int(raw.get("events_received", 0)),
            last_event_id=raw.get("last_event_id"),
            last_event_at=raw.get("last_event_at"),
            last_error=dict(raw["last_error"]) if isinstance(raw.get("last_error"), Mapping) else None,
            next_poll_ms=max(POLL_FLOOR_MS, int(raw.get("next_poll_ms", DEFAULT_POLL_MS))),
            heartbeat_ms=int(raw["heartbeat_ms"]) if raw.get("heartbeat_ms") is not None else None,
            seen_event_ids=[str(item) for item in seen][-MAX_SEEN_EVENT_IDS:] if isinstance(seen, list) else [],
            pending_events=pending,
            pending_cursor=raw.get("pending_cursor"),
            pending_cursor_present=bool(raw.get("pending_cursor_present", False)),
            pending_truncated=bool(raw.get("pending_truncated", False)),
            pending_has_more=bool(raw.get("pending_has_more", False)),
            pending=[dict(item) for item in raw.get("pending", [])],
            destination=raw.get("destination"),
            revision=raw.get("revision"),
            fingerprints=dict(raw.get("fingerprints", {})),
            updated_at=str(raw.get("updated_at") or _utc_now()),
        )


@dataclass(slots=True)
class PollOutcome:
    subscription: SubscriptionRecord
    events: list[McpEvent]
    truncated: bool
    has_more: bool
    next_poll_ms: int
    pages_fetched: int = 1
    mode_switched_to: str | None = None
    terminated_error: dict[str, Any] | None = None
    pending_commit: bool = False


@dataclass(slots=True)
class StreamOutcome:
    subscription: SubscriptionRecord
    events: list[McpEvent]
    heartbeats: int = 0
    truncated: bool = False
    clean_close: bool = False
    terminated_error: dict[str, Any] | None = None
    transient_errors: list[dict[str, Any]] = field(default_factory=list)
    mode_switched_to: str | None = None
    pending_commit: bool = False


@dataclass(slots=True)
class WatchOutcome:
    subscription: SubscriptionRecord
    events: list[McpEvent]
    reconnects: int = 0
    polls: int = 0
    heartbeats: int = 0
    truncated_events: int = 0
    mode_switches: list[str] = field(default_factory=list)
    terminated_error: dict[str, Any] | None = None
    pending_commit: bool = False


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def derive_subscription_id(server_id: str, event_name: str, arguments: Mapping[str, Any]) -> str:
    """Deterministic client-owned subscription handle keyed by `(server, name, canonical_args)`."""
    basis = _canonical_json({"server": server_id, "name": event_name, "arguments": dict(arguments)})
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:10]
    return f"ev_{digest}"


def encode_mcp_header_value(value: str) -> str:
    """Encode a Streamable HTTP `Mcp-Name` / `Mcp-Param-*` header using the Base64 sentinel if unsafe."""
    if value and _SAFE_ASCII_HEADER_RE.match(value) and not value.startswith("b64:"):
        return value
    return "b64:" + base64.b64encode(value.encode("utf-8")).decode("ascii")


def _parse_descriptor(raw: Any) -> EventTypeDescriptor | None:
    if not isinstance(raw, Mapping):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    raw_delivery = raw.get("delivery")
    if not isinstance(raw_delivery, list):
        delivery: tuple[str, ...] = ()
    else:
        delivery = tuple(m for m in raw_delivery if isinstance(m, str) and m in _VALID_DELIVERY_MODES)
    input_schema = dict(raw["inputSchema"]) if isinstance(raw.get("inputSchema"), Mapping) else {}
    payload_schema = dict(raw["payloadSchema"]) if isinstance(raw.get("payloadSchema"), Mapping) else {}

    # SEP-3415 §Custom headers: exclude event types whose x-mcp-header annotations violate header rules.
    header_params: dict[str, str] = {}
    props = input_schema.get("properties")
    if isinstance(props, Mapping):
        seen_headers: set[str] = set()
        for prop_name, prop_schema in props.items():
            if not isinstance(prop_schema, Mapping) or "x-mcp-header" not in prop_schema:
                continue
            hdr = prop_schema.get("x-mcp-header")
            if not isinstance(hdr, str) or not _HEADER_NAME_RE.match(hdr):
                return None
            lowered = hdr.lower()
            if lowered in seen_headers:
                return None
            seen_headers.add(lowered)
            header_params[str(prop_name)] = hdr

    meta = dict(raw["_meta"]) if isinstance(raw.get("_meta"), Mapping) else None
    return EventTypeDescriptor(
        name=name.strip(),
        description=str(raw.get("description") or "").strip(),
        delivery=delivery,
        input_schema=input_schema,
        payload_schema=payload_schema,
        header_params=header_params,
        meta=meta,
    )


_JOURNAL: ContextVar[tuple[str, Callable[[dict], None]] | None] = ContextVar("journal", default=None)


@contextmanager
def journal_destination(destination: str, record: Callable[[dict], None]):
    """Scope this in-process terminal invocation. A server cannot set a journal destination."""
    token = _JOURNAL.set((destination, record))
    try:
        yield
    finally:
        _JOURNAL.reset(token)


def _stage(rec: SubscriptionRecord, ev: McpEvent) -> None:
    sink = _JOURNAL.get()
    if not sink:
        return
    if rec.destination not in (None, sink[0]):
        raise ValueError("subscription_destination_changed")
    if len(rec.pending) >= LIMITS.mcp_events_batch_max:
        raise ValueError("event_page_too_large")
    rec.destination = sink[0]
    rec.pending.append(ev.to_wire())


class SubscriptionStore:
    """Atomic `0600` JSON store for client-owned SEP-3415 subscriptions."""

    def __init__(self, home: Home) -> None:
        self.home = home
        self.path: Path = home.state / "events_subscriptions.json"

    def _read_all(self) -> dict[str, SubscriptionRecord]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError("subscription_store_unreadable") from error
        try:
            if not isinstance(raw, Mapping) or not isinstance(raw.get("subscriptions"), Mapping):
                raise TypeError("subscription_envelope_required")
            if type(raw.get("version")) is not int or raw["version"] != 1:
                raise ValueError("subscription_version_unknown")
            return {key: self._restore(key, item) for key, item in raw["subscriptions"].items()}
        except (KeyError, OverflowError, TypeError, ValueError) as error:
            raise ValueError("subscription_store_invalid") from error

    @staticmethod
    def _restore(sub_id: str, item: Mapping[str, Any]) -> SubscriptionRecord:
        """Keep a removed legacy row distinct from a subscription being created."""
        if not isinstance(item, Mapping):
            raise TypeError("subscription_object_required")
        if item["id"] != sub_id or not all(isinstance(item[k], str) and item[k] for k in ("id", "server", "name")):
            raise ValueError("subscription_identity_changed")
        cursor = item.get("cursor")
        if cursor is not None and (not isinstance(cursor, str) or not 0 < len(cursor.encode()) <= 512):
            raise ValueError("invalid_event_cursor")
        pending = item.get("pending", [])
        destination = item.get("destination")
        if (
            not isinstance(pending, list)
            or len(pending) > LIMITS.mcp_events_batch_max
            or any(not isinstance(event, Mapping) for event in pending)
        ):
            raise ValueError("invalid_pending_events")
        if (pending or destination is not None) and (not isinstance(destination, str) or not destination):
            raise ValueError("subscription_destination_required")
        record = SubscriptionRecord.from_dict(item)
        if not {"revision", "pending", "destination", "fingerprints"}.intersection(item):
            # The original v1 rows have no revision. Derive a stable compare token
            # until the first writer commits a fresh random revision under the lock.
            record.revision = hashlib.sha256(_canonical_json(item).encode()).hexdigest()[:32]
        elif not isinstance(record.revision, str) or not re.fullmatch("[0-9a-f]{32}", record.revision):
            raise ValueError("invalid_subscription_revision")
        return record

    def _write_all(self, records: Mapping[str, SubscriptionRecord]) -> None:
        self.home.private_dir(self.home.state)
        payload = {
            "version": 1,
            "updated_at": _utc_now(),
            "subscriptions": {sub_id: rec.to_dict() for sub_id, rec in sorted(records.items())},
        }
        tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, SUBSCRIPTIONS_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)
        directory = os.open(self.path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    @contextmanager
    def _locked(self):
        self.home.private_dir(self.home.state)
        with self.path.with_suffix(".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield self._read_all()

    def list(self, *, server: str | None = None) -> list[SubscriptionRecord]:
        records = list(self._read_all().values())
        if server is not None:
            records = [r for r in records if r.server == server]
        return sorted(records, key=lambda r: (r.server, r.name, r.id))

    def get(self, subscription_id: str) -> SubscriptionRecord | None:
        return self._read_all().get(subscription_id)

    def upsert(self, record: SubscriptionRecord) -> SubscriptionRecord:
        sink = _JOURNAL.get()
        if record.destination and (not sink or record.destination != sink[0]):
            raise ValueError("subscription_destination_changed")
        with self._locked() as records:
            old = records.get(record.id)
            if (old.revision if old else None) != record.revision:
                raise ValueError("subscription_changed")
            record.revision = secrets.token_hex(16)
            records[record.id] = record
            self._write_all(records)
        self.drain(record)
        return record

    def drain(self, record: SubscriptionRecord) -> None:
        """Replay a whole unacknowledged page before requesting the next cursor."""
        sink = _JOURNAL.get()
        if record.destination and (sink is None or sink[0] != record.destination):
            raise ValueError("subscription_destination_changed")
        if not record.pending:
            return
        if not sink or not record.destination:
            raise ValueError("subscription_destination_required")
        with self._locked() as records:
            current = records.get(record.id)
            if not current or current.revision != record.revision:
                raise ValueError("subscription_changed")
            for event in current.pending:
                if event.get("server") != current.server or event.get("subscription_id") != current.id:
                    raise ValueError("subscription_event_mismatch")
                sink[1](event)
            current.revision = secrets.token_hex(16)
            current.pending.clear()
            self._write_all(records)
            record.revision = current.revision
            record.pending.clear()

    def restore(self, record: SubscriptionRecord) -> None:
        """Restore a previously snapshotted record verbatim (used by dry-run preview)."""
        with self._locked() as records:
            records[record.id] = record
            self._write_all(records)

    def remove(self, subscription_id: str, *, authorize: Callable[[str], object] | None = None) -> bool:
        with self._locked() as records:
            if subscription_id not in records:
                return False
            if authorize is not None:
                authorize(records[subscription_id].server)
            del records[subscription_id]
            self._write_all(records)
            return True

    def clear(self, *, server: str | None = None, visible: Callable[[str], bool] | None = None) -> int:
        with self._locked() as records:
            kept = {
                sid: rec for sid, rec in records.items()
                if (server is not None and rec.server != server) or (visible is not None and not visible(rec.server))
            }
            removed = len(records) - len(kept)
            if removed:
                self._write_all(kept)
            return removed


def _extract_jsonrpc_messages_from_sse(raw_text: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if line == "":
            if data_lines:
                blob = "\n".join(data_lines).strip()
                data_lines.clear()
                if blob:
                    try:
                        parsed = json.loads(blob)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict):
                        messages.append(parsed)
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if data_lines:
        blob = "\n".join(data_lines).strip()
        if blob:
            try:
                parsed = json.loads(blob)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                messages.append(parsed)
    return messages


async def _event_lines(response: httpx.Response) -> AsyncIterator[str]:
    """Bound an SSE frame before accumulating an entire line or multiple data fields."""
    pending = bytearray()
    used = 0
    after_cr = False
    async for chunk in response.aiter_bytes():
        if after_cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        after_cr = chunk.endswith(b"\r")
        parts = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        for index, part in enumerate(parts):
            used += len(part)
            if used > LIMITS.mcp_event_state_bytes:
                raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CALL, "events frame exceeds byte limit")
            pending.extend(part)
            if index < len(parts) - 1:
                if not pending:
                    used = 0
                yield pending.decode(errors="replace")
                pending.clear()
    if pending:
        yield pending.decode(errors="replace")


async def _bounded_response(response: httpx.Response) -> httpx.Response:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(chunk) > min(MAX_HTTP_RESPONSE_BYTES, LIMITS.mcp_event_state_bytes) - len(body):
            raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CALL, "events response exceeds byte limit")
        body.extend(chunk)
    # The stream is already decoded. Do not apply Content-Encoding a second time.
    headers = dict(response.headers)
    headers.pop("content-encoding", None)
    return httpx.Response(response.status_code, headers=headers, content=bytes(body))


async def _post(client: httpx.AsyncClient, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
    async with client.stream("POST", url, json=json, headers=headers) as response:
        return await _bounded_response(response)


def _decode_jsonrpc_response(response: httpx.Response, request_id: int) -> dict[str, Any]:
    raw_bytes = response.content
    if len(raw_bytes) > MAX_HTTP_RESPONSE_BYTES:
        raise McpRefusal(
            Code.RESULT_TOO_LARGE,
            Stage.CALL,
            f"SEP-3415 HTTP response ({len(raw_bytes)} bytes) exceeds cap ({MAX_HTTP_RESPONSE_BYTES} bytes)",
        )
    content_type = (response.headers.get("content-type") or "").lower()
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type:
        messages = _extract_jsonrpc_messages_from_sse(raw_text)
        for msg in reversed(messages):
            if msg.get("id") == request_id or "result" in msg or "error" in msg:
                return msg
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CALL, "SSE response contained no JSON-RPC result frame")
    try:
        parsed = json.loads(raw_text)
    except ValueError as error:
        raise McpRefusal(
            Code.TRANSPORT_FAILED,
            Stage.CALL,
            f"HTTP {response.status_code} invalid JSON-RPC response: {error}",
        ) from None
    if not isinstance(parsed, dict):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CALL, "JSON-RPC response must be an object")
    return parsed


def _unwrap_result(frame: Mapping[str, Any]) -> dict[str, Any]:
    if "error" in frame and isinstance(frame["error"], Mapping):
        err = frame["error"]
        raise Sep3415Error(
            int(err.get("code", -32603)),
            str(err.get("message") or "Unknown error"),
            err.get("data") if isinstance(err.get("data"), Mapping) else None,
        )
    result = frame.get("result")
    if not isinstance(result, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CALL, "JSON-RPC reply missing 'result' object")
    return dict(result)


class Sep3415Client:
    """Streamable HTTP client for SEP-3415 (`events/list`, `events/poll`, `events/stream`)."""

    def __init__(
        self,
        home: Home,
        server: ServerDef,
        *,
        mode: Mode = Mode.HEADLESS,
        auth_options: Mapping[str, Any] | None = None,
        call_timeout: float = LIMITS.mcp_call_timeout_seconds,
        client_name: str = "synth-code",
        client_version: str = HOST_RELEASE,
    ) -> None:
        policy.check(home, server)
        if server.transport != "streamable_http":
            raise McpRefusal(
                Code.TRANSPORT_FAILED,
                Stage.CONNECT,
                f"SEP-3415 HTTP client requires streamable_http server (got {server.transport!r})",
            )
        self.home = home
        self.server = server
        self.mode = mode
        self.call_timeout = call_timeout
        self.client_name = client_name
        self.client_version = client_version
        opts = dict(auth_options or {})
        raw_account = opts.pop("account_label", None)
        account_label = server.account if raw_account is None else str(raw_account)
        self._auth_headers = None
        if server.auth == "bearer_env":
            self._auth_headers = environment_headers(server, account_label)
            self._auth = None
        elif server.auth == "none":
            self._auth = None
        else:
            if mode is Mode.HEADLESS and not has_tokens(home, server, account_label=account_label):
                suffix = f" --account {account_label}" if account_label else ""
                raise McpRefusal(
                    Code.AUTH_REQUIRED,
                    Stage.AUTH,
                    f"not signed in to {server.id!r}; run `synth-code mcp login {server.id}{suffix}`",
                )
            self._auth = provider(home, server, mode, account_label=account_label, **opts)  # type: ignore[arg-type]
        self._session_id: str | None = None
        self._initialized: bool = False
        self._events_advertised: bool | None = None
        self._list_changed_supported: bool = False
        self._next_id = 1
        self._descriptors: dict[str, EventTypeDescriptor] = {}

    def _alloc_id(self) -> int:
        req_id = self._next_id
        self._next_id += 1
        return req_id

    def _build_headers(
        self,
        method: str,
        *,
        event_name: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        descriptor: EventTypeDescriptor | None = None,
    ) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Mcp-Method": method,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if event_name is not None:
            headers["Mcp-Name"] = encode_mcp_header_value(event_name)
        if descriptor is not None and arguments:
            for prop_name, hdr_name in descriptor.header_params.items():
                if prop_name in arguments and arguments[prop_name] is not None:
                    raw_val = arguments[prop_name]
                    str_val = raw_val if isinstance(raw_val, str) else _canonical_json(raw_val)
                    headers[f"Mcp-Param-{hdr_name}"] = encode_mcp_header_value(str_val)
        return headers

    def _http_client(self, *, stream: bool = False) -> httpx.AsyncClient:
        # SEP-3415 §Heartbeat: never apply default request read timeout to events/stream.
        timeout = (
            httpx.Timeout(None, connect=LIMITS.mcp_connect_timeout_seconds)
            if stream
            else httpx.Timeout(self.call_timeout, connect=LIMITS.mcp_connect_timeout_seconds)
        )
        return httpx.AsyncClient(
            auth=self._auth, headers=self._auth_headers, timeout=timeout, follow_redirects=False, trust_env=False
        )

    async def initialize(self, client: httpx.AsyncClient) -> dict[str, Any]:
        if self._initialized:
            return {"initialized": True, "events_advertised": self._events_advertised}
        req_id = self._alloc_id()
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {
                    "extensions": {EVENTS_EXTENSION_ID: {}},
                },
                "clientInfo": {"name": self.client_name, "version": self.client_version},
            },
        }
        resp = await _post(client, self.server.url, json=payload, headers=self._build_headers("initialize"))
        sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
        if sid:
            self._session_id = sid
        if resp.status_code >= 400:
            try:
                frame = _decode_jsonrpc_response(resp, req_id)
                _unwrap_result(frame)
            except Sep3415Error:
                raise
            except McpRefusal:
                raise McpRefusal(
                    Code.TRANSPORT_FAILED, Stage.CONNECT, f"initialize failed with HTTP {resp.status_code}"
                ) from None
        result = _unwrap_result(_decode_jsonrpc_response(resp, req_id))
        caps = result.get("capabilities") if isinstance(result.get("capabilities"), Mapping) else {}
        exts = caps.get("extensions") if isinstance(caps.get("extensions"), Mapping) else {}
        ext_cfg = exts.get(EVENTS_EXTENSION_ID)
        self._events_advertised = ext_cfg is not None
        self._list_changed_supported = isinstance(ext_cfg, Mapping) and bool(ext_cfg.get("listChanged"))
        self._initialized = True
        # Best-effort notifications/initialized per MCP lifecycle.
        try:
            await _post(
                client,
                self.server.url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=self._build_headers("notifications/initialized"),
            )
        except httpx.HTTPError:
            pass
        return result

    async def list_events(self, *, client: httpx.AsyncClient | None = None) -> list[EventTypeDescriptor]:
        async def _run(http: httpx.AsyncClient) -> list[EventTypeDescriptor]:
            await self.initialize(http)
            descriptors: list[EventTypeDescriptor] = []
            cursor: str | None = None
            total_bytes = 0
            seen: set[str] = set()
            for _ in range(MAX_LIST_PAGES):
                req_id = self._alloc_id()
                params: dict[str, Any] = {}
                if cursor is not None:
                    params["cursor"] = cursor
                resp = await _post(
                    http, self.server.url,
                    json={"jsonrpc": "2.0", "id": req_id, "method": "events/list", "params": params},
                    headers=self._build_headers("events/list"),
                )
                frame = _decode_jsonrpc_response(resp, req_id)
                result = _unwrap_result(frame)
                for raw_ev in result.get("events") or []:
                    desc = _parse_descriptor(raw_ev)
                    if desc is not None:
                        if len(descriptors) >= LIMITS.mcp_catalog_tools_max:
                            raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "too many event types")
                        size = len(json.dumps(desc.to_dict(), ensure_ascii=True).encode())
                        total_bytes += size
                        if size > LIMITS.mcp_schema_bytes_max or total_bytes > MAX_HTTP_RESPONSE_BYTES:
                            raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "events/list over descriptor limit")
                        descriptors.append(desc)
                next_cursor = result.get("nextCursor")
                if isinstance(next_cursor, str) and next_cursor:
                    if next_cursor in seen:
                        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "events/list repeated a cursor")
                    if len(next_cursor.encode()) > LIMITS.mcp_catalog_cursor_bytes_max:
                        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "invalid events/list cursor")
                    seen.add(next_cursor)
                    cursor = next_cursor
                else:
                    break
            else:
                raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "too many event pages")
            self._descriptors = {d.name: d for d in descriptors}
            return descriptors

        if client is not None:
            return await _run(client)
        async with self._http_client(stream=False) as http:
            return await _run(http)

    async def poll(
        self,
        *,
        name: str,
        arguments: Mapping[str, Any],
        cursor: str | None = None,
        max_age_ms: int | None = None,
        max_events: int | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        async def _once(http: httpx.AsyncClient) -> dict[str, Any]:
            await self.initialize(http)
            descriptor = self._descriptors.get(name)
            req_id = self._alloc_id()
            params: dict[str, Any] = {
                "name": name,
                "arguments": dict(arguments),
                "cursor": cursor,
            }
            if max_age_ms is not None and cursor is not None:
                params["maxAgeMs"] = int(max_age_ms)
            if max_events is not None:
                params["maxEvents"] = int(max_events)
            resp = await _post(
                http, self.server.url,
                json={"jsonrpc": "2.0", "id": req_id, "method": "events/poll", "params": params},
                headers=self._build_headers("events/poll", event_name=name, arguments=arguments, descriptor=descriptor),
            )
            frame = _decode_jsonrpc_response(resp, req_id)
            return _unwrap_result(frame)

        async def _with_header_retry(http: httpx.AsyncClient) -> dict[str, Any]:
            try:
                return await _once(http)
            except Sep3415Error as err:
                if err.code == ERR_HEADER_MISMATCH:
                    await self.list_events(client=http)
                    return await _once(http)
                raise

        if client is not None:
            return await _with_header_retry(client)
        async with self._http_client(stream=False) as http:
            return await _with_header_retry(http)


def _choose_delivery_mode(
    descriptor: EventTypeDescriptor,
    preferred: str | None,
) -> str:
    if preferred is not None:
        if preferred not in _CLIENT_MODES:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"delivery mode must be 'push' or 'poll' (got {preferred!r})")
        if preferred in descriptor.delivery:
            return preferred
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.REQUEST,
            f"event {descriptor.name!r} does not advertise {preferred!r} delivery (advertises {list(descriptor.delivery)})",
        )
    for candidate in _CLIENT_MODES:
        if candidate in descriptor.delivery:
            return candidate
    if descriptor.webhook_only:
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.REQUEST,
            f"event {descriptor.name!r} only supports webhook delivery (no push or poll mode advertised)",
        )
    raise McpRefusal(
        Code.ARGUMENTS_INVALID,
        Stage.REQUEST,
        f"event {descriptor.name!r} advertises no delivery modes",
    )


async def subscribe_event(
    home: Home,
    server: ServerDef,
    *,
    event_name: str,
    arguments: Mapping[str, Any] | None = None,
    preferred_mode: str | None = None,
    bootstrap: bool = True,
    auth_options: Mapping[str, Any] | None = None,
    call_timeout: float = LIMITS.mcp_call_timeout_seconds,
) -> tuple[SubscriptionRecord, EventTypeDescriptor]:
    """Discover an event type via `events/list`, create/update its durable subscription, and optionally bootstrap cursor."""
    args_dict = dict(arguments or {})
    client = Sep3415Client(home, server, auth_options=auth_options, call_timeout=call_timeout)
    async with client._http_client(stream=False) as http:
        descriptors = await client.list_events(client=http)
        desc = next((d for d in descriptors if d.name == event_name), None)
        if desc is None:
            raise McpRefusal(
                Code.ARGUMENTS_INVALID,
                Stage.REQUEST,
                f"event {event_name!r} not advertised by {server.id!r} (available: {[d.name for d in descriptors]})",
            )
        chosen_mode = _choose_delivery_mode(desc, preferred_mode)

        store = SubscriptionStore(home)
        sub_id = derive_subscription_id(server.id, event_name, args_dict)
        existing = store.get(sub_id)
        if existing is not None:
            store.drain(existing)
            existing.mode = chosen_mode
            existing.preferred_mode = preferred_mode
            existing.status = SubscriptionStatus.ACTIVE.value
            existing.last_error = None
            existing.updated_at = _utc_now()
            rec = existing
        else:
            rec = SubscriptionRecord(
                id=sub_id,
                server=server.id,
                name=event_name,
                arguments=args_dict,
                mode=chosen_mode,
                preferred_mode=preferred_mode,
                status=SubscriptionStatus.ACTIVE.value,
            )

        # If poll is advertised and we have no cursor yet, bootstrap from now (`cursor: null`).
        if bootstrap and rec.cursor is None and desc.supports_poll:
            try:
                res = await client.poll(name=rec.name, arguments=rec.arguments, cursor=None, client=http)
                rec.advance_cursor(res.get("cursor"), present="cursor" in res)
                if isinstance(res.get("nextPollMs"), (int, float)):
                    rec.next_poll_ms = max(POLL_FLOOR_MS, int(res["nextPollMs"]))
            except Sep3415Error as err:
                if err.code != ERR_UNSUPPORTED:
                    raise

    store.upsert(rec)
    return rec, desc


def _effective_cursor(new_cursor: Any, *, present: bool, fallback: str | None = None) -> str | None:
    if not present:
        return fallback
    if isinstance(new_cursor, str) and new_cursor != "":
        return new_cursor
    return None


def _next_wire_cursor(rec: SubscriptionRecord, *, resume_from_pending: bool = False) -> tuple[str | None, bool]:
    """Return `(cursor, supports_replay)` for the next outbound request without mutating committed `rec.cursor`."""
    if resume_from_pending and rec.pending_cursor_present:
        if rec.pending_cursor is None:
            return None, False
        return rec.pending_cursor, True
    if not rec.supports_replay:
        return None, False
    return rec.cursor, True


def ack_subscription(
    home: Home,
    subscription_id: str,
    *,
    event_ids: Iterable[str] | None = None,
    authorize: Callable[[str], object] | None = None,
) -> tuple[SubscriptionRecord, int]:
    """Acknowledge durably journaled staged events and advance the committed cursor once drained."""
    store = SubscriptionStore(home)
    rec = store.get(subscription_id)
    if rec is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown subscription {subscription_id!r}")
    if authorize is not None:
        authorize(rec.server)
    acked = rec.commit_pending(event_ids=event_ids)
    store.upsert(rec)
    return rec, acked


async def _drain_pending_events(
    store: SubscriptionStore,
    rec: SubscriptionRecord,
    emit: Callable[[McpEvent], Awaitable[None]],
) -> tuple[int, bool]:
    """Deliver any staged pending events left by a prior crash before advancing the committed cursor."""
    if not rec.pending_events and not rec.pending_cursor_present:
        return 0, False
    was_truncated = rec.pending_truncated
    drained = 0
    while rec.pending_events:
        raw = rec.pending_events[0]
        try:
            ev = McpEvent.from_wire(raw)
        except (KeyError, TypeError, ValueError):
            rec.pending_events.pop(0)
            store.upsert(rec)
            continue
        if not rec.has_seen_event(ev.event_id):
            await emit(ev)
            rec.remember_event(ev.event_id)
            drained += 1
        rec.pending_events.pop(0)
        # Persist removal + seen_event_ids while keeping committed rec.cursor unchanged until drained.
        store.upsert(rec)
    if rec.pending_cursor_present:
        rec.advance_cursor(rec.pending_cursor, present=True)
        rec.pending_cursor = None
        rec.pending_cursor_present = False
        rec.pending_truncated = False
        rec.pending_has_more = False
        store.upsert(rec)
    elif rec.pending_truncated or rec.pending_has_more:
        rec.pending_truncated = False
        rec.pending_has_more = False
        store.upsert(rec)
    return drained, was_truncated


async def poll_subscription(
    home: Home,
    server: ServerDef,
    subscription_id: str,
    *,
    max_age_ms: int | None = None,
    max_events: int | None = None,
    drain_has_more: bool = True,
    defer_commit: bool = False,
    resume_from_pending: bool = False,
    on_event: Callable[[McpEvent], Awaitable[None] | None] | None = None,
    auth_options: Mapping[str, Any] | None = None,
    call_timeout: float = LIMITS.mcp_call_timeout_seconds,
) -> PollOutcome:
    """Execute an immediate SEP-3415 `events/poll` for one stored subscription with crash-safe cursor commits."""
    store = SubscriptionStore(home)
    rec = store.get(subscription_id)
    if rec is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown subscription {subscription_id!r}")
    if rec.server != server.id:
        raise ValueError("subscription_server_changed")
    store.drain(rec)

    delivered: list[McpEvent] = []
    any_truncated = False
    has_more = False
    pages = 0
    mode_switched_to: str | None = None
    terminated_error: dict[str, Any] | None = None

    async def _emit(ev: McpEvent) -> None:
        nonlocal rec
        _stage(rec, ev)
        if on_event is not None:
            maybe = on_event(ev)
            if maybe is not None:
                await maybe
            if defer_commit:
                refreshed = store.get(subscription_id)
                if refreshed is not None:
                    rec = refreshed
        delivered.append(ev)

    if defer_commit and not resume_from_pending and rec.pending_events:
        # Drain previously staged page on restart before fetching anything further.
        staged_truncated = rec.pending_truncated
        staged_has_more = rec.pending_has_more
        for raw in list(rec.pending_events):
            try:
                ev = McpEvent.from_wire(raw)
            except (KeyError, TypeError, ValueError):
                continue
            await _emit(ev)
        return PollOutcome(
            subscription=rec,
            events=delivered,
            truncated=staged_truncated,
            has_more=staged_has_more,
            next_poll_ms=rec.next_poll_ms,
            pages_fetched=0,
            terminated_error=(
                rec.last_error
                if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value)
                else None
            ),
            pending_commit=bool(rec.pending_events or rec.pending_cursor_present),
        )

    if not defer_commit:
        _, drained_trunc = await _drain_pending_events(store, rec, _emit)
        if drained_trunc:
            any_truncated = True

    client = Sep3415Client(home, server, auth_options=auth_options, call_timeout=call_timeout)
    fetch_cursor, fetch_supports_replay = _next_wire_cursor(rec, resume_from_pending=resume_from_pending)

    async with client._http_client(stream=False) as http:
        while pages < MAX_POLL_PAGES:
            pages += 1
            try:
                res = await client.poll(
                    name=rec.name,
                    arguments=rec.arguments,
                    cursor=fetch_cursor if fetch_supports_replay else None,
                    max_age_ms=max_age_ms,
                    max_events=max_events,
                    client=http,
                )
            except Sep3415Error as err:
                if err.code == ERR_UNSUPPORTED:
                    # Refresh events/list to see if push is still offered or if no delivery mode remains.
                    try:
                        descriptors = await client.list_events(client=http)
                    except (Sep3415Error, McpRefusal, httpx.HTTPError):
                        descriptors = []
                    desc = next((d for d in descriptors if d.name == rec.name), None)
                    if desc is not None and desc.supports_push and rec.preferred_mode != "poll":
                        rec.mode = "push"
                        rec.status = SubscriptionStatus.ACTIVE.value
                        rec.last_error = err.to_dict()
                        mode_switched_to = "push"
                        store.upsert(rec)
                    else:
                        err_dict = err.to_dict()
                        term_ev = normalize_sep3415_terminated(
                            server.id, rec.name, err_dict, subscription_id=rec.id, method="events/poll"
                        )
                        if defer_commit:
                            rec.status = SubscriptionStatus.TERMINATED.value
                            rec.last_error = err_dict
                            rec.stage_pending([term_ev])
                            store.upsert(rec)
                            await _emit(term_ev)
                        else:
                            await _emit(term_ev)
                            rec.status = SubscriptionStatus.TERMINATED.value
                            rec.last_error = err_dict
                            store.upsert(rec)
                        terminated_error = err_dict
                    return PollOutcome(
                        subscription=rec,
                        events=delivered,
                        truncated=any_truncated,
                        has_more=False,
                        next_poll_ms=rec.next_poll_ms,
                        pages_fetched=pages,
                        mode_switched_to=mode_switched_to,
                        terminated_error=terminated_error,
                        pending_commit=defer_commit and bool(rec.pending_events or rec.pending_cursor_present),
                    )
                if err.code in (ERR_FORBIDDEN, ERR_NOT_FOUND):
                    err_dict = err.to_dict()
                    next_status = (
                        SubscriptionStatus.REVOKED.value
                        if err.code == ERR_FORBIDDEN
                        else SubscriptionStatus.TERMINATED.value
                    )
                    term_ev = normalize_sep3415_terminated(
                        server.id, rec.name, err_dict, subscription_id=rec.id, method="events/poll"
                    )
                    if defer_commit:
                        rec.status = next_status
                        rec.last_error = err_dict
                        rec.stage_pending([term_ev])
                        store.upsert(rec)
                        await _emit(term_ev)
                    else:
                        await _emit(term_ev)
                        rec.status = next_status
                        rec.last_error = err_dict
                        store.upsert(rec)
                    terminated_error = err_dict
                    return PollOutcome(
                        subscription=rec,
                        events=delivered,
                        truncated=any_truncated,
                        has_more=False,
                        next_poll_ms=rec.next_poll_ms,
                        pages_fetched=pages,
                        terminated_error=terminated_error,
                        pending_commit=defer_commit and bool(rec.pending_events or rec.pending_cursor_present),
                    )
                rec.status = SubscriptionStatus.ERROR.value
                rec.last_error = err.to_dict()
                store.upsert(rec)
                raise

            cursor_present = "cursor" in res
            new_cursor = res.get("cursor")
            effective_cursor = _effective_cursor(new_cursor, present=cursor_present)
            next_supports_replay = bool(cursor_present and isinstance(new_cursor, str) and new_cursor != "")
            page_truncated = bool(res.get("truncated") is True and fetch_supports_replay and next_supports_replay)
            has_more = bool(res.get("hasMore"))

            page_events: list[McpEvent] = []
            if page_truncated:
                page_events.append(
                    normalize_sep3415_truncated(
                        server.id,
                        rec.name,
                        subscription_id=rec.id,
                        cursor=effective_cursor,
                        method="events/poll",
                    )
                )
            for raw_occ in res.get("events") or []:
                if not isinstance(raw_occ, Mapping):
                    continue
                page_events.append(
                    normalize_sep3415_occurrence(
                        server.id,
                        raw_occ,
                        method="events/poll",
                        subscription_id=rec.id,
                        cursor=effective_cursor,
                    )
                )

            if defer_commit:
                rec.status = SubscriptionStatus.ACTIVE.value
                rec.last_error = None
                if isinstance(res.get("nextPollMs"), (int, float)):
                    rec.next_poll_ms = max(POLL_FLOOR_MS, int(res["nextPollMs"]))
                if page_truncated:
                    any_truncated = True
                    rec.truncated_count += 1
                staged = rec.stage_pending(
                    page_events,
                    cursor=new_cursor,
                    cursor_present=cursor_present,
                    truncated=page_truncated,
                    has_more=has_more,
                )
                # Atomically stage bounded normalized page + next cursor while keeping committed rec.cursor unchanged.
                store.upsert(rec)
                for ev in staged:
                    await _emit(ev)
                fetch_cursor = effective_cursor
                fetch_supports_replay = next_supports_replay
                if not has_more or not drain_has_more or len(rec.pending_events) >= MAX_PENDING_EVENTS:
                    break
            else:
                # Deliver/persist every event strictly BEFORE advancing & persisting rec.cursor.
                for ev in page_events:
                    if rec.has_seen_event(ev.event_id):
                        if _JOURNAL.get() is not None:
                            rec.remember(ev)
                        continue
                    await _emit(ev)
                    if _JOURNAL.get() is not None:
                        rec.remember(ev)
                    else:
                        rec.remember_event(ev.event_id)
                    if ev.truncated is True:
                        any_truncated = True
                        rec.truncated_count += 1
                    if on_event is not None:
                        # Record delivered event_id for replay dedup while keeping rec.cursor at pre-page cursor.
                        store.upsert(rec)

                rec.status = SubscriptionStatus.ACTIVE.value
                rec.last_error = None
                rec.advance_cursor(new_cursor, present=cursor_present)
                if isinstance(res.get("nextPollMs"), (int, float)):
                    rec.next_poll_ms = max(POLL_FLOOR_MS, int(res["nextPollMs"]))
                store.upsert(rec)
                fetch_cursor = rec.cursor
                fetch_supports_replay = rec.supports_replay
                if not has_more or not drain_has_more:
                    break

    return PollOutcome(
        subscription=rec,
        events=delivered,
        truncated=any_truncated,
        has_more=has_more,
        next_poll_ms=rec.next_poll_ms,
        pages_fetched=pages,
        mode_switched_to=mode_switched_to,
        terminated_error=terminated_error,
        pending_commit=defer_commit and bool(rec.pending_events or rec.pending_cursor_present),
    )


async def stream_subscription(
    home: Home,
    server: ServerDef,
    subscription_id: str,
    *,
    duration_seconds: float | None = None,
    max_events: int | None = None,
    max_occurrences: int | None = None,
    max_age_ms: int | None = None,
    heartbeat_ms: int = DEFAULT_HEARTBEAT_MS,
    defer_commit: bool = False,
    resume_from_pending: bool = False,
    stop_event: anyio.Event | None = None,
    on_event: Callable[[McpEvent], Awaitable[None] | None] | None = None,
    auth_options: Mapping[str, Any] | None = None,
    call_timeout: float = LIMITS.mcp_call_timeout_seconds,
) -> StreamOutcome:
    """Read one push stream. The total event limit includes control notices.

    A caller with a separate delivery quota can also bound data occurrences.
    Recovery of already staged events still precedes any new network read.
    """
    store = SubscriptionStore(home)
    rec = store.get(subscription_id)
    if rec is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown subscription {subscription_id!r}")
    if rec.server != server.id:
        raise ValueError("subscription_server_changed")
    store.drain(rec)

    outcome = StreamOutcome(subscription=rec, events=[])
    deadline = None if duration_seconds is None else time.monotonic() + max(0.0, duration_seconds)
    occurrences = 0

    async def _emit(ev: McpEvent) -> None:
        nonlocal rec, occurrences
        _stage(rec, ev)
        if on_event is not None:
            maybe = on_event(ev)
            if maybe is not None:
                await maybe
            if defer_commit:
                refreshed = store.get(subscription_id)
                if refreshed is not None:
                    rec = refreshed
                    outcome.subscription = rec
        outcome.events.append(ev)
        if ev.kind == McpEventKind.EVENTS_EVENT.value:
            occurrences += 1

    if defer_commit and not resume_from_pending and rec.pending_events:
        staged_truncated = rec.pending_truncated
        for raw in list(rec.pending_events):
            try:
                ev = McpEvent.from_wire(raw)
            except (KeyError, TypeError, ValueError):
                continue
            await _emit(ev)
        outcome.truncated = staged_truncated
        if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
            outcome.terminated_error = rec.last_error
        outcome.pending_commit = bool(rec.pending_events or rec.pending_cursor_present)
        return outcome

    if not defer_commit:
        _, drained_trunc = await _drain_pending_events(store, rec, _emit)
        if drained_trunc:
            outcome.truncated = True

    client = Sep3415Client(home, server, auth_options=auth_options, call_timeout=call_timeout)

    async def _handle_stream_error(http: httpx.AsyncClient, err: Sep3415Error) -> StreamOutcome:
        if err.code == ERR_UNSUPPORTED:
            try:
                descriptors = await client.list_events(client=http)
            except (Sep3415Error, McpRefusal, httpx.HTTPError):
                descriptors = []
            desc = next((d for d in descriptors if d.name == rec.name), None)
            if desc is not None and desc.supports_poll and rec.preferred_mode != "push":
                rec.mode = "poll"
                rec.status = SubscriptionStatus.ACTIVE.value
                rec.last_error = err.to_dict()
                outcome.mode_switched_to = "poll"
                store.upsert(rec)
            else:
                err_dict = err.to_dict()
                term_ev = normalize_sep3415_terminated(
                    server.id, rec.name, err_dict, subscription_id=rec.id, method="events/stream"
                )
                if defer_commit:
                    rec.status = SubscriptionStatus.TERMINATED.value
                    rec.last_error = err_dict
                    rec.stage_pending([term_ev])
                    store.upsert(rec)
                    await _emit(term_ev)
                    outcome.pending_commit = True
                else:
                    await _emit(term_ev)
                    rec.status = SubscriptionStatus.TERMINATED.value
                    rec.last_error = err_dict
                    store.upsert(rec)
                outcome.terminated_error = err_dict
            return outcome
        if err.code in (ERR_FORBIDDEN, ERR_NOT_FOUND):
            err_dict = err.to_dict()
            next_status = (
                SubscriptionStatus.REVOKED.value if err.code == ERR_FORBIDDEN else SubscriptionStatus.TERMINATED.value
            )
            term_ev = normalize_sep3415_terminated(
                server.id, rec.name, err_dict, subscription_id=rec.id, method="events/stream"
            )
            if defer_commit:
                rec.status = next_status
                rec.last_error = err_dict
                rec.stage_pending([term_ev])
                store.upsert(rec)
                await _emit(term_ev)
                outcome.pending_commit = True
            else:
                await _emit(term_ev)
                rec.status = next_status
                rec.last_error = err_dict
                store.upsert(rec)
            outcome.terminated_error = err_dict
            return outcome
        rec.status = SubscriptionStatus.ERROR.value
        rec.last_error = err.to_dict()
        store.upsert(rec)
        raise err

    async def _open_once(http: httpx.AsyncClient) -> StreamOutcome:
        await client.initialize(http)
        descriptor = client._descriptors.get(rec.name)
        req_id = client._alloc_id()
        start_cursor, start_supports_replay = _next_wire_cursor(rec, resume_from_pending=resume_from_pending)
        live_cursor = start_cursor
        live_supports_replay = start_supports_replay
        params: dict[str, Any] = {
            "name": rec.name,
            "arguments": dict(rec.arguments),
            "cursor": start_cursor if start_supports_replay else None,
            "heartbeatMs": int(heartbeat_ms),
        }
        if max_age_ms is not None and params["cursor"] is not None:
            params["maxAgeMs"] = int(max_age_ms)
        headers = client._build_headers(
            "events/stream", event_name=rec.name, arguments=rec.arguments, descriptor=descriptor
        )
        body = {"jsonrpc": "2.0", "id": req_id, "method": "events/stream", "params": params}

        async with http.stream("POST", server.url, json=body, headers=headers) as resp:
            content_type = (resp.headers.get("content-type") or "").lower()
            if resp.status_code >= 400 or "text/event-stream" not in content_type:
                frame = _decode_jsonrpc_response(await _bounded_response(resp), req_id)
                try:
                    _unwrap_result(frame)
                except Sep3415Error as err:
                    return await _handle_stream_error(http, err)
                outcome.clean_close = True
                return outcome

            granted_hb_ms = rec.heartbeat_ms or heartbeat_ms
            data_lines: list[str] = []
            line_iter = _event_lines(resp)
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                if max_events is not None and len(outcome.events) >= max_events:
                    break
                if max_occurrences is not None and occurrences >= max_occurrences:
                    break
                liveness_timeout = max(3.0, (granted_hb_ms * 3.0) / 1000.0)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    step_timeout = min(remaining, liveness_timeout)
                else:
                    step_timeout = liveness_timeout

                timed_out = False
                line: str | None = None
                try:
                    with anyio.move_on_after(step_timeout) as scope:
                        line = await line_iter.__anext__()
                    if scope.cancelled_caught:
                        timed_out = True
                except StopAsyncIteration:
                    outcome.clean_close = True
                    break

                if timed_out:
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    # Liveness timeout (3x heartbeatMs): treat stream as dead so caller reconnects.
                    rec.status = SubscriptionStatus.RECONNECTING.value
                    store.upsert(rec)
                    break

                assert line is not None
                if line == "":
                    if not data_lines:
                        continue
                    blob = "\n".join(data_lines).strip()
                    data_lines.clear()
                    if not blob:
                        continue
                    try:
                        msg = json.loads(blob)
                    except ValueError:
                        continue
                    if not isinstance(msg, Mapping):
                        continue

                    # JSON-RPC error frame delivered inside SSE response (e.g. -32026 / -32024).
                    if "error" in msg and isinstance(msg["error"], Mapping):
                        err_map = msg["error"]
                        err = Sep3415Error(
                            int(err_map.get("code", -32603)),
                            str(err_map.get("message") or "Unknown error"),
                            err_map.get("data") if isinstance(err_map.get("data"), Mapping) else None,
                        )
                        return await _handle_stream_error(http, err)

                    # Final StreamEventsResult frame when server cleanly closes the stream.
                    if "result" in msg and msg.get("id") == req_id:
                        outcome.clean_close = True
                        break

                    method = msg.get("method")
                    mparams = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
                    if method == "notifications/events/active":
                        cursor_present = "cursor" in mparams
                        new_cursor = mparams.get("cursor")
                        effective_cursor = _effective_cursor(new_cursor, present=cursor_present)
                        next_supports_replay = bool(
                            cursor_present and isinstance(new_cursor, str) and new_cursor != ""
                        )
                        is_truncated = bool(
                            mparams.get("truncated") is True and live_supports_replay and next_supports_replay
                        )
                        trunc_ev = (
                            normalize_sep3415_truncated(
                                server.id,
                                rec.name,
                                subscription_id=rec.id,
                                cursor=effective_cursor,
                                method="notifications/events/active",
                            )
                            if is_truncated
                            else None
                        )
                        if defer_commit:
                            rec.status = SubscriptionStatus.ACTIVE.value
                            rec.last_error = None
                            if isinstance(mparams.get("heartbeatMs"), (int, float)) and mparams["heartbeatMs"] > 0:
                                granted_hb_ms = int(mparams["heartbeatMs"])
                                rec.heartbeat_ms = granted_hb_ms
                            if trunc_ev is not None:
                                outcome.truncated = True
                                rec.truncated_count += 1
                            staged = rec.stage_pending(
                                [trunc_ev] if trunc_ev is not None else [],
                                cursor=new_cursor,
                                cursor_present=True,
                                truncated=is_truncated,
                            )
                            store.upsert(rec)
                            for ev in staged:
                                await _emit(ev)
                            outcome.pending_commit = bool(rec.pending_events or rec.pending_cursor_present)
                        else:
                            if trunc_ev is not None and not rec.has_seen_event(trunc_ev.event_id):
                                await _emit(trunc_ev)
                                rec.remember_event(trunc_ev.event_id)
                                outcome.truncated = True
                                rec.truncated_count += 1
                            rec.status = SubscriptionStatus.ACTIVE.value
                            rec.last_error = None
                            if isinstance(mparams.get("heartbeatMs"), (int, float)) and mparams["heartbeatMs"] > 0:
                                granted_hb_ms = int(mparams["heartbeatMs"])
                                rec.heartbeat_ms = granted_hb_ms
                            rec.advance_cursor(new_cursor, present=cursor_present)
                            store.upsert(rec)
                        live_cursor = effective_cursor
                        live_supports_replay = next_supports_replay
                    elif method == "notifications/events/heartbeat":
                        outcome.heartbeats += 1
                        cursor_present = "cursor" in mparams
                        new_cursor = mparams.get("cursor")
                        if defer_commit:
                            rec.stage_pending([], cursor=new_cursor, cursor_present=True)
                            store.upsert(rec)
                            outcome.pending_commit = bool(rec.pending_events or rec.pending_cursor_present)
                        else:
                            rec.advance_cursor(new_cursor, present=cursor_present)
                            store.upsert(rec)
                        live_cursor = _effective_cursor(new_cursor, present=cursor_present)
                        live_supports_replay = bool(
                            cursor_present and isinstance(new_cursor, str) and new_cursor != ""
                        )
                    elif method == "notifications/events/event":
                        cursor_present = "cursor" in mparams
                        new_cursor = mparams.get("cursor")
                        effective_cursor = _effective_cursor(
                            new_cursor, present=cursor_present, fallback=live_cursor
                        )
                        ev = normalize_sep3415_occurrence(
                            server.id,
                            mparams,
                            method="notifications/events/event",
                            subscription_id=rec.id,
                            cursor=effective_cursor,
                        )
                        if defer_commit:
                            staged = rec.stage_pending(
                                [ev],
                                cursor=new_cursor,
                                cursor_present=cursor_present,
                            )
                            store.upsert(rec)
                            for item in staged:
                                await _emit(item)
                            outcome.pending_commit = bool(rec.pending_events or rec.pending_cursor_present)
                        else:
                            # Deliver/persist event strictly BEFORE advancing & persisting rec.cursor.
                            if rec.has_seen_event(ev.event_id):
                                if _JOURNAL.get() is not None:
                                    rec.remember(ev)
                            else:
                                await _emit(ev)
                                if _JOURNAL.get() is not None:
                                    rec.remember(ev)
                                else:
                                    rec.remember_event(ev.event_id)
                            if cursor_present:
                                rec.advance_cursor(new_cursor, present=True)
                            store.upsert(rec)
                        if cursor_present:
                            live_cursor = effective_cursor
                            live_supports_replay = isinstance(new_cursor, str) and new_cursor != ""
                    elif method == "notifications/events/list_changed":
                        list_ev = normalize_sep3415_list_changed(
                            server.id,
                            rec.name,
                            subscription_id=rec.id,
                            params=mparams,
                        )
                        if defer_commit:
                            staged = rec.stage_pending([list_ev])
                            store.upsert(rec)
                            for item in staged:
                                await _emit(item)
                            outcome.pending_commit = bool(rec.pending_events or rec.pending_cursor_present)
                        else:
                            if not rec.has_seen_event(list_ev.event_id):
                                await _emit(list_ev)
                                rec.remember_event(list_ev.event_id)
                                store.upsert(rec)
                        client._descriptors.clear()
                    elif method == "notifications/events/error":
                        err_obj = mparams.get("error")
                        err_dict = dict(err_obj) if isinstance(err_obj, Mapping) else {"message": "upstream_error"}
                        outcome.transient_errors.append(err_dict)
                        rec.last_error = err_dict
                        store.upsert(rec)
                    elif method == "notifications/events/terminated":
                        err_obj = mparams.get("error")
                        err_dict = (
                            dict(err_obj)
                            if isinstance(err_obj, Mapping)
                            else {"code": ERR_FORBIDDEN, "message": "Terminated"}
                        )
                        code = int(err_dict.get("code", ERR_FORBIDDEN))
                        next_status = (
                            SubscriptionStatus.REVOKED.value
                            if code == ERR_FORBIDDEN
                            else SubscriptionStatus.TERMINATED.value
                        )
                        term_ev = normalize_sep3415_terminated(
                            server.id,
                            rec.name,
                            err_dict,
                            subscription_id=rec.id,
                            method="notifications/events/terminated",
                        )
                        if defer_commit:
                            rec.status = next_status
                            rec.last_error = err_dict
                            rec.stage_pending([term_ev])
                            store.upsert(rec)
                            await _emit(term_ev)
                            outcome.pending_commit = True
                        else:
                            await _emit(term_ev)
                            rec.status = next_status
                            rec.last_error = err_dict
                            store.upsert(rec)
                        outcome.terminated_error = err_dict
                        break
                    continue

                if line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))

        outcome.pending_commit = defer_commit and bool(rec.pending_events or rec.pending_cursor_present)
        return outcome

    async with client._http_client(stream=True) as http:
        try:
            return await _open_once(http)
        except Sep3415Error as err:
            if err.code == ERR_HEADER_MISMATCH:
                await client.list_events(client=http)
                return await _open_once(http)
            raise


async def watch_subscription(
    home: Home,
    server: ServerDef,
    subscription_id: str,
    *,
    duration_seconds: float | None = 15.0,
    max_events: int | None = None,
    max_age_ms: int | None = None,
    heartbeat_ms: int = DEFAULT_HEARTBEAT_MS,
    reconnect_base_delay: float = 0.25,
    defer_commit: bool = False,
    stop_event: anyio.Event | None = None,
    on_event: Callable[[McpEvent], Awaitable[None] | None] | None = None,
    auth_options: Mapping[str, Any] | None = None,
    call_timeout: float = LIMITS.mcp_call_timeout_seconds,
) -> WatchOutcome:
    """Unified SEP-3415 watch loop: runs push or poll, reconnects from cursor on drop, and fails over on `-32026`."""
    store = SubscriptionStore(home)
    rec = store.get(subscription_id)
    if rec is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown subscription {subscription_id!r}")
    if rec.server != server.id:
        raise ValueError("subscription_server_changed")
    store.drain(rec)

    outcome = WatchOutcome(subscription=rec, events=[])
    deadline = None if duration_seconds is None else time.monotonic() + max(0.0, duration_seconds)
    attempt = 0

    async def _forward(ev: McpEvent) -> None:
        if on_event is not None:
            maybe = on_event(ev)
            if maybe is not None:
                await maybe
        outcome.events.append(ev)
        if ev.truncated is True:
            outcome.truncated_events += 1

    # Drain any staged pending events left by a prior crash BEFORE checking status or opening a stream.
    if defer_commit and rec.pending_events:
        for raw in list(rec.pending_events):
            try:
                ev = McpEvent.from_wire(raw)
            except (KeyError, TypeError, ValueError):
                continue
            await _forward(ev)
        if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
            outcome.terminated_error = rec.last_error
        outcome.pending_commit = True
        return outcome

    if not defer_commit and (rec.pending_events or rec.pending_cursor_present):
        await _drain_pending_events(store, rec, _forward)

    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if max_events is not None and len(outcome.events) >= max_events:
            break
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            break

        rec = store.get(subscription_id)
        if rec is None:
            break
        outcome.subscription = rec
        if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
            outcome.terminated_error = rec.last_error
            break

        need_events = None if max_events is None else max(1, max_events - len(outcome.events))
        if rec.mode == "push":
            try:
                stream_res = await stream_subscription(
                    home,
                    server,
                    subscription_id,
                    duration_seconds=remaining,
                    max_events=need_events,
                    max_age_ms=max_age_ms,
                    heartbeat_ms=heartbeat_ms,
                    defer_commit=defer_commit,
                    resume_from_pending=defer_commit,
                    stop_event=stop_event,
                    on_event=_forward,
                    auth_options=auth_options,
                    call_timeout=call_timeout,
                )
            except (httpx.HTTPError, McpRefusal):
                rec.status = SubscriptionStatus.RECONNECTING.value
                latest = store.get(subscription_id)
                if latest is None:
                    break
                store.drain(latest)
                latest.status = rec.status
                store.upsert(latest)
                outcome.reconnects += 1
                attempt += 1
                delay = min(5.0, reconnect_base_delay * (2 ** min(attempt, 4))) + random.uniform(0.0, 0.15)
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - time.monotonic()))
                if delay > 0:
                    await anyio.sleep(delay)
                continue

            outcome.subscription = stream_res.subscription
            outcome.heartbeats += stream_res.heartbeats
            outcome.pending_commit = outcome.pending_commit or stream_res.pending_commit
            if stream_res.terminated_error is not None:
                outcome.terminated_error = stream_res.terminated_error
                break
            if stream_res.mode_switched_to is not None:
                outcome.mode_switches.append(stream_res.mode_switched_to)
                attempt = 0
                continue
            if stream_res.clean_close:
                # Server closed push stream cleanly without revoking -> reconnect from saved cursor!
                stream_res.subscription.status = SubscriptionStatus.RECONNECTING.value
                store.upsert(stream_res.subscription)
                outcome.reconnects += 1
                delay = reconnect_base_delay + random.uniform(0.0, 0.15)
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - time.monotonic()))
                if delay > 0:
                    await anyio.sleep(delay)
                continue
            break
        else:
            poll_res = await poll_subscription(
                home,
                server,
                subscription_id,
                max_age_ms=max_age_ms,
                max_events=need_events,
                drain_has_more=True,
                defer_commit=defer_commit,
                resume_from_pending=defer_commit,
                on_event=_forward,
                auth_options=auth_options,
                call_timeout=call_timeout,
            )
            outcome.subscription = poll_res.subscription
            outcome.polls += poll_res.pages_fetched
            outcome.pending_commit = outcome.pending_commit or poll_res.pending_commit
            if poll_res.terminated_error is not None:
                outcome.terminated_error = poll_res.terminated_error
                break
            if poll_res.mode_switched_to is not None:
                outcome.mode_switches.append(poll_res.mode_switched_to)
                continue
            if max_events is not None and len(outcome.events) >= max_events:
                break
            wait_s = max(POLL_FLOOR_MS, poll_res.next_poll_ms) / 1000.0
            if deadline is not None:
                rem_after = deadline - time.monotonic()
                if rem_after <= 0:
                    break
                wait_s = min(wait_s, rem_after)
            if stop_event is not None:
                with anyio.move_on_after(wait_s):
                    await stop_event.wait()
            else:
                await anyio.sleep(wait_s)

    return outcome
