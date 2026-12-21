"""First-class MCP server notifications: normalization, redaction, bounding, and collection."""

from __future__ import annotations

import hashlib
import json
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

import anyio
from mcp import types

from ..limits import LIMITS
from .refusal import redact

__all__ = [
    "METHOD_TO_KIND",
    "EventCollector",
    "McpEvent",
    "McpEventKind",
    "normalize_notification",
    "normalize_sep3415_list_changed",
    "normalize_sep3415_occurrence",
    "normalize_sep3415_terminated",
    "normalize_sep3415_truncated",
]


class McpEventKind(StrEnum):
    """Closed `mcp.event` notification kind set mirroring Rust `mcp_bridge::events::McpEventKind`."""

    TOOLS_LIST_CHANGED = "tools.list_changed"
    RESOURCES_UPDATED = "resources.updated"
    RESOURCES_LIST_CHANGED = "resources.list_changed"
    PROMPTS_LIST_CHANGED = "prompts.list_changed"
    LOGGING_MESSAGE = "logging.message"
    PROGRESS = "progress"
    CANCELLED = "cancelled"
    EVENTS_EVENT = "events.event"
    EVENTS_LIST_CHANGED = "events.list_changed"
    EVENTS_TERMINATED = "events.terminated"
    EVENTS_TRUNCATED = "events.truncated"
    CUSTOM = "custom"


METHOD_TO_KIND: Final[dict[str, McpEventKind]] = {
    "notifications/tools/list_changed": McpEventKind.TOOLS_LIST_CHANGED,
    "notifications/resources/updated": McpEventKind.RESOURCES_UPDATED,
    "notifications/resources/list_changed": McpEventKind.RESOURCES_LIST_CHANGED,
    "notifications/prompts/list_changed": McpEventKind.PROMPTS_LIST_CHANGED,
    "notifications/message": McpEventKind.LOGGING_MESSAGE,
    "notifications/progress": McpEventKind.PROGRESS,
    "notifications/cancelled": McpEventKind.CANCELLED,
    "notifications/events/event": McpEventKind.EVENTS_EVENT,
    "events/poll": McpEventKind.EVENTS_EVENT,
    "notifications/events/list_changed": McpEventKind.EVENTS_LIST_CHANGED,
    "notifications/events/terminated": McpEventKind.EVENTS_TERMINATED,
    "notifications/events/active": McpEventKind.EVENTS_TRUNCATED,
}

_NOTIFICATION_TYPES: Final[tuple[type[Any], ...]] = (
    types.ServerNotification,
    types.ToolListChangedNotification,
    types.ResourceUpdatedNotification,
    types.ResourceListChangedNotification,
    types.PromptListChangedNotification,
    types.LoggingMessageNotification,
    types.ProgressNotification,
    types.CancelledNotification,
    types.ElicitCompleteNotification,
    types.TaskStatusNotification,
    types.JSONRPCNotification,
    types.Notification,
)


@dataclass(frozen=True, slots=True)
class McpEvent:
    """One normalized, redacted, bounded MCP server notification or SEP-3415 event occurrence."""

    server: str
    event_id: str
    kind: str
    method: str
    event_name: str | None = None
    subscription_id: str | None = None
    cursor: str | None = None
    truncated: bool | None = None
    resource_uri: str | None = None
    level: str | None = None
    summary: str | None = None
    payload: dict[str, Any] | None = None
    observed_at_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "server": self.server,
            "event_id": self.event_id,
            "kind": self.kind,
            "method": self.method,
            "observed_at": self.observed_at_ms,
        }
        if self.event_name is not None:
            out["event_name"] = self.event_name
        if self.subscription_id is not None:
            out["subscription_id"] = self.subscription_id
        if self.cursor is not None:
            out["cursor"] = self.cursor
        if self.truncated is not None:
            out["truncated"] = self.truncated
        if self.resource_uri is not None:
            out["resource_uri"] = self.resource_uri
        if self.level is not None:
            out["level"] = self.level
        if self.summary is not None:
            out["summary"] = self.summary
        if self.payload is not None:
            out["payload"] = self.payload
        return out

    @classmethod
    def from_wire(cls, raw: Mapping[str, Any]) -> McpEvent:
        """Reconstruct a bounded `McpEvent` from its `to_wire()` representation."""
        payload_raw = raw.get("payload")
        return cls(
            server=str(raw["server"]),
            event_id=str(raw["event_id"]),
            kind=str(raw["kind"]),
            method=str(raw["method"]),
            event_name=str(raw["event_name"]) if raw.get("event_name") is not None else None,
            subscription_id=str(raw["subscription_id"]) if raw.get("subscription_id") is not None else None,
            cursor=str(raw["cursor"]) if raw.get("cursor") is not None else None,
            truncated=bool(raw["truncated"]) if raw.get("truncated") is not None else None,
            resource_uri=str(raw["resource_uri"]) if raw.get("resource_uri") is not None else None,
            level=str(raw["level"]) if raw.get("level") is not None else None,
            summary=str(raw["summary"]) if raw.get("summary") is not None else None,
            payload=dict(payload_raw) if isinstance(payload_raw, Mapping) else None,
            observed_at_ms=int(raw.get("observed_at", 0)),
        )


def _single_line(text: str) -> str:
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    return " ".join(cleaned.split())


def _bound_chars(text: str, max_chars: int) -> str:
    clean = _single_line(redact(text))
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 1:
        return clean[:max_chars]
    return clean[: max_chars - 1] + "…"


def _bound_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, Mapping):
        return {str(k): _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return redact(str(value))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _bounded_payload(params: Mapping[str, Any]) -> dict[str, Any] | None:
    if not params:
        return None
    sanitized = _redact_value(dict(params))
    encoded = _canonical_json(sanitized).encode("utf-8")
    if len(encoded) <= LIMITS.mcp_event_payload_bytes_max:
        return sanitized
    preview = _bound_chars(encoded.decode("utf-8", errors="replace"), LIMITS.mcp_event_summary_chars_max)
    return {
        "truncated": True,
        "original_bytes": len(encoded),
        "preview": preview,
    }


def _extract_method_and_params(notification: Any) -> tuple[str, dict[str, Any]]:
    raw = notification.root if hasattr(notification, "root") else notification
    if isinstance(raw, Mapping):
        method = str(raw.get("method") or "notifications/custom")
        params_raw = raw.get("params")
        params = dict(params_raw) if isinstance(params_raw, Mapping) else {}
        return method, params
    if hasattr(raw, "model_dump"):
        dumped = raw.model_dump(mode="json", by_alias=True, exclude_none=True)
        method = str(dumped.get("method") or "notifications/custom")
        params_raw = dumped.get("params")
        params = dict(params_raw) if isinstance(params_raw, Mapping) else {}
        return method, params
    method = str(getattr(raw, "method", None) or "notifications/custom")
    params_attr = getattr(raw, "params", None)
    params = dict(params_attr) if isinstance(params_attr, Mapping) else {}
    return method, params


def _extract_server_event_id(params: Mapping[str, Any]) -> str | None:
    candidates: list[Any] = [params.get("event_id"), params.get("id")]
    meta = params.get("_meta")
    if isinstance(meta, Mapping):
        candidates.append(meta.get("event_id"))
    for value in candidates:
        if isinstance(value, str):
            clean = _single_line(redact(value))
            if clean:
                return _bound_utf8(clean, LIMITS.mcp_event_id_bytes_max)
    return None


def _derive_event_id(server_id: str, method: str, params: Mapping[str, Any]) -> str:
    basis = _canonical_json({"server": server_id, "method": method, "params": _redact_value(dict(params))})
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _build_summary(kind: McpEventKind, method: str, params: Mapping[str, Any], resource_uri: str | None) -> str:
    if kind is McpEventKind.TOOLS_LIST_CHANGED:
        raw = "Tool catalog changed"
    elif kind is McpEventKind.RESOURCES_UPDATED:
        raw = f"Resource updated: {resource_uri}" if resource_uri else "Resource updated"
    elif kind is McpEventKind.RESOURCES_LIST_CHANGED:
        raw = "Resource list changed"
    elif kind is McpEventKind.PROMPTS_LIST_CHANGED:
        raw = "Prompt list changed"
    elif kind is McpEventKind.LOGGING_MESSAGE:
        logger = params.get("logger")
        data = params.get("data")
        data_text = data if isinstance(data, str) else _canonical_json(data) if data is not None else ""
        prefix = f"[{logger}] " if isinstance(logger, str) and logger else ""
        raw = f"{prefix}{data_text}".strip() or "Log message"
    elif kind is McpEventKind.PROGRESS:
        def _fmt_num(val: Any) -> str:
            if isinstance(val, float) and val.is_integer():
                return str(int(val))
            return str(val)

        progress = params.get("progress")
        total = params.get("total")
        msg = params.get("message")
        ratio = f"{_fmt_num(progress)}/{_fmt_num(total)}" if total is not None else _fmt_num(progress)
        raw = f"Progress {ratio}: {msg}" if isinstance(msg, str) and msg else f"Progress {ratio}"
    elif kind is McpEventKind.CANCELLED:
        req_id = params.get("requestId")
        reason = params.get("reason")
        base = f"Request {req_id} cancelled" if req_id is not None else "Request cancelled"
        raw = f"{base}: {reason}" if isinstance(reason, str) and reason else base
    elif kind is McpEventKind.EVENTS_LIST_CHANGED:
        raw = "Event catalog changed"
    elif kind is McpEventKind.EVENTS_EVENT:
        ev_name = params.get("name") or "event"
        data = params.get("data")
        detail = _canonical_json(data) if isinstance(data, Mapping) and data else ""
        raw = f"{ev_name}: {detail}" if detail else str(ev_name)
    elif kind is McpEventKind.EVENTS_TERMINATED:
        err = params.get("error")
        msg = err.get("message") if isinstance(err, Mapping) else None
        raw = f"Event subscription terminated: {msg}" if isinstance(msg, str) and msg else "Event subscription terminated"
    elif kind is McpEventKind.EVENTS_TRUNCATED:
        cursor = params.get("cursor")
        raw = f"Event stream truncated (cursor={cursor})" if isinstance(cursor, str) and cursor else "Event stream truncated"
    else:
        msg = params.get("summary") or params.get("message")
        raw = f"{method}: {msg}" if isinstance(msg, str) and msg else method
    return _bound_chars(raw, LIMITS.mcp_event_summary_chars_max)


_EVENT_NAME_BYTES_MAX: Final = 64


def normalize_sep3415_occurrence(
    server_id: str,
    occurrence: Mapping[str, Any],
    *,
    method: str = "notifications/events/event",
    subscription_id: str | None = None,
    cursor: str | None = None,
    observed_at_ms: int | None = None,
) -> McpEvent:
    """Normalize one SEP-3415 `EventOccurrence` into a redacted, bounded `McpEvent`."""
    raw_name = str(occurrence.get("name") or "event")
    event_name = _bound_utf8(_single_line(redact(raw_name)).replace("/", "_"), _EVENT_NAME_BYTES_MAX) or "event"
    raw_id = occurrence.get("eventId") or occurrence.get("event_id")
    if isinstance(raw_id, str) and raw_id.strip():
        event_id = _bound_utf8(_single_line(redact(raw_id)), LIMITS.mcp_event_id_bytes_max)
    else:
        event_id = _derive_event_id(server_id, f"{method}:{event_name}", occurrence)

    raw_cursor = cursor if cursor is not None else occurrence.get("cursor")
    clean_cursor = (
        _bound_utf8(_single_line(redact(str(raw_cursor))), 512)
        if isinstance(raw_cursor, str) and raw_cursor.strip()
        else None
    )
    clean_sub = (
        _bound_utf8(_single_line(redact(subscription_id)), LIMITS.mcp_event_id_bytes_max)
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    data_obj = occurrence.get("data")
    payload_input: dict[str, Any] = {
        "name": event_name,
        "data": dict(data_obj) if isinstance(data_obj, Mapping) else data_obj,
    }
    ts = occurrence.get("timestamp")
    if isinstance(ts, str) and ts.strip():
        payload_input["timestamp"] = ts
    payload = _bounded_payload(payload_input)

    data_preview = _canonical_json(_redact_value(data_obj)) if isinstance(data_obj, Mapping) and data_obj else ""
    raw_summary = f"{event_name}: {data_preview}" if data_preview else event_name
    summary = _bound_chars(raw_summary, LIMITS.mcp_event_summary_chars_max)
    observed = int(time.time() * 1000) if observed_at_ms is None else max(0, int(observed_at_ms))

    return McpEvent(
        server=server_id,
        event_id=event_id,
        kind=McpEventKind.EVENTS_EVENT.value,
        method=_bound_utf8(_single_line(redact(method)), LIMITS.mcp_event_method_bytes_max),
        event_name=event_name,
        subscription_id=clean_sub,
        cursor=clean_cursor,
        truncated=False,
        summary=summary,
        payload=payload,
        observed_at_ms=observed,
    )


def normalize_sep3415_truncated(
    server_id: str,
    event_name: str,
    *,
    subscription_id: str | None = None,
    cursor: str | None = None,
    method: str = "notifications/events/active",
    observed_at_ms: int | None = None,
) -> McpEvent:
    """Normalize a SEP-3415 `truncated: true` gap signal into a journalable `McpEvent`."""
    clean_name = _bound_utf8(_single_line(redact(event_name)).replace("/", "_"), _EVENT_NAME_BYTES_MAX) or "event"
    clean_cursor = (
        _bound_utf8(_single_line(redact(cursor)), 512)
        if isinstance(cursor, str) and cursor.strip()
        else None
    )
    clean_sub = (
        _bound_utf8(_single_line(redact(subscription_id)), LIMITS.mcp_event_id_bytes_max)
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    observed = int(time.time() * 1000) if observed_at_ms is None else max(0, int(observed_at_ms))
    basis = {"event_name": clean_name, "subscription_id": clean_sub, "cursor": clean_cursor, "truncated": True}
    event_id = _derive_event_id(server_id, f"{method}:truncated", basis)
    summary = _bound_chars(
        f"{clean_name}: gap detected (truncated, cursor={clean_cursor or 'none'})",
        LIMITS.mcp_event_summary_chars_max,
    )
    return McpEvent(
        server=server_id,
        event_id=event_id,
        kind=McpEventKind.EVENTS_TRUNCATED.value,
        method=_bound_utf8(_single_line(redact(method)), LIMITS.mcp_event_method_bytes_max),
        event_name=clean_name,
        subscription_id=clean_sub,
        cursor=clean_cursor,
        truncated=True,
        summary=summary,
        payload=_bounded_payload(basis),
        observed_at_ms=observed,
    )


def normalize_sep3415_terminated(
    server_id: str,
    event_name: str,
    error: Mapping[str, Any],
    *,
    subscription_id: str | None = None,
    method: str = "notifications/events/terminated",
    observed_at_ms: int | None = None,
) -> McpEvent:
    """Normalize a SEP-3415 `notifications/events/terminated` or terminal poll error into an `McpEvent`."""
    clean_name = _bound_utf8(_single_line(redact(event_name)).replace("/", "_"), _EVENT_NAME_BYTES_MAX) or "event"
    clean_sub = (
        _bound_utf8(_single_line(redact(subscription_id)), LIMITS.mcp_event_id_bytes_max)
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    observed = int(time.time() * 1000) if observed_at_ms is None else max(0, int(observed_at_ms))
    err_dict = dict(error)
    basis = {"event_name": clean_name, "subscription_id": clean_sub, "error": err_dict}
    event_id = _derive_event_id(server_id, f"{method}:terminated", basis)
    code = err_dict.get("code")
    msg = err_dict.get("message") or "terminated"
    summary = _bound_chars(f"{clean_name}: terminated ({code} {msg})", LIMITS.mcp_event_summary_chars_max)
    return McpEvent(
        server=server_id,
        event_id=event_id,
        kind=McpEventKind.EVENTS_TERMINATED.value,
        method=_bound_utf8(_single_line(redact(method)), LIMITS.mcp_event_method_bytes_max),
        event_name=clean_name,
        subscription_id=clean_sub,
        summary=summary,
        payload=_bounded_payload(basis),
        observed_at_ms=observed,
    )


def normalize_sep3415_list_changed(
    server_id: str,
    event_name: str | None = None,
    *,
    subscription_id: str | None = None,
    method: str = "notifications/events/list_changed",
    params: Mapping[str, Any] | None = None,
    observed_at_ms: int | None = None,
) -> McpEvent:
    """Normalize a SEP-3415 `notifications/events/list_changed` notification into an `McpEvent`."""
    clean_name = (
        _bound_utf8(_single_line(redact(event_name)).replace("/", "_"), _EVENT_NAME_BYTES_MAX) or None
        if isinstance(event_name, str) and event_name.strip()
        else None
    )
    clean_sub = (
        _bound_utf8(_single_line(redact(subscription_id)), LIMITS.mcp_event_id_bytes_max)
        if isinstance(subscription_id, str) and subscription_id.strip()
        else None
    )
    observed = int(time.time() * 1000) if observed_at_ms is None else max(0, int(observed_at_ms))
    raw_params = dict(params) if isinstance(params, Mapping) else {}
    raw_id = _extract_server_event_id(raw_params)
    basis = {"event_name": clean_name, "subscription_id": clean_sub, "params": raw_params}
    event_id = raw_id or _derive_event_id(server_id, f"{method}:list_changed", basis)
    summary = _bound_chars("Event catalog changed", LIMITS.mcp_event_summary_chars_max)
    return McpEvent(
        server=server_id,
        event_id=event_id,
        kind=McpEventKind.EVENTS_LIST_CHANGED.value,
        method=_bound_utf8(_single_line(redact(method)), LIMITS.mcp_event_method_bytes_max),
        event_name=clean_name,
        subscription_id=clean_sub,
        summary=summary,
        payload=_bounded_payload(basis),
        observed_at_ms=observed,
    )


def normalize_notification(
    server_id: str,
    notification: Any,
    *,
    observed_at_ms: int | None = None,
) -> McpEvent:
    """Normalize an MCP SDK notification or raw dict into a redacted, bounded `McpEvent`."""
    raw_method, params = _extract_method_and_params(notification)
    method = _bound_utf8(_single_line(redact(raw_method)) or "notifications/custom", LIMITS.mcp_event_method_bytes_max)
    kind = METHOD_TO_KIND.get(method, McpEventKind.CUSTOM)

    uri_raw = params.get("uri")
    resource_uri = _single_line(redact(str(uri_raw))) if uri_raw is not None and str(uri_raw).strip() else None

    level_raw = params.get("level")
    level = _single_line(redact(str(level_raw))) if level_raw is not None and str(level_raw).strip() else None

    event_id = _extract_server_event_id(params) or _derive_event_id(server_id, method, params)
    summary = _build_summary(kind, method, params, resource_uri)
    payload = _bounded_payload(params)
    observed = int(time.time() * 1000) if observed_at_ms is None else max(0, int(observed_at_ms))

    return McpEvent(
        server=server_id,
        event_id=event_id,
        kind=kind.value,
        method=method,
        resource_uri=resource_uri,
        level=level,
        summary=summary,
        payload=payload,
        observed_at_ms=observed,
    )


def _is_notification(message: Any) -> bool:
    if isinstance(message, _NOTIFICATION_TYPES):
        return True
    if isinstance(message, Mapping) and isinstance(message.get("method"), str):
        return "id" not in message
    return False


class EventCollector:
    """Bounded async notification collector compatible with `mcp.ClientSession(message_handler=...)`."""

    def __init__(self, server_id: str, *, max_events: int | None = None) -> None:
        self.server_id = server_id
        cap = LIMITS.mcp_event_queue_max if max_events is None else max(1, min(max_events, LIMITS.mcp_event_queue_max))
        self._cap = cap
        self._queue: deque[McpEvent] = deque()
        self._dropped = 0
        self._notify = anyio.Event()

    @property
    def dropped(self) -> int:
        return self._dropped

    def __len__(self) -> int:
        return len(self._queue)

    def record(self, notification: Any, *, observed_at_ms: int | None = None) -> McpEvent | None:
        event = normalize_notification(self.server_id, notification, observed_at_ms=observed_at_ms)
        if len(self._queue) >= self._cap:
            self._dropped += 1
            return None
        self._queue.append(event)
        self._notify.set()
        return event

    async def handle_message(self, message: Any) -> None:
        """Async callback for `mcp.ClientSession(..., message_handler=collector.handle_message)`."""
        if isinstance(message, Exception):
            return
        if _is_notification(message):
            self.record(message)

    def drain(self, max_events: int | None = None) -> list[McpEvent]:
        if max_events is None:
            items = list(self._queue)
            self._queue.clear()
            return items
        count = max(0, max_events)
        items: list[McpEvent] = []
        while self._queue and len(items) < count:
            items.append(self._queue.popleft())
        return items

    async def wait(self, *, wait_seconds: float, max_events: int) -> list[McpEvent]:
        target = max(1, min(max_events, self._cap))
        if wait_seconds > 0 and len(self._queue) < target:
            deadline = anyio.current_time() + wait_seconds
            while len(self._queue) < target:
                remaining = deadline - anyio.current_time()
                if remaining <= 0:
                    break
                self._notify = anyio.Event()
                if len(self._queue) >= target:
                    break
                with anyio.move_on_after(remaining):
                    await self._notify.wait()
        return self.drain(target)
