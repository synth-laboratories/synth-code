"""Negotiated bidirectional push bridge for Side Angel desktop and pill (SUB-620).

Protocol `push.v1` multiplexes correlated request/response frames with interleaved
durable (`changes`, `approval.settled`, `resync`) and disposable (`live`) push events
over the inherited owner pipe.

Architecture:
- Dedicated reader thread parses incoming frames and routes priority control calls
  (`cancel`, `approval`, `stop`, `resync_ack`) to a dedicated priority executor so
  they stay responsive during large transcript or preview reads.
- Bounded outbound queue with strict lane priority:
  0. Priority responses (cancel / approval / handshake / resync_ack)
  1. Normal responses (thread / snapshot / options)
  2. Durable push events (`changes`, `approval.settled`, `resync`)
  3. Disposable live chunks (`live`, coalesced by `(turn, message)` on backpressure)
- Single writer thread owns `writer.write` + `writer.flush`.
- On durable queue overflow, transient state is cleared and an explicit `resync` frame
  is emitted requiring a fresh snapshot; durable events are never silently skipped.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, BinaryIO

from ..labels import known_refusal, refusal_words
from .bridge import refusal
from .storage import canonical, decode

__all__ = [
    "BRIDGE_PROTOCOL_LEGACY",
    "BRIDGE_PROTOCOL_PUSH_V1",
    "BRIDGE_VERSION",
    "DEFAULT_CONTROL_QUEUE_MAX",
    "DEFAULT_DURABLE_QUEUE_MAX",
    "DEFAULT_LIVE_BYTES_MAX",
    "DEFAULT_LIVE_CHUNK_MAX_BYTES",
    "DEFAULT_LIVE_QUEUE_MAX",
    "DEFAULT_PRIORITY_QUEUE_MAX",
    "MAX_FRAME_BYTES",
    "MAX_REQUEST_BYTES",
    "PRIORITY_METHODS",
    "BoundedOutboundQueue",
    "BridgeProtocolError",
    "CursorAction",
    "CursorDecision",
    "CursorTracker",
    "LiveChunk",
    "PushBridgeServer",
    "is_handshake_request",
    "parse_push_request",
    "try_negotiate_handshake",
]

_LOG = logging.getLogger(__name__)

BRIDGE_VERSION = 1
BRIDGE_PROTOCOL_PUSH_V1 = "push.v1"
BRIDGE_PROTOCOL_LEGACY = "legacy"

MAX_REQUEST_BYTES = 65536
MAX_FRAME_BYTES = 1048576

DEFAULT_PRIORITY_QUEUE_MAX = 64
DEFAULT_CONTROL_QUEUE_MAX = 256
DEFAULT_DURABLE_QUEUE_MAX = 256
DEFAULT_LIVE_QUEUE_MAX = 64
DEFAULT_LIVE_CHUNK_MAX_BYTES = 65536
DEFAULT_LIVE_BYTES_MAX = 524288

# Canonical priority-lane methods shared with `macos/SideAngel/BridgeStream.swift`.
PRIORITY_METHODS = frozenset({
    "bridge.hello",
    "bridge.resync_ack",
    "desktop-cancel",
    "desktop-queue-steer",
    "desktop-queue-withdraw",
    "desktop-slash",
    "desktop-agent-stop",
    "desktop-job-stop",
    "desktop-decision",
    "desktop-decision-all",
    "desktop-automation",
    "automation-action",
    "decide",
    "stop",
    "answer",
    "defer",
})

BRIDGE_CONTROL_METHODS = frozenset({
    "bridge.hello",
    "bridge.subscribe",
    "bridge.unsubscribe",
    "bridge.resync_ack",
})

_PUSH_EVENT_KINDS = frozenset({
    "changes", "live", "approval.settled", "plugins.changed", "automations.changed", "resync",
})


class BridgeProtocolError(ValueError):
    """Typed refusal for `push.v1` framing, handshake, or attachment violations."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        self.message = message or refusal_words(code)
        super().__init__(self.code)


class CursorAction(StrEnum):
    APPLY = "apply"
    IGNORE_DUPLICATE = "ignore_duplicate"
    RESYNC_REQUIRED = "resync_required"


@dataclass(frozen=True, slots=True)
class CursorDecision:
    action: CursorAction
    new_cursor: int
    reason: str | None = None


class CursorTracker:
    """Consumer-side cursor continuity checker matching Section 3 of the interface spec.

    - Applies a `changes` batch only when `after == cursor` and `through > cursor`.
    - Ignores pure duplicates (`through <= cursor`).
    - Triggers resync on gaps (`after > cursor`) or partial overlaps (`after < cursor < through`).
    - Transient `live` chunks never advance the durable cursor.
    """

    def __init__(self, cursor: int = 0) -> None:
        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        self._cursor = cursor
        self._needs_resync = False

    @property
    def cursor(self) -> int:
        return self._cursor

    @property
    def needs_resync(self) -> bool:
        return self._needs_resync

    def reset(self, cursor: int) -> None:
        """Install a fresh snapshot cursor and clear any pending resync flag."""
        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        self._cursor = cursor
        self._needs_resync = False

    def mark_resync_required(self) -> None:
        self._needs_resync = True

    def evaluate_changes(self, after: int, through: int) -> CursorDecision:
        if type(after) is not int or type(through) is not int or after < 0 or through < after:
            self._needs_resync = True
            return CursorDecision(CursorAction.RESYNC_REQUIRED, self._cursor, "invalid_cursor_bounds")
        if self._needs_resync:
            return CursorDecision(CursorAction.RESYNC_REQUIRED, self._cursor, "resync_pending")
        if through <= self._cursor:
            return CursorDecision(CursorAction.IGNORE_DUPLICATE, self._cursor)
        if after == self._cursor:
            self._cursor = through
            return CursorDecision(CursorAction.APPLY, self._cursor)
        if after > self._cursor:
            self._needs_resync = True
            return CursorDecision(CursorAction.RESYNC_REQUIRED, self._cursor, "cursor_gap")
        self._needs_resync = True
        return CursorDecision(CursorAction.RESYNC_REQUIRED, self._cursor, "cursor_partial_overlap")

    def evaluate_settlement(self, after: int, through: int) -> CursorDecision:
        """Evaluate an `approval.settled` push; zero-width cursor matches still apply."""
        if type(after) is not int or type(through) is not int or after < 0 or through < after:
            self._needs_resync = True
            return CursorDecision(CursorAction.RESYNC_REQUIRED, self._cursor, "invalid_cursor_bounds")
        if self._needs_resync:
            return CursorDecision(CursorAction.RESYNC_REQUIRED, self._cursor, "resync_pending")
        if after == self._cursor and through == self._cursor:
            return CursorDecision(CursorAction.APPLY, self._cursor)
        return self.evaluate_changes(after, through)

    def can_apply_live(self) -> bool:
        """Transient live chunks never advance cursor and are dropped during resync."""
        return not self._needs_resync


def _trim_utf8_tail(text: str, max_bytes: int) -> str:
    """Return the longest valid UTF-8 suffix of TEXT fitting within MAX_BYTES."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    start = len(raw) - max_bytes
    while start < len(raw) and (raw[start] & 0xC0) == 0x80:
        start += 1
    return raw[start:].decode("utf-8")


@dataclass(frozen=True, slots=True)
class LiveChunk:
    """Disposable live output delta keyed by `(turn, message)` for coalescing."""

    attachment: str
    turn: str
    message: str
    offset: int
    text: str
    coalesced: bool = False

    def bounded(self, max_bytes: int = DEFAULT_LIVE_CHUNK_MAX_BYTES) -> LiveChunk:
        """Cap this disposable chunk's UTF-8 payload to MAX_BYTES, preserving the latest tail."""
        if len(self.text.encode("utf-8")) <= max_bytes:
            return self
        tail = _trim_utf8_tail(self.text, max_bytes)
        dropped_chars = len(self.text) - len(tail)
        return LiveChunk(
            attachment=self.attachment,
            turn=self.turn,
            message=self.message,
            offset=self.offset + dropped_chars,
            text=tail,
            coalesced=True,
        )

    def coalesce(self, newer: LiveChunk, *, max_bytes: int = DEFAULT_LIVE_CHUNK_MAX_BYTES) -> LiveChunk:
        """Merge a newer chunk for the same `(turn, message)` within a strict byte budget."""
        if newer.offset == self.offset + len(self.text):
            merged = LiveChunk(
                attachment=newer.attachment,
                turn=newer.turn,
                message=newer.message,
                offset=self.offset,
                text=self.text + newer.text,
                coalesced=True,
            )
            return merged.bounded(max_bytes)
        # Overlapping, reset, or out-of-band offset: newer chunk repairs from its own offset.
        return LiveChunk(
            attachment=newer.attachment,
            turn=newer.turn,
            message=newer.message,
            offset=newer.offset,
            text=newer.text,
            coalesced=True,
        ).bounded(max_bytes)

    def to_frame(self) -> dict[str, Any]:
        frame: dict[str, Any] = {
            "v": BRIDGE_VERSION,
            "event": "live",
            "attachment": self.attachment,
            "turn": self.turn,
            "message": self.message,
            "offset": self.offset,
            "text": self.text,
        }
        if self.coalesced:
            frame["coalesced"] = True
        return frame


@dataclass(frozen=True, slots=True)
class ParsedRequest:
    id: int
    method: str
    attachment: str
    params: dict[str, Any]


def is_handshake_request(message: Mapping[str, Any]) -> bool:
    """True when the first pipe frame is a `v: 1` `bridge.hello` handshake."""
    return (
        isinstance(message, Mapping)
        and message.get("v") == BRIDGE_VERSION
        and type(message.get("v")) is int
        and message.get("method") == "bridge.hello"
    )


def _same_attachment(actual: str, expected: str) -> bool:
    # Only ASCII strings are accepted by compare_digest. JSON can carry arbitrary
    # Unicode, including lone surrogate escapes, even for an invalid attachment.
    return secrets.compare_digest(actual.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass"))


def parse_push_request(message: Mapping[str, Any], *, expected_attachment: str | None) -> ParsedRequest:
    """Strictly validate one `push.v1` request envelope."""
    if not isinstance(message, Mapping) or set(message) != {"v", "id", "method", "attachment", "params"}:
        raise BridgeProtocolError("invalid_frame", "request frame keys must be v, id, method, attachment, params")
    version = message["v"]
    if type(version) is not int or version != BRIDGE_VERSION:
        raise BridgeProtocolError("unsupported_bridge_version", f"expected v={BRIDGE_VERSION}")
    req_id = message["id"]
    if type(req_id) is not int or not 0 < req_id < 2**53:
        raise BridgeProtocolError("invalid_request_id", "request id must be a positive 53-bit int")
    method = message["method"]
    if not isinstance(method, str) or not method:
        raise BridgeProtocolError("invalid_method", "method must be a non-empty string")
    attachment = message["attachment"]
    if not isinstance(attachment, str):
        raise BridgeProtocolError("invalid_attachment", "attachment must be a string")
    params = message["params"]
    if not isinstance(params, dict):
        raise BridgeProtocolError("invalid_params", "params must be a JSON object")
    if expected_attachment is not None and method != "bridge.hello" and not _same_attachment(attachment, expected_attachment):
        raise BridgeProtocolError("attachment_mismatch", "request attachment does not match active session")
    return ParsedRequest(id=req_id, method=method, attachment=attachment, params=params)


def encode_result_frame(req_id: int, result: Mapping[str, Any]) -> dict[str, Any]:
    return {"v": BRIDGE_VERSION, "id": req_id, "result": dict(result)}


def encode_error_frame(req_id: int | None, code: str, message: str | None = None) -> dict[str, Any]:
    return {
        "v": BRIDGE_VERSION,
        "id": req_id,
        "error": {"code": code, "message": message or refusal_words(code)},
    }


def encode_push_frame(
    event: str,
    *,
    attachment: str,
    after: int,
    through: int,
    changes: list[dict[str, Any]],
    reason: str | None = None,
) -> dict[str, Any]:
    if event not in _PUSH_EVENT_KINDS or event == "live":
        raise ValueError(f"unsupported durable push event: {event!r}")
    frame: dict[str, Any] = {
        "v": BRIDGE_VERSION,
        "event": event,
        "attachment": attachment,
        "after": after,
        "through": through,
        "changes": changes,
    }
    if reason is not None:
        frame["reason"] = reason
    return frame


class BoundedOutboundQueue:
    """Thread-safe bounded priority queue feeding the single pipe writer.

    Invariants:
    - Priority responses (`cancel`, `approval`, `stop`, `resync_ack`) drain before
      normal responses and before all push events.
    - Disposable `live` chunks coalesce in-place by `(turn, message)` under backpressure.
    - Durable queue overflow NEVER drops a durable event silently: it clears transient
      state, latches `resync_required = True`, and enqueues an explicit `resync` frame.
    """

    def __init__(
        self,
        *,
        attachment: str,
        priority_max: int = DEFAULT_PRIORITY_QUEUE_MAX,
        control_max: int = DEFAULT_CONTROL_QUEUE_MAX,
        durable_max: int = DEFAULT_DURABLE_QUEUE_MAX,
        live_max: int = DEFAULT_LIVE_QUEUE_MAX,
        live_chunk_max_bytes: int = DEFAULT_LIVE_CHUNK_MAX_BYTES,
        live_bytes_max: int = DEFAULT_LIVE_BYTES_MAX,
    ) -> None:
        for name, value in (
            ("priority_max", priority_max),
            ("control_max", control_max),
            ("durable_max", durable_max),
            ("live_max", live_max),
            ("live_chunk_max_bytes", live_chunk_max_bytes),
            ("live_bytes_max", live_bytes_max),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be >= 1")
        self._attachment = attachment
        self._priority_max = priority_max
        self._control_max = control_max
        self._durable_max = durable_max
        self._live_max = live_max
        self._live_chunk_max_bytes = min(live_chunk_max_bytes, live_bytes_max)
        self._live_bytes_max = live_bytes_max

        self._cond = threading.Condition()
        self._priority_responses: deque[dict[str, Any]] = deque()
        self._normal_responses: deque[dict[str, Any]] = deque()
        self._durable_events: deque[dict[str, Any]] = deque()
        self._live_chunks: OrderedDict[tuple[str, str], LiveChunk] = OrderedDict()
        self._live_bytes = 0

        self._closed = False
        self._resync_required = False
        self._last_durable_cursor = 0
        self._last_written_cursor = 0
        self.resync_count = 0
        self.live_coalesce_count = 0
        self.live_evicted_count = 0
        self.live_truncated_count = 0

    @property
    def live_buffered_bytes(self) -> int:
        with self._cond:
            return self._live_bytes

    @property
    def resync_required(self) -> bool:
        with self._cond:
            return self._resync_required

    @property
    def last_durable_cursor(self) -> int:
        with self._cond:
            return self._last_durable_cursor

    def set_cursor(self, cursor: int) -> None:
        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be >= 0")
        with self._cond:
            self._last_durable_cursor = cursor
            self._last_written_cursor = cursor

    def enqueue_response(self, frame: dict[str, Any], *, priority: bool = False) -> bool:
        with self._cond:
            if self._closed:
                return False
            target = self._priority_responses if priority else self._normal_responses
            limit = self._priority_max if priority else self._control_max
            if len(target) >= limit:
                return False
            target.append(frame)
            self._cond.notify_all()
            return True

    def enqueue_durable(
        self,
        event: str,
        *,
        after: int,
        through: int,
        changes: list[dict[str, Any]],
    ) -> bool:
        """Enqueue a durable push event (`changes` or `approval.settled`).

        Returns True when enqueued normally, False when overflow triggered `resync`
        or when a resync is already pending.
        """
        with self._cond:
            if self._closed or self._resync_required:
                return False
            if len(self._durable_events) >= self._durable_max:
                self._trigger_resync_locked("durable_queue_overflow")
                return False
            frame = encode_push_frame(
                event,
                attachment=self._attachment,
                after=after,
                through=through,
                changes=changes,
            )
            self._durable_events.append(frame)
            self._last_durable_cursor = max(self._last_durable_cursor, through)
            self._cond.notify_all()
            return True

    def enqueue_live(self, chunk: LiveChunk) -> bool:
        """Enqueue or coalesce a disposable `live` chunk; never advances durable cursor."""
        with self._cond:
            if self._closed or self._resync_required:
                return False
            key = (chunk.turn, chunk.message)
            existing = self._live_chunks.get(key)
            if existing is not None:
                old_bytes = len(existing.text.encode("utf-8"))
                raw_len = (
                    len(existing.text.encode("utf-8")) + len(chunk.text.encode("utf-8"))
                    if chunk.offset == existing.offset + len(existing.text)
                    else len(chunk.text.encode("utf-8"))
                )
                merged = existing.coalesce(chunk, max_bytes=self._live_chunk_max_bytes)
                new_bytes = len(merged.text.encode("utf-8"))
                if new_bytes < raw_len:
                    self.live_truncated_count += 1
                self._live_chunks[key] = merged
                self._live_chunks.move_to_end(key)
                self._live_bytes = max(0, self._live_bytes - old_bytes) + new_bytes
                self.live_coalesce_count += 1
            else:
                raw_bytes = len(chunk.text.encode("utf-8"))
                bounded = chunk.bounded(self._live_chunk_max_bytes)
                new_bytes = len(bounded.text.encode("utf-8"))
                if new_bytes < raw_bytes:
                    self.live_truncated_count += 1
                if len(self._live_chunks) >= self._live_max:
                    _, evicted = self._live_chunks.popitem(last=False)
                    self._live_bytes = max(0, self._live_bytes - len(evicted.text.encode("utf-8")))
                    self.live_evicted_count += 1
                self._live_chunks[key] = bounded
                self._live_bytes += new_bytes
            while self._live_bytes > self._live_bytes_max and len(self._live_chunks) > 1:
                _, evicted = self._live_chunks.popitem(last=False)
                self._live_bytes = max(0, self._live_bytes - len(evicted.text.encode("utf-8")))
                self.live_evicted_count += 1
            self._cond.notify_all()
            return True

    def trigger_resync(self, reason: str) -> None:
        with self._cond:
            if self._closed:
                return
            self._trigger_resync_locked(reason)

    def acknowledge_resync(self, cursor: int) -> None:
        """Clear latched resync state after client installs a fresh snapshot at CURSOR."""
        if type(cursor) is not int or cursor < 0:
            raise BridgeProtocolError("invalid_cursor", "resync cursor must be a non-negative integer")
        with self._cond:
            self._durable_events.clear()
            self._live_chunks.clear()
            self._live_bytes = 0
            self._last_durable_cursor = cursor
            self._last_written_cursor = cursor
            self._resync_required = False
            self._cond.notify_all()

    def _trigger_resync_locked(self, reason: str) -> None:
        self._durable_events.clear()
        self._live_chunks.clear()
        self._live_bytes = 0
        already_latched = self._resync_required
        self._resync_required = True
        self.resync_count += 1
        if not already_latched:
            resync_frame = encode_push_frame(
                "resync",
                attachment=self._attachment,
                after=self._last_written_cursor,
                through=self._last_written_cursor,
                changes=[],
                reason=reason,
            )
            self._durable_events.append(resync_frame)
            self._cond.notify_all()

    def pop_next(self, timeout: float | None = None) -> dict[str, Any] | None:
        """Pop the highest-priority outbound frame; return None once closed and drained."""
        with self._cond:
            while not self._has_items_locked():
                if self._closed:
                    return None
                if not self._cond.wait(timeout=timeout) and not self._has_items_locked():
                    return None
            if self._priority_responses:
                return self._priority_responses.popleft()
            if self._normal_responses:
                return self._normal_responses.popleft()
            if self._durable_events:
                frame = self._durable_events.popleft()
                through = frame.get("through")
                if type(through) is int and through > self._last_written_cursor:
                    self._last_written_cursor = through
                return frame
            _, chunk = self._live_chunks.popitem(last=False)
            self._live_bytes = max(0, self._live_bytes - len(chunk.text.encode("utf-8")))
            return chunk.to_frame()

    def _has_items_locked(self) -> bool:
        return bool(
            self._priority_responses
            or self._normal_responses
            or self._durable_events
            or self._live_chunks
        )

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class PushBridgeServer:
    """Bidirectional `push.v1` pipe server with dedicated reader, priority workers, and single writer."""

    def __init__(
        self,
        reader: BinaryIO,
        writer: BinaryIO,
        handler: Callable[[str, dict[str, Any]], dict[str, Any]],
        *,
        allowed_methods: frozenset[str],
        attachment: str | None = None,
        priority_max: int = DEFAULT_PRIORITY_QUEUE_MAX,
        control_max: int = DEFAULT_CONTROL_QUEUE_MAX,
        durable_max: int = DEFAULT_DURABLE_QUEUE_MAX,
        live_max: int = DEFAULT_LIVE_QUEUE_MAX,
        live_chunk_max_bytes: int = DEFAULT_LIVE_CHUNK_MAX_BYTES,
        live_bytes_max: int = DEFAULT_LIVE_BYTES_MAX,
        normal_workers: int = 4,
        priority_workers: int = 2,
        max_in_flight: int = 32,
        on_subscribe: Callable[[int], None] | None = None,
        on_unsubscribe: Callable[[], None] | None = None,
        on_resync_ack: Callable[[int], None] | None = None,
    ) -> None:
        self.attachment = attachment or f"att-{secrets.token_hex(8)}"
        self._reader = reader
        self._writer = writer
        self._handler = handler
        self._allowed_methods = allowed_methods | BRIDGE_CONTROL_METHODS
        self._max_in_flight = max_in_flight
        self._priority_max_in_flight = priority_max
        self._on_subscribe = on_subscribe
        self._on_unsubscribe = on_unsubscribe
        self._on_resync_ack = on_resync_ack

        self.outbound = BoundedOutboundQueue(
            attachment=self.attachment,
            priority_max=priority_max,
            control_max=control_max,
            durable_max=durable_max,
            live_max=live_max,
            live_chunk_max_bytes=live_chunk_max_bytes,
            live_bytes_max=live_bytes_max,
        )
        self._state_lock = threading.Lock()
        self._in_flight = 0
        self._priority_in_flight = 0
        self._stopped = threading.Event()
        self._normal_pool = ThreadPoolExecutor(max_workers=normal_workers, thread_name_prefix="bridge-normal")
        self._priority_pool = ThreadPoolExecutor(max_workers=priority_workers, thread_name_prefix="bridge-priority")
        self._writer_thread: threading.Thread | None = None
        self.write_error: BaseException | None = None

    def handshake_result(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "bridge_protocol": BRIDGE_PROTOCOL_PUSH_V1,
            "attachment": self.attachment,
            "limits": {
                "max_request_bytes": MAX_REQUEST_BYTES,
                "max_frame_bytes": MAX_FRAME_BYTES,
                "durable_queue_max": self.outbound._durable_max,
                "live_queue_max": self.outbound._live_max,
                "priority_queue_max": self.outbound._priority_max,
            },
        }
        if "desktop-opening-snapshot" in self._allowed_methods:
            result["opening_snapshot"] = True
        return result

    def publish_changes(self, *, after: int, through: int, changes: list[dict[str, Any]]) -> bool:
        return self.outbound.enqueue_durable("changes", after=after, through=through, changes=changes)

    def publish_live(self, *, turn: str, message: str, offset: int, text: str) -> bool:
        return self.outbound.enqueue_live(
            LiveChunk(
                attachment=self.attachment,
                turn=turn,
                message=message,
                offset=offset,
                text=text,
            )
        )

    def publish_approval_settled(
        self,
        settlement: Mapping[str, Any],
        *,
        after: int | None = None,
        through: int | None = None,
    ) -> bool:
        cursor = self.outbound.last_durable_cursor
        effective_after = cursor if after is None else after
        if through is None:
            effective_through = effective_after
        else:
            effective_through = max(through, effective_after)
        return self.outbound.enqueue_durable(
            "approval.settled",
            after=effective_after,
            through=effective_through,
            changes=[dict(settlement)],
        )

    def publish_plugins_changed(
        self,
        event_payload: Mapping[str, Any],
        *,
        after: int | None = None,
        through: int | None = None,
    ) -> bool:
        return self._publish_whole("plugins.changed", event_payload, after, through)

    def publish_automations_changed(
        self,
        event_payload: Mapping[str, Any],
        *,
        after: int | None = None,
        through: int | None = None,
    ) -> bool:
        return self._publish_whole("automations.changed", event_payload, after, through)

    def _publish_whole(
        self, event: str, payload: Mapping[str, Any], after: int | None, through: int | None,
    ) -> bool:
        """Send the whole of a list; it moves the cursor only when the caller says so."""
        start = self.outbound.last_durable_cursor if after is None else after
        end = start if through is None or through < start else through
        return self.outbound.enqueue_durable(event, after=start, through=end, changes=[dict(payload)])

    def trigger_resync(self, reason: str) -> None:
        self.outbound.trigger_resync(reason)

    def serve(self, *, initial_handshake: ParsedRequest | None = None) -> None:
        """Start the single writer thread, emit optional handshake reply, and run the reader loop."""
        self._handshaked = initial_handshake is not None
        self._writer_thread = threading.Thread(target=self._writer_loop, name="bridge-writer", daemon=True)
        self._writer_thread.start()
        try:
            if initial_handshake is not None:
                self.outbound.enqueue_response(
                    encode_result_frame(initial_handshake.id, self.handshake_result()),
                    priority=True,
                )
            self._reader_loop()
        finally:
            self._shutdown()

    def _reader_loop(self) -> None:
        while not self._stopped.is_set():
            raw = self._reader.readline(MAX_REQUEST_BYTES + 1)
            if not raw:
                return
            if len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
                self.outbound.enqueue_response(
                    encode_error_frame(None, "request_too_large", "request exceeds 64 KiB frame limit"),
                    priority=True,
                )
                return
            req_id: int | None = None
            try:
                decoded = decode(raw)
                raw_id = decoded.get("id")
                if type(raw_id) is int and 0 < raw_id < 2**53:
                    req_id = raw_id
                request = parse_push_request(decoded, expected_attachment=self.attachment)
                if request.method == "bridge.hello":
                    if getattr(self, "_handshaked", False):
                        if not _same_attachment(request.attachment, self.attachment):
                            raise BridgeProtocolError("attachment_mismatch", "request attachment does not match active session")
                    else:
                        self._handshaked = True
            except (BridgeProtocolError, ValueError, TypeError, KeyError) as error:
                code = error.code if isinstance(error, BridgeProtocolError) else refusal(error)
                msg = error.message if isinstance(error, BridgeProtocolError) else refusal_words(code)
                self.outbound.enqueue_response(encode_error_frame(req_id, code, msg), priority=True)
                continue

            if request.method not in self._allowed_methods:
                self.outbound.enqueue_response(
                    encode_error_frame(request.id, "app_request_refused", f"method {request.method!r} not allowed"),
                    priority=True,
                )
                continue

            is_priority = request.method in PRIORITY_METHODS
            if not is_priority:
                with self._state_lock:
                    if self._in_flight >= self._max_in_flight:
                        self.outbound.enqueue_response(
                            encode_error_frame(request.id, "bridge_overloaded", "too many concurrent requests"),
                            priority=True,
                        )
                        continue
                    self._in_flight += 1
            else:
                with self._state_lock:
                    if self._priority_in_flight >= self._priority_max_in_flight:
                        self.outbound.enqueue_response(
                            encode_error_frame(request.id, "bridge_overloaded", "too many priority requests"),
                            priority=True,
                        )
                        continue
                    self._in_flight += 1
                    self._priority_in_flight += 1

            pool = self._priority_pool if is_priority else self._normal_pool
            pool.submit(self._execute_request, request, is_priority)

    def _execute_request(self, request: ParsedRequest, is_priority: bool) -> None:
        try:
            if request.method == "bridge.hello":
                result = self.handshake_result()
            elif request.method == "bridge.resync_ack":
                cursor = request.params.get("cursor")
                if type(cursor) is not int or cursor < 0:
                    raise BridgeProtocolError("invalid_cursor", "resync_ack requires non-negative integer cursor")
                self.outbound.acknowledge_resync(cursor)
                if self._on_resync_ack is not None:
                    self._on_resync_ack(cursor)
                result = {"acknowledged": True, "cursor": cursor}
            elif request.method == "bridge.subscribe":
                after = request.params.get("after", 0)
                if type(after) is not int or after < 0:
                    raise BridgeProtocolError("invalid_cursor", "subscribe after must be a non-negative integer")
                self.outbound.acknowledge_resync(after)
                if self._on_subscribe is not None:
                    self._on_subscribe(after)
                result = {"subscribed": True, "attachment": self.attachment, "after": after}
            elif request.method == "bridge.unsubscribe":
                if self._on_unsubscribe is not None:
                    self._on_unsubscribe()
                result = {"unsubscribed": True, "attachment": self.attachment}
            else:
                result = self._handler(request.method, request.params)
            frame = encode_result_frame(request.id, result)
        except BridgeProtocolError as error:
            frame = encode_error_frame(request.id, error.code, known_refusal(error.code) or error.message)
        except (KeyError, ValueError, TypeError, OSError, EOFError, RuntimeError) as error:
            code = refusal(error)
            frame = encode_error_frame(request.id, code, refusal_words(code))
        except Exception:  # noqa: BLE001 -- an unanswered request would hold its caller for good
            _LOG.exception("bridge request failed: method=%s", request.method)
            frame = encode_error_frame(request.id, "bridge_request_failed", refusal_words("bridge_request_failed"))
        finally:
            with self._state_lock:
                self._in_flight = max(0, self._in_flight - 1)
                if is_priority:
                    self._priority_in_flight = max(0, self._priority_in_flight - 1)

        if not self.outbound.enqueue_response(frame, priority=is_priority):
            # Outbound response queue saturated; drop connection fail-closed.
            self._stopped.set()
            self.outbound.close()

    def _writer_loop(self) -> None:
        while True:
            frame = self.outbound.pop_next()
            if frame is None:
                return
            try:
                encoded = canonical(frame)
                if len(encoded) > MAX_FRAME_BYTES:
                    req_id = frame.get("id")
                    if req_id is not None:
                        encoded = canonical(
                            encode_error_frame(req_id, "app_response_limit", "response exceeds 1 MiB limit")
                        )
                    elif frame.get("event") == "live":
                        # Disposable live frames must never discard durable cursor continuity.
                        self.outbound.live_evicted_count += 1
                        continue
                    else:
                        self.outbound.trigger_resync("frame_size_limit")
                        continue
                self._writer.write(encoded + b"\n")
                self._writer.flush()
            except OSError as error:
                self.write_error = error
                self._stopped.set()
                self.outbound.close()
                return

    def _shutdown(self) -> None:
        self._stopped.set()
        self._priority_pool.shutdown(wait=True)
        self._normal_pool.shutdown(wait=True)
        self.outbound.close()
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=5.0)


def try_negotiate_handshake(
    first_message: Mapping[str, Any],
) -> tuple[str, ParsedRequest | None]:
    """Inspect the first pipe message and decide between `push.v1` and legacy mode.

    Returns `(BRIDGE_PROTOCOL_PUSH_V1, parsed_hello)` when the peer explicitly advertises
    `push.v1` in a `v: 1` `bridge.hello` handshake, or `(BRIDGE_PROTOCOL_LEGACY, None)`
    when the peer uses the legacy `{id, action, arguments}` request format.
    Raises `BridgeProtocolError` if a `v: 1` handshake requests only unknown protocols.
    """
    if not is_handshake_request(first_message):
        return BRIDGE_PROTOCOL_LEGACY, None

    request = parse_push_request(first_message, expected_attachment=None)
    protocols = request.params.get("protocols")
    if not isinstance(protocols, list) or not all(isinstance(item, str) for item in protocols):
        raise BridgeProtocolError("invalid_protocols", "handshake params.protocols must be a list of strings")
    if BRIDGE_PROTOCOL_PUSH_V1 in protocols:
        return BRIDGE_PROTOCOL_PUSH_V1, request
    if BRIDGE_PROTOCOL_LEGACY in protocols:
        return BRIDGE_PROTOCOL_LEGACY, request
    raise BridgeProtocolError(
        "unsupported_bridge_protocol",
        f"no supported protocol in {protocols!r}",
    )
