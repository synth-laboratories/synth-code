"""Typed renderer inputs prepared after durable history hydration."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .render_types import NodePhase
from .transcript_frames import MessageCompleted, ToolKind, ToolOutcome

__all__ = [
    "IGNORED_KINDS",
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
    # Rendered only when its job failed (SYN-6469): a side agent's advice that could not be delivered.
    ADVICE_COMPLETED = "advice.completed"
    ADVISOR_REVIEW_FINISHED = "advisor.review.finished"
    ADVISOR_REVIEW_INCOMPLETE = "advisor.review.incomplete"
    ADVISOR_HANDOFF_INCLUDED = "advisor.handoff_included"
    ADVISOR_HANDOFF_RESOLVED = "advisor.handoff_resolved"
    ADVISOR_DECISION_OPENED = "advisor.decision.opened"
    ADVISOR_DECISION_ADVANCED = "advisor.decision.advanced"
    ADVISOR_DECISION_BLOCKED = "advisor.decision.blocked"
    AGENT_MESSAGE = "agent.message"
    AGENT_MESSAGE_REFUSED = "agent.message_refused"
    AGENT_NOTICE = "agent.notice"
    AGENT_PANEL_REQUESTED = "agent.panel_requested"
    AGENT_PROFILE_APPLIED = "agent.profile.applied"
    AGENT_UI_CHANGED = "agent.ui.changed"
    APPROVAL_CLOSED = "approval.closed"
    APPROVAL_GRANT_CLEARED = "approval.grant.cleared"
    APPROVAL_GRANT_SET = "approval.grant.set"
    APPROVAL_REFUSED = "approval.refused"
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
    MONITOR_FIRED = "monitor.fired"
    NODE_CLOSED = "node.closed"
    NODE_OPENED = "node.opened"
    NODE_STATUS = "node.status"
    NOTIFICATION_REQUESTED = "notification.requested"
    PROVIDER_PAUSED = "provider.paused"
    PROVIDER_RESUMED = "provider.resumed"
    REASONING_SUMMARY = "reasoning.summary"
    RUN_FINISHED = "run.finished"
    SIDE_INTERVENTION_UNRESOLVED = "side.intervention.unresolved"
    SIDE_RECOMMENDATION = "side.recommendation"
    SOURCE_FACT = "source.fact"
    TERMINAL_COMMAND = "terminal.command"
    TOOL_APPROVAL_PENDING = "tool.approval_pending"
    TOOL_FINISHED = "tool.finished"
    TOOL_STARTED = "tool.started"
    TURN_FINISHED = "turn.finished"
    TURN_RESERVED = "turn.reserved"
    TURN_STEER_REFUSED = "turn.steer_refused"
    USER_MESSAGE = "user.message"
    USER_STEER = "user.steer"
    WAKE_FIRED = "wake.fired"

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
    # Synthesized by the TUI, never sent by the daemon: a frame the wire boundary refused.
    WIRE_REFUSED = "tui.wire_refused"
    # A daemon kind in `IGNORED_KINDS`: decoded on purpose and never rendered.
    IGNORED = "tui.ignored"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            return cls.IGNORED if value in IGNORED_KINDS else cls.UNKNOWN
        return None


def _ignored(reason: str, *kinds: str) -> dict[str, str]:
    return dict.fromkeys(kinds, reason)


# The closed list of journal kinds the daemon emits that this client deliberately does not
# render, each with the reason. Anything neither an `EventKind` nor listed here decodes to
# `EventKind.UNKNOWN` and renders as a visible "Unknown event · <kind>" row.
# `tests/test_event_kinds_rust.py` cross-checks this list against the Rust kind literals.
IGNORED_KINDS: Mapping[str, str] = {
    "advisor.review.retry_requested": "internal recovery before an Advisor outcome or an incomplete review",
    "advisor.handoff.retry_requested": "internal recovery of a forwarded recommendation awaiting disposition",
    "workflow.reviewed": "saved review replay receipt used to mount the workflow panel",
    **_ignored("scope and digest are retained in the Advisor review receipt", "memory.standard.snapshot"),
    **_ignored("turn lifecycle; turn.reserved opens the turn and turn.finished closes it",
               "turn.started"),
    **_ignored("whole-turn diff; the per-file file.changed rows already show each edit",
               "turn.diff"),
    **_ignored("run lifecycle bookkeeping (start, pause, resume); run.finished is the rendered end",
               "run.started", "run.paused", "run.resumed"),
    **_ignored("profile reload on reopen; core.profile.active carries the visible profile",
               "core.profile.restored"),
    **_ignored("settings echo; config.changed carries the visible change",
               "settings.queued", "settings.applied"),
    **_ignored("compaction bookkeeping; context.compacted is the visible divider",
               "context.checkpoint"),
    **_ignored("MCP bridge bookkeeping (digests and sizes only); the kind:mcp tool row is visible",
               "mcp.catalog.pinned", "mcp.call.settled"),
    **_ignored("MCP server line for the system prompt (outcome and digest only)", "mcp.servers.line"),  # lane:mcpinteg
    **_ignored("intermediate effect steps; the proposal and the outcome rows are visible",
               "effect.claimed", "effect.dispatching"),
    **_ignored("workflow state-machine bookkeeping; node.* events drive the visible panels",
               "machine.transition"),
    **_ignored("agent wake scheduling; wake.fired is the visible row and the woken turn renders",
               "wake.scheduled", "wake.blocked", "wake.superseded"),
    **_ignored("a stale-approval wake whose card was answered first; nothing woke (lane:followups)", "wake.skipped"),
    **_ignored("once-per-run marker that side agents' wakes are armed (wakes/policy.rs)",
               "agent_wakes.armed"),
    **_ignored("side-agent playbook revision; the F2 playbook detail reads the revisions",
               "agent.playbook.revised"),
    **_ignored("Glyph bridge facts that feed monitors and panels; the panel and any woken turn are the visible rows",
               "glyph.event", "glyph.source.registered", "attempt.started", "attempt.finished",
               "source.ended", "source.stalled", "view.mounted"),
    **_ignored("a side agent's quiet `ok` or post-steer recap (SYN-6706); the steer is the visible row, never chat",
               "side.outcome"),
    **_ignored("side-digest gate bookkeeping; the woken turn (or its silence) is the visible outcome",
               "side_digest.reviewed", "side_digest.skipped_unchanged"),
    **_ignored("run budget crossing; it wakes the Manager, whose steer or notify_user is the visible row",
               "budget.threshold"),
    **_ignored("eval-mode model I/O capture stopped at its byte cap; the trace bundle records it",
               "trace.capture_capped"),
    **_ignored("a turn claimed a queued steer; input.steered is the visible disposition",
               "input.steer_claimed"),
    **_ignored("side-advice job lifecycle; side.recommendation carries the visible advice "
               "(a failed advice.completed renders as an unresolved intervention)",
               "advice.claimed", "advice.paused", "advice.resumed"),
    **_ignored("adapter step protocol; tool.* and approval.* carry the visible rows",
               "step.requested", "step.answered", "step.closed", "tool.settled"),
    **_ignored("long-turn context plan (owner 2026-12-11); the model's context only, the journal "
               "keeps every output and the checkpoint step's own text renders as its message",
               "step.outputs_hidden", "step.checkpoint_requested", "step.checkpoint_applied",
               "step.completed_empty"),
    **_ignored("viewer access grants; not part of the conversation",
               "viewer.granted", "viewer.revoked"),
    **_ignored("agent panel revision; agent.panel_requested drives the visible panel",
               "panel.changed"),
    **_ignored("side-agent panel facts; the side-agent panel column (subagents/panels.py) draws them",
               "panel.updated", "panel.stale", "panel.fresh"),
    **_ignored("hillclimb plugin bookkeeping, not conversation content",
               "hillclimb.candidate.frozen", "hillclimb.campaign.revised",
               "hillclimb.grade.recorded", "hillclimb.wake.admitted",
               "hillclimb.wake.rejected"),
    **_ignored("native research and plugin document facts, not conversation content",
               "artifacts.publication.recorded", "artifacts.revoke.recorded",
               "artifacts.share.recorded", "experiment.observation.recorded",
               "experiment.observation.revised", "experiment.paired_grade.recorded",
               "experiment.trial.revised", "index.observation.recorded",
               "pressure.correction.recorded", "pressure.correction.revised",
               "pressure.decision.revised", "research.attention.recorded",
               "research.concern.revised", "research.decision.recorded",
               "research.hypothesis.revised", "research.interpretation.revised",
               "research.note.revised", "research.panel.revised", "research.policy.selected",
               "research.question.revised", "research.recommendation.recorded",
               "research.thread.revised", "skill.pin.revised", "swarms.request.recorded",
               "swarms.result.recorded", "tanha.constraint.recorded",
               "tanha.constraint.revised", "tanha.contract.revised", "tanha.standard.revised"),
    **_ignored("Core measurement bookkeeping; Advisor reads the experiment source fact",
               "experiment.measurement.recorded"),
    **_ignored("workspace_evaluate record (lane:bridge); its scores render as glyph.event facts",
               "workspace.evaluation.recorded",
               "workspace.evaluation.failed",
               "workspace.evaluation.glyph_missing"),  # lane:bridge: the fault stays in the journal; the sim grader counts it
    **_ignored("source plugin registration; source.fact carries the job notices",
               "source.registered"),
    **_ignored("memory provenance (SYN-6247): which MEMORY.md revision a session read; not conversation content",
               "memory.read.recorded"),
    **_ignored("monitor backlog bound (lane:glyphdur2); the rows it skipped stay glyph.event facts",
               "monitor.backlog.truncated"),
    **_ignored("approved monitor probe refused fail-closed (SYN-6465); recorded in journal telemetry and monitor state",
               "monitor.probe.refused"),
    **_ignored("approved monitor probe entered quarantine (SYN-6709); its owner gets one signal wake with the failure",
               "monitor.probe.quarantined"),
    **_ignored("monitor evidence revision amending a retained delivery occurrence without adding a new fire row",
               "monitor.evidence.revised"),
    **_ignored("paired evidence wake signal; the committed source fact supplies the panel measurements",
               "glyph.paired_evidence"),
    **_ignored("a launched campaign reached a terminal lifecycle (lane:hcread); Core's woken turn is the visible row",
               "research.campaign.terminal"),
    **_ignored("evidence binding receipt (SYN-6492): which run a session's evidence tool is bound to; the panel reads it, not the transcript",
               "hillclimb.evidence.bound"),
    **_ignored("saved review workflow replay receipt (composition.rs); read by workflow status/replay rather than the chat transcript",
               "workflow.reviewed"),
    **_ignored("hosted Glyph ViewIntent custody lifecycle (SYN-6551); recorded for replay idempotency rather than chat transcript",
               "glyph.view_intent.received", "glyph.view_intent.resolved"),
    **_ignored("verified authored Glyph view receipt (SYN-6504); stored in visuals projection rather than chat transcript",
               "glyph.view.authored"),
    **_ignored("Core bounded comparison artifact receipt (SYN-6506); tracked in bounded_comparisons_v1 rather than chat transcript",
               "research.comparison.recorded"),
}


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


class WithdrawnInput(StrEnum):
    """What an `input.withdrawn` took back: a turn-bound steer, or a queued message."""

    STEER = "steer"
    MESSAGE = "message"


# Every disposition that ends an input's queue life; its remembered preview is dropped.
INPUT_TERMINAL_KINDS = frozenset({
    EventKind.INPUT_ADMITTED,
    EventKind.INPUT_STEERED,
    EventKind.INPUT_WITHDRAWN,
    EventKind.INPUT_NOT_DELIVERED,
    EventKind.INPUT_QUARANTINED,
})


@dataclass(frozen=True, slots=True)
class InputWithdrawn:
    """An `input.withdrawn` payload, already checked by `wire._event_payload`."""

    input_id: str
    withdrawn: WithdrawnInput

    @classmethod
    def decode(cls, payload: Mapping[str, Any]) -> InputWithdrawn:
        steer = payload.get("delivery") == "turn_only" or payload.get("steering") is not None
        return cls(payload["id"], WithdrawnInput.STEER if steer else WithdrawnInput.MESSAGE)

    @property
    def speaker(self) -> str:
        match self.withdrawn:
            case WithdrawnInput.STEER:
                return "Steer withdrawn"
            case WithdrawnInput.MESSAGE:
                return "Queued message withdrawn"

    @property
    def reason(self) -> str:
        match self.withdrawn:
            case WithdrawnInput.STEER:
                return "turn was stopped"
            case WithdrawnInput.MESSAGE:
                return "not sent"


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
            outcome = data["outcome"]
            label = (data.get("fault") or {}).get("label", "Turn stopped")
            if outcome["kind"] == TurnOutcome.CANCELLED and outcome.get("reason") in {"user", "run_cancel"}:
                label = "Turn cancelled"
            return TurnFinished(TurnOutcome(outcome["kind"]), label)
        case _:
            return None
