"""Typed decode boundary for daemon subscription frames.

Every drained frame passes `decode_frame` once, before any listener or projection reads it.
A frame either decodes to a `WireFrame` whose fields every downstream reader relies on are
present and well typed, or to a `WireRefusal` naming the fault and the key path. The boundary
never raises: a malformed daemon frame becomes a visible refusal, not a TUI crash.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from .agent_stall import LastSign, StallReason
from .limits import LIMITS
from .model_catalog_schema import CatalogFreshness, CatalogOrigin, CatalogUpdateReason
from .transcript_frames import MessagePhase

__all__ = [
    "FrameType",
    "HistoryRows",
    "WireError",
    "WireFault",
    "WireFrame",
    "WireRefusal",
    "decode_frame",
    "history_rows",
]

IDENTIFIER_MAX = LIMITS.wire_identifier_max
INT_MIN, INT_MAX = -(2**63), 2**63 - 1


class WireFault(StrEnum):
    MISSING = "missing"
    WRONG_TYPE = "wrong_type"
    OUT_OF_RANGE = "out_of_range"
    NOT_FINITE = "not_finite"
    TOO_LARGE = "too_large"


class WithdrawnStatus(StrEnum):
    """`input.withdrawn` carries the flattened `Input::Withdrawn` tag (engine-core delivery.rs)."""

    WITHDRAWN = "withdrawn"


class InputDelivery(StrEnum):
    """`delivery` on input facts: only turn-scoped steers set it (turn_steering.rs)."""

    TURN_ONLY = "turn_only"


class NoticeLevel(StrEnum):
    """`agent.notice` level (agent_tools.rs `NoticeLevel`, snake_case)."""

    INFO = "info"
    WARNING = "warning"


class PanelOp(StrEnum):
    """`panel.updated` op (agent_tools/panel.rs `apply`)."""

    MOUNTED = "mounted"
    REVISED = "revised"
    RETIRED = "retired"
    HIDDEN = "hidden"
    SHOWN = "shown"


class PanelBadge(StrEnum):
    """`panel.stale`/`panel.fresh` badge (agent_tools/panel.rs `after_monitor_tick`)."""

    DATA_STALLED = "data_stalled"


class SideTurnPhase(StrEnum):
    RUNNING = "running"
    STOPPING = "stopping"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETE = "complete"
    CANCELLED = "cancelled"
    REFUSED = "refused"
    UNKNOWN = "unknown"


class FrameType(StrEnum):
    EVENT = "event"
    LIVE = "live"
    HISTORY = "history"
    CAUGHT_UP = "caught_up"
    RESYNCING = "resyncing"
    REFUSED = "refused"
    DISCONNECTED = "disconnected"


class WireError(ValueError):
    """One field failed its reader; `path` is the dotted key path from the frame body."""

    def __init__(self, fault: WireFault, path: str) -> None:
        super().__init__(f"{fault} at {path}")
        self.fault = fault
        self.path = path


@dataclass(frozen=True, slots=True)
class WireFrame:
    type: FrameType
    body: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class WireRefusal:
    type: FrameType | None
    fault: WireFault
    path: str
    sequence: int | None
    kind: str | None

    @property
    def words(self) -> str:
        """The line a person reads: what was left out."""
        if self.sequence is not None:
            return f"Event #{self.sequence} not readable"
        return "Live reply not readable" if self.type is FrameType.LIVE else "Part of the history not readable"

    @property
    def label(self) -> str:
        """The record `/event` keeps: which field broke which rule."""
        where = f"#{self.sequence}" if self.sequence is not None else "frame"
        return f"Unreadable {self.type or 'frame'} {where} · {self.fault} at {self.path}"


# ---- field readers --------------------------------------------------------------------

_ABSENT = object()


def _get(fields: Mapping[str, Any], name: str, path: str) -> Any:
    value = fields.get(name, _ABSENT)
    if value is _ABSENT:
        raise WireError(WireFault.MISSING, path)
    return value


def obj(fields: Mapping[str, Any], name: str, path: str) -> Mapping[str, Any]:
    value = _get(fields, name, path)
    if not isinstance(value, Mapping):
        raise WireError(WireFault.WRONG_TYPE, path)
    return value


def opt_obj(fields: Mapping[str, Any], name: str, path: str) -> Mapping[str, Any] | None:
    value = fields.get(name)
    if value is not None and not isinstance(value, Mapping):
        raise WireError(WireFault.WRONG_TYPE, path)
    return value


def text(fields: Mapping[str, Any], name: str, path: str, *, limit: int | None = None) -> str:
    value = _get(fields, name, path)
    if not isinstance(value, str):
        raise WireError(WireFault.WRONG_TYPE, path)
    if limit is not None and len(value) > limit:
        raise WireError(WireFault.TOO_LARGE, path)
    return value


def ident(fields: Mapping[str, Any], name: str, path: str) -> str:
    value = text(fields, name, path, limit=IDENTIFIER_MAX)
    if not value:
        raise WireError(WireFault.OUT_OF_RANGE, path)
    return value


def opt_text(fields: Mapping[str, Any], name: str, path: str, *, limit: int | None = IDENTIFIER_MAX) -> str | None:
    if fields.get(name) is None:
        return None
    return text(fields, name, path, limit=limit)


def choice(fields: Mapping[str, Any], name: str, path: str, values: type[StrEnum]) -> str:
    """A closed enum with no UNKNOWN member: an unlisted string is out of range."""
    value = text(fields, name, path, limit=IDENTIFIER_MAX)
    if value not in values.__members__.values():
        raise WireError(WireFault.OUT_OF_RANGE, path)
    return value


def integer(fields: Mapping[str, Any], name: str, path: str, *, low: int = INT_MIN) -> int:
    value = _get(fields, name, path)
    if isinstance(value, float) and not math.isfinite(value):
        raise WireError(WireFault.NOT_FINITE, path)
    if type(value) is not int:
        raise WireError(WireFault.WRONG_TYPE, path)
    if not low <= value <= INT_MAX:
        raise WireError(WireFault.OUT_OF_RANGE, path)
    return value


def opt_integer(fields: Mapping[str, Any], name: str, path: str, *, low: int = INT_MIN) -> int | None:
    if fields.get(name) is None:
        return None
    return integer(fields, name, path, low=low)


def boolean(fields: Mapping[str, Any], name: str, path: str) -> bool:
    value = _get(fields, name, path)
    if type(value) is not bool:
        raise WireError(WireFault.WRONG_TYPE, path)
    return value


def texts(fields: Mapping[str, Any], name: str, path: str) -> list[str]:
    value = _get(fields, name, path)
    if not isinstance(value, list):
        raise WireError(WireFault.WRONG_TYPE, path)
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise WireError(WireFault.WRONG_TYPE, f"{path}.{index}")
    return value


def timestamp(fields: Mapping[str, Any], name: str, path: str) -> None:
    if fields.get(name) is None:
        return
    value = text(fields, name, path, limit=LIMITS.wire_timestamp_chars_max)
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise WireError(WireFault.OUT_OF_RANGE, path) from None


# ---- event payload schemas ------------------------------------------------------------


def _message(display: Mapping[str, Any], at: str) -> None:
    ident(display, "message_id", f"{at}.message_id")
    integer(display, "index", f"{at}.index", low=0)
    choice(display, "phase", f"{at}.phase", MessagePhase)
    boolean(display, "stream_final", f"{at}.stream_final")
    text(display, "text", f"{at}.text")


def _finish(fields: Mapping[str, Any], at: str) -> None:
    text(fields, "outcome", f"{at}.outcome", limit=IDENTIFIER_MAX)
    opt_integer(fields, "exit_code", f"{at}.exit_code")
    opt_integer(fields, "duration_ms", f"{at}.duration_ms", low=0)
    texts(fields, "preview", f"{at}.preview")
    integer(fields, "omitted_lines", f"{at}.omitted_lines", low=0)


def _event_payload(kind: str, event: Mapping[str, Any]) -> None:
    payload = obj(event, "payload", "payload")
    change = opt_obj(event, "history_change", "history_change")
    row = opt_obj(change, "upsert", "history_change.upsert") if change is not None else None
    display, display_at = (row, "history_change.upsert") if row is not None else (payload, "payload")
    opt_text(payload, "id", "payload.id")
    match kind:
        case "message.completed":
            ident(payload, "message_id", "payload.message_id")
            _message(display, display_at)
        case "reasoning.summary":
            ident(payload, "item", "payload.item")
            text(display, "text", f"{display_at}.text")
        case "tool.started":
            ident(payload, "tool_id", "payload.tool_id")
            text(payload, "target", "payload.target")
            ident(display, "tool_id", f"{display_at}.tool_id")
            text(display, "tool_kind" if row is not None else "kind",
                 f"{display_at}.{'tool_kind' if row is not None else 'kind'}", limit=IDENTIFIER_MAX)
            text(display, "target", f"{display_at}.target")
            opt_text(display, "parent_tool_id", f"{display_at}.parent_tool_id")
            if row is not None and (finish := opt_obj(row, "finish", f"{display_at}.finish")) is not None:
                _finish(finish, f"{display_at}.finish")
        case "tool.finished":
            ident(payload, "tool_id", "payload.tool_id")
            opt_obj(payload, "pin", "payload.pin")
            if row is not None:
                _finish(obj(row, "finish", f"{display_at}.finish"), f"{display_at}.finish")
            else:
                _finish(payload, "payload")
        case "file.changed":
            opt_text(payload, "tool_id", "payload.tool_id")
            text(payload, "path", "payload.path")
            opt_text(payload, "rename_to", "payload.rename_to", limit=None)
        case "step.answered":
            calls = payload.get("function_calls")
            if not isinstance(calls, list):
                raise WireError(WireFault.WRONG_TYPE, "payload.function_calls")
            if calls:
                if not isinstance(calls[0], Mapping):
                    raise WireError(WireFault.WRONG_TYPE, "payload.function_calls.0")
                ident(calls[0], "name", "payload.function_calls.0.name")
            receipt = opt_obj(payload, "receipt", "payload.receipt")
            if receipt is not None and (messages := receipt.get("messages")) is not None:
                if not isinstance(messages, list):
                    raise WireError(WireFault.WRONG_TYPE, "payload.receipt.messages")
                if messages:
                    if not isinstance(messages[-1], Mapping):
                        raise WireError(WireFault.WRONG_TYPE, "payload.receipt.messages.last")
                    text(messages[-1], "text", "payload.receipt.messages.last.text")
        case "turn.finished":
            outcome = obj(payload, "outcome", "payload.outcome")
            text(outcome, "kind", "payload.outcome.kind", limit=IDENTIFIER_MAX)
            if (fault := opt_obj(payload, "fault", "payload.fault")) is not None:
                opt_text(fault, "label", "payload.fault.label", limit=None)
            opt_integer(payload, "repeated_calls", "payload.repeated_calls", low=0)
        case "turn.reserved":
            text(payload, "role", "payload.role", limit=IDENTIFIER_MAX)
            text(payload, "provider", "payload.provider", limit=IDENTIFIER_MAX)
            for name in ("model", "effort", "service_tier"):
                opt_text(payload, name, f"payload.{name}")
            if payload.get("steerable") is not None:
                boolean(payload, "steerable", "payload.steerable")
        case "node.opened":
            ident(payload, "node", "payload.node")
        case "node.status" | "node.closed":
            ident(payload, "node", "payload.node")
            text(payload, "status", "payload.status", limit=IDENTIFIER_MAX)
        case "input.steer_step_included":
            ident(payload, "operation", "payload.operation")
            turn = ident(payload, "turn", "payload.turn")
            if turn != event.get("turn") or payload.get("delivery") != "turn_only":
                raise WireError(WireFault.OUT_OF_RANGE, "payload.turn_or_delivery")
            integer(payload, "step", "payload.step", low=1)
            integer(payload, "requested_seq", "payload.requested_seq", low=1)
            digest = text(payload, "request_digest", "payload.request_digest", limit=64)
            if len(digest) != 64 or not all(character in "0123456789abcdef" for character in digest):
                raise WireError(WireFault.OUT_OF_RANGE, "payload.request_digest")
        case "input.withdrawn":
            # Queue path (input_queue.rs append_status): {id, target, status, steering};
            # `/steer` path (turn_steering.rs disposition): {id, status, operation, outcome, delivery}.
            ident(payload, "id", "payload.id")
            choice(payload, "status", "payload.status", WithdrawnStatus)
            for name in ("target", "operation", "outcome"):
                opt_text(payload, name, f"payload.{name}")
            if payload.get("delivery") is not None:
                choice(payload, "delivery", "payload.delivery", InputDelivery)
            opt_obj(payload, "steering", "payload.steering")
        case "advice.completed":
            # advice/jobs.rs complete: {job, state, reason, detail, fault}; a failed job renders.
            ident(payload, "job", "payload.job")
            text(payload, "state", "payload.state", limit=IDENTIFIER_MAX)
            opt_text(payload, "reason", "payload.reason", limit=None)
        case "agent.message_refused":
            # messaging.rs, three shapes: {from, reason: Refusal text, refusal},
            # {from, reason: fault code, fault, cause}, {from, message_index, refusal}.
            if payload.get("reason") is not None:
                text(payload, "reason", "payload.reason", limit=None)
            else:
                refusal = obj(payload, "refusal", "payload.refusal")
                text(refusal, "code", "payload.refusal.code", limit=IDENTIFIER_MAX)
        case "approval.refused":
            # provider_approval.rs: {id, request: u64 server request id, refusal: Refusal}.
            refusal = obj(payload, "refusal", "payload.refusal")
            text(refusal, "code", "payload.refusal.code", limit=IDENTIFIER_MAX)
        case "agent.notice":
            # agent_tools.rs notify_user: {from, text, level, call}.
            text(payload, "from", "payload.from", limit=IDENTIFIER_MAX)
            text(payload, "text", "payload.text")
            choice(payload, "level", "payload.level", NoticeLevel)
        case "tool.approval_pending":
            ident(payload, "effect_id", "payload.effect_id")
        case "turn.awaiting_wake":
            # awaiting_wake.rs: {step, pending: [node, …]}; Core's turn ended on its delegation.
            integer(payload, "step", "payload.step", low=0)
            pending = _get(payload, "pending", "payload.pending")
            if not isinstance(pending, list) or not pending:
                raise WireError(WireFault.WRONG_TYPE, "payload.pending")
            for index, node in enumerate(pending):
                ident({"node": node}, "node", f"payload.pending[{index}]")
        case "wake.fired":
            # wakes.rs fire: {key, role, trigger: {deadline: {at_ms, by?}} | {signal: {kind, seq}}, observed_at}.
            ident(payload, "key", "payload.key")
            text(payload, "role", "payload.role", limit=IDENTIFIER_MAX)
            trigger = obj(payload, "trigger", "payload.trigger")
            if (signal := opt_obj(trigger, "signal", "payload.trigger.signal")) is not None:
                text(signal, "kind", "payload.trigger.signal.kind", limit=IDENTIFIER_MAX)
                integer(signal, "seq", "payload.trigger.signal.seq", low=0)
            elif (monitor := opt_obj(trigger, "monitor", "payload.trigger.monitor")) is not None:
                # wakes/ticker.rs journal_pass: {monitor: {id, owner_role, spec}, snapshot, observed_at}.
                ident(obj(monitor, "monitor", "payload.trigger.monitor.monitor"), "id",
                      "payload.trigger.monitor.monitor.id")
            else:
                deadline = obj(trigger, "deadline", "payload.trigger.deadline")
                integer(deadline, "at_ms", "payload.trigger.deadline.at_ms", low=0)
                opt_text(deadline, "by", "payload.trigger.deadline.by", limit=IDENTIFIER_MAX)
        case "monitor.fired":
            # monitors/facts.rs record_fired: {monitor_id, owner, condition: {type, ...}, evidence, observed_at}.
            ident(payload, "monitor_id", "payload.monitor_id")
            text(payload, "owner", "payload.owner", limit=IDENTIFIER_MAX)
            text(obj(payload, "condition", "payload.condition"), "type", "payload.condition.type",
                 limit=IDENTIFIER_MAX)
            obj(payload, "evidence", "payload.evidence")
        case "monitor.evidence.revised":
            # monitors/facts.rs record_evidence_revised: immutable revision amending one occurrence.
            ident(payload, "occurrence_id", "payload.occurrence_id")
            ident(payload, "monitor_id", "payload.monitor_id")
            text(payload, "owner", "payload.owner", limit=IDENTIFIER_MAX)
            integer(payload, "monitor_fact_seq", "payload.monitor_fact_seq", low=1)
            integer(payload, "evidence_revision", "payload.evidence_revision", low=2)
            obj(payload, "evidence", "payload.evidence")
        case "panel.updated":
            # agent_tools/panel.rs apply: {op, panel_id, monitors, call}; mount and revise also
            # carry {source, view_spec: {view, stale_after_ms}}.
            ident(payload, "panel_id", "payload.panel_id")
            texts(payload, "monitors", "payload.monitors")
            text(payload, "call", "payload.call", limit=IDENTIFIER_MAX)
            if choice(payload, "op", "payload.op", PanelOp) != PanelOp.RETIRED:
                text(payload, "source", "payload.source", limit=IDENTIFIER_MAX)
                spec = obj(payload, "view_spec", "payload.view_spec")
                text(spec, "view", "payload.view_spec.view", limit=IDENTIFIER_MAX)
                integer(spec, "stale_after_ms", "payload.view_spec.stale_after_ms", low=1)
        case "panel.stale" | "panel.fresh":
            # agent_tools/panel.rs after_monitor_tick: {panel_id, source, badge}; stale adds {monitor}.
            ident(payload, "panel_id", "payload.panel_id")
            text(payload, "source", "payload.source", limit=IDENTIFIER_MAX)
            choice(payload, "badge", "payload.badge", PanelBadge)
            if kind == "panel.stale":
                ident(payload, "monitor", "payload.monitor")
        case "agent.profile.applied":
            # profile_agents/applied.rs record: {version, by: {kind, name?}, change: {op, ...}, turn}.
            integer(payload, "version", "payload.version", low=1)
            by = obj(payload, "by", "payload.by")
            text(by, "kind", "payload.by.kind", limit=IDENTIFIER_MAX)
            opt_text(by, "name", "payload.by.name")
            text(obj(payload, "change", "payload.change"), "op", "payload.change.op", limit=IDENTIFIER_MAX)
        case "provider.paused" | "provider.resumed":
            # turn_settlement.rs pause / resume_provider: {provider, reason}.
            text(payload, "provider", "payload.provider", limit=IDENTIFIER_MAX)
            text(payload, "reason", "payload.reason", limit=IDENTIFIER_MAX)
        case "turn.steer_refused":
            # step_steering.rs SteerRefused: {turn, operation, code, requeued_as?}.
            text(payload, "code", "payload.code", limit=IDENTIFIER_MAX)
            opt_text(payload, "requeued_as", "payload.requeued_as")
        case "mcp.event":
            # mcp_bridge/events.rs EventFact: {server, event_id, kind, method, ...}.
            ident(payload, "server", "payload.server")
            ident(payload, "event_id", "payload.event_id")
            text(payload, "kind", "payload.kind", limit=IDENTIFIER_MAX)
            text(payload, "method", "payload.method", limit=IDENTIFIER_MAX)
            opt_text(payload, "event_name", "payload.event_name", limit=IDENTIFIER_MAX)
            opt_text(payload, "subscription_id", "payload.subscription_id", limit=IDENTIFIER_MAX)
            opt_text(payload, "cursor", "payload.cursor", limit=None)
            opt_text(payload, "resource_uri", "payload.resource_uri", limit=None)
            opt_text(payload, "level", "payload.level")
            opt_text(payload, "summary", "payload.summary", limit=None)
            opt_integer(payload, "observed_at", "payload.observed_at", low=0)
        case "model/updated":
            # SUB-611: scoped catalog update notification (model_catalog.py / model_catalog.rs).
            ident(payload, "schema_version", "payload.schema_version")
            scope = obj(payload, "scope", "payload.scope")
            for field in ("provider", "account", "workspace", "session", "role"):
                opt_text(scope, field, f"payload.scope.{field}")
            ident(payload, "revision", "payload.revision")
            opt_text(payload, "previous_revision", "payload.previous_revision")
            choice(payload, "freshness", "payload.freshness", CatalogFreshness)
            choice(payload, "origin", "payload.origin", CatalogOrigin)
            ident(payload, "observed_at", "payload.observed_at")
            timestamp(payload, "observed_at", "payload.observed_at")
            timestamp(payload, "expires_at", "payload.expires_at")
            choice(payload, "reason", "payload.reason", CatalogUpdateReason)
            for list_field in ("added", "removed", "changed"):
                entries = payload.get(list_field)
                if entries is None:
                    continue
                if not isinstance(entries, list):
                    raise WireError(WireFault.WRONG_TYPE, f"payload.{list_field}")
                for idx, entry in enumerate(entries):
                    entry_path = f"payload.{list_field}.{idx}"
                    if not isinstance(entry, Mapping):
                        raise WireError(WireFault.WRONG_TYPE, entry_path)
                    ident(entry, "provider_id", f"{entry_path}.provider_id")
                    ident(entry, "model_id", f"{entry_path}.model_id")


def _event(body: Mapping[str, Any]) -> None:
    event = obj(body, "event", "event")
    integer(event, "seq", "event.seq", low=0)
    kind = ident(event, "kind", "event.kind")
    opt_text(event, "turn", "event.turn")
    opt_text(event, "run", "event.run")
    timestamp(event, "at", "event.at")
    try:
        _event_payload(kind, event)
    except WireError as error:
        raise WireError(error.fault, f"event.{error.path}") from None


def _live(body: Mapping[str, Any]) -> None:
    frame = obj(body, "frame", "frame")
    kind = ident(frame, "kind", "frame.kind")
    opt_text(frame, "turn", "frame.turn")
    if kind == "turn.progress":
        text(frame, "label", "frame.label", limit=IDENTIFIER_MAX)


def connection_error(fields: Mapping[str, Any], name: str, path: str) -> BaseException | str:
    """A connection fault: the subscription thread (client.py) publishes the transport
    exception itself, so an exception is the typed form; text is accepted from a peer."""
    value = _get(fields, name, path)
    if isinstance(value, BaseException):
        return value
    return text(fields, name, path, limit=None)


def _connection(body: Mapping[str, Any]) -> None:
    connection_error(body, "error", "error")


def _history(body: Mapping[str, Any]) -> None:
    history = obj(body, "history", "history")
    state = obj(body, "state", "state")
    integer(history, "cursor", "history.cursor", low=0)
    text(history, "run", "history.run", limit=IDENTIFIER_MAX)
    opt_obj(state, "workflow_event", "state.workflow_event")
    if clocks := opt_obj(state, "open_tool_clocks", "state.open_tool_clocks"):
        for seq in clocks:
            timestamp(clocks, seq, f"state.open_tool_clocks.{seq}")
    if (activity := state.get("side_activity")) is not None:
        if not isinstance(activity, list):
            raise WireError(WireFault.WRONG_TYPE, "state.side_activity")
        if len(activity) > 64:
            raise WireError(WireFault.TOO_LARGE, "state.side_activity")
        for index, row in enumerate(activity):
            path = f"state.side_activity.{index}"
            if not isinstance(row, Mapping):
                raise WireError(WireFault.WRONG_TYPE, path)
            ident(row, "role", f"{path}.role")
            ident(row, "turn", f"{path}.turn")
            choice(row, "phase", f"{path}.phase", SideTurnPhase)
            timestamp(row, "started_at", f"{path}.started_at")
            timestamp(row, "inference_at", f"{path}.inference_at")
            opt_text(row, "inference_summary", f"{path}.inference_summary", limit=LIMITS.wire_side_activity_summary_chars_max)
            opt_text(row, "model", f"{path}.model", limit=LIMITS.wire_side_activity_model_chars_max)
            opt_text(row, "effort", f"{path}.effort", limit=LIMITS.wire_side_activity_effort_chars_max)
            if (progress := opt_obj(row, "progress", f"{path}.progress")) is not None:
                _agent_progress(progress, f"{path}.progress")


def _agent_progress(progress: Mapping[str, Any], path: str) -> None:
    """`src/agent_progress.rs`: null token counts are unreported, never zero."""
    timestamp(progress, "finished_at", f"{path}.finished_at")
    for side in ("input_tokens", "output_tokens", "repeated_calls"):
        opt_integer(progress, side, f"{path}.{side}", low=0)
    if (handoff := opt_obj(progress, "handoff", f"{path}.handoff")) is not None:
        integer(handoff, "seq", f"{path}.handoff.seq", low=1)
        boolean(handoff, "delivered", f"{path}.handoff.delivered")
    if (outcome := opt_obj(progress, "outcome", f"{path}.outcome")) is not None:
        text(outcome, "kind", f"{path}.outcome.kind", limit=IDENTIFIER_MAX)
        opt_text(outcome, "reason", f"{path}.outcome.reason", limit=IDENTIFIER_MAX)
    if (stall := opt_obj(progress, "stall", f"{path}.stall")) is not None:
        _open_stall(stall, f"{path}.stall")


def _open_stall(stall: Mapping[str, Any], path: str) -> None:
    """`src/worker_stall.rs` `OpenStall`: the fields `Stall.decode` reads."""
    integer(stall, "stalled_seq", f"{path}.stalled_seq", low=1)
    timestamp(stall, "at", f"{path}.at")
    integer(stall, "silent_ms", f"{path}.silent_ms", low=0)
    sign = obj(stall, "last_sign", f"{path}.last_sign")
    if choice(sign, "kind", f"{path}.last_sign.kind", LastSign) == LastSign.FACT:
        ident(sign, "fact", f"{path}.last_sign.fact")
        integer(sign, "seq", f"{path}.last_sign.seq", low=1)
    reason = obj(stall, "reason", f"{path}.reason")
    if choice(reason, "kind", f"{path}.reason.kind", StallReason) == StallReason.PROVIDER_RETRY:
        ident(reason, "label", f"{path}.reason.label")


_BODY: dict[FrameType, Callable[[Mapping[str, Any]], None]] = {
    FrameType.EVENT: _event,
    FrameType.LIVE: _live,
    FrameType.HISTORY: _history,
    FrameType.REFUSED: _connection,
    FrameType.DISCONNECTED: _connection,
}


def _sequence(raw: Mapping[str, Any]) -> int | None:
    event = raw.get("event")
    seq = event.get("seq") if isinstance(event, Mapping) else None
    return seq if type(seq) is int and 0 <= seq <= INT_MAX else None


def decode_frame(raw: object) -> WireFrame | WireRefusal:
    """Decode one subscription frame. Never raises."""
    if not isinstance(raw, Mapping):
        return WireRefusal(None, WireFault.WRONG_TYPE, "frame", None, None)
    kind = raw.get("type")
    if not isinstance(kind, str):
        fault = WireFault.MISSING if kind is None else WireFault.WRONG_TYPE
        return WireRefusal(None, fault, "type", None, None)
    try:
        frame_type = FrameType(kind)
    except ValueError:
        return WireRefusal(None, WireFault.OUT_OF_RANGE, "type", None, None)
    try:
        if (check := _BODY.get(frame_type)) is not None:
            check(raw)
    except WireError as error:
        event = raw.get("event")
        event_kind = event.get("kind") if isinstance(event, Mapping) else None
        return WireRefusal(
            frame_type, error.fault, error.path, _sequence(raw),
            event_kind if isinstance(event_kind, str) and len(event_kind) <= IDENTIFIER_MAX else None,
        )
    return WireFrame(frame_type, raw)


# ---- history seed rows ----------------------------------------------------------------

# History lists keyed by sequence: event rows, then display blocks (`HistorySnapshot`).
_HISTORY_EVENTS = ("rows", "active_turns", "approvals")
_HISTORY_BLOCKS = ("transcript", "open_tools")


@dataclass(frozen=True, slots=True)
class HistoryRows:
    """A history frame's rows keyed by sequence; each unreadable row is one refusal."""

    events: dict[int, Mapping[str, Any]]
    blocks: dict[int, Mapping[str, Any]]
    refused: list[WireRefusal]


def _keyed(history: Mapping[str, Any], name: str, into: dict[int, Mapping[str, Any]],
           refused: list[WireRefusal]) -> None:
    at = f"history.{name}"
    items = history.get(name)
    if not isinstance(items, list):
        fault = WireFault.MISSING if items is None else WireFault.WRONG_TYPE
        refused.append(WireRefusal(FrameType.HISTORY, fault, at, None, None))
        return
    for index, item in enumerate(items):
        try:
            if not isinstance(item, Mapping):
                raise WireError(WireFault.WRONG_TYPE, f"{at}.{index}")
            sequence = integer(item, "seq", f"{at}.{index}.seq", low=0)
        except WireError as error:
            refused.append(WireRefusal(FrameType.HISTORY, error.fault, error.path, None, None))
            continue
        into[sequence] = item


def history_rows(history: Mapping[str, Any], state: Mapping[str, Any]) -> HistoryRows:
    """Key a decoded history frame's rows by sequence. Never raises.

    Only the envelope (`seq`) is read here; each merged row then passes `decode_frame` as
    an event, so one bad row becomes a refusal and the rest of the history still loads.
    """
    events: dict[int, Mapping[str, Any]] = {}
    blocks: dict[int, Mapping[str, Any]] = {}
    refused: list[WireRefusal] = []
    for name in _HISTORY_EVENTS:
        _keyed(history, name, events, refused)
    workflow = state.get("workflow_event")
    if workflow is not None:
        _keyed({"workflow_event": [workflow]}, "workflow_event", events, refused)
    for name in _HISTORY_BLOCKS:
        _keyed(history, name, blocks, refused)
    return HistoryRows(events, blocks, refused)
