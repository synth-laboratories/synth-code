"""Members that wait for the owner, were stopped or cannot be heard, and the heading that counts members by state."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Final, Protocol

from synth_code.agent_labels import INCIDENT_LABELS, Cause
from synth_code.approval_marks import local_clock
from synth_code.labels import code_label

__all__ = [
    "ACTIVE", "APPROVAL_NEEDED", "DENIED_FACT", "STALE", "STALLED", "LostLink", "MemberWaits", "StopReason", "member_summary",
    "reported_words", "settled_words", "stopped_by", "tool_words",
]

APPROVAL_NEEDED = "Approval needed"
STALE = "Stale"
STALLED = INCIDENT_LABELS[Cause.STALLED]
ACTIVE = frozenset({"Running", "Stopping", APPROVAL_NEEDED, STALLED})
DENIED_FACT = "effect.denied"
_DECIDED = frozenset({"effect.approved", DENIED_FACT, "effect.superseded", "effect.invalidated"})
# The first states ask something of the owner or can still be stopped.
_ORDER = (
    APPROVAL_NEEDED, STALLED, STALE, "Running", "Stopping", "Queued", "Blocked", "Failed", "Superseded", "Done", "Denied", "Ready",
    "Timed out", "Budget exceeded", "Restarted", "Stopped", "Run closed",
)


class StopReason(StrEnum):
    """Why a turn was cancelled (`CancelReason`, `crates/engine-core/src/lifecycle/turn.rs`)."""

    USER = "user"
    RUN_CANCEL = "run_cancel"
    REPLACED = "replaced"
    BUDGET = "budget"
    DEADLINE = "deadline"
    DAEMON_RESTART = "daemon_restart"
    PLUGIN_REVOKED = "plugin_revoked"


_STOPPED_BY: Final = {
    StopReason.USER: "You",
    StopReason.RUN_CANCEL: "Run ended",
    StopReason.REPLACED: "Replaced",
    StopReason.BUDGET: "Budget",
    StopReason.DEADLINE: "Time limit",
    StopReason.DAEMON_RESTART: "Restart",
    StopReason.PLUGIN_REVOKED: "Plugin access revoked",
}
_CODE: Final = re.compile(r"(?:Subagent \S+ \w+: )?\(([a-z][a-z0-9_]*)\)")
_SAID_BY_STATE: Final = frozenset({"cancelled", "timed_out"})


def stopped_by(data: Mapping) -> str:
    """Who or what stopped a turn; "" for a reason only a newer runtime knows."""
    reason = data.get("reason")
    return _STOPPED_BY[StopReason(reason)] if reason in _STOPPED_BY else ""


def settled_words(data: Mapping) -> str:
    """What a settled member said. A summary that is only a code is no message: "" when the state says the same."""
    summary = data.get("summary") or ""
    if (coded := _CODE.fullmatch(summary)) is None:
        return summary
    return "" if data.get("settlement_cause") in _SAID_BY_STATE else code_label(coded[1])


def reported_words(data: Mapping) -> str:
    """What a settled member's report to its parent says to the owner. A report of an unfinished member tells
    the parent agent what to do about it, so the owner reads its state instead; "" for that."""
    said = settled_words(data)
    return "" if said.startswith(f"Subagent {data.get('from')} did not finish: ") else said


def tool_words(tool: str) -> str:
    """`create_file` as a person reads it. A program such as `pytest` keeps its own name."""
    return code_label(tool) if "_" in tool and tool.isidentifier() else tool


def _counted(state: str, count: int) -> str:
    if state == APPROVAL_NEEDED:
        return "needs you" if count == 1 else "need you"
    return state.lower()


class MemberWaits:
    """The undecided effects of each running turn. One answer of two leaves a member waiting."""

    def __init__(self) -> None:
        self._turns: dict[str, str] = {}

    def observe(self, kind: str, turn: str | None, data: Mapping) -> tuple[str, bool] | None:
        """The turn whose wait may have changed and whether it still waits, or None."""
        if kind == "tool.approval_pending" and turn:
            self._turns[data["effect_id"]] = turn
        elif kind in _DECIDED:
            # A wait that began before this client attached is known only by the event's own turn.
            turn = self._turns.pop(data["effect"], turn)
        elif kind == "turn.finished" and turn:
            self._turns = {effect: held for effect, held in self._turns.items() if held != turn}
            return None
        else:
            return None
        return (turn, turn in self._turns.values()) if turn else None


class Member(Protocol):
    state: str


class LostLink:
    """While the runtime cannot be heard, what was active is stale since its last event."""

    def __init__(self) -> None:
        self.since = ""
        self._before: dict[str, str] = {}

    def lose(self, members: Mapping[str, Member], at: str | None) -> None:
        if not self.since:
            self.since = local_clock(at)
        for key, member in members.items():
            if member.state in ACTIVE:
                self._before[key], member.state = member.state, STALE

    def restore(self, members: Mapping[str, Member]) -> None:
        """Give back what no newer event replaced."""
        for key, state in self._before.items():
            if (member := members.get(key)) is not None and member.state == STALE:
                member.state = state
        self.since = ""
        self._before.clear()


def member_summary(states: Iterable[str], stale_since: str = "") -> str:
    counts = Counter(states)
    shown = [
        f"{counts[state]} {_counted(state, counts[state])}" + (f" since {stale_since}" if state == STALE and stale_since else "")
        for state in _ORDER if counts[state]
    ]
    return "Subagents · " + " · ".join(shown) if shown else ""
