"""The one table of words for side agents and subagents.

The terminal draws these strings itself; the Mac app receives them from the bridge
(`companion/cli.py`). A state therefore reads the same on both clients. The few words the
Mac app holds of its own are checked against this table by `tests/test_agent_labels.py`.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from .side_quiet import ACTED_OUTCOME, QUIET_OUTCOME

__all__ = [
    "ADVICE_LABELS",
    "AGENT_NAMES",
    "ANSWER_COUNTS",
    "CHECK_LABELS",
    "HANDOFF_LABELS",
    "INCIDENT_LABELS",
    "NODE_LABELS",
    "NO_REPLY",
    "OUTCOME_LABELS",
    "RECOVERY_KEY",
    "RECOVERY_KEY_WORDS",
    "RECOVERY_LABELS",
    "TOKENS_UNAVAILABLE",
    "WAKE_LABELS",
    "WATCH_LABELS",
    "Answer",
    "Cause",
    "Check",
    "Handoff",
    "Recovery",
    "agent_name",
    "ago_label",
    "clock_label",
    "elapsed_label",
    "wake_label",
]


class Handoff(StrEnum):
    """How far an agent's latest message to Core got. Delivery says nothing about use."""

    SENT = "sent"
    DELIVERED = "delivered"
    USED = "used"
    DEFERRED = "deferred"


HANDOFF_LABELS = {
    Handoff.SENT: "Sent to Core",
    Handoff.DELIVERED: "Delivered to Core",
    Handoff.USED: "Core reports using feedback",
    Handoff.DEFERRED: "Core deferred feedback",
}

# `side` is the role id of the shipped Advisor; `advisor` is its playbook's name.
AGENT_NAMES = {
    "core": "Core",
    "agent": "Core",
    "owner": "You",
    "manager": "Manager",
    "side": "Advisor",
    "advisor": "Advisor",
    "visualizer": "Visualizer",
}

# `node.status` / `node.closed` status without its own `status_label`, and a snapshot row's state.
NODE_LABELS = {
    "open": "Ready",
    "complete": "Done",
    "pending_init": "Queued",
    "running": "Running",
    "interrupted": "Cancelled",
    "completed": "Done",
    "errored": "Failed",
    "failed": "Failed",
    "refused": "Refused",
    "timed_out": "Timed out",
    "budget_exceeded": "Budget exceeded",
    "cancelled": "Cancelled",
    "shutdown": "Cancelled",
}

NO_REPLY = "No chat reply"
OUTCOME_LABELS = {
    QUIET_OUTCOME: NO_REPLY,
    ACTED_OUTCOME: "Acted",
    "recommend": "Recommendation queued",
    "no_change": "No change recommended",
    "abstain": "Abstained",
    "queued": "Queued for Core",
    "delivered": "Delivered",
    "suggest": "Suggested a change",
    "completed": "Completed",
    "cancelled": "Stopped",
    "failed": "Failed",
    "refused": "Refused",
    "timed_out": "Timed out",
    "budget_exceeded": "Budget exceeded",
}


class Answer(StrEnum):
    """What Core did with the Advisor's recommendation."""

    ACCEPTED = "accepted"
    ALREADY_IN_PROGRESS = "already_in_progress"
    DECLINED = "declined"
    NEEDS_EVIDENCE = "needs_evidence"


ADVICE_LABELS = {
    Answer.ACCEPTED: "Core accepted",
    Answer.ALREADY_IN_PROGRESS: "Core already working",
    Answer.DECLINED: "Core declined",
    Answer.NEEDS_EVIDENCE: "Core needs evidence",
}
# The same after a number.
ANSWER_COUNTS = {
    Answer.ACCEPTED: "accepted",
    Answer.ALREADY_IN_PROGRESS: "already in progress",
    Answer.DECLINED: "declined",
    Answer.NEEDS_EVIDENCE: "sent back for evidence",
}


class Check(StrEnum):
    """How a side agent's own check ended when it wrote no chat reply."""

    QUIET = "quiet"
    ACTED = "acted"
    UNCHANGED = "unchanged"


CHECK_LABELS = {
    Check.QUIET: "Quiet check",
    Check.ACTED: "Acted",
    Check.UNCHANGED: "No changes",
}

WAKE_LABELS = {
    "cadence": "Scheduled check",
    "input": "Direct message",
    "signal:job.failed": "Job failure",
    "signal:approval.pending>10min": "Approval overdue",
    "signal:source.monitorable": "New source",
    "signal:glyph.source.registered": "New data stream",
    "signal:source.registered": "Source registered",
    "signal:glyph.paired_exception": "Paired exception",
    "signal:panel.stale": "Stale panel",
    "signal:turn.settled:core": "Core finished",
    "signal:agent.message": "Manager request",
    "signal:delegation.settled": "Subagent result",
    "signal:job.settled": "Job finished",
}
# What an agent looks out for, by the signal that wakes it. A scheduled check and a direct message name nothing.
WATCH_LABELS = {
    "signal:job.failed": "failed jobs",
    "signal:job.settled": "finished jobs",
    "signal:approval.pending>10min": "late approvals",
    "signal:source.monitorable": "new sources",
    "signal:glyph.source.registered": "new data",
    "signal:source.registered": "new data",
    "signal:glyph.paired_exception": "paired results",
    "signal:panel.stale": "stale panels",
    "signal:turn.settled:core": "Core's answers",
    "signal:delegation.settled": "subagent results",
}
_ASKED = "signal:user.asked:"

TOKENS_UNAVAILABLE = "Tokens unavailable"


class Cause(StrEnum):
    """Why an agent's work is unavailable, blocked, declined or late."""

    SIGNED_OUT = "signed_out"
    PROVIDER_PAUSED = "provider_paused"
    SIDE_BUDGET = "side_budget"
    WAKE_BLOCKED = "wake_blocked"
    ACCESS_REVOKED = "access_revoked"
    CORE_DECLINED = "core_declined"
    EVIDENCE_REPLACED = "evidence_replaced"
    NOT_DELIVERED = "not_delivered"
    ANSWER_LOST = "answer_lost"
    STALLED = "stalled"


INCIDENT_LABELS = {
    Cause.SIGNED_OUT: "Sign in required",
    Cause.PROVIDER_PAUSED: "Inference paused",
    Cause.SIDE_BUDGET: "Side-agent budget used",
    Cause.WAKE_BLOCKED: "Check not run",
    Cause.ACCESS_REVOKED: "Access revoked",
    Cause.CORE_DECLINED: ADVICE_LABELS[Answer.DECLINED],
    Cause.EVIDENCE_REPLACED: "Replaced by newer evidence",
    Cause.NOT_DELIVERED: "Message not delivered",
    # The runtime's own sentence for the fault (`FaultCode::AnswerLost`, src/fault.rs).
    Cause.ANSWER_LOST: "The model service lost the answer",
    Cause.STALLED: "Stalled",
}


class Recovery(StrEnum):
    """What the owner can do about it, where there is something to do."""

    SIGN_IN = "sign_in"
    RESUME = "resume"
    GRANT_ACCESS = "grant_access"
    SEND_AGAIN = "send_again"
    STOP = "stop"


RECOVERY_LABELS = {
    Recovery.SIGN_IN: "/login",
    Recovery.RESUME: "Resume",
    Recovery.GRANT_ACCESS: "/plugins",
    Recovery.SEND_AGAIN: "Send again",
    Recovery.STOP: "Stop",
}

# The ones a key does in the terminal's list of agents. The others are commands, or `x stop`.
RECOVERY_KEY = "r"
RECOVERY_KEY_WORDS = {
    Recovery.RESUME: f"{RECOVERY_KEY} resume",
    Recovery.SEND_AGAIN: f"{RECOVERY_KEY} send again",
}


def agent_name(role: str, shown: str = "") -> str:
    """A shipped agent's name, else the name its profile or node shows, else its own id."""
    return AGENT_NAMES.get(role) or shown or role[:1].upper() + role[1:]


def wake_label(key: str) -> str:
    """The reason a wake key names, or "" when the key names none."""
    if key.startswith(_ASKED):
        return WAKE_LABELS["input"]
    return WAKE_LABELS.get(key, "")


def elapsed_label(milliseconds: int) -> str:
    """Whole seconds: a count that turns over many times a second cannot be read."""
    minutes, seconds = divmod(milliseconds // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"


def ago_label(at: datetime, now: datetime) -> str:
    """How long before NOW, in the largest whole unit; a day or more is a date."""
    minutes = int((now - at).total_seconds()) // 60
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} h ago"
    local = at.astimezone()
    return f"{local:%b} {local.day}"


def clock_label(at: datetime) -> str:
    """The owner's local wall clock."""
    return f"{at.astimezone():%H:%M:%S}"
