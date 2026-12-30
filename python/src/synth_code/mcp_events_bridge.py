"""First-class MCP events bridge: selector matching, crash-safe milestone pipeline, and multi-server fan-in.

Bridges SEP-3415 MCP events (`synth_code.mcp_host.sep3415` + `synth_code.mcp_host.events`)
to typed host milestones (`synth_code.host_milestones.MilestoneIngestStore`) with:

- Strict selector parsing & matching (`mcp:<server>`, `mcp:<server>/<kind>`,
  `mcp:<server>/event:<event_name>`, `mcp:<server>/<event_name>` shorthand) matching
  Rust `src/mcp_bridge/events.rs` & `src/profile_agents.rs` semantics so generic
  notifications (`tools.list_changed`, `notifications/progress`, `tool_progress`)
  never match named event selectors.
- Crash-safe exact-once commit protocol (`McpMilestoneBridge`): stages SEP-3415 events
  with `defer_commit=True`, checks active binding generation & scope before acting,
  commits `MilestoneIngestStore.ingest(...)` durably first (`0o600` atomic write), and
  calls `sep3415.ack_subscription(...)` only after durable commit or idempotent duplicate.
- Security invariant: an event conveys occurrence, never permission — untrusted payload
  fields never grant permissions, widen roots, or alter spend caps.
- Concurrent multi-server fan-in (`MultiServerEventHub`) with isolated
  `(server_name, subscription_id, event_id)` tracking, automatic `-32026` push-to-poll
  failover, `notifications/events/list_changed` catalog refresh callbacks, explicit
  `truncated: true` gap/resync surfacing (`GapResyncRequired`), `-32023`/`-32024`
  terminal cleanup, and redacted-by-default `EventStreamHealth` diagnostics.
"""

from __future__ import annotations

import argparse
import functools
import inspect
import json
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

import anyio
import httpx

from .cli_refusal import print_error
from .host_milestones import (
    BindingStatus,
    HostMilestoneError,
    HostMilestonePacket,
    IngestOutcome,
    InvalidMilestonePacketError,
    MilestoneBinding,
    MilestoneBindingError,
    MilestoneIngestStore,
    MilestoneKind,
    UnsupportedMilestoneKindError,
    parse_milestone_kind,
)
from .limits import LIMITS
from .mcp_host.events import (
    _EVENT_NAME_BYTES_MAX,
    METHOD_TO_KIND,
    McpEvent,
    McpEventKind,
)
from .mcp_host.refusal import McpRefusal
from .mcp_host.refusal import redact as _mcp_redact
from .mcp_host.registry import Home, ServerDef
from .mcp_host.sep3415 import (
    DEFAULT_HEARTBEAT_MS,
    ERR_FORBIDDEN,
    ERR_NOT_FOUND,
    MAX_SEEN_EVENT_IDS,
    POLL_FLOOR_MS,
    EventTypeDescriptor,
    Sep3415Client,
    Sep3415Error,
    SubscriptionRecord,
    SubscriptionStatus,
    SubscriptionStore,
    ack_subscription,
    poll_subscription,
    stream_subscription,
)
from .redact import redact as _secret_redact
from .terminal_output import print_text

__all__ = [
    "IGNORED_UNTRUSTED_POLICY_FIELDS",
    "BridgeBatchOutcome",
    "BridgeEventResult",
    "EventStreamHealth",
    "EventTrackingKey",
    "FanInOutcome",
    "GapResyncRequired",
    "InvalidEventSelectorError",
    "McpEventBridgeError",
    "McpEventFilter",
    "McpMilestoneBridge",
    "MilestoneRoutePolicy",
    "MultiServerEventHub",
    "ServerSubscriptionTarget",
    "SubscriptionHealth",
    "build_parser",
    "build_store_health",
    "main",
    "matches_mcp_event",
    "parse_mcp_event_selector",
    "redact_mapping",
    "redact_text",
]

EventTrackingKey = tuple[str, str, str]

_VALID_EVENT_NAME_NO_COLON_RE: Final = re.compile(r"^[A-Za-z0-9._-]+$")
_VALID_EVENT_NAME_WITH_COLON_RE: Final = re.compile(r"^[A-Za-z0-9._:-]+$")
_SENSITIVE_KEY_RE: Final = re.compile(
    r"(?i)(?:^|_)(?:authorization|token|access_token|refresh_token|secret|password|passwd|api_key|apikey|cookie|bearer|private_key)(?:$|_)"
)
_GENERIC_NOTIFICATION_METHODS: Final = frozenset(
    {
        "notifications/tools/list_changed",
        "notifications/resources/updated",
        "notifications/resources/list_changed",
        "notifications/prompts/list_changed",
        "notifications/message",
        "notifications/progress",
        "notifications/cancelled",
        "tools/list_changed",
        "tool_progress",
    }
)
_TERMINAL_ERROR_CODES: Final = frozenset({ERR_NOT_FOUND, ERR_FORBIDDEN})

# Privileged/policy keys that an untrusted MCP event payload might attempt to inject.
# Extraction is strictly allowlist-driven; these names are also surfaced in audit diagnostics
# when present so callers and tests can observe that privilege escalation attempts were ignored.
IGNORED_UNTRUSTED_POLICY_FIELDS: Final = frozenset(
    {
        "admin",
        "allow_write",
        "approval",
        "approved",
        "binding_status",
        "budget",
        "budget_cap",
        "budget_usd",
        "capabilities",
        "grants",
        "milestones_enabled",
        "permission",
        "permissions",
        "policy",
        "policy_override",
        "role",
        "roles",
        "roots",
        "scope",
        "scopes",
        "spend_cap",
        "spend_cap_usd",
        "spend_cap_usd_cents",
        "widen_roots",
        "workspace_roots",
        "workspace_write",
    }
)

_DEFAULT_EVENT_KIND_MAP: Final[dict[str, MilestoneKind]] = {
    MilestoneKind.KICKOFF.value: MilestoneKind.KICKOFF,
    MilestoneKind.DRAFT_READY.value: MilestoneKind.DRAFT_READY,
}


# ---------------------------------------------------------------- errors


class McpEventBridgeError(ValueError):
    """Base typed error for MCP event selector parsing and bridge configuration."""

    code: str = "mcp_event_bridge_error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.detail = redact_text(detail)
        super().__init__(f"{self.code}: {self.detail}")


class InvalidEventSelectorError(McpEventBridgeError):
    """Raised when an `mcp:...` wake/filter selector violates the closed grammar."""

    code = "invalid_mcp_event_selector"


# ---------------------------------------------------------------- redaction & helpers


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _ms_to_utc_iso(timestamp_ms: int) -> str:
    if timestamp_ms <= 0:
        return _utc_now()
    dt = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=UTC)
    return dt.isoformat().replace("+00:00", "Z")


def redact_text(text: str) -> str:
    """Strip both registered MCP host secrets and general credential patterns."""
    first = _mcp_redact(str(text))
    cleaned, _ = _secret_redact(first)
    return cleaned


def redact_mapping(value: Any) -> Any:
    """Recursively redact secrets and sensitive-key values from arbitrary JSON-like structures."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if _SENSITIVE_KEY_RE.search(key_str):
                out[key_str] = "[redacted]"
            else:
                out[key_str] = redact_mapping(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_mapping(item) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return redact_text(str(value))


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _valid_server_name(name: str) -> bool:
    if not name or "/" in name or _has_control_chars(name):
        return False
    if any(ch.isspace() for ch in name):
        return False
    return len(name.encode("utf-8")) <= _EVENT_NAME_BYTES_MAX


def _valid_event_name(name: str, *, allow_colon: bool) -> bool:
    if not name or "/" in name or _has_control_chars(name):
        return False
    if len(name.encode("utf-8")) > _EVENT_NAME_BYTES_MAX:
        return False
    pattern = _VALID_EVENT_NAME_WITH_COLON_RE if allow_colon else _VALID_EVENT_NAME_NO_COLON_RE
    return pattern.fullmatch(name) is not None


def _parse_event_kind(raw: str) -> McpEventKind | None:
    try:
        return McpEventKind(raw)
    except ValueError:
        return None


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


# ---------------------------------------------------------------- selector & matcher


@dataclass(frozen=True, slots=True)
class McpEventFilter:
    """Parsed MCP wake/event selector mirroring Rust `SignalSource::McpEvent`.

    Supports:
    - ``mcp:<server>``: any event from ``<server>``
    - ``mcp:<server>/<kind>``: generic notification kind (closed ``McpEventKind`` set)
    - ``mcp:<server>/event:<event_name>``: named SEP-3415 event occurrence (colon allowed)
    - ``mcp:<server>/<event_name>``: shorthand for named SEP-3415 event occurrence
    """

    server: str
    kind: McpEventKind | None = None
    event_name: str | None = None
    raw_selector: str | None = None

    def __post_init__(self) -> None:
        if not _valid_server_name(self.server):
            raise InvalidEventSelectorError(f"invalid MCP server identifier {self.server!r}")
        if self.event_name is not None:
            if not _valid_event_name(self.event_name, allow_colon=True):
                raise InvalidEventSelectorError(f"invalid MCP event name {self.event_name!r}")
            if self.kind is None:
                object.__setattr__(self, "kind", McpEventKind.EVENTS_EVENT)
            elif self.kind is not McpEventKind.EVENTS_EVENT:
                raise InvalidEventSelectorError(
                    f"named event filter requires kind {McpEventKind.EVENTS_EVENT.value!r} (got {self.kind.value!r})"
                )

    @property
    def is_named_event(self) -> bool:
        return self.event_name is not None

    @property
    def canonical_selector(self) -> str:
        if self.event_name is not None:
            return f"mcp:{self.server}/event:{self.event_name}"
        if self.kind is not None:
            return f"mcp:{self.server}/{self.kind.value}"
        return f"mcp:{self.server}"

    def matches(self, event: McpEvent | Mapping[str, Any]) -> bool:
        """Return True iff `event` matches this selector under strict Rust-aligned rules."""
        ev_server, ev_kind, ev_method, ev_name = _extract_event_fields(event)
        if ev_server != self.server:
            return False

        effective_kind = McpEventKind.EVENTS_EVENT if (self.kind is None and self.event_name is not None) else self.kind
        if effective_kind is not None and ev_kind != effective_kind.value:
            return False

        if self.event_name is not None:
            # Defense in depth: a generic notification must NEVER match a named event selector,
            # even if a raw dict sets `event_name` alongside a generic notification method/kind.
            if ev_kind != McpEventKind.EVENTS_EVENT.value:
                return False
            if ev_method in _GENERIC_NOTIFICATION_METHODS:
                return False
            return ev_name == self.event_name

        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "kind": self.kind.value if self.kind is not None else None,
            "event_name": self.event_name,
            "selector": self.canonical_selector,
            "is_named_event": self.is_named_event,
        }


def _extract_event_fields(event: McpEvent | Mapping[str, Any]) -> tuple[str, str, str, str | None]:
    if isinstance(event, McpEvent):
        return event.server, event.kind, event.method, event.event_name
    if not isinstance(event, Mapping):
        raise TypeError("event must be an McpEvent or mapping")
    server = str(event.get("server") or "")
    method = str(event.get("method") or "")
    raw_kind = event.get("kind")
    if isinstance(raw_kind, McpEventKind):
        kind = raw_kind.value
    elif isinstance(raw_kind, str) and raw_kind.strip():
        kind = raw_kind.strip()
    else:
        kind = METHOD_TO_KIND.get(method, McpEventKind.CUSTOM).value
    raw_name = event.get("event_name")
    event_name = str(raw_name) if isinstance(raw_name, str) and raw_name != "" else None
    return server, kind, method, event_name


def parse_mcp_event_selector(selector: str) -> McpEventFilter:
    """Parse `mcp:<server>[/<kind>|/event:<event_name>|/<event_name>]` into an `McpEventFilter`."""
    if not isinstance(selector, str):
        raise InvalidEventSelectorError("selector must be a string")
    raw = selector.strip()
    if not raw.startswith("mcp:"):
        raise InvalidEventSelectorError(f"selector {selector!r} must start with 'mcp:'")
    rest = raw[len("mcp:") :]
    if "/" not in rest:
        server = rest.strip()
        if not _valid_server_name(server):
            raise InvalidEventSelectorError(f"invalid server name in selector {selector!r}")
        return McpEventFilter(server=server, kind=None, event_name=None, raw_selector=raw)

    server_part, tail = rest.split("/", 1)
    server = server_part.strip()
    if not _valid_server_name(server):
        raise InvalidEventSelectorError(f"invalid server name in selector {selector!r}")

    trimmed = tail.strip()
    if not trimmed:
        raise InvalidEventSelectorError(f"empty event/kind segment in selector {selector!r}")

    if trimmed.startswith("event:"):
        name = trimmed[len("event:") :].strip()
        if not _valid_event_name(name, allow_colon=True):
            raise InvalidEventSelectorError(f"invalid named event {name!r} in selector {selector!r}")
        return McpEventFilter(
            server=server,
            kind=McpEventKind.EVENTS_EVENT,
            event_name=name,
            raw_selector=raw,
        )

    parsed_kind = _parse_event_kind(trimmed)
    if parsed_kind is not None:
        return McpEventFilter(server=server, kind=parsed_kind, event_name=None, raw_selector=raw)

    if _valid_event_name(trimmed, allow_colon=False):
        return McpEventFilter(
            server=server,
            kind=McpEventKind.EVENTS_EVENT,
            event_name=trimmed,
            raw_selector=raw,
        )

    raise InvalidEventSelectorError(f"unknown MCP event kind or invalid event name {trimmed!r} in {selector!r}")


def matches_mcp_event(selector: str | McpEventFilter, event: McpEvent | Mapping[str, Any]) -> bool:
    """Return True if `event` matches `selector` (parsed via `parse_mcp_event_selector` if str)."""
    flt = selector if isinstance(selector, McpEventFilter) else parse_mcp_event_selector(selector)
    return flt.matches(event)


# ---------------------------------------------------------------- gap & milestone models


@dataclass(frozen=True, slots=True)
class GapResyncRequired:
    """Explicit gap/resync signal emitted when a SEP-3415 server reports `truncated: true`."""

    server: str
    subscription_id: str
    event_name: str
    cursor: str | None
    method: str
    detected_at_ms: int
    reason: str = "history_truncated"
    recommended_action: str = "explicit_resync"

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": redact_text(self.server),
            "subscription_id": redact_text(self.subscription_id),
            "event_name": redact_text(self.event_name),
            "cursor": redact_text(self.cursor) if self.cursor is not None else None,
            "method": redact_text(self.method),
            "detected_at_ms": self.detected_at_ms,
            "reason": redact_text(self.reason),
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True, slots=True)
class MilestoneRoutePolicy:
    """Immutable owner-approved policy mapping one MCP server's named events to a milestone binding.

    Security invariant: this policy is frozen and owner-owned. Incoming MCP event payloads
    convey occurrence only and can never mutate permissions, roots, binding status, or spend caps.
    """

    server: str
    binding_id: str
    selectors: tuple[McpEventFilter, ...] = ()
    event_kind_map: Mapping[str, MilestoneKind] = field(default_factory=lambda: dict(_DEFAULT_EVENT_KIND_MAP))
    expected_generation: int | None = None
    allowed_evidence_prefixes: tuple[str, ...] = ()
    permitted_roots: tuple[str, ...] = ()
    spend_cap_usd_cents: int | None = None
    ack_rejected: bool = True
    subscription_id: str | None = None

    def __post_init__(self) -> None:
        if not _valid_server_name(self.server):
            raise McpEventBridgeError(f"invalid server name {self.server!r}", code="invalid_route_policy")
        if not isinstance(self.binding_id, str) or not self.binding_id.strip():
            raise McpEventBridgeError("binding_id must be a non-empty string", code="invalid_route_policy")
        object.__setattr__(self, "binding_id", self.binding_id.strip())

        if self.subscription_id is not None and (
            not isinstance(self.subscription_id, str)
            or not self.subscription_id.strip()
            or len(self.subscription_id) > 256
            or self.expected_generation is None
        ):
            raise McpEventBridgeError("scoped route requires subscription and generation", code="invalid_route_policy")

        normalized_map: dict[str, MilestoneKind] = {}
        for ev_name, raw_kind in self.event_kind_map.items():
            clean_name = str(ev_name).strip()
            if not _valid_event_name(clean_name, allow_colon=True):
                raise McpEventBridgeError(
                    f"invalid milestone event name {ev_name!r}",
                    code="invalid_route_policy",
                )
            normalized_map[clean_name] = parse_milestone_kind(raw_kind)
        if not normalized_map:
            raise McpEventBridgeError("event_kind_map must not be empty", code="invalid_route_policy")
        object.__setattr__(self, "event_kind_map", normalized_map)

        if self.selectors:
            parsed_selectors: list[McpEventFilter] = []
            for item in self.selectors:
                flt = item if isinstance(item, McpEventFilter) else parse_mcp_event_selector(str(item))
                if flt.server != self.server:
                    raise McpEventBridgeError(
                        f"selector server {flt.server!r} does not match route server {self.server!r}",
                        code="invalid_route_policy",
                    )
                if not flt.is_named_event:
                    raise McpEventBridgeError(
                        f"milestone route selectors must target named events (got {flt.canonical_selector!r})",
                        code="invalid_route_policy",
                    )
                parsed_selectors.append(flt)
            object.__setattr__(self, "selectors", tuple(parsed_selectors))
        else:
            default_selectors = tuple(
                McpEventFilter(server=self.server, kind=McpEventKind.EVENTS_EVENT, event_name=name)
                for name in sorted(normalized_map)
            )
            object.__setattr__(self, "selectors", default_selectors)

        if self.expected_generation is not None and (
            isinstance(self.expected_generation, bool)
            or not isinstance(self.expected_generation, int)
            or self.expected_generation < 1
        ):
            raise McpEventBridgeError("expected_generation must be an integer >= 1", code="invalid_route_policy")
        if self.spend_cap_usd_cents is not None and (
            isinstance(self.spend_cap_usd_cents, bool)
            or not isinstance(self.spend_cap_usd_cents, int)
            or self.spend_cap_usd_cents < 0
        ):
            raise McpEventBridgeError("spend_cap_usd_cents must be an integer >= 0", code="invalid_route_policy")

        object.__setattr__(self, "allowed_evidence_prefixes", tuple(str(p) for p in self.allowed_evidence_prefixes))
        object.__setattr__(self, "permitted_roots", tuple(str(r) for r in self.permitted_roots))

    def matches_event(self, event: McpEvent) -> bool:
        if self.subscription_id is not None and event.subscription_id != self.subscription_id:
            return False
        return any(flt.matches(event) for flt in self.selectors)

    def resolve_milestone_kind(self, event: McpEvent) -> MilestoneKind | None:
        if event.event_name is None:
            return None
        return self.event_kind_map.get(event.event_name)


@dataclass(frozen=True, slots=True)
class BridgeEventResult:
    """Structured disposition of one MCP event processed by `McpMilestoneBridge`."""

    event: McpEvent
    status: Literal["accepted", "duplicate", "ignored", "rejected", "lifecycle"]
    ingest_outcome: IngestOutcome | None = None
    reason_code: str | None = None
    detail: str | None = None
    ignored_policy_fields: tuple[str, ...] = ()

    @property
    def wake_intent_id(self) -> str | None:
        if self.ingest_outcome is None:
            return None
        return self.ingest_outcome.wake_intent.wake_intent_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": redact_text(self.event.server),
            "event_id": redact_text(self.event.event_id),
            "event_name": redact_text(self.event.event_name) if self.event.event_name else None,
            "kind": self.event.kind,
            "status": self.status,
            "wake_intent_id": self.wake_intent_id,
            "reason_code": self.reason_code,
            "detail": redact_text(self.detail) if self.detail else None,
            "ignored_policy_fields": list(self.ignored_policy_fields),
        }


@dataclass(slots=True)
class BridgeBatchOutcome:
    """Outcome of one crash-safe staged poll/stream batch committed through `McpMilestoneBridge`."""

    subscription: SubscriptionRecord
    events: list[McpEvent] = field(default_factory=list)
    results: list[BridgeEventResult] = field(default_factory=list)
    accepted_count: int = 0
    duplicate_count: int = 0
    ignored_count: int = 0
    rejected_count: int = 0
    acked_count: int = 0
    gaps: list[GapResyncRequired] = field(default_factory=list)
    list_changed: list[McpEvent] = field(default_factory=list)
    terminated_error: dict[str, Any] | None = None
    mode_switched_to: str | None = None
    pending_commit: bool = False


# ---------------------------------------------------------------- milestone bridge


def _extract_occurrence_data(event: McpEvent) -> Mapping[str, Any]:
    if not isinstance(event.payload, Mapping):
        return {}
    nested = event.payload.get("data")
    if isinstance(nested, Mapping):
        return nested
    return event.payload


def _detect_untrusted_policy_fields(data: Mapping[str, Any], raw_payload: Mapping[str, Any] | None) -> tuple[str, ...]:
    found: set[str] = set()
    for mapping in (data, raw_payload or {}):
        for key in mapping:
            key_lower = str(key).strip().lower()
            if key_lower in IGNORED_UNTRUSTED_POLICY_FIELDS:
                found.add(str(key))
    return tuple(sorted(found))


def _default_host_event_id(event: McpEvent, data: Mapping[str, Any]) -> str:
    raw = data.get("host_event_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return event.event_id


class McpMilestoneBridge:
    """Crash-safe SEP-3415 -> `MilestoneIngestStore` exact-once bridge.

    Commit protocol:
    1. Fetch staged events with `defer_commit=True` (committed SEP-3415 cursor does NOT move).
    2. Validate active binding generation & scope BEFORE acting (event conveys occurrence,
       never permission).
    3. Commit `MilestoneIngestStore.ingest(...)` durably FIRST (`0o600` atomic write + fsync).
    4. Call `sep3415.ack_subscription(...)` ONLY AFTER durable milestone commit returns
       `"accepted"` or `"duplicate"`.
    """

    def __init__(
        self,
        home: Home,
        milestone_store: MilestoneIngestStore,
        routes: Sequence[MilestoneRoutePolicy],
        *,
        on_gap_resync: Callable[[GapResyncRequired], Awaitable[None] | None] | None = None,
        on_list_changed: Callable[[McpEvent], Awaitable[None] | None] | None = None,
        on_terminated: Callable[[McpEvent, dict[str, Any] | None], Awaitable[None] | None] | None = None,
    ) -> None:
        self.home = home
        self.milestone_store = milestone_store
        self._routes: dict[str, dict[str, MilestoneRoutePolicy]] = {}
        for route in routes:
            by_subscription = self._routes.setdefault(route.server, {})
            handle = route.subscription_id or ""
            # A legacy server-wide route must never catch an unenrolled session on a scoped server.
            if handle in by_subscription or "" in by_subscription or (not handle and by_subscription):
                raise McpEventBridgeError(
                    f"duplicate milestone route for server {route.server!r}",
                    code="duplicate_route_policy",
                )
            by_subscription[handle] = route
        self._on_gap_resync = on_gap_resync
        self._on_list_changed = on_list_changed
        self._on_terminated = on_terminated

    def policy_for(self, server_id: str, subscription_id: str | None = None) -> MilestoneRoutePolicy | None:
        routes = self._routes.get(server_id, {})
        return routes.get(subscription_id or "") or routes.get("")

    def routes(self) -> tuple[MilestoneRoutePolicy, ...]:
        return tuple(route for _, routes in sorted(self._routes.items()) for _, route in sorted(routes.items()))

    def _validate_active_binding(
        self,
        route: MilestoneRoutePolicy,
        data: Mapping[str, Any],
    ) -> MilestoneBinding:
        binding = self.milestone_store.get_binding(route.binding_id)
        if binding is None:
            raise MilestoneBindingError(
                f"binding {route.binding_id!r} is not registered",
                code="binding_not_found",
            )
        if binding.binding_status is BindingStatus.REVOKED:
            raise MilestoneBindingError(
                f"binding {route.binding_id!r} is revoked",
                code="binding_revoked",
            )
        if not binding.milestones_enabled:
            raise MilestoneBindingError(
                f"milestones are disabled by owner policy for binding {route.binding_id!r}",
                code="milestones_disabled",
            )
        if route.expected_generation is not None and binding.generation != route.expected_generation:
            raise MilestoneBindingError(
                f"route expected generation {route.expected_generation}, active binding is {binding.generation}",
                code="stale_generation",
            )

        payload_binding = data.get("binding_id")
        if payload_binding is not None and (
            not isinstance(payload_binding, str) or payload_binding.strip() != binding.binding_id
        ):
            raise MilestoneBindingError(
                f"event binding_id {payload_binding!r} does not match bound {binding.binding_id!r}",
                code="binding_mismatch",
            )

        payload_generation = data.get("generation")
        if payload_generation is not None:
            if isinstance(payload_generation, bool) or not isinstance(payload_generation, int):
                raise InvalidMilestonePacketError("event generation must be an integer")
            if payload_generation != binding.generation:
                raise MilestoneBindingError(
                    f"event generation {payload_generation} does not match active binding generation {binding.generation}",
                    code="stale_generation",
                )

        payload_thread = data.get("thread_id")
        if payload_thread is not None and (
            not isinstance(payload_thread, str) or payload_thread.strip() != binding.thread_id
        ):
            raise MilestoneBindingError(
                f"event thread_id {payload_thread!r} does not match bound thread {binding.thread_id!r}",
                code="thread_mismatch",
            )

        return binding

    def translate_event(
        self,
        event: McpEvent,
        *,
        route: MilestoneRoutePolicy,
        binding: MilestoneBinding,
    ) -> tuple[HostMilestonePacket, tuple[str, ...]]:
        """Translate one matching SEP-3415 `McpEvent` into a strictly allowlisted `HostMilestonePacket`."""
        kind = route.resolve_milestone_kind(event)
        if kind is None:
            raise UnsupportedMilestoneKindError(
                f"event {event.event_name!r} is not mapped to an owner-approved milestone kind"
            )

        data = _extract_occurrence_data(event)
        ignored_policy = _detect_untrusted_policy_fields(data, event.payload)

        payload_kind = data.get("kind")
        if payload_kind is not None:
            parsed_payload_kind = parse_milestone_kind(payload_kind)
            if parsed_payload_kind is not kind:
                raise UnsupportedMilestoneKindError(
                    f"payload kind {parsed_payload_kind.value!r} conflicts with event {event.event_name!r} ({kind.value!r})"
                )

        raw_pos = data.get("host_position")
        if raw_pos is None:
            raise InvalidMilestonePacketError("host_position is required in milestone event payload")

        raw_emitted_at = data.get("emitted_at")
        if not isinstance(raw_emitted_at, str) or not raw_emitted_at.strip():
            payload_ts = event.payload.get("timestamp") if isinstance(event.payload, Mapping) else None
            if isinstance(payload_ts, str) and payload_ts.strip():
                raw_emitted_at = payload_ts.strip()
            else:
                raw_emitted_at = _ms_to_utc_iso(event.observed_at_ms)

        raw_refs = data.get("approved_evidence_refs", ())
        if isinstance(raw_refs, Sequence) and not isinstance(raw_refs, (str, bytes)):
            refs_tuple = tuple(raw_refs)
        elif raw_refs is None:
            refs_tuple = ()
        else:
            raise InvalidMilestonePacketError("approved_evidence_refs must be a sequence of strings")

        if route.allowed_evidence_prefixes and refs_tuple:
            for ref in refs_tuple:
                if not isinstance(ref, str) or not any(ref.startswith(p) for p in route.allowed_evidence_prefixes):
                    raise MilestoneBindingError(
                        f"evidence ref {ref!r} is outside owner-approved prefixes",
                        code="evidence_scope_denied",
                    )

        origin = data.get("origin", "host")
        packet = HostMilestonePacket(
            host_event_id=_default_host_event_id(event, data),
            binding_id=binding.binding_id,
            generation=binding.generation,
            kind=kind,
            thread_id=binding.thread_id,
            host_position=raw_pos,  # type: ignore[arg-type]
            emitted_at=raw_emitted_at,
            origin=origin,  # type: ignore[arg-type]
            turn_id=data.get("turn_id"),
            approved_evidence_refs=refs_tuple,
            subscription_id=event.subscription_id,
            draft_revision=data.get("draft_revision"),
            tree_digest=data.get("tree_digest"),
            file_count=data.get("file_count"),
        )
        return packet, ignored_policy

    def process_event(
        self,
        event: McpEvent,
        *,
        before_milestone_commit: Callable[[McpEvent], None] | None = None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None = None,
    ) -> BridgeEventResult:
        """Validate, translate, and durably ingest one `McpEvent` into `MilestoneIngestStore`.

        Does NOT call `ack_subscription`; callers use `commit_staged_batch`, `poll_once`, or
        `stream_once` for the full crash-safe commit-then-ack protocol.
        """
        if event.kind in (
            McpEventKind.EVENTS_TRUNCATED.value,
            McpEventKind.EVENTS_LIST_CHANGED.value,
            McpEventKind.EVENTS_TERMINATED.value,
        ):
            return BridgeEventResult(event=event, status="lifecycle", reason_code=event.kind)

        route = self.policy_for(event.server, event.subscription_id)
        if route is None or not route.matches_event(event):
            return BridgeEventResult(
                event=event,
                status="ignored",
                reason_code="unmatched_selector",
                detail="event did not match any owner-approved named milestone selector",
            )

        data = _extract_occurrence_data(event)
        ignored_policy = _detect_untrusted_policy_fields(data, event.payload)

        try:
            binding = self._validate_active_binding(route, data)
            packet, ignored_policy = self.translate_event(event, route=route, binding=binding)
        except HostMilestoneError as err:
            return BridgeEventResult(
                event=event,
                status="rejected",
                reason_code=err.code,
                detail=err.detail,
                ignored_policy_fields=ignored_policy,
            )

        if before_milestone_commit is not None:
            before_milestone_commit(event)

        try:
            outcome = self.milestone_store.ingest(packet)
        except HostMilestoneError as err:
            return BridgeEventResult(
                event=event,
                status="rejected",
                reason_code=err.code,
                detail=err.detail,
                ignored_policy_fields=ignored_policy,
            )

        if after_milestone_commit is not None:
            after_milestone_commit(event, outcome)

        return BridgeEventResult(
            event=event,
            status=outcome.status,
            ingest_outcome=outcome,
            ignored_policy_fields=ignored_policy,
        )

    async def commit_staged_batch(
        self,
        subscription_id: str,
        events: Sequence[McpEvent],
        *,
        pending_commit: bool = True,
        truncated: bool = False,
        mode_switched_to: str | None = None,
        terminated_error: Mapping[str, Any] | None = None,
        before_milestone_commit: Callable[[McpEvent], None] | None = None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None = None,
    ) -> BridgeBatchOutcome:
        """Commit staged events into `MilestoneIngestStore` first, then `ack_subscription`."""
        store = SubscriptionStore(self.home)
        rec = store.get(subscription_id)
        if rec is None:
            raise McpEventBridgeError(f"unknown subscription {subscription_id!r}", code="subscription_not_found")

        for event in events:
            if event.server != rec.server or event.subscription_id not in (None, subscription_id):
                raise McpEventBridgeError("event outside staged subscription", code="subscription_mismatch")
        events = [
            replace(ev, subscription_id=subscription_id) if ev.subscription_id is None else ev
            for ev in events
        ]
        batch = BridgeBatchOutcome(
            subscription=rec,
            events=list(events),
            mode_switched_to=mode_switched_to,
            terminated_error=redact_mapping(dict(terminated_error)) if isinstance(terminated_error, Mapping) else None,
            pending_commit=pending_commit,
        )

        seen_gap_keys: set[tuple[str, str, str | None]] = set()
        for ev in events:
            if ev.kind == McpEventKind.EVENTS_TRUNCATED.value or ev.truncated is True:
                gap = GapResyncRequired(
                    server=ev.server,
                    subscription_id=ev.subscription_id or subscription_id,
                    event_name=ev.event_name or rec.name,
                    cursor=ev.cursor,
                    method=ev.method,
                    detected_at_ms=ev.observed_at_ms or int(time.time() * 1000),
                )
                gap_key = (gap.server, gap.subscription_id, gap.cursor)
                if gap_key not in seen_gap_keys:
                    seen_gap_keys.add(gap_key)
                    batch.gaps.append(gap)
                    if self._on_gap_resync is not None:
                        await _maybe_await(self._on_gap_resync(gap))

            if ev.kind == McpEventKind.EVENTS_LIST_CHANGED.value:
                batch.list_changed.append(ev)
                if self._on_list_changed is not None:
                    await _maybe_await(self._on_list_changed(ev))

            if ev.kind == McpEventKind.EVENTS_TERMINATED.value and self._on_terminated is not None:
                await _maybe_await(self._on_terminated(ev, batch.terminated_error))

            res = self.process_event(
                ev,
                before_milestone_commit=before_milestone_commit,
                after_milestone_commit=after_milestone_commit,
            )
            batch.results.append(res)

            should_ack = False
            if res.status == "accepted":
                batch.accepted_count += 1
                should_ack = True
            elif res.status == "duplicate":
                batch.duplicate_count += 1
                should_ack = True
            elif res.status == "ignored":
                batch.ignored_count += 1
                should_ack = True
            elif res.status == "lifecycle":
                should_ack = True
            elif res.status == "rejected":
                batch.rejected_count += 1
                route = self.policy_for(ev.server, ev.subscription_id)
                should_ack = route.ack_rejected if route is not None else True

            # Only advance/drain SEP-3415 pending state AFTER durable milestone commit or clean disposition.
            if pending_commit and should_ack:
                updated_rec, acked = ack_subscription(self.home, subscription_id, event_ids=[ev.event_id])
                batch.subscription = updated_rec
                batch.acked_count += acked

        if truncated and not batch.gaps:
            gap = GapResyncRequired(
                server=rec.server,
                subscription_id=subscription_id,
                event_name=rec.name,
                cursor=batch.subscription.cursor,
                method="sep3415",
                detected_at_ms=int(time.time() * 1000),
            )
            batch.gaps.append(gap)
            if self._on_gap_resync is not None:
                await _maybe_await(self._on_gap_resync(gap))

        # If no events were staged (e.g. empty poll or heartbeat cursor), flush pending cursor cleanly.
        if pending_commit:
            refreshed = store.get(subscription_id)
            if refreshed is not None and not refreshed.pending_events and refreshed.pending_cursor_present:
                updated_rec, acked = ack_subscription(self.home, subscription_id, event_ids=[])
                batch.subscription = updated_rec
                batch.acked_count += acked
            elif refreshed is not None:
                batch.subscription = refreshed
            batch.pending_commit = bool(
                batch.subscription.pending_events or batch.subscription.pending_cursor_present
            )

        return batch

    async def poll_once(
        self,
        server: ServerDef,
        subscription_id: str,
        *,
        max_age_ms: int | None = None,
        max_events: int | None = None,
        drain_has_more: bool = True,
        auth_options: Mapping[str, Any] | None = None,
        call_timeout: float = LIMITS.mcp_call_timeout_seconds,
        before_milestone_commit: Callable[[McpEvent], None] | None = None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None = None,
    ) -> BridgeBatchOutcome:
        """Execute one crash-safe `events/poll` (`defer_commit=True`) -> milestone commit -> ack."""
        poll_out = await poll_subscription(
            self.home,
            server,
            subscription_id,
            max_age_ms=max_age_ms,
            max_events=max_events,
            drain_has_more=drain_has_more,
            defer_commit=True,
            auth_options=auth_options,
            call_timeout=call_timeout,
        )
        return await self.commit_staged_batch(
            subscription_id,
            poll_out.events,
            pending_commit=poll_out.pending_commit,
            truncated=poll_out.truncated,
            mode_switched_to=poll_out.mode_switched_to,
            terminated_error=poll_out.terminated_error,
            before_milestone_commit=before_milestone_commit,
            after_milestone_commit=after_milestone_commit,
        )

    async def stream_once(
        self,
        server: ServerDef,
        subscription_id: str,
        *,
        duration_seconds: float | None = LIMITS.mcp_events_wait_seconds_default,
        max_events: int | None = None,
        max_age_ms: int | None = None,
        heartbeat_ms: int = DEFAULT_HEARTBEAT_MS,
        stop_event: anyio.Event | None = None,
        auth_options: Mapping[str, Any] | None = None,
        call_timeout: float = LIMITS.mcp_call_timeout_seconds,
        before_milestone_commit: Callable[[McpEvent], None] | None = None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None = None,
    ) -> BridgeBatchOutcome:
        """Execute one crash-safe `events/stream` (`defer_commit=True`) -> milestone commit -> ack."""
        stream_out = await stream_subscription(
            self.home,
            server,
            subscription_id,
            duration_seconds=duration_seconds,
            max_events=max_events,
            max_age_ms=max_age_ms,
            heartbeat_ms=heartbeat_ms,
            defer_commit=True,
            stop_event=stop_event,
            auth_options=auth_options,
            call_timeout=call_timeout,
        )
        return await self.commit_staged_batch(
            subscription_id,
            stream_out.events,
            pending_commit=stream_out.pending_commit,
            truncated=stream_out.truncated,
            mode_switched_to=stream_out.mode_switched_to,
            terminated_error=stream_out.terminated_error,
            before_milestone_commit=before_milestone_commit,
            after_milestone_commit=after_milestone_commit,
        )


# ---------------------------------------------------------------- health & multi-server fan-in


@dataclass(frozen=True, slots=True)
class SubscriptionHealth:
    """Redacted per-subscription health snapshot."""

    server: str
    subscription_id: str
    event_name: str
    mode: str
    status: str
    active: bool
    cursor: str | None
    events_delivered: int = 0
    duplicates_suppressed: int = 0
    milestones_accepted: int = 0
    milestones_duplicate: int = 0
    milestones_rejected: int = 0
    mode_switches: tuple[str, ...] = ()
    truncated_count: int = 0
    gap_resync_required: bool = False
    list_changed_count: int = 0
    terminated_code: int | None = None
    last_error: dict[str, Any] | None = None
    last_event_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": redact_text(self.server),
            "subscription_id": redact_text(self.subscription_id),
            "event_name": redact_text(self.event_name),
            "mode": self.mode,
            "status": self.status,
            "active": self.active,
            "cursor": redact_text(self.cursor) if self.cursor is not None else None,
            "events_delivered": self.events_delivered,
            "duplicates_suppressed": self.duplicates_suppressed,
            "milestones_accepted": self.milestones_accepted,
            "milestones_duplicate": self.milestones_duplicate,
            "milestones_rejected": self.milestones_rejected,
            "mode_switches": list(self.mode_switches),
            "truncated_count": self.truncated_count,
            "gap_resync_required": self.gap_resync_required,
            "list_changed_count": self.list_changed_count,
            "terminated_code": self.terminated_code,
            "last_error": redact_mapping(self.last_error) if self.last_error is not None else None,
            "last_event_id": redact_text(self.last_event_id) if self.last_event_id is not None else None,
        }


@dataclass(frozen=True, slots=True)
class EventStreamHealth:
    """Redacted multi-server MCP event stream health diagnostics."""

    overall_status: Literal["healthy", "degraded", "terminated", "idle"]
    servers: tuple[str, ...]
    active_subscriptions: int
    total_subscriptions: int
    total_events_delivered: int
    total_duplicates_suppressed: int
    gap_resync_required: tuple[GapResyncRequired, ...]
    subscriptions: tuple[SubscriptionHealth, ...]
    redacted: bool = True
    generated_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "servers": [redact_text(s) for s in self.servers],
            "active_subscriptions": self.active_subscriptions,
            "total_subscriptions": self.total_subscriptions,
            "total_events_delivered": self.total_events_delivered,
            "total_duplicates_suppressed": self.total_duplicates_suppressed,
            "gap_resync_required": [gap.to_dict() for gap in self.gap_resync_required],
            "subscriptions": [sub.to_dict() for sub in self.subscriptions],
            "redacted": True,
            "generated_at": self.generated_at,
        }


@dataclass(frozen=True, slots=True)
class ServerSubscriptionTarget:
    """Registered target server + subscription managed by `MultiServerEventHub`."""

    server: ServerDef
    subscription_id: str
    auth_options: Mapping[str, Any] | None = None


@dataclass(slots=True)
class _RuntimeSubStats:
    server: str
    subscription_id: str
    event_name: str
    mode: str
    status: str
    active: bool = True
    cursor: str | None = None
    events_delivered: int = 0
    duplicates_suppressed: int = 0
    delivered_ids: dict[str, None] = field(default_factory=dict)
    in_flight: str | None = None
    arguments_json: str = field(default="{}", repr=False)
    milestones_accepted: int = 0
    milestones_duplicate: int = 0
    milestones_rejected: int = 0
    mode_switches: list[str] = field(default_factory=list)
    truncated_count: int = 0
    gap_resync_required: bool = False
    list_changed_count: int = 0
    terminated_code: int | None = None
    last_error: dict[str, Any] | None = None
    last_event_id: str | None = None


@dataclass(slots=True)
class FanInOutcome:
    """Aggregated outcome of one concurrent multi-server fan-in run."""

    events: list[McpEvent] = field(default_factory=list)
    events_by_server: dict[str, list[McpEvent]] = field(default_factory=dict)
    bridge_results: list[BridgeEventResult] = field(default_factory=list)
    gaps: list[GapResyncRequired] = field(default_factory=list)
    list_changes: list[tuple[str, McpEvent, list[EventTypeDescriptor]]] = field(default_factory=list)
    terminated: dict[str, dict[str, Any]] = field(default_factory=dict)
    mode_switches: dict[str, list[str]] = field(default_factory=dict)
    worker_errors: dict[str, dict[str, Any]] = field(default_factory=dict)
    health: EventStreamHealth | None = None


def _compute_overall_status(subs: Sequence[SubscriptionHealth]) -> Literal["healthy", "degraded", "terminated", "idle"]:
    if not subs:
        return "idle"
    active = [s for s in subs if s.active]
    if not active and all(s.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value) for s in subs):
        return "terminated"
    if any(
        s.gap_resync_required
        or s.status in (SubscriptionStatus.ERROR.value, SubscriptionStatus.RECONNECTING.value, SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value)
        for s in subs
    ):
        return "degraded"
    return "healthy"


def _error_code_from_dict(err: Mapping[str, Any] | None) -> int | None:
    if not isinstance(err, Mapping):
        return None
    raw_code = err.get("code")
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        return raw_code
    return None


def build_store_health(home: Home, *, server: str | None = None) -> EventStreamHealth:
    """Build a redacted `EventStreamHealth` snapshot directly from persisted `SubscriptionStore`."""
    store = SubscriptionStore(home)
    records = store.list(server=server)
    subs: list[SubscriptionHealth] = []
    gaps: list[GapResyncRequired] = []
    servers: list[str] = []
    total_events = 0

    for rec in records:
        if rec.server not in servers:
            servers.append(rec.server)
        is_terminal = rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value)
        is_active = rec.status in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.RECONNECTING.value)
        redacted_err = redact_mapping(rec.last_error) if isinstance(rec.last_error, Mapping) else None
        term_code = _error_code_from_dict(redacted_err) if is_terminal else None
        gap_needed = rec.truncated_count > 0 or rec.pending_truncated
        if gap_needed:
            gaps.append(
                GapResyncRequired(
                    server=rec.server,
                    subscription_id=rec.id,
                    event_name=rec.name,
                    cursor=rec.cursor,
                    method="sep3415",
                    detected_at_ms=0,
                )
            )
        total_events += rec.events_received
        subs.append(
            SubscriptionHealth(
                server=redact_text(rec.server),
                subscription_id=redact_text(rec.id),
                event_name=redact_text(rec.name),
                mode=rec.mode,
                status=rec.status,
                active=is_active,
                cursor=redact_text(rec.cursor) if rec.cursor is not None else None,
                events_delivered=rec.events_received,
                truncated_count=rec.truncated_count,
                gap_resync_required=gap_needed,
                terminated_code=term_code,
                last_error=redacted_err,
                last_event_id=redact_text(rec.last_event_id) if rec.last_event_id is not None else None,
            )
        )

    return EventStreamHealth(
        overall_status=_compute_overall_status(subs),
        servers=tuple(sorted(servers)),
        active_subscriptions=sum(1 for s in subs if s.active),
        total_subscriptions=len(subs),
        total_events_delivered=total_events,
        total_duplicates_suppressed=0,
        gap_resync_required=tuple(gaps),
        subscriptions=tuple(subs),
        redacted=True,
    )


class MultiServerEventHub:
    """Concurrent multi-server SEP-3415 fan-in coordinator with isolated tracking & redacted health."""

    def __init__(
        self,
        home: Home,
        *,
        bridge: McpMilestoneBridge | None = None,
        on_event: Callable[[McpEvent], Awaitable[None] | None] | None = None,
        on_list_changed: Callable[[str, McpEvent, list[EventTypeDescriptor]], Awaitable[None] | None] | None = None,
        on_gap_resync: Callable[[GapResyncRequired], Awaitable[None] | None] | None = None,
        on_terminated: Callable[[str, str, int | None, dict[str, Any]], Awaitable[None] | None] | None = None,
        refresh_on_list_changed: bool = True,
        prune_terminated_from_store: bool = False,
        call_timeout: float = LIMITS.mcp_call_timeout_seconds,
    ) -> None:
        self.home = home
        self.bridge = bridge
        self._on_event = on_event
        self._on_list_changed = on_list_changed
        self._on_gap_resync = on_gap_resync
        self._on_terminated = on_terminated
        self.refresh_on_list_changed = refresh_on_list_changed
        self.prune_terminated_from_store = prune_terminated_from_store
        self.call_timeout = call_timeout

        self._active_targets: dict[str, ServerSubscriptionTarget] = {}
        self._stats: dict[str, _RuntimeSubStats] = {}
        self._gaps: list[GapResyncRequired] = []
        self._catalogs: dict[str, tuple[EventTypeDescriptor, ...]] = {}

    def register_subscription(
        self,
        server: ServerDef,
        subscription_id: str,
        *,
        auth_options: Mapping[str, Any] | None = None,
    ) -> ServerSubscriptionTarget:
        """Register an existing stored SEP-3415 subscription for multi-server fan-in."""
        store = SubscriptionStore(self.home)
        rec = store.get(subscription_id)
        if rec is None:
            raise McpEventBridgeError(f"unknown subscription {subscription_id!r}", code="subscription_not_found")
        if rec.server != server.id:
            raise McpEventBridgeError(
                f"subscription {subscription_id!r} belongs to server {rec.server!r}, not {server.id!r}",
                code="server_mismatch",
            )
        target = ServerSubscriptionTarget(
            server=server,
            subscription_id=subscription_id,
            auth_options=dict(auth_options) if auth_options is not None else None,
        )
        is_terminal = rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value)
        if not is_terminal:
            self._active_targets[subscription_id] = target
        self._stats[subscription_id] = _RuntimeSubStats(
            arguments_json=json.dumps(rec.arguments, sort_keys=True, allow_nan=False),
            server=rec.server,
            subscription_id=rec.id,
            event_name=rec.name,
            mode=rec.mode,
            status=rec.status,
            active=not is_terminal,
            cursor=rec.cursor,
            truncated_count=rec.truncated_count,
            gap_resync_required=rec.truncated_count > 0 or rec.pending_truncated,
            terminated_code=_error_code_from_dict(rec.last_error) if is_terminal else None,
            last_error=redact_mapping(rec.last_error) if isinstance(rec.last_error, Mapping) else None,
            last_event_id=rec.last_event_id,
        )
        return target

    def unregister_subscription(self, subscription_id: str) -> bool:
        removed = self._active_targets.pop(subscription_id, None) is not None
        stats = self._stats.get(subscription_id)
        if stats is not None:
            stats.active = False
        return removed

    def active_subscriptions(self) -> tuple[str, ...]:
        return tuple(sorted(self._active_targets))

    def catalog_for(self, server_id: str) -> tuple[EventTypeDescriptor, ...]:
        return self._catalogs.get(server_id, ())

    def has_delivered(self, server: str, subscription_id: str, event_id: str) -> bool:
        """Check whether `(server, subscription_id, event_id)` was already delivered by this hub."""
        stats = self._stats.get(subscription_id)
        return stats is not None and stats.server == server and event_id in stats.delivered_ids

    def cleanup_terminated(self, *, prune_store: bool = False) -> list[str]:
        """Remove all terminated/revoked subscriptions from active tracking (and optionally store)."""
        cleaned: list[str] = []
        store = SubscriptionStore(self.home)
        for sub_id, stats in list(self._stats.items()):
            if stats.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
                self._active_targets.pop(sub_id, None)
                stats.active = False
                if prune_store:
                    store.remove(sub_id)
                cleaned.append(sub_id)
        return sorted(cleaned)

    def _sync_stats_from_record(self, stats: _RuntimeSubStats, rec: SubscriptionRecord) -> None:
        stats.mode = rec.mode
        stats.status = rec.status
        stats.cursor = rec.cursor
        stats.last_event_id = rec.last_event_id or stats.last_event_id
        if isinstance(rec.last_error, Mapping):
            stats.last_error = redact_mapping(rec.last_error)
        if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
            stats.active = False
            stats.terminated_code = _error_code_from_dict(stats.last_error)

    async def _handle_terminal(
        self,
        target: ServerSubscriptionTarget,
        stats: _RuntimeSubStats,
        rec: SubscriptionRecord,
        err_dict: Mapping[str, Any],
        outcome: FanInOutcome,
    ) -> None:
        redacted_err = redact_mapping(dict(err_dict))
        code = _error_code_from_dict(redacted_err)
        self._sync_stats_from_record(stats, rec)
        stats.active = False
        stats.last_error = redacted_err
        stats.terminated_code = code
        self._active_targets.pop(target.subscription_id, None)
        outcome.terminated[target.subscription_id] = redacted_err

        if self.prune_terminated_from_store and code in _TERMINAL_ERROR_CODES:
            SubscriptionStore(self.home).remove(target.subscription_id)

        if self._on_terminated is not None:
            await _maybe_await(self._on_terminated(target.server.id, target.subscription_id, code, redacted_err))

    async def _refresh_catalog(
        self,
        target: ServerSubscriptionTarget,
        event: McpEvent,
        stats: _RuntimeSubStats,
        outcome: FanInOutcome,
    ) -> None:
        stats.list_changed_count += 1
        descriptors: list[EventTypeDescriptor] = []
        if self.refresh_on_list_changed:
            client = Sep3415Client(
                self.home,
                target.server,
                auth_options=target.auth_options,
                call_timeout=self.call_timeout,
            )
            try:
                descriptors = await client.list_events()
                self._catalogs[target.server.id] = tuple(descriptors)
            except (Sep3415Error, McpRefusal, httpx.HTTPError) as err:
                stats.last_error = redact_mapping({"code": "catalog_refresh_failed", "message": str(err)})
        outcome.list_changes.append((target.server.id, event, descriptors))
        if self._on_list_changed is not None:
            await _maybe_await(self._on_list_changed(target.server.id, event, descriptors))

    async def _surface_gap(
        self,
        gap: GapResyncRequired,
        stats: _RuntimeSubStats,
        outcome: FanInOutcome,
    ) -> None:
        stats.truncated_count += 1
        stats.gap_resync_required = True
        self._gaps.append(gap)
        outcome.gaps.append(gap)
        if self._on_gap_resync is not None:
            await _maybe_await(self._on_gap_resync(gap))

    async def _deliver_event(
        self,
        target: ServerSubscriptionTarget,
        stats: _RuntimeSubStats,
        event: McpEvent,
        outcome: FanInOutcome,
        *,
        defer_commit: bool,
        before_milestone_commit: Callable[[McpEvent], None] | None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None,
    ) -> None:
        if (
            event.server != target.server.id
            or event.subscription_id not in (None, target.subscription_id)
            or self._stats.get(target.subscription_id) is not stats
            or self._active_targets.get(target.subscription_id) is not target
        ):
            raise McpEventBridgeError("event outside active subscription", code="subscription_mismatch")

        if event.subscription_id is None:
            event = replace(event, subscription_id=target.subscription_id)

        if event.kind == McpEventKind.EVENTS_TRUNCATED.value or event.truncated is True:
            gap = GapResyncRequired(
                server=event.server,
                subscription_id=event.subscription_id or target.subscription_id,
                event_name=event.event_name or stats.event_name,
                cursor=event.cursor,
                method=event.method,
                detected_at_ms=event.observed_at_ms or int(time.time() * 1000),
            )
            await self._surface_gap(gap, stats, outcome)
            if defer_commit:
                updated, _ = ack_subscription(self.home, target.subscription_id, event_ids=[event.event_id])
                self._sync_stats_from_record(stats, updated)
            return

        if event.kind == McpEventKind.EVENTS_LIST_CHANGED.value:
            await self._refresh_catalog(target, event, stats, outcome)
            if defer_commit:
                updated, _ = ack_subscription(self.home, target.subscription_id, event_ids=[event.event_id])
                self._sync_stats_from_record(stats, updated)
            return

        if event.kind == McpEventKind.EVENTS_TERMINATED.value:
            if defer_commit:
                updated, _ = ack_subscription(self.home, target.subscription_id, event_ids=[event.event_id])
                self._sync_stats_from_record(stats, updated)
            return

        # Polling and callbacks yield control. The owner may have stopped or replaced the subscription.
        store = SubscriptionStore(self.home)
        current = store.get(target.subscription_id)
        if (
            current is None
            or current.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.RECONNECTING)
            or current.server != event.server
            or current.name != stats.event_name
            or json.dumps(current.arguments, sort_keys=True, allow_nan=False) != stats.arguments_json
        ):
            raise McpEventBridgeError("subscription no longer authorized", code="subscription_changed")
        if stats.in_flight is not None:
            raise McpEventBridgeError("subscription delivery in progress", code="delivery_in_progress")

        if event.event_id in stats.delivered_ids:
            stats.duplicates_suppressed += 1
            if defer_commit:
                current.commit_pending(event_ids=[event.event_id])
                self._sync_stats_from_record(stats, store.upsert(current))
            return

        if self.bridge is not None:
            res = self.bridge.process_event(
                event,
                before_milestone_commit=before_milestone_commit,
                after_milestone_commit=after_milestone_commit,
            )
            outcome.bridge_results.append(res)
            if res.status == "accepted":
                stats.milestones_accepted += 1
            elif res.status == "duplicate":
                stats.milestones_duplicate += 1
            elif res.status == "rejected":
                stats.milestones_rejected += 1

        # Keep the durable staged event retryable if a required handler fails or is cancelled.
        if self._on_event is not None:
            stats.in_flight = event.event_id
            try:
                await _maybe_await(self._on_event(event))
            finally:
                stats.in_flight = None
            if self._active_targets.get(target.subscription_id) is not target:
                raise McpEventBridgeError("subscription changed during delivery", code="subscription_changed")

        # Compare-and-swap the observed revision. A callback must not acknowledge a newer enrollment.
        if defer_commit:
            current.commit_pending(event_ids=[event.event_id])
            self._sync_stats_from_record(stats, store.upsert(current))

        if len(stats.delivered_ids) >= MAX_SEEN_EVENT_IDS:
            del stats.delivered_ids[next(iter(stats.delivered_ids))]
        stats.delivered_ids[event.event_id] = None
        stats.events_delivered += 1
        stats.last_event_id = event.event_id
        outcome.events.append(event)
        outcome.events_by_server.setdefault(event.server, []).append(event)

    async def _run_subscription_worker(
        self,
        target: ServerSubscriptionTarget,
        outcome: FanInOutcome,
        *,
        deadline: float | None,
        max_events: int | None,
        defer_commit: bool,
        stop_event: anyio.Event | None,
        before_milestone_commit: Callable[[McpEvent], None] | None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None,
    ) -> None:
        store = SubscriptionStore(self.home)
        stats = self._stats[target.subscription_id]
        delivered_here = 0

        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if max_events is not None and delivered_here >= max_events:
                break
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                break

            rec = store.get(target.subscription_id)
            if rec is None:
                self._active_targets.pop(target.subscription_id, None)
                stats.active = False
                break
            self._sync_stats_from_record(stats, rec)
            if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
                await self._handle_terminal(target, stats, rec, rec.last_error or {}, outcome)
                break

            if rec.status in (SubscriptionStatus.PAUSED, SubscriptionStatus.COMPLETED):
                stats.active = False
                break
            need = None if max_events is None else max(1, max_events - delivered_here)
            previous_mode = rec.mode

            if rec.mode == "push":
                try:
                    stream_out = await stream_subscription(
                        self.home,
                        target.server,
                        target.subscription_id,
                        duration_seconds=remaining,
                        # Gap and catalog notices do not count as deliveries. Bound
                        # the full batch as well so a stream of notices still yields.
                        max_events=LIMITS.mcp_events_batch_max if need is not None else None,
                        max_occurrences=need,
                        defer_commit=defer_commit,
                        stop_event=stop_event,
                        auth_options=target.auth_options,
                        call_timeout=self.call_timeout,
                    )
                except (Sep3415Error, McpRefusal, httpx.HTTPError) as err:
                    error_info = redact_mapping({"code": "stream_error", "message": str(err)})
                    stats.last_error = error_info
                    stats.status = SubscriptionStatus.ERROR.value
                    outcome.worker_errors[target.subscription_id] = error_info
                    break

                self._sync_stats_from_record(stats, stream_out.subscription)
                for ev in stream_out.events:
                    before_count = stats.events_delivered
                    await self._deliver_event(
                        target,
                        stats,
                        ev,
                        outcome,
                        defer_commit=defer_commit,
                        before_milestone_commit=before_milestone_commit,
                        after_milestone_commit=after_milestone_commit,
                    )
                    if stats.events_delivered > before_count:
                        delivered_here += 1

                if defer_commit:
                    refreshed = store.get(target.subscription_id)
                    if refreshed is not None and not refreshed.pending_events and refreshed.pending_cursor_present:
                        updated, _ = ack_subscription(self.home, target.subscription_id, event_ids=[])
                        self._sync_stats_from_record(stats, updated)

                if stream_out.terminated_error is not None:
                    await self._handle_terminal(
                        target, stats, stream_out.subscription, stream_out.terminated_error, outcome
                    )
                    break

                if stream_out.mode_switched_to is not None:
                    transition = f"{previous_mode}->{stream_out.mode_switched_to}"
                    stats.mode_switches.append(transition)
                    outcome.mode_switches.setdefault(target.subscription_id, []).append(transition)
                    # Immediately fail over to the new mode in the next loop iteration!
                    continue

                # Clean close after delivering events (or deadline reached) exits cleanly when goal met.
                if stream_out.clean_close:
                    if max_events is not None and delivered_here >= max_events:
                        break
                    if remaining is None or delivered_here > 0:
                        break
                break

            else:
                try:
                    poll_out = await poll_subscription(
                        self.home,
                        target.server,
                        target.subscription_id,
                        max_events=need,
                        drain_has_more=True,
                        defer_commit=defer_commit,
                        auth_options=target.auth_options,
                        call_timeout=self.call_timeout,
                    )
                except (Sep3415Error, McpRefusal, httpx.HTTPError) as err:
                    error_info = redact_mapping({"code": "poll_error", "message": str(err)})
                    stats.last_error = error_info
                    stats.status = SubscriptionStatus.ERROR.value
                    outcome.worker_errors[target.subscription_id] = error_info
                    break

                self._sync_stats_from_record(stats, poll_out.subscription)
                for ev in poll_out.events:
                    before_count = stats.events_delivered
                    await self._deliver_event(
                        target,
                        stats,
                        ev,
                        outcome,
                        defer_commit=defer_commit,
                        before_milestone_commit=before_milestone_commit,
                        after_milestone_commit=after_milestone_commit,
                    )
                    if stats.events_delivered > before_count:
                        delivered_here += 1

                if defer_commit:
                    refreshed = store.get(target.subscription_id)
                    if refreshed is not None and not refreshed.pending_events and refreshed.pending_cursor_present:
                        updated, _ = ack_subscription(self.home, target.subscription_id, event_ids=[])
                        self._sync_stats_from_record(stats, updated)

                if poll_out.terminated_error is not None:
                    await self._handle_terminal(
                        target, stats, poll_out.subscription, poll_out.terminated_error, outcome
                    )
                    break

                if poll_out.mode_switched_to is not None:
                    transition = f"{previous_mode}->{poll_out.mode_switched_to}"
                    stats.mode_switches.append(transition)
                    outcome.mode_switches.setdefault(target.subscription_id, []).append(transition)
                    continue

                if max_events is not None and delivered_here >= max_events:
                    break
                if deadline is None:
                    break
                rem_after = deadline - time.monotonic()
                if rem_after <= 0 or delivered_here > 0:
                    break
                wait_s = min(rem_after, max(POLL_FLOOR_MS, poll_out.next_poll_ms) / 1000.0)
                if stop_event is not None:
                    with anyio.move_on_after(wait_s):
                        await stop_event.wait()
                else:
                    await anyio.sleep(wait_s)

    async def _run_subscription_worker_isolated(
        self,
        target: ServerSubscriptionTarget,
        outcome: FanInOutcome,
        *,
        deadline: float | None,
        max_events: int | None,
        defer_commit: bool,
        stop_event: anyio.Event | None,
        before_milestone_commit: Callable[[McpEvent], None] | None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None,
    ) -> None:
        handle = target.subscription_id
        if self._active_targets.get(handle) is not target:
            return
        stats = self._stats[handle]
        try:
            await self._run_subscription_worker(
                target,
                outcome,
                deadline=deadline,
                max_events=max_events,
                defer_commit=defer_commit,
                stop_event=stop_event,
                before_milestone_commit=before_milestone_commit,
                after_milestone_commit=after_milestone_commit,
            )
        except anyio.get_cancelled_exc_class():
            raise
        except Exception as error:
            if isinstance(error, MemoryError):
                raise
            # Quarantine this worker without disclosing callback text or retiring a replacement.
            code = "subscription_worker_failed"
            if isinstance(error, McpEventBridgeError):
                code = error.code
            elif isinstance(error, ValueError) and error.args == ("subscription_changed",):
                code = "subscription_changed"
            outcome.worker_errors[handle] = {"code": "worker_error", "error_type": type(error).__name__}
            stats.last_error = {"code": code}
            stats.status = SubscriptionStatus.ERROR.value
            stats.active = False
            if self._active_targets.get(handle) is target:
                del self._active_targets[handle]

    async def fan_in(
        self,
        *,
        duration_seconds: float | None = LIMITS.mcp_events_wait_seconds_default,
        max_events_per_subscription: int | None = None,
        defer_commit: bool | None = None,
        stop_event: anyio.Event | None = None,
        before_milestone_commit: Callable[[McpEvent], None] | None = None,
        after_milestone_commit: Callable[[McpEvent, IngestOutcome], None] | None = None,
    ) -> FanInOutcome:
        """Run all active registered server subscriptions concurrently via `anyio` task group."""
        use_deferred = (self.bridge is not None or self._on_event is not None) if defer_commit is None else bool(defer_commit)
        deadline = None if duration_seconds is None else time.monotonic() + max(0.0, float(duration_seconds))
        outcome = FanInOutcome()

        targets = [self._active_targets[sub_id] for sub_id in sorted(self._active_targets)]
        async with anyio.create_task_group() as tg:
            for target in targets:
                tg.start_soon(
                    functools.partial(
                        self._run_subscription_worker_isolated,
                        target,
                        outcome,
                        deadline=deadline,
                        max_events=max_events_per_subscription,
                        defer_commit=use_deferred,
                        stop_event=stop_event,
                        before_milestone_commit=before_milestone_commit,
                        after_milestone_commit=after_milestone_commit,
                    )
                )

        outcome.health = self.health()
        return outcome

    def health(self, *, server: str | None = None) -> EventStreamHealth:
        """Return redacted `EventStreamHealth` diagnostics across all tracked subscriptions."""
        subs: list[SubscriptionHealth] = []
        servers: list[str] = []
        total_delivered = 0
        total_dupes = 0

        for sub_id in sorted(self._stats):
            st = self._stats[sub_id]
            if server is not None and st.server != server:
                continue
            if st.server not in servers:
                servers.append(st.server)
            total_delivered += st.events_delivered
            total_dupes += st.duplicates_suppressed
            subs.append(
                SubscriptionHealth(
                    server=redact_text(st.server),
                    subscription_id=redact_text(st.subscription_id),
                    event_name=redact_text(st.event_name),
                    mode=st.mode,
                    status=st.status,
                    active=st.active,
                    cursor=redact_text(st.cursor) if st.cursor is not None else None,
                    events_delivered=st.events_delivered,
                    duplicates_suppressed=st.duplicates_suppressed,
                    milestones_accepted=st.milestones_accepted,
                    milestones_duplicate=st.milestones_duplicate,
                    milestones_rejected=st.milestones_rejected,
                    mode_switches=tuple(st.mode_switches),
                    truncated_count=st.truncated_count,
                    gap_resync_required=st.gap_resync_required,
                    list_changed_count=st.list_changed_count,
                    terminated_code=st.terminated_code,
                    last_error=redact_mapping(st.last_error) if st.last_error is not None else None,
                    last_event_id=redact_text(st.last_event_id) if st.last_event_id is not None else None,
                )
            )

        gaps = tuple(gap for gap in self._gaps if server is None or gap.server == server)
        return EventStreamHealth(
            overall_status=_compute_overall_status(subs),
            servers=tuple(sorted(servers)),
            active_subscriptions=sum(1 for s in subs if s.active),
            total_subscriptions=len(subs),
            total_events_delivered=total_delivered,
            total_duplicates_suppressed=total_dupes,
            gap_resync_required=gaps,
            subscriptions=tuple(subs),
            redacted=True,
        )


# ---------------------------------------------------------------- standalone CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m synth_code.mcp_events_bridge",
        description="First-class MCP events selector matcher and redacted stream health diagnostics.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_health = sub.add_parser("health", help="Show redacted MCP event subscription stream health.")
    p_health.add_argument("--home", type=Path, default=None, help="Path to MCP home directory.")
    p_health.add_argument("--server", type=str, default=None, help="Filter diagnostics to one server id.")
    p_health.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_match = sub.add_parser("match", help="Evaluate an MCP event selector against a candidate event.")
    p_match.add_argument("selector", type=str, help="Selector (e.g. mcp:codex/draft_ready or mcp:codex/event:draft_ready).")
    p_match.add_argument("--event-json", type=str, default=None, help="JSON object representing a normalized McpEvent.")
    p_match.add_argument("--server", type=str, default=None, help="Event server id.")
    p_match.add_argument("--method", type=str, default="notifications/events/event", help="MCP notification method.")
    p_match.add_argument("--kind", type=str, default=None, help="Explicit McpEventKind value.")
    p_match.add_argument("--event-name", type=str, default=None, help="Named SEP-3415 event name.")
    p_match.add_argument("--event-id", type=str, default="evt-cli", help="Event id.")
    p_match.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    return parser


def _render_health_text(snapshot: EventStreamHealth) -> str:
    header = (
        f"MCP Event Stream Health: {snapshot.overall_status} "
        f"(active={snapshot.active_subscriptions}/{snapshot.total_subscriptions}, "
        f"delivered={snapshot.total_events_delivered}, gaps={len(snapshot.gap_resync_required)})"
    )
    lines = [header]
    for sub in snapshot.subscriptions:
        row = (
            f"  {sub.subscription_id}  [{sub.status}]  {sub.server}/{sub.event_name}"
            f"  mode={sub.mode}  cursor={sub.cursor or 'none'}  delivered={sub.events_delivered}"
        )
        if sub.gap_resync_required:
            row += f"  gap_resync=required(truncated={sub.truncated_count})"
        if sub.terminated_code is not None:
            row += f"  terminated_code={sub.terminated_code}"
        lines.append(row)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "health":
        home = Home(args.home) if args.home is not None else Home()
        snapshot = build_store_health(home, server=args.server)
        if args.as_json:
            print(json.dumps(snapshot.to_dict(), indent=2, sort_keys=True))
        else:
            print_text(_render_health_text(snapshot))
        return 0

    if args.command == "match":
        try:
            flt = parse_mcp_event_selector(args.selector)
        except InvalidEventSelectorError as err:
            err_payload = {"ok": False, "code": err.code, "detail": err.detail}
            if args.as_json:
                print_error(err_payload, as_json=True)
            else:
                print_text(f"error: {err.detail}", file=sys.stderr)
            return 2

        if args.event_json is not None:
            try:
                candidate = json.loads(args.event_json)
            except (ValueError, RecursionError) as err:
                msg = f"invalid --event-json: {err}"
                if args.as_json:
                    print_error({"ok": False, "code": "invalid_event_json", "detail": msg}, as_json=True)
                else:
                    print_text(f"error: {msg}", file=sys.stderr)
                return 2
            if not isinstance(candidate, Mapping):
                msg = "--event-json must decode to a JSON object"
                if args.as_json:
                    print_error({"ok": False, "code": "invalid_event_json", "detail": msg}, as_json=True)
                else:
                    print_text(f"error: {msg}", file=sys.stderr)
                return 2
            event_payload: dict[str, Any] = dict(candidate)
        else:
            if not args.server:
                msg = "--server is required when --event-json is not provided"
                if args.as_json:
                    print_error({"ok": False, "code": "missing_server", "detail": msg}, as_json=True)
                else:
                    print_text(f"error: {msg}", file=sys.stderr)
                return 2
            event_payload = {
                "server": args.server,
                "event_id": args.event_id,
                "method": args.method,
            }
            if args.kind is not None:
                event_payload["kind"] = args.kind
            if args.event_name is not None:
                event_payload["event_name"] = args.event_name

        matched = flt.matches(event_payload)
        result_payload = {
            "ok": True,
            "matched": matched,
            "selector": flt.canonical_selector,
            "filter": flt.to_dict(),
            "event": redact_mapping(event_payload),
        }
        if args.as_json:
            print(json.dumps(result_payload, indent=2, sort_keys=True))
        else:
            verdict = "MATCH" if matched else "NO_MATCH"
            print_text(f"{verdict}: {flt.canonical_selector}")
        return 0

    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
