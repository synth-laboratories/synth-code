"""Typed renderer inputs prepared after durable history hydration."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .render_types import NodePhase
from .transcript_frames import MessageCompleted, ToolKind, ToolOutcome

__all__ = [
    "EventKind",
    "FileChanged",
    "ReasoningSummary",
    "RenderEvent",
    "RenderNode",
    "TaskPhase",
    "ToolFinished",
    "ToolStarted",
    "TurnFinished",
    "TurnOutcome",
    "render_event",
    "render_node",
]


class EventKind(StrEnum):
    UNKNOWN = "?"
    AGENT_MESSAGE = "agent.message"
    AGENT_PANEL_REQUESTED = "agent.panel_requested"
    AGENT_UI_CHANGED = "agent.ui.changed"
    APPROVAL_CLOSED = "approval.closed"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    CONFIG_CHANGED = "config.changed"
    CONTEXT_COMPACTED = "context.compacted"
    CORE_MODEL_CHANGED = "core.model.changed"
    CORE_NOTIFICATION_REQUESTED = "core.notification.requested"
    CORE_PROFILE_ACTIVE = "core.profile.active"
    CORE_SERVICE_TIER_CHANGED = "core.service_tier.changed"
    CORE_STEER_REQUESTED = "core.steer.requested"
    CORE_TURN_SERVICE_TIER = "core.turn.service_tier"
    CORE_USER_NOTIFIED = "core.user.notified"
    EFFECT_APPROVED = "effect.approved"
    EFFECT_DENIED = "effect.denied"
    EFFECT_IN_DOUBT = "effect.in_doubt"
    EFFECT_PROPOSED = "effect.proposed"
    EFFECT_RECONCILED = "effect.reconciled"
    EFFECT_REFUSED = "effect.refused"
    EFFECT_SUCCEEDED = "effect.succeeded"
    FILE_CHANGED = "file.changed"
    INPUT_RECEIVED = "input.received"
    MESSAGE_COMPLETED = "message.completed"
    NODE_CLOSED = "node.closed"
    NODE_OPENED = "node.opened"
    NODE_STATUS = "node.status"
    NOTIFICATION_REQUESTED = "notification.requested"
    REASONING_SUMMARY = "reasoning.summary"
    RUN_FINISHED = "run.finished"
    SIDE_INTERVENTION_UNRESOLVED = "side.intervention.unresolved"
    SIDE_RECOMMENDATION = "side.recommendation"
    SOURCE_FACT = "source.fact"
    TERMINAL_COMMAND = "terminal.command"
    TOOL_FINISHED = "tool.finished"
    TOOL_STARTED = "tool.started"
    TURN_FINISHED = "turn.finished"
    TURN_RESERVED = "turn.reserved"
    USER_MESSAGE = "user.message"
    USER_STEER = "user.steer"

    CORE_AGENT_WOKEN = "core.agent.woken"
    CORE_INTENT_ADMITTED = "core.intent.admitted"
    CORE_INTENT_REJECTED = "core.intent.rejected"
    CORE_MACHINE_BLOCKED = "core.machine.blocked"
    CORE_MACHINE_RETURNED = "core.machine.returned"
    CORE_MACHINE_TRANSITION = "core.machine.transition"
    CORE_MACHINE_WOKEN = "core.machine.woken"
    CORE_MESSAGE_SENT = "core.message.sent"
    CORE_WAKE_BLOCKED = "core.wake.blocked"
    NOTIFICATION_DELIVERED = "notification.delivered"
    TURN_CANCEL_REQUESTED = "turn.cancel_requested"
    INPUT_QUEUED = "input.queued"
    INPUT_ADMITTED = "input.admitted"
    INPUT_STEERED = "input.steered"
    INPUT_WITHDRAWN = "input.withdrawn"
    INPUT_NOT_DELIVERED = "input.not_delivered"
    INPUT_QUARANTINED = "input.quarantined"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            return cls.UNKNOWN
        return None


class TurnOutcome(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    UNKNOWN = "?"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            return cls.UNKNOWN
        return None


class TaskPhase(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    DONE = "done"
    FAILED = "failed"
    UNKNOWN = "?"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            return cls.UNKNOWN
        return None


@dataclass(frozen=True, slots=True)
class ReasoningSummary:
    item: str
    text: str


@dataclass(frozen=True, slots=True)
class ToolFinished:
    tool_id: str
    outcome: ToolOutcome
    exit_code: int | None
    duration_ms: int | None
    preview: tuple[str, ...]
    omitted_lines: int
    retained: bool
    projected: bool

    @classmethod
    def decode(
        cls, tool_id: str, fields: Mapping[str, Any], *, projected: bool
    ) -> ToolFinished:
        return cls(
            tool_id,
            ToolOutcome(fields["outcome"]),
            fields.get("exit_code"),
            fields.get("duration_ms"),
            tuple(fields["preview"]),
            fields["omitted_lines"],
            bool(fields.get("pin") or fields.get("touched")),
            projected,
        )


@dataclass(frozen=True, slots=True)
class ToolStarted:
    tool_id: str
    tool_kind: ToolKind
    target: str
    parent_tool_id: str | None
    pinned: bool
    finish: ToolFinished | None


@dataclass(frozen=True, slots=True)
class FileChanged:
    tool_id: str | None
    path: str
    rename_to: str | None


@dataclass(frozen=True, slots=True)
class TurnFinished:
    outcome: TurnOutcome
    cancelled_label: str


TranscriptPayload = (
    MessageCompleted
    | ReasoningSummary
    | ToolStarted
    | ToolFinished
    | FileChanged
    | TurnFinished
)


@dataclass(frozen=True, slots=True)
class RenderNode:
    name: str
    phase: NodePhase


def _render_node(event: Mapping[str, Any], kind: EventKind) -> RenderNode | None:
    if kind not in {EventKind.NODE_OPENED, EventKind.NODE_STATUS, EventKind.NODE_CLOSED}:
        return None
    data = event["payload"]
    phase = NodePhase.OPEN if kind is EventKind.NODE_OPENED else NodePhase(data.get("status"))
    return RenderNode(data["node"], phase)


def render_node(event: Mapping[str, Any]) -> RenderNode | None:
    return event.node if isinstance(event, RenderEvent) else _render_node(event, EventKind(event["kind"]))


@dataclass(frozen=True, slots=True, eq=False)
class RenderEvent(Mapping[str, Any]):
    """One decoded event with its original envelope for legacy readers and trace."""

    wire: Mapping[str, Any]
    sequence: int
    kind: EventKind
    turn: str | None
    transcript: TranscriptPayload | None
    node: RenderNode | None

    def __getitem__(self, key: str) -> Any:
        return self.wire[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.wire)

    def __len__(self) -> int:
        return len(self.wire)


def render_event(event: Mapping[str, Any]) -> RenderEvent:
    if isinstance(event, RenderEvent):
        return event
    sequence = event["seq"]
    if type(sequence) is not int:
        raise ValueError(f"Renderer event {event['kind']!r} has an invalid sequence")
    kind = EventKind(event["kind"])
    return RenderEvent(
        event, sequence, kind, event.get("turn"), _transcript(event, kind), _render_node(event, kind)
    )


def _transcript(event: Mapping[str, Any], kind: EventKind) -> TranscriptPayload | None:
    data = event["payload"]
    change = event.get("history_change")
    row = change["upsert"] if change else None
    display = row if row is not None else data
    match kind:
        case EventKind.MESSAGE_COMPLETED:
            return MessageCompleted.decode(display)
        case EventKind.REASONING_SUMMARY:
            return ReasoningSummary(data["item"], display["text"])
        case EventKind.TOOL_STARTED:
            tool_id = display["tool_id"]
            finish = display["finish"] if row is not None else None
            return ToolStarted(
                tool_id,
                ToolKind(display["tool_kind"] if row is not None else display["kind"]),
                display["target"],
                display.get("parent_tool_id"),
                bool(data.get("pin")),
                ToolFinished.decode(tool_id, finish, projected=True)
                if finish is not None
                else None,
            )
        case EventKind.TOOL_FINISHED:
            return ToolFinished.decode(
                data["tool_id"],
                row["finish"] if row is not None else data,
                projected=row is not None,
            )
        case EventKind.FILE_CHANGED:
            return FileChanged(data.get("tool_id"), data["path"], data.get("rename_to"))
        case EventKind.TURN_FINISHED:
            return TurnFinished(
                TurnOutcome(data["outcome"]["kind"]),
                (data.get("fault") or {}).get("label", "Turn stopped"),
            )
        case _:
            return None
