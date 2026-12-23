"""First-class MCP events dispatcher bridging SEP-3415 into bounded Rex hooks & floating cards.

Connects SEP-3415 multi-server event streams (`synth_code.mcp_host.sep3415`,
`synth_code.mcp_events_bridge.MultiServerEventHub`, and `McpMilestoneBridge`) directly into:
- Bounded local Rex session hooks (`synth_code.rex_event_hooks.RexEventHookEngine`, SUB-455), and
- Optional native floating Rex cards (`synth_code.rex_glyph_floating.GlyphFloatingPanelController`,
  SUB-249 / SUB-448) with a plain-text fallback on a server without floating layers.

Key guarantees:
1. **Typed, Versioned & Redacted `RexEvent` Envelopes (`synth.mcp-rex-event.v1`)**:
   - Normalizes incoming SEP-3415 events (`McpEvent`, `McpEventRecord`, `RoutedServerEvent`)
     into `RexEventKind` (`mcp.event`, `mcp.milestone`, `mcp.question`, `mcp.health_change`)
     with strict key omission and secret-pattern scrubbing by default so sensitive tokens or
     credentials never leak into hook diagnostics, status snapshots, or floating card text.
2. **Crash-Safe Exact-Once Ordering (`defer_commit=True`)**:
   - Durable `0o600` sequence/dedup state + milestone commit + hook dispatch + optional floating
     panel update execute strictly BEFORE `sep3415.ack_subscription(...)`.
   - Any mid-dispatch crash, hook execution failure, or transient Rex IPC refusal leaves the
     SEP-3415 cursor unadvanced and staged events intact; restarting against the same state
     directory replays cleanly without dropping events or duplicating side effects.
3. **Bounded Fan-In Coalescing & Single Reused Floating Panel**:
   - High-frequency normal-priority `mcp.event` bursts across multiple servers are coalesced
     within a bounded window while high-priority milestones (`kickoff`, `draft_ready`),
     questions (`mcp.question`), and critical health changes are never dropped.
   - Reuses and updates a single named Rex floating panel block (`com.superlogical.terminal.write`
     + atomic `0o600` card file) instead of spawning unbounded floating panels.
4. **Side-Effect-Free Preview (`dry_run=True`)**:
   - Returns full `RexEvent` envelopes, `RexEventHookEngine.dry_run(...)` traces, and
     `PlannedPanelUpdate` previews with zero Rex mutations, zero durable writes, and zero
     SEP-3415 cursor commits.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Literal
from uuid import uuid4

import anyio
import httpx

from .cells import sanitize_text
from .limits import LIMITS
from .mcp_events_bridge import (
    BridgeEventResult,
    EventStreamHealth,
    EventTrackingKey,
    FanInOutcome,
    GapResyncRequired,
    McpMilestoneBridge,
    MultiServerEventHub,
    ServerSubscriptionTarget,
    build_store_health,
)
from .mcp_events_bridge import redact_text as _bridge_redact_text
from .mcp_host.events import McpEvent, McpEventKind, normalize_sep3415_occurrence
from .mcp_host.refusal import McpRefusal
from .mcp_host.registry import Home, ServerDef
from .mcp_host.registry import load as load_server_def
from .mcp_host.sep3415 import (
    DEFAULT_HEARTBEAT_MS,
    Sep3415Client,
    Sep3415Error,
    SubscriptionRecord,
    SubscriptionStatus,
    SubscriptionStore,
    ack_subscription,
    poll_subscription,
    stream_subscription,
)
from .rex_client_ops import RexClientError, terminal_write
from .rex_event_hooks import (
    DispatchTrace,
    HookNotFoundError,
    HookOutcome,
    LocalEventKind,
    LocalSessionEvent,
    RexEventHookEngine,
)
from .rex_event_hooks import redact_mapping as _hook_redact_mapping
from .rex_event_hooks import redact_text as _hook_redact_text
from .rex_glyph_floating import (
    DEFAULT_GLYPH_PANEL_BOUNDS,
    ComparisonCard,
    EvidenceIdentity,
    FallbackMode,
    GlyphFloatingPanelController,
    GlyphPanelHandle,
    MetricDelta,
    PanelKind,
    PanelState,
    QuestionCard,
    QuestionChoice,
    build_glyph_panel_label,
    compute_content_sha256,
    render_comparison_card_text,
    render_question_card_text,
)
from .rex_layers import (
    Bounds,
    RexLayerError,
    RexTargetNotFoundError,
    RexTransportError,
    RexUnsupportedCapabilityError,
)

__all__ = [
    "DEFAULT_COALESCE_WINDOW_SECONDS",
    "DEFAULT_PANEL_ITEM_ID",
    "DISPATCHER_STATE_SCHEMA_VERSION",
    "HIGH_PRIORITY_EVENT_NAMES",
    "REX_EVENT_SCHEMA_VERSION",
    "DispatcherBatchOutcome",
    "EventDispatchOutcome",
    "EventPriority",
    "McpEventRecord",
    "McpEventsRexDispatcher",
    "McpRexDispatchError",
    "McpRexDispatchMetrics",
    "PlannedPanelUpdate",
    "RexEvent",
    "RexEventKind",
    "RoutedServerEvent",
    "convert_mcp_event_to_rex_event",
    "default_dispatcher_state_dir",
    "inspect_dispatcher_state",
    "redact_rex_mapping",
    "redact_rex_text",
    "run_bounded_dispatch",
    "run_bounded_dispatch_async",
]

REX_EVENT_SCHEMA_VERSION: Final[str] = "synth.mcp-rex-event.v1"
DISPATCHER_STATE_SCHEMA_VERSION: Final[str] = "synth.mcp-rex-dispatcher-state.v1"
DEFAULT_PANEL_ITEM_ID: Final[str] = "mcp-events-feed"
DEFAULT_COALESCE_WINDOW_SECONDS: Final[float] = LIMITS.mcp_event_coalesce_seconds
MAX_DEDUP_KEYS: Final[int] = LIMITS.mcp_event_dedup_keys
MAX_SEQ_MAP_ENTRIES: Final[int] = LIMITS.mcp_event_sequences
MAX_RECENT_PANEL_ENTRIES: Final[int] = LIMITS.mcp_event_recent_rows
STATE_FILE_MODE: Final[int] = 0o600
_MAX_STATE_FILE_BYTES: Final[int] = LIMITS.mcp_event_state_bytes
_ID_SAFE_RE: Final = re.compile(r"[^A-Za-z0-9._:@/-]+")
_JSON_SENSITIVE_PAIR_RE: Final = re.compile(
    r'(?i)"([A-Za-z0-9_-]*(?:token|secret|password|passwd|api[_-]?key|apikey|authorization|'
    r'cookie|credential|bearer|private[_-]?key|clipboard|transcript|evidence|selection|provider_data)'
    r'[A-Za-z0-9_-]*)"\s*:\s*(?:"(?:\\.|[^"\\])*"|[^,}\]]+)'
)

HIGH_PRIORITY_EVENT_NAMES: Final[frozenset[str]] = frozenset(
    {
        "kickoff",
        "draft_ready",
        "milestone.kickoff",
        "milestone.draft_ready",
        "question",
        "question.pending",
        "approval.requested",
    }
)

_LIVE_CARD_VIEWER_SCRIPT: Final[str] = (
    "import pathlib, sys\n"
    "card_path = pathlib.Path(sys.argv[1])\n"
    "def render() -> None:\n"
    "    try:\n"
    "        text = card_path.read_text(encoding='utf-8')\n"
    "    except OSError:\n"
    "        return\n"
    "    sys.stdout.write('\\x1b[2J\\x1b[H' + text + '\\n')\n"
    "    sys.stdout.flush()\n"
    "render()\n"
    "for _line in sys.stdin:\n"
    "    render()\n"
)


# ---------------------------------------------------------------- enums & errors


class RexEventKind(StrEnum):
    """Typed local Rex event kinds bridged from SEP-3415 MCP events."""

    MCP_EVENT = "mcp.event"
    MCP_MILESTONE = "mcp.milestone"
    MCP_QUESTION = "mcp.question"
    MCP_HEALTH_CHANGE = "mcp.health_change"


class EventPriority(StrEnum):
    """Scheduling and coalescing priority for incoming MCP events."""

    HIGH = "high"
    NORMAL = "normal"


class McpRexDispatchError(RuntimeError):
    """Raised when a crash-safe MCP -> Rex dispatch fails before SEP-3415 ack."""

    def __init__(self, detail: str, *, code: str = "mcp_rex_dispatch_failed") -> None:
        self.code = code
        self.detail = redact_rex_text(detail)[0]
        super().__init__(f"{self.code}: {self.detail}")


# ---------------------------------------------------------------- redaction helpers


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def redact_rex_text(text: str) -> tuple[str, tuple[str, ...]]:
    """Apply layered MCP-host, core-secret, and Rex-hook redaction to text."""
    raw = str(text)
    scrubbed_json = _JSON_SENSITIVE_PAIR_RE.sub(lambda m: f'"{m.group(1)}":"[REDACTED]"', raw)
    step1 = _bridge_redact_text(scrubbed_json)
    step2, hook_kinds = _hook_redact_text(step1)
    kinds: list[str] = list(hook_kinds)
    if (step1 != scrubbed_json or scrubbed_json != raw) and "secret" not in kinds:
        kinds.append("secret")
    return sanitize_text(step2), tuple(dict.fromkeys(kinds))


def redact_rex_mapping(
    data: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
    """Omit sensitive keys and scrub secret-shaped substrings across nested mappings."""
    safe_map, omitted, hook_secrets = _hook_redact_mapping(data)
    all_secrets: list[str] = list(hook_secrets)

    def _deep_bridge_scrub(value: Any) -> Any:
        if isinstance(value, str):
            cleaned, kinds = redact_rex_text(value)
            all_secrets.extend(kinds)
            return cleaned
        if isinstance(value, Mapping):
            return {str(k): _deep_bridge_scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_deep_bridge_scrub(item) for item in value]
        return value

    scrubbed = _deep_bridge_scrub(safe_map)
    assert isinstance(scrubbed, dict)
    return scrubbed, omitted, tuple(dict.fromkeys(all_secrets))


def _sanitize_local_id(raw: str, *, fallback: str = "ev") -> str:
    cleaned = _ID_SAFE_RE.sub("_", raw.strip()).strip("_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{fallback}_{cleaned}" if cleaned else fallback
    if len(cleaned) <= 128:
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{cleaned[:LIMITS.mcp_event_key_chars]}_{digest}"


def _atomic_write_private_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp"
    payload = text.encode("utf-8")
    fd: int | None = None
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, STATE_FILE_MODE)
        os.fchmod(fd, STATE_FILE_MODE)
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp_path, path)
        os.chmod(path, STATE_FILE_MODE)
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise McpRexDispatchError(
            f"failed to atomically persist {path.name}: {exc}", code="state_io_error"
        ) from exc


# ---------------------------------------------------------------- event & metric models


@dataclass(frozen=True, slots=True)
class McpEventRecord:
    """Typed SEP-3415 event record interoperable with `synth_code.mcp_host.events.McpEvent`."""

    server: str
    event_id: str
    kind: str = McpEventKind.EVENTS_EVENT.value
    method: str = "notifications/events/event"
    event_name: str | None = None
    subscription_id: str | None = None
    cursor: str | None = None
    truncated: bool | None = None
    resource_uri: str | None = None
    level: str | None = None
    summary: str | None = None
    payload: Mapping[str, Any] | None = None
    observed_at_ms: int = 0

    @classmethod
    def from_mcp_event(cls, event: McpEvent) -> McpEventRecord:
        return cls(
            server=event.server,
            event_id=event.event_id,
            kind=event.kind,
            method=event.method,
            event_name=event.event_name,
            subscription_id=event.subscription_id,
            cursor=event.cursor,
            truncated=event.truncated,
            resource_uri=event.resource_uri,
            level=event.level,
            summary=event.summary,
            payload=dict(event.payload) if isinstance(event.payload, Mapping) else None,
            observed_at_ms=event.observed_at_ms,
        )

    def to_mcp_event(self) -> McpEvent:
        return McpEvent(
            server=self.server,
            event_id=self.event_id,
            kind=self.kind,
            method=self.method,
            event_name=self.event_name,
            subscription_id=self.subscription_id,
            cursor=self.cursor,
            truncated=self.truncated,
            resource_uri=self.resource_uri,
            level=self.level,
            summary=self.summary,
            payload=dict(self.payload) if isinstance(self.payload, Mapping) else None,
            observed_at_ms=self.observed_at_ms,
        )


@dataclass(frozen=True, slots=True)
class RoutedServerEvent:
    """SEP-3415 event annotated with multi-server routing & optional milestone bridge context."""

    server: str
    subscription_id: str
    event: McpEvent | McpEventRecord
    bridge_result: BridgeEventResult | None = None
    cursor: str | None = None
    health_status: str | None = None
    priority: EventPriority | None = None

    def as_mcp_event(self) -> McpEvent:
        base = self.event.to_mcp_event() if isinstance(self.event, McpEventRecord) else self.event
        if base.subscription_id == self.subscription_id and (
            self.cursor is None or base.cursor == self.cursor
        ):
            return base
        return McpEvent(
            server=self.server or base.server,
            event_id=base.event_id,
            kind=base.kind,
            method=base.method,
            event_name=base.event_name,
            subscription_id=self.subscription_id or base.subscription_id,
            cursor=self.cursor if self.cursor is not None else base.cursor,
            truncated=base.truncated,
            resource_uri=base.resource_uri,
            level=base.level,
            summary=base.summary,
            payload=dict(base.payload) if isinstance(base.payload, Mapping) else None,
            observed_at_ms=base.observed_at_ms,
        )


@dataclass(frozen=True, slots=True)
class RexEvent:
    """Versioned, strictly redacted local Rex event envelope derived from an MCP event."""

    event_id: str
    source_event_id: str
    seq: int
    kind: RexEventKind
    local_kind: LocalEventKind
    server: str
    subscription_id: str
    event_name: str | None
    cursor: str | None
    project_id: str
    run_id: str
    generation: int
    emitted_ts: float
    priority: EventPriority
    summary: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    omitted_fields: tuple[str, ...] = ()
    secret_redactions: tuple[str, ...] = ()
    coalesced_count: int = 0
    schema_version: str = REX_EVENT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", copy.deepcopy(dict(self.payload)))

    def to_local_session_event(self) -> LocalSessionEvent:
        """Convert into a `LocalSessionEvent` accepted by `RexEventHookEngine`."""
        local_payload: dict[str, Any] = {
            "mcp_schema_version": self.schema_version,
            "mcp_kind": self.kind.value,
            "mcp_server": self.server,
            "mcp_subscription_id": self.subscription_id,
            "mcp_source_event_id": self.source_event_id,
            "mcp_event_name": self.event_name,
            "mcp_cursor": self.cursor,
            "mcp_priority": self.priority.value,
            "coalesced_count": self.coalesced_count,
            "data": copy.deepcopy(dict(self.payload)),
        }
        return LocalSessionEvent(
            event_id=self.event_id,
            seq=self.seq,
            kind=self.local_kind,
            project_id=self.project_id,
            run_id=self.run_id,
            generation=self.generation,
            emitted_ts=self.emitted_ts,
            summary=self.summary,
            payload=local_payload,
        )

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_summary, s_kinds = redact_rex_text(self.summary)
        safe_payload, omitted, p_kinds = redact_rex_mapping(self.payload)
        all_omitted = tuple(dict.fromkeys([*self.omitted_fields, *omitted]))
        all_secrets = tuple(dict.fromkeys([*self.secret_redactions, *s_kinds, *p_kinds]))
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "source_event_id": redact_rex_text(self.source_event_id)[0],
            "seq": self.seq,
            "kind": self.kind.value,
            "local_kind": self.local_kind.value,
            "server": redact_rex_text(self.server)[0],
            "subscription_id": redact_rex_text(self.subscription_id)[0],
            "event_name": redact_rex_text(self.event_name)[0] if self.event_name else None,
            "cursor": redact_rex_text(self.cursor)[0] if self.cursor else None,
            "project_id": self.project_id,
            "run_id": self.run_id,
            "generation": self.generation,
            "emitted_ts": self.emitted_ts,
            "priority": self.priority.value,
            "summary": safe_summary,
            "payload": safe_payload,
            "omitted_fields": list(all_omitted),
            "secret_redactions": list(all_secrets),
            "coalesced_count": self.coalesced_count,
        }

    def to_dict(self, *, redact: bool = True) -> dict[str, Any]:
        # Strictly redacted by default; RexEvent already stores redacted payload/summary.
        if redact:
            return self.to_redacted_dict()
        return self.to_redacted_dict()


@dataclass(slots=True)
class McpRexDispatchMetrics:
    """Structured runtime metrics tracked by `McpEventsRexDispatcher`."""

    events_received: int = 0
    events_dispatched: int = 0
    events_coalesced: int = 0
    events_deduped: int = 0
    events_acked: int = 0
    hook_failures: int = 0
    hook_refusals: int = 0
    panel_updates: int = 0
    milestones_accepted: int = 0
    milestones_duplicate: int = 0
    milestones_rejected: int = 0
    last_cursor_by_server: dict[str, str | None] = field(default_factory=dict)
    degraded_reason: str | None = None

    def to_redacted_dict(self) -> dict[str, Any]:
        safe_cursors = {
            redact_rex_text(srv)[0]: (redact_rex_text(cur)[0] if cur is not None else None)
            for srv, cur in sorted(self.last_cursor_by_server.items())
        }
        return {
            "events_received": self.events_received,
            "events_dispatched": self.events_dispatched,
            "events_coalesced": self.events_coalesced,
            "events_deduped": self.events_deduped,
            "events_acked": self.events_acked,
            "hook_failures": self.hook_failures,
            "hook_refusals": self.hook_refusals,
            "panel_updates": self.panel_updates,
            "milestones_accepted": self.milestones_accepted,
            "milestones_duplicate": self.milestones_duplicate,
            "milestones_rejected": self.milestones_rejected,
            "last_cursor_by_server": safe_cursors,
            "degraded_reason": (
                redact_rex_text(self.degraded_reason)[0] if self.degraded_reason else None
            ),
        }


@dataclass(frozen=True, slots=True)
class PlannedPanelUpdate:
    """Trace of a floating Rex card creation/update (or dry-run plan)."""

    session_id: str | None
    panel_label: str
    action: Literal["open", "update", "fallback_text", "noop"]
    panel_kind: PanelKind
    card_text: str
    event_count: int
    block_id: str | None = None
    layer_id: str | None = None
    fallback_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "panel_label": self.panel_label,
            "action": self.action,
            "panel_kind": self.panel_kind.value,
            "card_text": redact_rex_text(self.card_text)[0],
            "event_count": self.event_count,
            "block_id": self.block_id,
            "layer_id": self.layer_id,
            "fallback_mode": self.fallback_mode,
        }


@dataclass(frozen=True, slots=True)
class EventDispatchOutcome:
    """Structured outcome of dispatching one SEP-3415 event through `McpEventsRexDispatcher`."""

    source_key: EventTrackingKey
    rex_event: RexEvent
    status: Literal["dispatched", "coalesced", "deduped", "dry_run", "failed"]
    dry_run: bool
    acked: bool
    bridge_result: BridgeEventResult | None = None
    hook_trace: DispatchTrace | None = None
    panel_update: PlannedPanelUpdate | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_key": list(self.source_key),
            "rex_event": self.rex_event.to_redacted_dict(),
            "status": self.status,
            "dry_run": self.dry_run,
            "acked": self.acked,
            "bridge_result": self.bridge_result.to_dict() if self.bridge_result else None,
            "hook_trace": self.hook_trace.to_dict() if self.hook_trace else None,
            "panel_update": self.panel_update.to_dict() if self.panel_update else None,
            "error": redact_rex_text(self.error)[0] if self.error else None,
        }


@dataclass(slots=True)
class DispatcherBatchOutcome:
    """Aggregated outcome of one poll, stream, batch, or multi-server fan-in dispatch."""

    dry_run: bool
    outcomes: list[EventDispatchOutcome] = field(default_factory=list)
    fan_in_outcome: FanInOutcome | None = None
    metrics_snapshot: dict[str, Any] = field(default_factory=dict)
    planned_panel_updates: list[PlannedPanelUpdate] = field(default_factory=list)
    traces: list[DispatchTrace] = field(default_factory=list)
    gaps: list[GapResyncRequired] = field(default_factory=list)
    terminated: dict[str, dict[str, Any]] = field(default_factory=dict)
    mode_switches: dict[str, list[str]] = field(default_factory=dict)

    @property
    def dispatched_count(self) -> int:
        return sum(1 for item in self.outcomes if item.status in {"dispatched", "dry_run"})

    @property
    def coalesced_count(self) -> int:
        return sum(1 for item in self.outcomes if item.status == "coalesced")

    @property
    def deduped_count(self) -> int:
        return sum(1 for item in self.outcomes if item.status == "deduped")

    @property
    def acked_count(self) -> int:
        return sum(1 for item in self.outcomes if item.acked)


# ---------------------------------------------------------------- event conversion


def _extract_event_data(event: McpEvent) -> Mapping[str, Any]:
    if not isinstance(event.payload, Mapping):
        return {}
    nested = event.payload.get("data")
    if isinstance(nested, Mapping):
        return nested
    return event.payload


def _classify_event(
    event: McpEvent,
    *,
    bridge_result: BridgeEventResult | None = None,
    explicit_kind: RexEventKind | None = None,
    explicit_priority: EventPriority | None = None,
) -> tuple[RexEventKind, LocalEventKind, EventPriority]:
    if explicit_kind is not None:
        kind = explicit_kind
    elif event.kind in (
        McpEventKind.EVENTS_TRUNCATED.value,
        McpEventKind.EVENTS_TERMINATED.value,
        McpEventKind.EVENTS_LIST_CHANGED.value,
    ) or event.truncated is True:
        kind = RexEventKind.MCP_HEALTH_CHANGE
    else:
        data = _extract_event_data(event)
        ev_name = (event.event_name or "").strip().lower()
        data_kind = str(data.get("kind") or "").strip().lower()
        if (
            (bridge_result is not None and bridge_result.status in {"accepted", "duplicate"})
            or ev_name in {"kickoff", "draft_ready", "milestone.kickoff", "milestone.draft_ready"}
            or ev_name.startswith("milestone.")
            or data_kind in {"kickoff", "draft_ready"}
        ):
            kind = RexEventKind.MCP_MILESTONE
        elif (
            ev_name in {"question", "question.pending", "approval.requested"}
            or ev_name.startswith("question.")
            or ev_name.endswith(".question")
            or "question" in data
            or "choices" in data
        ):
            kind = RexEventKind.MCP_QUESTION
        else:
            kind = RexEventKind.MCP_EVENT

    if kind is RexEventKind.MCP_QUESTION:
        local_kind = LocalEventKind.QUESTION_PENDING
    elif kind is RexEventKind.MCP_HEALTH_CHANGE:
        local_kind = LocalEventKind.RECONNECTED
    else:
        local_kind = LocalEventKind.JOB_STATUS

    if explicit_priority is not None:
        priority = explicit_priority
    elif (
        kind in (RexEventKind.MCP_MILESTONE, RexEventKind.MCP_QUESTION)
        or (
            kind is RexEventKind.MCP_HEALTH_CHANGE
            and event.kind
            in (
                McpEventKind.EVENTS_TRUNCATED.value,
                McpEventKind.EVENTS_TERMINATED.value,
            )
        )
        or (event.event_name or "").strip().lower() in HIGH_PRIORITY_EVENT_NAMES
    ):
        priority = EventPriority.HIGH
    else:
        priority = EventPriority.NORMAL

    return kind, local_kind, priority


def _build_redacted_summary(
    event: McpEvent,
    kind: RexEventKind,
    safe_data: Mapping[str, Any],
    *,
    coalesced_count: int = 0,
) -> tuple[str, tuple[str, ...]]:
    label = event.event_name or event.kind or kind.value
    detail_parts: list[str] = []
    for candidate_key in ("status", "stage", "phase", "message", "summary", "prompt", "title", "reason"):
        val = safe_data.get(candidate_key)
        if isinstance(val, str) and val.strip():
            detail_parts.append(val.strip())
            break
    if not detail_parts and safe_data:
        compact_pairs: list[str] = []
        for key in sorted(safe_data):
            if key in {"name", "timestamp", "host_event_id"}:
                continue
            val = safe_data[key]
            if isinstance(val, (str, int, float, bool)):
                compact_pairs.append(f"{key}={val}")
            if len(compact_pairs) >= 4:
                break
        if compact_pairs:
            detail_parts.append(", ".join(compact_pairs))
    if not detail_parts and event.summary:
        # Scrub any raw JSON-quoted sensitive keys from event.summary before fallback use.
        detail_parts.append(event.summary)

    raw_text = f"[{event.server}] {label}"
    if detail_parts:
        raw_text = f"{raw_text}: {detail_parts[0]}"
    if coalesced_count > 0:
        raw_text = f"{raw_text} (+{coalesced_count} coalesced)"

    cleaned, secret_kinds = redact_rex_text(raw_text)
    max_chars = LIMITS.mcp_event_summary_chars_max
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1] + "…"
    return cleaned, secret_kinds


def convert_mcp_event_to_rex_event(
    event: McpEvent | McpEventRecord | RoutedServerEvent,
    *,
    seq: int,
    project_id: str = "default",
    run_id: str = "mcp-events",
    generation: int = 1,
    subscription_id: str | None = None,
    bridge_result: BridgeEventResult | None = None,
    explicit_kind: RexEventKind | None = None,
    explicit_priority: EventPriority | None = None,
    coalesced_count: int = 0,
    now_ts: float | None = None,
) -> RexEvent:
    """Convert an incoming SEP-3415 event into a strictly redacted, versioned `RexEvent`."""
    routed_priority: EventPriority | None = explicit_priority
    routed_bridge = bridge_result
    if isinstance(event, RoutedServerEvent):
        mcp_ev = event.as_mcp_event()
        if routed_bridge is None:
            routed_bridge = event.bridge_result
        if routed_priority is None:
            routed_priority = event.priority
        sub_id = subscription_id or event.subscription_id or mcp_ev.subscription_id or "direct"
    elif isinstance(event, McpEventRecord):
        mcp_ev = event.to_mcp_event()
        sub_id = subscription_id or mcp_ev.subscription_id or "direct"
    elif isinstance(event, McpEvent):
        mcp_ev = event
        sub_id = subscription_id or mcp_ev.subscription_id or "direct"
    else:
        raise TypeError(f"Expected McpEvent, McpEventRecord, or RoutedServerEvent; got {type(event).__name__}")

    kind, local_kind, priority = _classify_event(
        mcp_ev,
        bridge_result=routed_bridge,
        explicit_kind=explicit_kind,
        explicit_priority=routed_priority,
    )

    raw_data = _extract_event_data(mcp_ev)
    safe_data, omitted_fields, payload_secrets = redact_rex_mapping(raw_data)
    if routed_bridge is not None:
        safe_data["milestone_status"] = routed_bridge.status
        if routed_bridge.wake_intent_id:
            safe_data["wake_intent_id"] = routed_bridge.wake_intent_id
        if routed_bridge.reason_code:
            safe_data["milestone_reason_code"] = routed_bridge.reason_code

    summary, summary_secrets = _build_redacted_summary(
        mcp_ev,
        kind,
        safe_data,
        coalesced_count=coalesced_count,
    )
    all_secrets = tuple(dict.fromkeys([*payload_secrets, *summary_secrets]))

    emitted_ts = (
        float(now_ts)
        if now_ts is not None
        else (mcp_ev.observed_at_ms / 1000.0 if mcp_ev.observed_at_ms > 0 else time.time())
    )
    if not math.isfinite(emitted_ts) or emitted_ts < 0.0:
        emitted_ts = time.time()

    scoped_event_id = _sanitize_local_id(
        f"mcp:{mcp_ev.server}:{sub_id}:{mcp_ev.event_id}",
        fallback="mcp",
    )
    safe_server = redact_rex_text(mcp_ev.server)[0]
    safe_sub = redact_rex_text(sub_id)[0]
    safe_name = redact_rex_text(mcp_ev.event_name)[0] if mcp_ev.event_name else None
    safe_cursor = redact_rex_text(mcp_ev.cursor)[0] if mcp_ev.cursor else None

    return RexEvent(
        event_id=scoped_event_id,
        source_event_id=mcp_ev.event_id,
        seq=seq,
        kind=kind,
        local_kind=local_kind,
        server=safe_server,
        subscription_id=safe_sub,
        event_name=safe_name,
        cursor=safe_cursor,
        project_id=_sanitize_local_id(project_id, fallback="proj"),
        run_id=_sanitize_local_id(run_id, fallback="run"),
        generation=max(0, int(generation)),
        emitted_ts=emitted_ts,
        priority=priority,
        summary=summary,
        payload=safe_data,
        omitted_fields=omitted_fields,
        secret_redactions=all_secrets,
        coalesced_count=max(0, int(coalesced_count)),
    )


# ---------------------------------------------------------------- durable 0o600 dispatcher state


@dataclass
class _DispatcherPersistentState:
    schema_version: str = DISPATCHER_STATE_SCHEMA_VERSION
    next_seq: int = 1
    event_seq_map: dict[str, int] = field(default_factory=dict)
    completed_keys: list[str] = field(default_factory=list)
    last_cursor_by_server: dict[str, str | None] = field(default_factory=dict)
    panel_block_id: str | None = None
    panel_layer_id: str | None = None
    panel_label: str | None = None
    panel_revision: int = 0
    recent_panel_lines: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "next_seq": self.next_seq,
            "event_seq_map": dict(self.event_seq_map),
            "completed_keys": list(self.completed_keys[-MAX_DEDUP_KEYS:]),
            "last_cursor_by_server": dict(self.last_cursor_by_server),
            "panel_block_id": self.panel_block_id,
            "panel_layer_id": self.panel_layer_id,
            "panel_label": self.panel_label,
            "panel_revision": self.panel_revision,
            "recent_panel_lines": list(self.recent_panel_lines[-MAX_RECENT_PANEL_ENTRIES:]),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _DispatcherPersistentState:
        version = raw.get("schema_version")
        if version != DISPATCHER_STATE_SCHEMA_VERSION:
            raise McpRexDispatchError(
                f"unsupported dispatcher state version {version!r}",
                code="state_version_mismatch",
            )
        seq_map_raw = raw.get("event_seq_map")
        seq_map = (
            {str(k): int(v) for k, v in seq_map_raw.items()}
            if isinstance(seq_map_raw, Mapping)
            else {}
        )
        completed_raw = raw.get("completed_keys")
        completed = (
            [str(k) for k in completed_raw][-MAX_DEDUP_KEYS:]
            if isinstance(completed_raw, list)
            else []
        )
        cursors_raw = raw.get("last_cursor_by_server")
        cursors = (
            {str(k): (str(v) if v is not None else None) for k, v in cursors_raw.items()}
            if isinstance(cursors_raw, Mapping)
            else {}
        )
        lines_raw = raw.get("recent_panel_lines")
        lines = (
            [redact_rex_text(str(item))[0] for item in lines_raw][-MAX_RECENT_PANEL_ENTRIES:]
            if isinstance(lines_raw, list)
            else []
        )
        return cls(
            schema_version=DISPATCHER_STATE_SCHEMA_VERSION,
            next_seq=max(1, int(raw.get("next_seq", 1))),
            event_seq_map=seq_map,
            completed_keys=completed,
            last_cursor_by_server=cursors,
            panel_block_id=str(raw["panel_block_id"]) if raw.get("panel_block_id") else None,
            panel_layer_id=str(raw["panel_layer_id"]) if raw.get("panel_layer_id") else None,
            panel_label=str(raw["panel_label"]) if raw.get("panel_label") else None,
            panel_revision=max(0, int(raw.get("panel_revision", 0))),
            recent_panel_lines=lines,
        )


class _DispatcherStateStore:
    """Atomic `0o600` JSON store for exact-once dispatcher dedup & cursor metadata."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> _DispatcherPersistentState:
        if not self.path.exists():
            return _DispatcherPersistentState()
        if self.path.is_symlink():
            raise McpRexDispatchError(
                f"refusing to read symlink state store {self.path}",
                code="state_symlink_refused",
            )
        try:
            st = self.path.lstat()
            if st.st_size > _MAX_STATE_FILE_BYTES:
                raise McpRexDispatchError("dispatcher state store exceeds size limit", code="state_too_large")
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
        except McpRexDispatchError:
            raise
        except (OSError, ValueError) as exc:
            raise McpRexDispatchError(f"failed to load dispatcher state: {exc}", code="state_io_error") from exc
        if not isinstance(parsed, Mapping):
            raise McpRexDispatchError("dispatcher state store root must be a JSON object", code="state_corrupt")
        return _DispatcherPersistentState.from_dict(parsed)

    def save(self, state: _DispatcherPersistentState) -> None:
        if self.path.is_symlink():
            raise McpRexDispatchError(
                f"refusing to overwrite symlink state store {self.path}",
                code="state_symlink_refused",
            )
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
        _atomic_write_private_text(self.path, payload)


# ---------------------------------------------------------------- dispatcher


def _tracking_key_str(key: EventTrackingKey) -> str:
    return f"{key[0]}|{key[1]}|{key[2]}"


class McpEventsRexDispatcher:
    """Crash-safe dispatcher bridging SEP-3415 MCP events into Rex hooks and floating cards."""

    def __init__(
        self,
        *,
        hook_engine: RexEventHookEngine,
        home: Home | None = None,
        hub: MultiServerEventHub | None = None,
        milestone_bridge: McpMilestoneBridge | None = None,
        panel_controller: GlyphFloatingPanelController | None = None,
        rex_session_id: str | None = None,
        state_dir: Path | str | None = None,
        workspace_id: str = "synth-code",
        project_id: str = "default",
        run_id: str = "mcp-events",
        generation: int = 1,
        panel_item_id: str = DEFAULT_PANEL_ITEM_ID,
        panel_bounds: Bounds | Sequence[float] | Mapping[str, float] = DEFAULT_GLYPH_PANEL_BOUNDS,
        coalesce_window_seconds: float = DEFAULT_COALESCE_WINDOW_SECONDS,
        max_normal_per_burst_key: int = 1,
        dry_run: bool = False,
        retry_on_hook_failure: bool = True,
        clock: Callable[[], float] | None = None,
        panel_command_factory: Callable[[Path], Sequence[str]] | None = None,
        call_timeout: float = LIMITS.mcp_call_timeout_seconds,
    ) -> None:
        self.hook_engine = hook_engine
        self.home = home if home is not None else (hub.home if hub is not None else None)
        self.hub = hub
        self.milestone_bridge = (
            milestone_bridge
            if milestone_bridge is not None
            else (hub.bridge if hub is not None else None)
        )
        self.panel_controller = panel_controller
        self.rex_session_id = rex_session_id
        self.workspace_id = _sanitize_local_id(workspace_id, fallback="ws")
        self.project_id = _sanitize_local_id(project_id, fallback="proj")
        self.run_id = _sanitize_local_id(run_id, fallback="run")
        self.generation = max(0, int(generation))
        self.panel_item_id = _sanitize_local_id(panel_item_id, fallback="mcp-feed")
        self.panel_bounds = Bounds.from_any(panel_bounds)
        self.coalesce_window_seconds = max(0.0, float(coalesce_window_seconds))
        self.max_normal_per_burst_key = max(1, int(max_normal_per_burst_key))
        self.dry_run = bool(dry_run)
        self.retry_on_hook_failure = bool(retry_on_hook_failure)
        self._clock = clock or time.monotonic
        self._panel_command_factory = panel_command_factory
        self.call_timeout = float(call_timeout)

        resolved_state_dir: Path | None = None
        if state_dir is not None:
            resolved_state_dir = Path(state_dir)
        elif self.home is not None:
            resolved_state_dir = self.home.state / "mcp_rex_dispatcher"
        elif hook_engine.state_path is not None:
            resolved_state_dir = hook_engine.state_path.parent / "mcp_rex_dispatcher"
        self.state_dir = resolved_state_dir

        self._lock = threading.RLock()
        self._store = (
            _DispatcherStateStore(self.state_dir / "mcp_rex_dispatcher_state.json")
            if self.state_dir is not None
            else None
        )
        self._state = self._store.load() if self._store is not None else _DispatcherPersistentState()
        self._sync_initial_seq_with_hooks()

        self.metrics = McpRexDispatchMetrics(
            last_cursor_by_server=dict(self._state.last_cursor_by_server),
        )
        self._coalesce_last_ts: dict[tuple[str, str], float] = {}
        self._panel_handle: GlyphPanelHandle | None = None
        self._last_card_text: str | None = None

    # -- properties & state helpers

    @property
    def card_file_path(self) -> Path | None:
        if self.state_dir is None:
            return None
        return self.state_dir / f"{self.panel_item_id}.card.txt"

    @property
    def panel_handle(self) -> GlyphPanelHandle | None:
        with self._lock:
            return self._panel_handle

    @property
    def last_card_text(self) -> str | None:
        with self._lock:
            return self._last_card_text

    def _sync_initial_seq_with_hooks(self) -> None:
        max_hook_seq = 0
        for hook_id in self.hook_engine.registered_hook_ids:
            try:
                snap = self.hook_engine.get_cursor(hook_id)
            except HookNotFoundError:
                continue
            max_hook_seq = max(max_hook_seq, snap.committed_seq)
        if self._state.next_seq <= max_hook_seq:
            self._state.next_seq = max_hook_seq + 1

    def _persist_state(self) -> None:
        if self._store is not None:
            self._store.save(self._state)

    def _allocate_seq(self, key: EventTrackingKey, *, persist: bool) -> int:
        key_s = _tracking_key_str(key)
        existing = self._state.event_seq_map.get(key_s)
        if existing is not None:
            return existing
        seq = self._state.next_seq
        self._state.next_seq += 1
        self._state.event_seq_map[key_s] = seq
        if len(self._state.event_seq_map) > MAX_SEQ_MAP_ENTRIES:
            overflow = len(self._state.event_seq_map) - MAX_SEQ_MAP_ENTRIES
            for old_key in list(self._state.event_seq_map.keys())[:overflow]:
                del self._state.event_seq_map[old_key]
        if persist:
            self._persist_state()
        return seq

    def _is_completed(self, key: EventTrackingKey) -> bool:
        return _tracking_key_str(key) in self._state.completed_keys

    def _mark_completed(
        self,
        keys: Sequence[EventTrackingKey],
        *,
        server: str,
        cursor: str | None,
    ) -> None:
        for key in keys:
            key_s = _tracking_key_str(key)
            if key_s not in self._state.completed_keys:
                self._state.completed_keys.append(key_s)
        if len(self._state.completed_keys) > MAX_DEDUP_KEYS:
            overflow = len(self._state.completed_keys) - MAX_DEDUP_KEYS
            del self._state.completed_keys[:overflow]
        if cursor is not None:
            safe_cur = redact_rex_text(cursor)[0]
            self._state.last_cursor_by_server[server] = safe_cur
            self.metrics.last_cursor_by_server[server] = safe_cur
        self._persist_state()

    # -- status snapshot

    def status_snapshot(self) -> dict[str, Any]:
        """Return a strictly redacted operational snapshot safe for diagnostics and UI."""
        with self._lock:
            hub_health = self.hub.health().to_dict() if self.hub is not None else None
            panel_info: dict[str, Any] | None = None
            if self._panel_handle is not None:
                panel_info = {
                    "label": self._panel_handle.label,
                    "block_id": self._panel_handle.block_id,
                    "layer_id": self._panel_handle.layer_id,
                    "fallback_mode": self._panel_handle.fallback_mode.value,
                    "state": self._panel_handle.state.value,
                    "revision": self._state.panel_revision,
                }
            elif self._state.panel_label is not None:
                panel_info = {
                    "label": self._state.panel_label,
                    "block_id": self._state.panel_block_id,
                    "layer_id": self._state.panel_layer_id,
                    "fallback_mode": None,
                    "state": "persisted",
                    "revision": self._state.panel_revision,
                }
            return {
                "schema_version": REX_EVENT_SCHEMA_VERSION,
                "redacted": True,
                "dry_run": self.dry_run,
                "project_id": self.project_id,
                "run_id": self.run_id,
                "generation": self.generation,
                "metrics": self.metrics.to_redacted_dict(),
                "panel": panel_info,
                "recent_events": [redact_rex_text(line)[0] for line in self._state.recent_panel_lines],
                "registered_hooks": list(self.hook_engine.registered_hook_ids),
                "hub_health": hub_health,
                "generated_at": _utc_now(),
            }

    # -- floating card rendering & update

    def _build_panel_evidence(self, *, revision_num: int, card_payload: Any) -> EvidenceIdentity:
        return EvidenceIdentity(
            workspace_id=self.workspace_id,
            run_id=self.run_id,
            item_id=self.panel_item_id,
            revision=f"rev-{revision_num}",
            content_sha256=compute_content_sha256(card_payload),
            kind=PanelKind.COMPARISON,
        )

    def _render_card_for_event(
        self,
        rex_event: RexEvent,
        *,
        revision_num: int,
        recent_lines: Sequence[str],
        metrics_override: McpRexDispatchMetrics | None = None,
    ) -> tuple[EvidenceIdentity, ComparisonCard, str]:
        m = metrics_override or self.metrics
        safe_summary, _ = redact_rex_text(rex_event.summary)
        status_label = (
            "degraded"
            if m.degraded_reason
            else (
                "question_pending"
                if rex_event.kind is RexEventKind.MCP_QUESTION
                else (
                    "milestone"
                    if rex_event.kind is RexEventKind.MCP_MILESTONE
                    else "active"
                )
            )
        )
        card_payload = {
            "event_id": rex_event.event_id,
            "kind": rex_event.kind.value,
            "server": rex_event.server,
            "summary": safe_summary,
            "revision": revision_num,
            "recent": list(recent_lines),
        }
        evidence = self._build_panel_evidence(revision_num=revision_num, card_payload=card_payload)
        deltas = (
            MetricDelta(
                label="events_dispatched",
                baseline=max(0, m.events_dispatched - 1),
                candidate=m.events_dispatched,
                unit="events",
            ),
            MetricDelta(
                label="events_coalesced",
                baseline=0,
                candidate=m.events_coalesced,
                unit="events",
                higher_is_better=False,
            ),
            MetricDelta(
                label="milestones_accepted",
                baseline=0,
                candidate=m.milestones_accepted,
                unit="milestones",
            ),
        )
        card = ComparisonCard(
            evidence=evidence,
            title=f"MCP Events Feed ({rex_event.server})",
            baseline_label=f"prev rev-{max(0, revision_num - 1)}",
            candidate_label=f"{rex_event.kind.value} rev-{revision_num}",
            deltas=deltas,
            status=status_label,
        )
        base_text = render_comparison_card_text(card)
        feed_lines = [base_text, "", f"Latest ({rex_event.kind.value}): {safe_summary}"]
        if rex_event.kind is RexEventKind.MCP_QUESTION:
            prompt_text = str(rex_event.payload.get("prompt") or rex_event.payload.get("question") or safe_summary)
            raw_choices = rex_event.payload.get("choices")
            choices_list: list[QuestionChoice] = []
            if isinstance(raw_choices, Sequence) and not isinstance(raw_choices, (str, bytes)):
                for idx, item in enumerate(raw_choices[:LIMITS.mcp_event_choice_rows], start=1):
                    if isinstance(item, Mapping):
                        cid = _sanitize_local_id(str(item.get("id") or f"opt-{idx}"), fallback="opt")
                        lbl = redact_rex_text(str(item.get("label") or cid))[0]
                        detail = redact_rex_text(str(item.get("detail") or ""))[0]
                        choices_list.append(
                            QuestionChoice(
                                choice_id=cid,
                                label=lbl,
                                detail=detail,
                                recommended=bool(item.get("recommended", False)),
                            )
                        )
                    elif isinstance(item, str) and item.strip():
                        cid = _sanitize_local_id(f"opt-{idx}", fallback="opt")
                        choices_list.append(QuestionChoice(choice_id=cid, label=redact_rex_text(item)[0]))
            if choices_list:
                q_ev = EvidenceIdentity(
                    workspace_id=self.workspace_id,
                    run_id=self.run_id,
                    item_id=self.panel_item_id,
                    revision=f"rev-{revision_num}",
                    content_sha256=compute_content_sha256({"q": prompt_text, "rev": revision_num}),
                    kind=PanelKind.QUESTION,
                )
                q_card = QuestionCard(
                    evidence=q_ev,
                    title=f"MCP Question ({rex_event.server})",
                    prompt=redact_rex_text(prompt_text)[0],
                    choices=tuple(choices_list),
                )
                feed_lines.append("")
                feed_lines.append(render_question_card_text(q_card))

        if recent_lines:
            feed_lines.append("Recent MCP Events:")
            for entry in recent_lines[-MAX_RECENT_PANEL_ENTRIES:]:
                feed_lines.append(f"  * {redact_rex_text(entry)[0]}")
        if m.degraded_reason:
            feed_lines.append(f"Degraded: {redact_rex_text(m.degraded_reason)[0]}")

        final_text = redact_rex_text("\n".join(feed_lines))[0]
        return evidence, card, final_text

    def _build_viewer_command(self, card_file: Path) -> list[str]:
        if self._panel_command_factory is not None:
            return list(self._panel_command_factory(card_file))
        return [sys.executable, "-P", "-u", "-c", _LIVE_CARD_VIEWER_SCRIPT, str(card_file)]

    def _update_floating_panel(
        self,
        rex_event: RexEvent,
        *,
        dry_run: bool,
        sim_recent_lines: Sequence[str],
        sim_metrics: McpRexDispatchMetrics | None = None,
    ) -> PlannedPanelUpdate | None:
        if self.panel_controller is None or not self.rex_session_id:
            return None

        next_rev = self._state.panel_revision + 1
        evidence, card, card_text = self._render_card_for_event(
            rex_event,
            revision_num=next_rev,
            recent_lines=sim_recent_lines,
            metrics_override=sim_metrics,
        )
        label = build_glyph_panel_label(evidence)
        has_existing = (
            self._panel_handle is not None
            or self._state.panel_block_id is not None
        )

        if dry_run:
            return PlannedPanelUpdate(
                session_id=self.rex_session_id,
                panel_label=label,
                action="update" if has_existing else "open",
                panel_kind=PanelKind.COMPARISON,
                card_text=card_text,
                event_count=len(sim_recent_lines),
                block_id=(
                    self._panel_handle.block_id
                    if self._panel_handle is not None
                    else self._state.panel_block_id
                ),
                layer_id=(
                    self._panel_handle.layer_id
                    if self._panel_handle is not None
                    else self._state.panel_layer_id
                ),
                fallback_mode=(
                    self._panel_handle.fallback_mode.value
                    if self._panel_handle is not None
                    else None
                ),
            )

        card_file = self.card_file_path
        if card_file is None:
            raise McpRexDispatchError(
                "state_dir (or home/hook state_path) is required to back live Rex floating panel cards",
                code="missing_state_dir",
            )
        _atomic_write_private_text(card_file, card_text + "\n")

        # Check capability before target.resolve so servers without layers skip native RPCs cleanly.
        native_supported = True
        if self._panel_handle is None:
            try:
                self.panel_controller.layer_client.require_floating_layers_supported()
            except RexUnsupportedCapabilityError:
                native_supported = False

        # Try adopting an existing named floating panel block across dispatcher restarts.
        if self._panel_handle is None and native_supported:
            try:
                resolved = self.panel_controller.resolve_panel_by_label(self.rex_session_id, label)
                if resolved.block_id is not None:
                    self._panel_handle = GlyphPanelHandle(
                        session_id=self.rex_session_id,
                        evidence=evidence,
                        label=label,
                        bounds=self.panel_bounds,
                        idempotency_key=f"adopted:{label}",
                        fallback_mode=FallbackMode.NATIVE,
                        state=PanelState.FLOATING,
                        block_id=resolved.block_id,
                        layer_id=resolved.layer_id or self._state.panel_layer_id,
                        revision=next_rev,
                    )
            except RexTargetNotFoundError:
                self._state.panel_block_id = None
                self._state.panel_layer_id = None
            except (RexTransportError, RexClientError):
                raise
            except RexLayerError:
                self._state.panel_block_id = None
                self._state.panel_layer_id = None

        if self._panel_handle is None:
            handle = self.panel_controller.open_panel(
                self.rex_session_id,
                evidence,
                command=self._build_viewer_command(card_file),
                bounds=self.panel_bounds,
                operation_id=f"mcp-rex-feed:{self.run_id}:{self.panel_item_id}",
                focus=False,
                card=card,
            )
            self._panel_handle = handle
            self._state.panel_block_id = handle.block_id
            self._state.panel_layer_id = handle.layer_id
            self._state.panel_label = handle.label
            self._state.panel_revision = next_rev
            self._last_card_text = card_text
            self.metrics.panel_updates += 1
            self._persist_state()
            action: Literal["open", "update", "fallback_text", "noop"] = (
                "open" if handle.is_native else "fallback_text"
            )
            return PlannedPanelUpdate(
                session_id=self.rex_session_id,
                panel_label=handle.label,
                action=action,
                panel_kind=PanelKind.COMPARISON,
                card_text=card_text,
                event_count=len(sim_recent_lines),
                block_id=handle.block_id,
                layer_id=handle.layer_id,
                fallback_mode=handle.fallback_mode.value,
            )

        # Reuse existing floating panel without creating a second panel.
        handle = self._panel_handle
        if handle.is_native and handle.block_id is not None:
            caller = self.panel_controller._effective_ops_caller()
            terminal_write(
                self.rex_session_id,
                handle.block_id,
                "refresh\n",
                server=self.panel_controller._server,
                client=self.panel_controller._client_id,
                caller=caller,
                timeout=self.panel_controller._timeout_seconds,
            )
            self._panel_handle = replace(handle, evidence=evidence, revision=next_rev)
            self._state.panel_block_id = handle.block_id
            self._state.panel_layer_id = handle.layer_id
            self._state.panel_label = handle.label
            self._state.panel_revision = next_rev
            self._last_card_text = card_text
            self.metrics.panel_updates += 1
            self._persist_state()
            return PlannedPanelUpdate(
                session_id=self.rex_session_id,
                panel_label=handle.label,
                action="update",
                panel_kind=PanelKind.COMPARISON,
                card_text=card_text,
                event_count=len(sim_recent_lines),
                block_id=handle.block_id,
                layer_id=handle.layer_id,
                fallback_mode=FallbackMode.NATIVE.value,
            )

        # Plain-text fallback mode: card_file already updated cleanly.
        self._panel_handle = replace(
            handle,
            evidence=evidence,
            fallback_text=card_text,
            revision=next_rev,
        )
        self._state.panel_revision = next_rev
        self._last_card_text = card_text
        self.metrics.panel_updates += 1
        self._persist_state()
        return PlannedPanelUpdate(
            session_id=self.rex_session_id,
            panel_label=handle.label,
            action="fallback_text",
            panel_kind=PanelKind.COMPARISON,
            card_text=card_text,
            event_count=len(sim_recent_lines),
            block_id=None,
            layer_id=None,
            fallback_mode=FallbackMode.TEXT.value,
        )

    # -- core dispatch (single & batch)

    def _ack_if_needed(
        self,
        subscription_id: str | None,
        event_ids: Sequence[str],
        *,
        server: str,
        defer_commit: bool,
        dry_run: bool,
    ) -> tuple[bool, str | None]:
        if dry_run or not defer_commit or self.home is None or not subscription_id:
            return False, None
        clean_ids = [eid for eid in event_ids if eid]
        updated, acked = ack_subscription(self.home, subscription_id, event_ids=clean_ids)
        self.metrics.events_acked += acked
        if updated.cursor is not None:
            safe_cur = redact_rex_text(updated.cursor)[0]
            self._state.last_cursor_by_server[server] = safe_cur
            self.metrics.last_cursor_by_server[server] = safe_cur
            self._persist_state()
        return True, updated.cursor

    def dispatch_event(
        self,
        event: McpEvent | McpEventRecord | RoutedServerEvent,
        *,
        subscription_id: str | None = None,
        defer_commit: bool = False,
        dry_run: bool | None = None,
        before_ack: Callable[[RexEvent], None] | None = None,
        user_gesture_token: str | None = None,
        raise_on_failure: bool = True,
        coalesced_count: int = 0,
        coalesced_keys: Sequence[EventTrackingKey] = (),
        coalesced_event_ids: Sequence[str] = (),
        run_milestone_bridge: bool = True,
    ) -> EventDispatchOutcome:
        """Dispatch one SEP-3415 event with exact-once crash-safe ordering before ack."""
        effective_dry_run = self.dry_run if dry_run is None else bool(dry_run)
        routed_bridge: BridgeEventResult | None = None
        if isinstance(event, RoutedServerEvent):
            mcp_ev = event.as_mcp_event()
            routed_bridge = event.bridge_result
            sub_id = subscription_id or event.subscription_id or mcp_ev.subscription_id or "direct"
        elif isinstance(event, McpEventRecord):
            mcp_ev = event.to_mcp_event()
            sub_id = subscription_id or mcp_ev.subscription_id or "direct"
        elif isinstance(event, McpEvent):
            mcp_ev = event
            sub_id = subscription_id or mcp_ev.subscription_id or "direct"
        else:
            raise TypeError(f"Expected McpEvent, McpEventRecord, or RoutedServerEvent; got {type(event).__name__}")

        key: EventTrackingKey = (mcp_ev.server, sub_id, mcp_ev.event_id)

        with self._lock:
            if not effective_dry_run:
                self.metrics.events_received += 1

            # 1. Exact-once durable deduplication check.
            if self._is_completed(key):
                seq = self._state.event_seq_map.get(_tracking_key_str(key), self._state.next_seq)
                rex_ev = convert_mcp_event_to_rex_event(
                    mcp_ev,
                    seq=seq,
                    project_id=self.project_id,
                    run_id=self.run_id,
                    generation=self.generation,
                    subscription_id=sub_id,
                    bridge_result=routed_bridge,
                    coalesced_count=coalesced_count,
                )
                acked = False
                if not effective_dry_run:
                    self.metrics.events_deduped += 1
                    acked, _ = self._ack_if_needed(
                        sub_id,
                        [mcp_ev.event_id, *coalesced_event_ids],
                        server=mcp_ev.server,
                        defer_commit=defer_commit,
                        dry_run=False,
                    )
                return EventDispatchOutcome(
                    source_key=key,
                    rex_event=rex_ev,
                    status="deduped",
                    dry_run=effective_dry_run,
                    acked=acked,
                    bridge_result=routed_bridge,
                )

            # 2. Classify & check time-window coalescing for normal-priority single events.
            kind, _, priority = _classify_event(mcp_ev, bridge_result=routed_bridge)
            coalesce_key = (mcp_ev.server, mcp_ev.event_name or kind.value)
            now_mono = float(self._clock())
            if (
                priority is EventPriority.NORMAL
                and coalesced_count == 0
                and self.coalesce_window_seconds > 0.0
            ):
                last_mono = self._coalesce_last_ts.get(coalesce_key)
                if (
                    last_mono is not None
                    and now_mono >= last_mono
                    and (now_mono - last_mono) < self.coalesce_window_seconds
                ):
                    seq = self._state.next_seq
                    rex_ev = convert_mcp_event_to_rex_event(
                        mcp_ev,
                        seq=seq,
                        project_id=self.project_id,
                        run_id=self.run_id,
                        generation=self.generation,
                        subscription_id=sub_id,
                        bridge_result=routed_bridge,
                        coalesced_count=1,
                    )
                    acked = False
                    if not effective_dry_run:
                        self.metrics.events_coalesced += 1
                        self._mark_completed([key], server=mcp_ev.server, cursor=mcp_ev.cursor)
                        acked, _ = self._ack_if_needed(
                            sub_id,
                            [mcp_ev.event_id],
                            server=mcp_ev.server,
                            defer_commit=defer_commit,
                            dry_run=False,
                        )
                    return EventDispatchOutcome(
                        source_key=key,
                        rex_event=rex_ev,
                        status="coalesced",
                        dry_run=effective_dry_run,
                        acked=acked,
                        bridge_result=routed_bridge,
                    )

            # 3. Milestone bridge durable commit FIRST (only in live mode).
            bridge_res = routed_bridge
            if not effective_dry_run and run_milestone_bridge and bridge_res is None and self.milestone_bridge is not None:
                bridge_res = self.milestone_bridge.process_event(mcp_ev)
                if bridge_res.status == "accepted":
                    self.metrics.milestones_accepted += 1
                elif bridge_res.status == "duplicate":
                    self.metrics.milestones_duplicate += 1
                elif bridge_res.status == "rejected":
                    self.metrics.milestones_rejected += 1
            elif not effective_dry_run and bridge_res is not None:
                if bridge_res.status == "accepted":
                    self.metrics.milestones_accepted += 1
                elif bridge_res.status == "duplicate":
                    self.metrics.milestones_duplicate += 1
                elif bridge_res.status == "rejected":
                    self.metrics.milestones_rejected += 1

            # 4. Allocate deterministic sequence & convert to strictly redacted RexEvent.
            if effective_dry_run:
                seq = self._state.event_seq_map.get(_tracking_key_str(key), self._state.next_seq)
            else:
                seq = self._allocate_seq(key, persist=True)

            rex_ev = convert_mcp_event_to_rex_event(
                mcp_ev,
                seq=seq,
                project_id=self.project_id,
                run_id=self.run_id,
                generation=self.generation,
                subscription_id=sub_id,
                bridge_result=bridge_res,
                coalesced_count=coalesced_count,
            )
            local_ev = rex_ev.to_local_session_event()

            # 5. Dispatch into bounded RexEventHookEngine.
            if effective_dry_run:
                dry_report = self.hook_engine.dry_run(
                    [local_ev], user_gesture_token=user_gesture_token
                )
                trace = dry_report.traces[0]
                sim_lines = [*self._state.recent_panel_lines, rex_ev.summary][-MAX_RECENT_PANEL_ENTRIES:]
                sim_metrics = copy.deepcopy(self.metrics)
                sim_metrics.events_dispatched += 1
                planned_panel = self._update_floating_panel(
                    rex_ev,
                    dry_run=True,
                    sim_recent_lines=sim_lines,
                    sim_metrics=sim_metrics,
                )
                return EventDispatchOutcome(
                    source_key=key,
                    rex_event=rex_ev,
                    status="dry_run",
                    dry_run=True,
                    acked=False,
                    bridge_result=bridge_res,
                    hook_trace=trace,
                    panel_update=planned_panel,
                )

            trace = self.hook_engine.dispatch(
                local_ev,
                user_gesture_token=user_gesture_token,
                raise_on_policy_refusal=False,
            )
            refused_count = len(trace.refused_hooks)
            failed_decisions = [d for d in trace.decisions if d.outcome is HookOutcome.FAILED]
            if refused_count:
                self.metrics.hook_refusals += refused_count
            if failed_decisions:
                self.metrics.hook_failures += len(failed_decisions)
                first_fail = failed_decisions[0]
                err_msg = (
                    f"hook {first_fail.hook_id!r} failed ({first_fail.reason_code}): "
                    f"{first_fail.error_message or first_fail.explanation}"
                )
                self.metrics.degraded_reason = redact_rex_text(err_msg)[0]
                if self.retry_on_hook_failure:
                    if raise_on_failure:
                        raise McpRexDispatchError(err_msg, code="hook_execution_failed")
                    return EventDispatchOutcome(
                        source_key=key,
                        rex_event=rex_ev,
                        status="failed",
                        dry_run=False,
                        acked=False,
                        bridge_result=bridge_res,
                        hook_trace=trace,
                        error=self.metrics.degraded_reason,
                    )

            # 6. Optional Rex floating panel creation/update BEFORE ack_subscription.
            candidate_lines = [*self._state.recent_panel_lines, rex_ev.summary][-MAX_RECENT_PANEL_ENTRIES:]
            preview_metrics = copy.deepcopy(self.metrics)
            preview_metrics.events_dispatched += 1
            try:
                panel_update = self._update_floating_panel(
                    rex_ev,
                    dry_run=False,
                    sim_recent_lines=candidate_lines,
                    sim_metrics=preview_metrics,
                )
            except Exception as exc:
                safe_err = redact_rex_text(f"rex panel update failed: {type(exc).__name__}: {exc}")[0]
                self.metrics.degraded_reason = safe_err
                if raise_on_failure:
                    raise McpRexDispatchError(safe_err, code="rex_panel_failed") from exc
                return EventDispatchOutcome(
                    source_key=key,
                    rex_event=rex_ev,
                    status="failed",
                    dry_run=False,
                    acked=False,
                    bridge_result=bridge_res,
                    hook_trace=trace,
                    error=safe_err,
                )

            # 7. Optional crash/verification hook right before durable commit + SEP-3415 ack.
            if before_ack is not None:
                before_ack(rex_ev)

            # 8. Durable completion & SEP-3415 ack_subscription (ONLY after hooks + panel succeed).
            self._state.recent_panel_lines = candidate_lines
            self.metrics.events_dispatched += 1
            self.metrics.degraded_reason = None
            if priority is EventPriority.NORMAL:
                self._coalesce_last_ts[coalesce_key] = now_mono

            all_keys = [key, *coalesced_keys]
            self._mark_completed(all_keys, server=mcp_ev.server, cursor=mcp_ev.cursor)

            ack_ids = [mcp_ev.event_id, *coalesced_event_ids]
            acked, _ = self._ack_if_needed(
                sub_id,
                ack_ids,
                server=mcp_ev.server,
                defer_commit=defer_commit,
                dry_run=False,
            )
            return EventDispatchOutcome(
                source_key=key,
                rex_event=rex_ev,
                status="dispatched",
                dry_run=False,
                acked=acked,
                bridge_result=bridge_res,
                hook_trace=trace,
                panel_update=panel_update,
            )

    def dispatch_batch(
        self,
        events: Sequence[McpEvent | McpEventRecord | RoutedServerEvent],
        *,
        subscription_id: str | None = None,
        defer_commit: bool = False,
        dry_run: bool | None = None,
        before_ack: Callable[[RexEvent], None] | None = None,
        user_gesture_token: str | None = None,
        raise_on_failure: bool = True,
        run_milestone_bridge: bool = True,
    ) -> DispatcherBatchOutcome:
        """Dispatch a burst/batch of SEP-3415 events with bounded coalescing and priority preservation.

        High-priority events (`kickoff`, `draft_ready`, `mcp.question`, critical health changes)
        are NEVER coalesced or dropped. Normal-priority bursts sharing `(server, event_name)`
        collapse to at most `max_normal_per_burst_key` representatives per batch so Rex hooks and
        the single reused floating panel are never flooded.
        """
        effective_dry_run = self.dry_run if dry_run is None else bool(dry_run)
        batch = DispatcherBatchOutcome(dry_run=effective_dry_run)
        if not events:
            batch.metrics_snapshot = self.status_snapshot()["metrics"]
            return batch

        # Normalize & partition into dispatchable entries while preserving ordering of high-priority events.
        normalized: list[tuple[McpEvent, str, BridgeEventResult | None, RexEventKind, EventPriority]] = []
        for raw in events:
            routed_bridge: BridgeEventResult | None = None
            explicit_prio: EventPriority | None = None
            if isinstance(raw, RoutedServerEvent):
                mcp_ev = raw.as_mcp_event()
                routed_bridge = raw.bridge_result
                explicit_prio = raw.priority
                sub_id = subscription_id or raw.subscription_id or mcp_ev.subscription_id or "direct"
            elif isinstance(raw, McpEventRecord):
                mcp_ev = raw.to_mcp_event()
                sub_id = subscription_id or mcp_ev.subscription_id or "direct"
            elif isinstance(raw, McpEvent):
                mcp_ev = raw
                sub_id = subscription_id or mcp_ev.subscription_id or "direct"
            else:
                raise TypeError(f"Unsupported event item type: {type(raw).__name__}")
            kind, _, prio = _classify_event(
                mcp_ev,
                bridge_result=routed_bridge,
                explicit_priority=explicit_prio,
            )
            normalized.append((mcp_ev, sub_id, routed_bridge, kind, prio))

        # Group normal-priority bursts by (server, sub_id, event_name_or_kind) so each burst key
        # emits at most `max_normal_per_burst_key` representatives (keeping the latest event) while
        # carrying all coalesced event IDs for crash-safe ack ONLY after the representative succeeds.
        normal_indices_by_key: dict[tuple[str, str, str], list[int]] = {}
        for idx, (mcp_ev, sub_id, _, kind, prio) in enumerate(normalized):
            if prio is EventPriority.NORMAL:
                ckey = (mcp_ev.server, sub_id, mcp_ev.event_name or kind.value)
                normal_indices_by_key.setdefault(ckey, []).append(idx)

        suppressed_into: dict[int, int] = {}
        rep_coalesced_indices: dict[int, list[int]] = {}
        for idxs in normal_indices_by_key.values():
            if len(idxs) <= self.max_normal_per_burst_key:
                continue
            kept = idxs[-self.max_normal_per_burst_key :]
            dropped = idxs[: -self.max_normal_per_burst_key]
            rep_idx = kept[-1]
            rep_coalesced_indices[rep_idx] = dropped
            for d_idx in dropped:
                suppressed_into[d_idx] = rep_idx

        if effective_dry_run:
            # Simulate the entire representative batch in a single hook_engine.dry_run() pass
            # with monotonically advancing simulated seqs and zero disk/Rex/cursor mutations.
            rep_entries: list[tuple[int, EventTrackingKey, RexEvent, BridgeEventResult | None]] = []
            outcome_slots: list[EventDispatchOutcome | None] = [None] * len(normalized)
            sim_seq = self._state.next_seq
            for idx, (mcp_ev, sub_id, routed_bridge, _, _) in enumerate(normalized):
                key: EventTrackingKey = (mcp_ev.server, sub_id, mcp_ev.event_id)
                if idx in suppressed_into:
                    rex_ev = convert_mcp_event_to_rex_event(
                        mcp_ev,
                        seq=sim_seq,
                        project_id=self.project_id,
                        run_id=self.run_id,
                        generation=self.generation,
                        subscription_id=sub_id,
                        bridge_result=routed_bridge,
                        coalesced_count=1,
                    )
                    outcome_slots[idx] = EventDispatchOutcome(
                        source_key=key,
                        rex_event=rex_ev,
                        status="coalesced",
                        dry_run=True,
                        acked=False,
                        bridge_result=routed_bridge,
                    )
                    continue
                if self._is_completed(key):
                    rex_ev = convert_mcp_event_to_rex_event(
                        mcp_ev,
                        seq=self._state.event_seq_map.get(_tracking_key_str(key), sim_seq),
                        project_id=self.project_id,
                        run_id=self.run_id,
                        generation=self.generation,
                        subscription_id=sub_id,
                        bridge_result=routed_bridge,
                    )
                    outcome_slots[idx] = EventDispatchOutcome(
                        source_key=key,
                        rex_event=rex_ev,
                        status="deduped",
                        dry_run=True,
                        acked=False,
                        bridge_result=routed_bridge,
                    )
                    continue
                dropped_idxs = rep_coalesced_indices.get(idx, [])
                rex_ev = convert_mcp_event_to_rex_event(
                    mcp_ev,
                    seq=sim_seq,
                    project_id=self.project_id,
                    run_id=self.run_id,
                    generation=self.generation,
                    subscription_id=sub_id,
                    bridge_result=routed_bridge,
                    coalesced_count=len(dropped_idxs),
                )
                sim_seq += 1
                rep_entries.append((idx, key, rex_ev, routed_bridge))

            dry_report = (
                self.hook_engine.dry_run(
                    [entry[2].to_local_session_event() for entry in rep_entries],
                    user_gesture_token=user_gesture_token,
                )
                if rep_entries
                else None
            )
            sim_lines = list(self._state.recent_panel_lines)
            sim_metrics = copy.deepcopy(self.metrics)
            for pos, (idx, key, rex_ev, routed_bridge) in enumerate(rep_entries):
                trace = dry_report.traces[pos] if dry_report is not None else None
                sim_lines = [*sim_lines, rex_ev.summary][-MAX_RECENT_PANEL_ENTRIES:]
                sim_metrics.events_dispatched += 1
                planned_panel = self._update_floating_panel(
                    rex_ev,
                    dry_run=True,
                    sim_recent_lines=sim_lines,
                    sim_metrics=sim_metrics,
                )
                outcome_slots[idx] = EventDispatchOutcome(
                    source_key=key,
                    rex_event=rex_ev,
                    status="dry_run",
                    dry_run=True,
                    acked=False,
                    bridge_result=routed_bridge,
                    hook_trace=trace,
                    panel_update=planned_panel,
                )
                if trace is not None:
                    batch.traces.append(trace)
                if planned_panel is not None:
                    batch.planned_panel_updates.append(planned_panel)

            batch.outcomes = [slot for slot in outcome_slots if slot is not None]
            batch.metrics_snapshot = self.status_snapshot()["metrics"]
            return batch

        coalesced_outcome_pos: dict[int, int] = {}
        for idx, (mcp_ev, sub_id, routed_bridge, _, _) in enumerate(normalized):
            if idx in suppressed_into:
                # Recorded as coalesced; its event_id will be acked together with its representative!
                key = (mcp_ev.server, sub_id, mcp_ev.event_id)
                self.metrics.events_received += 1
                self.metrics.events_coalesced += 1
                rex_ev = convert_mcp_event_to_rex_event(
                    mcp_ev,
                    seq=self._state.next_seq,
                    project_id=self.project_id,
                    run_id=self.run_id,
                    generation=self.generation,
                    subscription_id=sub_id,
                    bridge_result=routed_bridge,
                    coalesced_count=1,
                )
                coalesced_outcome_pos[idx] = len(batch.outcomes)
                batch.outcomes.append(
                    EventDispatchOutcome(
                        source_key=key,
                        rex_event=rex_ev,
                        status="coalesced",
                        dry_run=False,
                        acked=False,
                        bridge_result=routed_bridge,
                    )
                )
                continue

            dropped_idxs = rep_coalesced_indices.get(idx, [])
            c_keys: list[EventTrackingKey] = []
            c_eids: list[str] = []
            for d_idx in dropped_idxs:
                d_ev, d_sub, _, _, _ = normalized[d_idx]
                c_keys.append((d_ev.server, d_sub, d_ev.event_id))
                c_eids.append(d_ev.event_id)

            outcome = self.dispatch_event(
                RoutedServerEvent(
                    server=mcp_ev.server,
                    subscription_id=sub_id,
                    event=mcp_ev,
                    bridge_result=routed_bridge,
                    cursor=mcp_ev.cursor,
                ),
                subscription_id=sub_id,
                defer_commit=defer_commit,
                dry_run=False,
                before_ack=before_ack,
                user_gesture_token=user_gesture_token,
                raise_on_failure=raise_on_failure,
                coalesced_count=len(dropped_idxs),
                coalesced_keys=c_keys,
                coalesced_event_ids=c_eids,
                run_milestone_bridge=run_milestone_bridge,
            )
            if outcome.acked:
                for d_idx in dropped_idxs:
                    pos = coalesced_outcome_pos.get(d_idx)
                    if pos is not None:
                        batch.outcomes[pos] = replace(batch.outcomes[pos], acked=True)
            batch.outcomes.append(outcome)
            if outcome.hook_trace is not None:
                batch.traces.append(outcome.hook_trace)
            if outcome.panel_update is not None:
                batch.planned_panel_updates.append(outcome.panel_update)

        batch.metrics_snapshot = self.status_snapshot()["metrics"]
        return batch

    def dispatch_health_change(
        self,
        health: EventStreamHealth,
        *,
        server: str | None = None,
        reason: str | None = None,
        dry_run: bool | None = None,
        user_gesture_token: str | None = None,
    ) -> EventDispatchOutcome:
        """Emit a typed, redacted `mcp.health_change` `RexEvent` from an `EventStreamHealth` snapshot."""
        srv = server or (health.servers[0] if health.servers else "mcp-hub")
        payload_dict: dict[str, Any] = {
            "overall_status": health.overall_status,
            "active_subscriptions": health.active_subscriptions,
            "total_subscriptions": health.total_subscriptions,
            "total_events_delivered": health.total_events_delivered,
            "gap_count": len(health.gap_resync_required),
        }
        if reason:
            payload_dict["reason"] = redact_rex_text(reason)[0]
        event_id = _sanitize_local_id(
            f"health-{srv}-{health.overall_status}-{health.total_events_delivered}-{uuid4().hex[:8]}",
            fallback="health",
        )
        synth_ev = McpEvent(
            server=srv,
            event_id=event_id,
            kind=McpEventKind.EVENTS_TRUNCATED.value if health.gap_resync_required else "health.change",
            method="synth/mcp/health_change",
            event_name="health_change",
            subscription_id="hub-health",
            summary=f"MCP stream health {health.overall_status} (active={health.active_subscriptions}/{health.total_subscriptions})",
            payload={"name": "health_change", "data": payload_dict},
            observed_at_ms=int(time.time() * 1000),
        )
        effective_dry_run = self.dry_run if dry_run is None else bool(dry_run)
        with self._lock:
            seq = self._state.next_seq if effective_dry_run else self._allocate_seq((srv, "hub-health", event_id), persist=True)
            rex_ev = convert_mcp_event_to_rex_event(
                synth_ev,
                seq=seq,
                project_id=self.project_id,
                run_id=self.run_id,
                generation=self.generation,
                subscription_id="hub-health",
                explicit_kind=RexEventKind.MCP_HEALTH_CHANGE,
                explicit_priority=EventPriority.HIGH,
            )
            local_ev = rex_ev.to_local_session_event()
            if effective_dry_run:
                report = self.hook_engine.dry_run([local_ev], user_gesture_token=user_gesture_token)
                sim_lines = [*self._state.recent_panel_lines, rex_ev.summary][-MAX_RECENT_PANEL_ENTRIES:]
                planned = self._update_floating_panel(rex_ev, dry_run=True, sim_recent_lines=sim_lines)
                return EventDispatchOutcome(
                    source_key=(srv, "hub-health", event_id),
                    rex_event=rex_ev,
                    status="dry_run",
                    dry_run=True,
                    acked=False,
                    hook_trace=report.traces[0],
                    panel_update=planned,
                )

            self.metrics.events_received += 1
            trace = self.hook_engine.dispatch(
                local_ev,
                user_gesture_token=user_gesture_token,
                raise_on_policy_refusal=False,
            )
            candidate_lines = [*self._state.recent_panel_lines, rex_ev.summary][-MAX_RECENT_PANEL_ENTRIES:]
            preview_metrics = copy.deepcopy(self.metrics)
            preview_metrics.events_dispatched += 1
            panel_update = self._update_floating_panel(
                rex_ev,
                dry_run=False,
                sim_recent_lines=candidate_lines,
                sim_metrics=preview_metrics,
            )
            self._state.recent_panel_lines = candidate_lines
            self.metrics.events_dispatched += 1
            self._mark_completed([(srv, "hub-health", event_id)], server=srv, cursor=None)
            return EventDispatchOutcome(
                source_key=(srv, "hub-health", event_id),
                rex_event=rex_ev,
                status="dispatched",
                dry_run=False,
                acked=False,
                hook_trace=trace,
                panel_update=panel_update,
            )

    # -- hub callback adapter

    async def handle_hub_event(self, event: McpEvent) -> EventDispatchOutcome:
        """Async callback compatible with `MultiServerEventHub(..., on_event=dispatcher.handle_hub_event)`.

        Note: `MultiServerEventHub` invokes `on_event` strictly BEFORE calling `ack_subscription`,
        so `defer_commit=False` here avoids double-acking while raising on failure prevents the hub
        from advancing the SEP-3415 cursor.
        """
        return self.dispatch_event(
            event,
            subscription_id=event.subscription_id,
            defer_commit=False,
            dry_run=self.dry_run,
            raise_on_failure=True,
            run_milestone_bridge=(self.hub is None or self.hub.bridge is None),
        )

    # -- live SEP-3415 poll / stream / multi-server fan-in

    async def _preview_poll_readonly(
        self,
        server: ServerDef,
        rec: SubscriptionRecord,
        *,
        max_age_ms: int | None = None,
        max_events: int | None = None,
        auth_options: Mapping[str, Any] | None = None,
        call_timeout: float | None = None,
    ) -> list[McpEvent]:
        """Read-only SEP-3415 poll for `dry_run=True`: zero writes to SubscriptionStore, zero acks."""
        assert self.home is not None
        events: list[McpEvent] = []
        if rec.pending_events:
            for raw in rec.pending_events:
                try:
                    events.append(McpEvent.from_wire(raw))
                except (KeyError, TypeError, ValueError):
                    continue
            return events

        client = Sep3415Client(
            self.home,
            server,
            auth_options=auth_options,
            call_timeout=call_timeout or self.call_timeout,
        )
        res = await client.poll(
            name=rec.name,
            arguments=rec.arguments,
            cursor=rec.cursor if rec.supports_replay else None,
            max_age_ms=max_age_ms,
            max_events=max_events,
        )
        new_cursor = res.get("cursor")
        effective_cursor = new_cursor if isinstance(new_cursor, str) and new_cursor else rec.cursor
        for raw_occ in res.get("events") or []:
            if not isinstance(raw_occ, Mapping):
                continue
            events.append(
                normalize_sep3415_occurrence(
                    server.id,
                    raw_occ,
                    method="events/poll",
                    subscription_id=rec.id,
                    cursor=effective_cursor,
                )
            )
        return events

    def _flush_empty_pending_cursor(self, subscription_id: str, server_id: str) -> None:
        if self.home is None:
            return
        store = SubscriptionStore(self.home)
        refreshed = store.get(subscription_id)
        if refreshed is not None and not refreshed.pending_events and refreshed.pending_cursor_present:
            updated, _ = ack_subscription(self.home, subscription_id, event_ids=[])
            if updated.cursor is not None:
                safe_cur = redact_rex_text(updated.cursor)[0]
                self._state.last_cursor_by_server[server_id] = safe_cur
                self.metrics.last_cursor_by_server[server_id] = safe_cur
                self._persist_state()

    async def poll_once(
        self,
        server: ServerDef,
        subscription_id: str,
        *,
        max_age_ms: int | None = None,
        max_events: int | None = None,
        drain_has_more: bool = True,
        dry_run: bool | None = None,
        auth_options: Mapping[str, Any] | None = None,
        call_timeout: float | None = None,
        before_ack: Callable[[RexEvent], None] | None = None,
        user_gesture_token: str | None = None,
        raise_on_failure: bool = True,
    ) -> DispatcherBatchOutcome:
        """Execute one crash-safe SEP-3415 `events/poll` -> Rex hooks + floating card -> ack."""
        if self.home is None:
            raise McpRexDispatchError("home is required for poll_once", code="missing_home")
        effective_dry_run = self.dry_run if dry_run is None else bool(dry_run)
        store = SubscriptionStore(self.home)
        rec = store.get(subscription_id)
        if rec is None:
            raise McpRexDispatchError(f"unknown subscription {subscription_id!r}", code="subscription_not_found")

        if effective_dry_run:
            preview_events = await self._preview_poll_readonly(
                server,
                rec,
                max_age_ms=max_age_ms,
                max_events=max_events,
                auth_options=auth_options,
                call_timeout=call_timeout,
            )
            return self.dispatch_batch(
                preview_events,
                subscription_id=subscription_id,
                defer_commit=False,
                dry_run=True,
                user_gesture_token=user_gesture_token,
                raise_on_failure=raise_on_failure,
            )

        poll_out = await poll_subscription(
            self.home,
            server,
            subscription_id,
            max_age_ms=max_age_ms,
            max_events=max_events,
            drain_has_more=drain_has_more,
            defer_commit=True,
            auth_options=auth_options,
            call_timeout=call_timeout or self.call_timeout,
        )
        batch = self.dispatch_batch(
            poll_out.events,
            subscription_id=subscription_id,
            defer_commit=True,
            dry_run=False,
            before_ack=before_ack,
            user_gesture_token=user_gesture_token,
            raise_on_failure=raise_on_failure,
        )
        if not poll_out.events:
            self._flush_empty_pending_cursor(subscription_id, server.id)
        if poll_out.subscription.cursor is not None and server.id not in self.metrics.last_cursor_by_server:
            safe_cur = redact_rex_text(poll_out.subscription.cursor)[0]
            self.metrics.last_cursor_by_server[server.id] = safe_cur
        if poll_out.mode_switched_to:
            batch.mode_switches[subscription_id] = [poll_out.mode_switched_to]
        if poll_out.terminated_error:
            batch.terminated[subscription_id] = dict(poll_out.terminated_error)
        batch.metrics_snapshot = self.status_snapshot()["metrics"]
        return batch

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
        dry_run: bool | None = None,
        auth_options: Mapping[str, Any] | None = None,
        call_timeout: float | None = None,
        before_ack: Callable[[RexEvent], None] | None = None,
        user_gesture_token: str | None = None,
        raise_on_failure: bool = True,
    ) -> DispatcherBatchOutcome:
        """Execute one crash-safe SEP-3415 `events/stream` push -> Rex hooks + floating card -> ack."""
        if self.home is None:
            raise McpRexDispatchError("home is required for stream_once", code="missing_home")
        effective_dry_run = self.dry_run if dry_run is None else bool(dry_run)
        store = SubscriptionStore(self.home)
        rec = store.get(subscription_id)
        if rec is None:
            raise McpRexDispatchError(f"unknown subscription {subscription_id!r}", code="subscription_not_found")

        if effective_dry_run:
            # Snapshot SubscriptionRecord before staging, then restore so dry_run causes zero mutations.
            original_rec = SubscriptionRecord.from_dict(rec.to_dict())
            try:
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
                    call_timeout=call_timeout or self.call_timeout,
                )
            finally:
                store.restore(original_rec)
            return self.dispatch_batch(
                stream_out.events,
                subscription_id=subscription_id,
                defer_commit=False,
                dry_run=True,
                user_gesture_token=user_gesture_token,
                raise_on_failure=raise_on_failure,
            )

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
            call_timeout=call_timeout or self.call_timeout,
        )
        batch = self.dispatch_batch(
            stream_out.events,
            subscription_id=subscription_id,
            defer_commit=True,
            dry_run=False,
            before_ack=before_ack,
            user_gesture_token=user_gesture_token,
            raise_on_failure=raise_on_failure,
        )
        if not stream_out.events:
            self._flush_empty_pending_cursor(subscription_id, server.id)
        if stream_out.mode_switched_to:
            batch.mode_switches[subscription_id] = [stream_out.mode_switched_to]
        if stream_out.terminated_error:
            batch.terminated[subscription_id] = dict(stream_out.terminated_error)
        batch.metrics_snapshot = self.status_snapshot()["metrics"]
        return batch

    async def fan_in(
        self,
        targets: Sequence[ServerSubscriptionTarget] | None = None,
        *,
        duration_seconds: float | None = LIMITS.mcp_events_wait_seconds_default,
        max_events_per_subscription: int | None = None,
        stop_event: anyio.Event | None = None,
        dry_run: bool | None = None,
        before_ack: Callable[[RexEvent], None] | None = None,
        user_gesture_token: str | None = None,
        raise_on_failure: bool = True,
    ) -> DispatcherBatchOutcome:
        """Concurrently fetch SEP-3415 events across multiple servers, coalesce bursts, and commit-before-ack."""
        if self.home is None:
            raise McpRexDispatchError("home is required for fan_in", code="missing_home")
        effective_dry_run = self.dry_run if dry_run is None else bool(dry_run)

        resolved_targets: list[ServerSubscriptionTarget]
        if targets is not None:
            resolved_targets = list(targets)
        elif self.hub is not None:
            resolved_targets = [
                self.hub._active_targets[sid]
                for sid in self.hub.active_subscriptions()
                if sid in self.hub._active_targets
            ]
        else:
            resolved_targets = []

        batch = DispatcherBatchOutcome(dry_run=effective_dry_run)
        if not resolved_targets:
            batch.metrics_snapshot = self.status_snapshot()["metrics"]
            return batch

        store = SubscriptionStore(self.home)
        collected_events: list[RoutedServerEvent] = []
        mode_switches: dict[str, list[str]] = {}
        terminated: dict[str, dict[str, Any]] = {}
        gaps: list[GapResyncRequired] = []
        empty_flush_targets: list[tuple[str, str]] = []
        fetch_lock = anyio.Lock()

        async def _fetch_one(target: ServerSubscriptionTarget) -> None:
            rec = store.get(target.subscription_id)
            if rec is None:
                return
            if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
                async with fetch_lock:
                    terminated[target.subscription_id] = dict(rec.last_error or {})
                return

            original_snapshot = SubscriptionRecord.from_dict(rec.to_dict()) if effective_dry_run else None
            try:
                for _attempt in range(2):
                    rec = store.get(target.subscription_id)
                    if rec is None:
                        break
                    prev_mode = rec.mode
                    if rec.mode == "push":
                        try:
                            out = await stream_subscription(
                                self.home,
                                target.server,
                                target.subscription_id,
                                duration_seconds=duration_seconds,
                                max_events=max_events_per_subscription,
                                defer_commit=True,
                                stop_event=stop_event,
                                auth_options=target.auth_options,
                                call_timeout=self.call_timeout,
                            )
                        except (Sep3415Error, McpRefusal, httpx.HTTPError) as err:
                            self.metrics.degraded_reason = redact_rex_text(
                                f"stream error on {target.server.id}: {err}"
                            )[0]
                            break

                        async with fetch_lock:
                            for ev in out.events:
                                if ev.truncated is True or ev.kind == McpEventKind.EVENTS_TRUNCATED.value:
                                    gaps.append(
                                        GapResyncRequired(
                                            server=ev.server,
                                            subscription_id=target.subscription_id,
                                            event_name=ev.event_name or rec.name,
                                            cursor=ev.cursor,
                                            method=ev.method,
                                            detected_at_ms=ev.observed_at_ms or int(time.time() * 1000),
                                        )
                                    )
                                collected_events.append(
                                    RoutedServerEvent(
                                        server=target.server.id,
                                        subscription_id=target.subscription_id,
                                        event=ev,
                                        cursor=ev.cursor,
                                    )
                                )
                            if not out.events:
                                empty_flush_targets.append((target.subscription_id, target.server.id))
                            if out.terminated_error is not None:
                                terminated[target.subscription_id] = dict(out.terminated_error)
                            if out.mode_switched_to is not None:
                                mode_switches.setdefault(target.subscription_id, []).append(
                                    f"{prev_mode}->{out.mode_switched_to}"
                                )
                        if out.mode_switched_to is not None and not effective_dry_run:
                            continue
                        break
                    else:
                        if effective_dry_run:
                            try:
                                preview_evs = await self._preview_poll_readonly(
                                    target.server,
                                    rec,
                                    max_events=max_events_per_subscription,
                                    auth_options=target.auth_options,
                                )
                            except (Sep3415Error, McpRefusal, httpx.HTTPError) as err:
                                self.metrics.degraded_reason = redact_rex_text(
                                    f"poll preview error on {target.server.id}: {err}"
                                )[0]
                                break
                            async with fetch_lock:
                                for ev in preview_evs:
                                    collected_events.append(
                                        RoutedServerEvent(
                                            server=target.server.id,
                                            subscription_id=target.subscription_id,
                                            event=ev,
                                            cursor=ev.cursor,
                                        )
                                    )
                            break

                        try:
                            out_p = await poll_subscription(
                                self.home,
                                target.server,
                                target.subscription_id,
                                max_events=max_events_per_subscription,
                                drain_has_more=True,
                                defer_commit=True,
                                auth_options=target.auth_options,
                                call_timeout=self.call_timeout,
                            )
                        except (Sep3415Error, McpRefusal, httpx.HTTPError) as err:
                            self.metrics.degraded_reason = redact_rex_text(
                                f"poll error on {target.server.id}: {err}"
                            )[0]
                            break

                        async with fetch_lock:
                            for ev in out_p.events:
                                if ev.truncated is True or ev.kind == McpEventKind.EVENTS_TRUNCATED.value:
                                    gaps.append(
                                        GapResyncRequired(
                                            server=ev.server,
                                            subscription_id=target.subscription_id,
                                            event_name=ev.event_name or rec.name,
                                            cursor=ev.cursor,
                                            method=ev.method,
                                            detected_at_ms=ev.observed_at_ms or int(time.time() * 1000),
                                        )
                                    )
                                collected_events.append(
                                    RoutedServerEvent(
                                        server=target.server.id,
                                        subscription_id=target.subscription_id,
                                        event=ev,
                                        cursor=ev.cursor,
                                    )
                                )
                            if not out_p.events:
                                empty_flush_targets.append((target.subscription_id, target.server.id))
                            if out_p.terminated_error is not None:
                                terminated[target.subscription_id] = dict(out_p.terminated_error)
                            if out_p.mode_switched_to is not None:
                                mode_switches.setdefault(target.subscription_id, []).append(
                                    f"{prev_mode}->{out_p.mode_switched_to}"
                                )
                        if out_p.mode_switched_to is not None:
                            continue
                        break
            finally:
                if original_snapshot is not None:
                    store.restore(original_snapshot)

        async with anyio.create_task_group() as tg:
            for target in resolved_targets:
                tg.start_soon(functools.partial(_fetch_one, target))

        # Dispatch collected multi-server batch with bounded coalescing and crash-safe ack!
        dispatched_batch = self.dispatch_batch(
            collected_events,
            defer_commit=not effective_dry_run,
            dry_run=effective_dry_run,
            before_ack=before_ack,
            user_gesture_token=user_gesture_token,
            raise_on_failure=raise_on_failure,
        )

        if not effective_dry_run:
            for sub_id, srv_id in empty_flush_targets:
                self._flush_empty_pending_cursor(sub_id, srv_id)
            if self.hub is not None:
                for target in resolved_targets:
                    rec = store.get(target.subscription_id)
                    stats = self.hub._stats.get(target.subscription_id)
                    if rec is not None and stats is not None:
                        self.hub._sync_stats_from_record(stats, rec)

        dispatched_batch.gaps.extend(gaps)
        dispatched_batch.terminated.update(terminated)
        dispatched_batch.mode_switches.update(mode_switches)
        dispatched_batch.metrics_snapshot = self.status_snapshot()["metrics"]
        return dispatched_batch


# ---------------------------------------------------------------- bounded wiring helpers


_MAX_DISPATCH_DURATION_SECONDS: Final[float] = LIMITS.mcp_dispatch_seconds
_MAX_DISPATCH_EVENTS_PER_SUB: Final[int] = LIMITS.mcp_dispatch_events


def _default_hooks_store_path() -> Path:
    explicit = os.environ.get("SYNTH_CODE_HOME")
    base = Path(explicit).expanduser() if explicit and explicit.strip() else Path.home() / ".synth-code"
    return base / "rex" / "event-hooks.json"


def default_dispatcher_state_dir(home: Home | None = None) -> Path:
    """Resolve the default durable state directory for `McpEventsRexDispatcher`."""
    resolved_home = home if home is not None else Home()
    return resolved_home.state / "mcp_rex_dispatcher"


def inspect_dispatcher_state(
    *,
    state_dir: Path | str | None = None,
    home: Home | None = None,
    dispatcher: McpEventsRexDispatcher | None = None,
) -> dict[str, Any]:
    """Return a strictly redacted snapshot of live or persisted `McpEventsRexDispatcher` state."""
    resolved_home = home or (
        dispatcher.home if dispatcher is not None and dispatcher.home is not None else Home()
    )
    if dispatcher is not None:
        snap = dispatcher.status_snapshot()
        snap["live_dispatcher"] = True
        snap["state_dir"] = str(dispatcher.state_dir) if dispatcher.state_dir is not None else None
        snap["mcp_home"] = str(resolved_home.root)
        snap["subscriptions_store"] = str(resolved_home.state / "events_subscriptions.json")
        if snap.get("hub_health") is None:
            snap["hub_health"] = redact_rex_mapping(build_store_health(resolved_home).to_dict())[0]
        return snap

    resolved_state_dir = (
        Path(state_dir) if state_dir is not None else default_dispatcher_state_dir(resolved_home)
    )
    state_file = resolved_state_dir / "mcp_rex_dispatcher_state.json"
    degraded_reason: str | None = None
    state_exists = state_file.exists() or state_file.is_symlink()
    try:
        persisted = _DispatcherStateStore(state_file).load()
    except McpRexDispatchError as exc:
        persisted = _DispatcherPersistentState()
        degraded_reason = redact_rex_text(str(exc))[0]

    safe_cursors = {
        redact_rex_text(srv)[0]: (redact_rex_text(cur)[0] if cur is not None else None)
        for srv, cur in sorted(persisted.last_cursor_by_server.items())
    }
    panel_info: dict[str, Any] | None = None
    if persisted.panel_label is not None or persisted.panel_block_id is not None:
        panel_info = {
            "label": redact_rex_text(persisted.panel_label)[0] if persisted.panel_label else None,
            "block_id": persisted.panel_block_id,
            "layer_id": persisted.panel_layer_id,
            "fallback_mode": None,
            "state": "persisted",
            "revision": persisted.panel_revision,
        }

    hub_health = redact_rex_mapping(build_store_health(resolved_home).to_dict())[0]
    if degraded_reason is None and hub_health.get("overall_status") == "degraded":
        degraded_reason = "mcp_event_stream_degraded"

    metrics = McpRexDispatchMetrics(
        last_cursor_by_server=safe_cursors,
        degraded_reason=degraded_reason,
    ).to_redacted_dict()
    metrics["completed_keys_count"] = len(persisted.completed_keys)
    metrics["next_seq"] = persisted.next_seq

    return {
        "schema_version": REX_EVENT_SCHEMA_VERSION,
        "redacted": True,
        "live_dispatcher": False,
        "dry_run": False,
        "mcp_home": str(resolved_home.root),
        "subscriptions_store": str(resolved_home.state / "events_subscriptions.json"),
        "state_dir": str(resolved_state_dir),
        "state_exists": state_exists,
        "metrics": metrics,
        "panel": panel_info,
        "recent_events": [redact_rex_text(line)[0] for line in persisted.recent_panel_lines],
        "registered_hooks": [],
        "hub_health": hub_health,
        "generated_at": _utc_now(),
    }


def _summarize_batch_outcome(
    batch: DispatcherBatchOutcome,
    *,
    resolved_home: Home,
    subscriptions_considered: int,
    subscriptions_targeted: Sequence[str],
    skipped_subscriptions: Sequence[Mapping[str, Any]],
    registered_hooks: Sequence[str],
) -> dict[str, Any]:
    hook_decisions: list[dict[str, Any]] = []
    hook_executed = 0
    hook_dry_run = 0
    hook_refused = 0
    hook_failed = 0
    for trace in batch.traces:
        trace_event_id = str(trace.event.get("event_id") or "") if isinstance(trace.event, Mapping) else ""
        for decision in trace.decisions:
            if decision.outcome is HookOutcome.EXECUTED:
                hook_executed += 1
            elif decision.outcome is HookOutcome.DRY_RUN_WOULD_EXECUTE:
                hook_dry_run += 1
            elif decision.outcome is HookOutcome.REFUSED:
                hook_refused += 1
            elif decision.outcome is HookOutcome.FAILED:
                hook_failed += 1
            first_action: Mapping[str, Any] | None = None
            if decision.actions:
                first_action = decision.actions[0]
            elif decision.preview_actions:
                first_action = decision.preview_actions[0]
            raw_kind = first_action.get("action_kind") if isinstance(first_action, Mapping) else None
            raw_summary = first_action.get("summary") if isinstance(first_action, Mapping) else None
            hook_decisions.append(
                {
                    "event_id": redact_rex_text(trace_event_id)[0],
                    "hook_id": redact_rex_text(decision.hook_id)[0],
                    "outcome": decision.outcome.value,
                    "reason_code": decision.reason_code,
                    "explanation": redact_rex_text(decision.explanation)[0],
                    "action_kind": str(raw_kind) if raw_kind is not None else None,
                    "action_summary": (
                        redact_rex_text(str(raw_summary))[0] if raw_summary else None
                    ),
                }
            )

    events_summary: list[dict[str, Any]] = []
    failed_count = 0
    for item in batch.outcomes:
        if item.status == "failed":
            failed_count += 1
        redacted_ev = item.rex_event.to_redacted_dict()
        events_summary.append(
            {
                "event_id": redacted_ev["event_id"],
                "source_event_id": redacted_ev["source_event_id"],
                "server": redacted_ev["server"],
                "subscription_id": redacted_ev["subscription_id"],
                "kind": redacted_ev["kind"],
                "event_name": redacted_ev["event_name"],
                "priority": redacted_ev["priority"],
                "status": item.status,
                "acked": item.acked,
                "coalesced_count": redacted_ev["coalesced_count"],
                "summary": redacted_ev["summary"],
                "error": redact_rex_text(item.error)[0] if item.error else None,
            }
        )

    safe_terminated: dict[str, Any] = {}
    for sub_id, err_map in sorted(batch.terminated.items()):
        safe_terminated[redact_rex_text(sub_id)[0]] = redact_rex_mapping(err_map)[0]

    safe_metrics = redact_rex_mapping(batch.metrics_snapshot)[0] if batch.metrics_snapshot else {}
    degraded_raw = safe_metrics.get("degraded_reason")
    degraded_reason = redact_rex_text(str(degraded_raw))[0] if degraded_raw else None

    return {
        "schema_version": REX_EVENT_SCHEMA_VERSION,
        "redacted": True,
        "dry_run": batch.dry_run,
        "mcp_home": str(resolved_home.root),
        "subscriptions_store": str(resolved_home.state / "events_subscriptions.json"),
        "subscriptions_considered": subscriptions_considered,
        "subscriptions_targeted": [redact_rex_text(sid)[0] for sid in subscriptions_targeted],
        "skipped_subscriptions": [redact_rex_mapping(entry)[0] for entry in skipped_subscriptions],
        "registered_hooks": [redact_rex_text(hid)[0] for hid in registered_hooks],
        "counts": {
            "total": len(batch.outcomes),
            "dispatched": batch.dispatched_count,
            "coalesced": batch.coalesced_count,
            "deduped": batch.deduped_count,
            "acked": batch.acked_count,
            "failed": failed_count,
            "hook_executed": hook_executed,
            "hook_dry_run": hook_dry_run,
            "hook_refused": hook_refused,
            "hook_failed": hook_failed,
            "panel_updates": len(batch.planned_panel_updates),
        },
        "events": events_summary,
        "hook_decisions": hook_decisions,
        "panel_updates": [update.to_dict() for update in batch.planned_panel_updates],
        "gaps": [redact_rex_mapping(gap.to_dict())[0] for gap in batch.gaps],
        "terminated": safe_terminated,
        "mode_switches": {
            redact_rex_text(sid)[0]: list(switches)
            for sid, switches in sorted(batch.mode_switches.items())
        },
        "metrics": safe_metrics,
        "degraded_reason": degraded_reason,
    }


async def run_bounded_dispatch_async(
    *,
    home: Home | None = None,
    dispatcher: McpEventsRexDispatcher | None = None,
    hook_engine: RexEventHookEngine | None = None,
    hooks_store_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    dry_run: bool = False,
    duration_seconds: float = 2.0,
    max_events_per_subscription: int | None = 25,
    server_id: str | None = None,
    subscription_id: str | None = None,
    rex_session_id: str | None = None,
    panel_controller: GlyphFloatingPanelController | None = None,
    raise_on_failure: bool = False,
) -> dict[str, Any]:
    """Run one safe bounded `McpEventsRexDispatcher` pass over active/pending SEP-3415 subscriptions."""
    if not math.isfinite(duration_seconds) or duration_seconds < 0.0 or duration_seconds > _MAX_DISPATCH_DURATION_SECONDS:
        raise ValueError(f"duration_seconds must be between 0 and {_MAX_DISPATCH_DURATION_SECONDS:g}")
    if max_events_per_subscription is not None and (
        type(max_events_per_subscription) is not int
        or max_events_per_subscription < 1
        or max_events_per_subscription > _MAX_DISPATCH_EVENTS_PER_SUB
    ):
        raise ValueError(f"max_events_per_subscription must be an integer between 1 and {_MAX_DISPATCH_EVENTS_PER_SUB}")

    resolved_home = home or (
        dispatcher.home if dispatcher is not None and dispatcher.home is not None else Home()
    )
    store = SubscriptionStore(resolved_home)
    records = store.list(server=server_id)
    if subscription_id is not None:
        matched = [rec for rec in records if rec.id == subscription_id]
        if not matched:
            raise McpRexDispatchError(
                f"unknown subscription {subscription_id!r}",
                code="subscription_not_found",
            )
        records = matched

    targets: list[ServerSubscriptionTarget] = []
    skipped: list[dict[str, Any]] = []
    hub_targets = (
        dispatcher.hub._active_targets
        if dispatcher is not None and dispatcher.hub is not None
        else {}
    )
    for rec in records:
        if rec.status in (SubscriptionStatus.REVOKED.value, SubscriptionStatus.TERMINATED.value):
            err_msg = ""
            if isinstance(rec.last_error, Mapping):
                err_msg = str(rec.last_error.get("message") or rec.last_error.get("code") or "")
            skipped.append(
                {
                    "subscription_id": rec.id,
                    "server": rec.server,
                    "status": rec.status,
                    "reason": redact_rex_text(err_msg or f"subscription is {rec.status}")[0],
                }
            )
            continue
        existing_target = hub_targets.get(rec.id)
        if existing_target is not None:
            targets.append(existing_target)
            continue
        try:
            srv = load_server_def(resolved_home, rec.server)
        except McpRefusal as refusal:
            skipped.append(
                {
                    "subscription_id": rec.id,
                    "server": rec.server,
                    "status": rec.status,
                    "reason": redact_rex_text(f"{refusal.code}: {refusal.cause}")[0],
                }
            )
            continue
        targets.append(ServerSubscriptionTarget(server=srv, subscription_id=rec.id))

    active_dispatcher = dispatcher
    if active_dispatcher is None:
        resolved_hooks_path = (
            Path(hooks_store_path) if hooks_store_path is not None else _default_hooks_store_path()
        )
        engine = hook_engine or RexEventHookEngine(state_path=resolved_hooks_path)
        resolved_state_dir = (
            Path(state_dir) if state_dir is not None else default_dispatcher_state_dir(resolved_home)
        )
        active_dispatcher = McpEventsRexDispatcher(
            home=resolved_home,
            hook_engine=engine,
            panel_controller=panel_controller,
            rex_session_id=rex_session_id,
            state_dir=resolved_state_dir,
            dry_run=dry_run,
        )

    batch = await active_dispatcher.fan_in(
        targets,
        duration_seconds=duration_seconds,
        max_events_per_subscription=max_events_per_subscription,
        dry_run=dry_run,
        raise_on_failure=raise_on_failure,
    )
    return _summarize_batch_outcome(
        batch,
        resolved_home=resolved_home,
        subscriptions_considered=len(records),
        subscriptions_targeted=[t.subscription_id for t in targets],
        skipped_subscriptions=skipped,
        registered_hooks=active_dispatcher.hook_engine.registered_hook_ids,
    )


def run_bounded_dispatch(
    *,
    home: Home | None = None,
    dispatcher: McpEventsRexDispatcher | None = None,
    hook_engine: RexEventHookEngine | None = None,
    hooks_store_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    dry_run: bool = False,
    duration_seconds: float = 2.0,
    max_events_per_subscription: int | None = 25,
    server_id: str | None = None,
    subscription_id: str | None = None,
    rex_session_id: str | None = None,
    panel_controller: GlyphFloatingPanelController | None = None,
    raise_on_failure: bool = False,
) -> dict[str, Any]:
    """Synchronous entry point for one safe bounded `McpEventsRexDispatcher` pass."""
    return anyio.run(
        functools.partial(
            run_bounded_dispatch_async,
            home=home,
            dispatcher=dispatcher,
            hook_engine=hook_engine,
            hooks_store_path=hooks_store_path,
            state_dir=state_dir,
            dry_run=dry_run,
            duration_seconds=duration_seconds,
            max_events_per_subscription=max_events_per_subscription,
            server_id=server_id,
            subscription_id=subscription_id,
            rex_session_id=rex_session_id,
            panel_controller=panel_controller,
            raise_on_failure=raise_on_failure,
        )
    )
