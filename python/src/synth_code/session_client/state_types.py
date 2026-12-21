"""Immutable normalized session-state value objects and transcript parsers (SUB-619)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..turn_status import JournalConnection
from ..wire import WireRefusal

__all__ = [
    "ActiveTurnRecord",
    "BatchApplyResult",
    "BatchStatus",
    "ChangeBatch",
    "DelegatedNodeState",
    "ExecutionPhase",
    "FreshnessStatus",
    "LiveChunkState",
    "MachineSnapshot",
    "ObservedInputRecord",
    "PendingApproval",
    "RoleAutomationState",
    "RoleDimensionState",
    "RoleExecutionState",
    "RoleFreshnessState",
    "SessionSettings",
    "SessionStateView",
    "TranscriptEntry",
    "build_transcript_entry",
    "build_transcript_entry_from_block",
    "canonical_role",
    "side_phase_to_execution",
]

_ROLE_ALIASES: Mapping[str, str] = {"side": "advisor", "agent": "core"}


def canonical_role(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip().lower()
    return _ROLE_ALIASES.get(cleaned, cleaned)


class ExecutionPhase(StrEnum):
    """Per-role execution dimension (independent of automation and freshness)."""

    IDLE = "idle"
    RUNNING = "running"
    STOPPING = "stopping"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETE = "complete"
    CANCELLED = "cancelled"
    FAILED = "failed"
    REFUSED = "refused"
    UNKNOWN = "unknown"


class FreshnessStatus(StrEnum):
    """Per-role data freshness dimension (independent of execution and automation)."""

    CONNECTING = "connecting"
    LIVE = "live"
    STALE = "stale"
    RESYNCING = "resyncing"
    DISCONNECTED = "disconnected"
    UNKNOWN = "unknown"


class BatchStatus(StrEnum):
    """Disposition of applying one live change batch."""

    APPLIED = "applied"
    DUPLICATE_IGNORED = "duplicate_ignored"
    RESYNC_REQUIRED = "resync_required"


@dataclass(frozen=True, slots=True)
class ChangeBatch:
    """Contiguous durable change batch carrying explicit cursor bounds."""

    after: int
    through: int
    events: tuple[Mapping[str, Any], ...] = ()
    attachment_id: str | None = None
    generation: int | None = None

    def __post_init__(self) -> None:
        if type(self.after) is not int or self.after < 0:
            raise ValueError("ChangeBatch.after must be a non-negative integer")
        if type(self.through) is not int or self.through < self.after:
            raise ValueError("ChangeBatch.through must be an integer >= after")
        if not isinstance(self.events, tuple):
            object.__setattr__(self, "events", tuple(self.events))


@dataclass(frozen=True, slots=True)
class BatchApplyResult:
    """Outcome of applying a ``ChangeBatch`` to ``SessionStateReducer``."""

    status: BatchStatus
    cursor: int
    applied_count: int = 0
    refused_count: int = 0
    gap_after: int | None = None


@dataclass(frozen=True, slots=True)
class ActiveTurnRecord:
    """Authoritative active-turn entry sourced from snapshot + live turn events."""

    turn_id: str
    role: str
    phase: ExecutionPhase
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    service_tier: str | None = None
    steerable: bool = True
    started_at: str | None = None
    reserved_seq: int = 0
    trigger_kind: str | None = None
    cause_seq: int | None = None
    open_tools: tuple[str, ...] = ()
    owner_steering: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "turn_id": self.turn_id,
            "role": self.role,
            "phase": self.phase.value,
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "service_tier": self.service_tier,
            "steerable": self.steerable,
            "started_at": self.started_at,
            "reserved_seq": self.reserved_seq,
            "trigger_kind": self.trigger_kind,
            "cause_seq": self.cause_seq,
            "open_tools": list(self.open_tools),
            **({"owner_steering": self.owner_steering} if self.owner_steering is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class PendingApproval:
    """One runtime-owned pending approval entry."""

    approval_id: str
    kind: str
    seq: int
    turn_id: str | None = None
    role: str | None = None
    digest: str | None = None
    phase: str = "pending"

    def to_dict(self) -> dict[str, object]:
        return {
            "approval_id": self.approval_id,
            "kind": self.kind,
            "seq": self.seq,
            "turn_id": self.turn_id,
            "role": self.role,
            "digest": self.digest,
            "phase": self.phase,
        }


@dataclass(frozen=True, slots=True)
class DelegatedNodeState:
    """Authoritative state for one delegated child node."""

    node_id: str
    parent: str
    state: str
    node_class: str = "subagent"
    assignment: str = ""
    result: str | None = None
    last_seq: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "parent": self.parent,
            "state": self.state,
            "node_class": self.node_class,
            "assignment": self.assignment,
            "result": self.result,
            "last_seq": self.last_seq,
        }


@dataclass(frozen=True, slots=True)
class MachineSnapshot:
    """State of one automation state machine bound to a role."""

    name: str
    state: str
    count: int | None = None
    limit: int | None = None
    blocked: bool = False
    last_seq: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "state": self.state,
            "count": self.count,
            "limit": self.limit,
            "blocked": self.blocked,
            "last_seq": self.last_seq,
        }


@dataclass(frozen=True, slots=True)
class RoleExecutionState:
    """Dimension 1: Role execution state."""

    phase: ExecutionPhase = ExecutionPhase.IDLE
    active_turn_id: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    service_tier: str | None = None
    trigger_kind: str | None = None
    cause_seq: int | None = None
    started_at: str | None = None
    last_outcome: str | None = None
    last_inference_at: str | None = None
    last_inference_summary: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "phase": self.phase.value,
            "active_turn_id": self.active_turn_id,
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "service_tier": self.service_tier,
            "trigger_kind": self.trigger_kind,
            "cause_seq": self.cause_seq,
            "started_at": self.started_at,
            "last_outcome": self.last_outcome,
            "last_inference_at": self.last_inference_at,
            "last_inference_summary": self.last_inference_summary,
        }


@dataclass(frozen=True, slots=True)
class RoleAutomationState:
    """Dimension 2: Role automation state (armed wakes, confirmed deadlines, machines, policy)."""

    armed_signals: tuple[str, ...] = ()
    next_deadline_ms: int | None = None
    machines: tuple[MachineSnapshot, ...] = ()
    policy_version: int | None = None
    policy_summary: tuple[str, ...] = ()
    truncated: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "armed_signals": list(self.armed_signals),
            "next_deadline_ms": self.next_deadline_ms,
            "machines": [m.to_dict() for m in self.machines],
            "policy_version": self.policy_version,
            "policy_summary": list(self.policy_summary),
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class RoleFreshnessState:
    """Dimension 3: Role data freshness state (live link + panel/source staleness)."""

    status: FreshnessStatus = FreshnessStatus.CONNECTING
    stale_panels: frozenset[str] = frozenset()
    stale_reason: str | None = None
    last_fresh_seq: int | None = None
    observed_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "stale_panels": sorted(self.stale_panels),
            "stale_reason": self.stale_reason,
            "last_fresh_seq": self.last_fresh_seq,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True, slots=True)
class RoleDimensionState:
    """Three orthogonal dimensions tracked per role."""

    role: str
    execution: RoleExecutionState = RoleExecutionState()
    automation: RoleAutomationState = RoleAutomationState()
    data_freshness: RoleFreshnessState = RoleFreshnessState()

    def to_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "execution": self.execution.to_dict(),
            "automation": self.automation.to_dict(),
            "data_freshness": self.data_freshness.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class SessionSettings:
    """Authoritative runtime configuration and model/tier bindings."""

    profile: dict[str, Any]
    profile_revision: str | None
    models: dict[tuple[str, str], dict[str, Any]]
    service_tiers: dict[tuple[str, str, str], str]
    provider_pauses: dict[str, str]

    def to_normalized_dict(self) -> dict[str, object]:
        return {
            "profile": dict(self.profile),
            "profile_revision": self.profile_revision,
            "models": {
                f"{role}:{provider}": dict(binding)
                for (role, provider), binding in sorted(self.models.items())
            },
            "service_tiers": {
                f"{role}:{provider}:{model}": tier
                for (role, provider, model), tier in sorted(self.service_tiers.items())
            },
            "provider_pauses": dict(sorted(self.provider_pauses.items())),
        }


@dataclass(frozen=True, slots=True)
class TranscriptEntry:
    """Normalized durable display row keyed by journal sequence."""

    seq: int
    kind: str
    role: str | None
    turn_id: str | None
    text: str | None = None
    message_id: str | None = None
    phase: str | None = None
    tool_id: str | None = None
    at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "role": self.role,
            "turn_id": self.turn_id,
            "text": self.text,
            "message_id": self.message_id,
            "phase": self.phase,
            "tool_id": self.tool_id,
            "at": self.at,
        }


@dataclass(frozen=True, slots=True)
class LiveChunkState:
    """Ephemeral streaming chunk buffer; never advances the durable cursor."""

    turn_id: str
    stream_id: str
    kind: str
    offset: int
    text: str
    phase: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "turn_id": self.turn_id,
            "stream_id": self.stream_id,
            "kind": self.kind,
            "offset": self.offset,
            "text": self.text,
            "phase": self.phase,
        }


@dataclass(frozen=True, slots=True)
class ObservedInputRecord:
    """Durable journal facts observed for one authored input operation."""

    operation: str
    recipient: str | None
    status: str
    seq: int
    turn_id: str | None = None
    outcome: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "operation": self.operation,
            "recipient": self.recipient,
            "status": self.status,
            "seq": self.seq,
            "turn_id": self.turn_id,
            "outcome": self.outcome,
        }


@dataclass(frozen=True, slots=True)
class SessionStateView:
    """Immutable normalized projection shared identically by TUI and Desktop consumers."""

    run_id: str
    cursor: int
    history_cursor: int | None
    history_before: int | None
    connection: JournalConnection
    resync_count: int
    last_gap_after: int | None
    active_turns: tuple[ActiveTurnRecord, ...]
    pending_approvals: tuple[PendingApproval, ...]
    roles: tuple[RoleDimensionState, ...]
    nodes: tuple[DelegatedNodeState, ...]
    settings: SessionSettings
    transcript: tuple[TranscriptEntry, ...]
    live_chunks: tuple[LiveChunkState, ...]
    inputs: tuple[ObservedInputRecord, ...]
    wire_refusals: tuple[WireRefusal, ...]

    def to_normalized_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "cursor": self.cursor,
            "history_cursor": self.history_cursor,
            "history_before": self.history_before,
            "connection": self.connection.value,
            "resync_count": self.resync_count,
            "last_gap_after": self.last_gap_after,
            "active_turns": [turn.to_dict() for turn in self.active_turns],
            "pending_approvals": [approval.to_dict() for approval in self.pending_approvals],
            "roles": [role.to_dict() for role in self.roles],
            "nodes": [node.to_dict() for node in self.nodes],
            "settings": self.settings.to_normalized_dict(),
            "transcript": [row.to_dict() for row in self.transcript],
            "live_chunks": [chunk.to_dict() for chunk in self.live_chunks],
            "inputs": [entry.to_dict() for entry in self.inputs],
            "wire_refusals": [refusal.label for refusal in self.wire_refusals],
        }


def _extract_input_text(parts: object) -> str:
    if not isinstance(parts, Sequence) or isinstance(parts, (str, bytes)):
        return ""
    return "".join(
        part["text"]
        for part in parts
        if isinstance(part, Mapping) and part.get("type") == "text" and isinstance(part.get("text"), str)
    )


def side_phase_to_execution(raw: object) -> ExecutionPhase:
    mapping = {
        "running": ExecutionPhase.RUNNING,
        "stopping": ExecutionPhase.STOPPING,
        "awaiting_approval": ExecutionPhase.AWAITING_APPROVAL,
        "complete": ExecutionPhase.COMPLETE,
        "cancelled": ExecutionPhase.CANCELLED,
        "refused": ExecutionPhase.REFUSED,
        "unknown": ExecutionPhase.UNKNOWN,
    }
    return mapping[raw] if isinstance(raw, str) and raw in mapping else ExecutionPhase.UNKNOWN


def build_transcript_entry_from_block(block: Mapping[str, Any]) -> TranscriptEntry | None:
    seq, kind = block.get("seq"), block.get("kind")
    if type(seq) is not int or not isinstance(kind, str):
        return None
    if kind == "input":
        return TranscriptEntry(
            seq=seq, kind="input", role=canonical_role(block.get("target")),
            turn_id=None, text=_extract_input_text(block.get("parts")),
        )
    if kind == "message":
        return TranscriptEntry(
            seq=seq, kind="message", role=canonical_role(block.get("role")),
            turn_id=block.get("turn") if isinstance(block.get("turn"), str) else None,
            text=block.get("text") if isinstance(block.get("text"), str) else None,
            message_id=block.get("message_id") if isinstance(block.get("message_id"), str) else None,
            phase=block.get("phase") if isinstance(block.get("phase"), str) else None,
        )
    if kind == "tool":
        return TranscriptEntry(
            seq=seq, kind="tool", role=None,
            turn_id=block.get("turn") if isinstance(block.get("turn"), str) else None,
            text=block.get("target") if isinstance(block.get("target"), str) else None,
            tool_id=block.get("tool_id") if isinstance(block.get("tool_id"), str) else None,
        )
    if kind == "reasoning":
        return TranscriptEntry(
            seq=seq, kind="reasoning", role=None,
            turn_id=block.get("turn") if isinstance(block.get("turn"), str) else None,
            text=block.get("text") if isinstance(block.get("text"), str) else None,
        )
    return None


def build_transcript_entry(
    event: Mapping[str, Any],
    active_turns: Mapping[str, ActiveTurnRecord],
) -> TranscriptEntry | None:
    seq, kind, payload = event.get("seq"), event.get("kind"), event.get("payload")
    if type(seq) is not int or not isinstance(kind, str) or not isinstance(payload, Mapping):
        return None
    change = event.get("history_change")
    upsert = change.get("upsert") if isinstance(change, Mapping) else None
    display = upsert if isinstance(upsert, Mapping) else payload
    turn_id = event.get("turn") if isinstance(event.get("turn"), str) else None
    at = event.get("at") if isinstance(event.get("at"), str) else None
    if kind == "input.received":
        return TranscriptEntry(
            seq=seq, kind="input", role=canonical_role(payload.get("target")),
            turn_id=turn_id, text=_extract_input_text(display.get("parts")), at=at,
        )
    if kind == "message.completed":
        role = canonical_role(display.get("role") or payload.get("role"))
        if role is None and turn_id and turn_id in active_turns:
            role = active_turns[turn_id].role
        return TranscriptEntry(
            seq=seq, kind="message", role=role, turn_id=turn_id,
            text=display.get("text") if isinstance(display.get("text"), str) else None,
            message_id=payload.get("message_id") if isinstance(payload.get("message_id"), str) else None,
            phase=display.get("phase") if isinstance(display.get("phase"), str) else None,
            at=at,
        )
    if kind == "tool.started":
        return TranscriptEntry(
            seq=seq, kind="tool",
            role=active_turns[turn_id].role if turn_id and turn_id in active_turns else None,
            turn_id=turn_id,
            text=display.get("target") if isinstance(display.get("target"), str) else None,
            tool_id=payload.get("tool_id") if isinstance(payload.get("tool_id"), str) else None,
            at=at,
        )
    return None
