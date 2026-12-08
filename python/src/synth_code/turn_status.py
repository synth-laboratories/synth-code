"""One typed live-turn status, derived from journal events and live frames (SYN-6450).

The footer reads `TurnStatus`, never a display string. `TurnStatusKind.IDLE` is the
named absence of a running turn; it is what "Stopping…" always clears to, because a
finished or cancelled turn leaves `LiveTurns.active`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from .live_turns import LiveTurns
from .renderer_events import RenderEvent
from .turn_phase import TurnPhase, turn_phase

_SECONDS_PER_MINUTE = 60
_MS_PER_SECOND = 1000


class TurnStatusKind(StrEnum):
    IDLE = "idle"
    THINKING = "thinking"
    RUNNING_TOOL = "running_tool"
    WRITING = "writing"
    AWAITING_APPROVAL = "awaiting_approval"
    STOPPING = "stopping"
    RETRYING = "retrying"
    # The journal subscription is down or replaying; whatever the turn shows is stale.
    RECONNECTING = "reconnecting"


class JournalConnection(StrEnum):
    """The journal subscription's link state, set only from typed `wire.FrameType`s."""

    # Named absence: no `caught_up` yet on first attach; nothing has been lost.
    CONNECTING = "connecting"
    LIVE = "live"
    DISCONNECTED = "disconnected"
    RESYNCING = "resyncing"

    @property
    def reconnecting(self) -> bool:
        return self in (JournalConnection.DISCONNECTED, JournalConnection.RESYNCING)


_LABELS = {
    TurnStatusKind.IDLE: "Idle",
    TurnStatusKind.THINKING: "Thinking",
    TurnStatusKind.RUNNING_TOOL: "Running tool",
    TurnStatusKind.WRITING: "Writing",
    TurnStatusKind.AWAITING_APPROVAL: "Awaiting approval",
    TurnStatusKind.STOPPING: "Stopping…",
    TurnStatusKind.RETRYING: "Retrying",
    TurnStatusKind.RECONNECTING: "Reconnecting…",
}


class StartTime(StrEnum):
    """Named absence for a turn whose reservation carried no timestamp."""

    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class TurnStatus:
    kind: TurnStatusKind
    started_at: float | StartTime = StartTime.UNKNOWN

    def elapsed_seconds(self, now: float) -> int | StartTime:
        """Wall-clock seconds since the turn started; ticks with no tokens arriving."""
        if isinstance(self.started_at, StartTime):
            return self.started_at
        return max(0, int(now - self.started_at))

    def next_tick_ms(self, now: float) -> int | None:
        """Milliseconds until the elapsed label changes, so the loop wakes to repaint it.

        `None` (no deadline) when nothing ticks: idle, or no known start time.
        """
        if self.kind is TurnStatusKind.IDLE or isinstance(self.started_at, StartTime):
            return None
        into_second = max(0.0, now - self.started_at) % 1
        return max(1, math.ceil((1 - into_second) * _MS_PER_SECOND))

    def label(self, now: float) -> str:
        """The footer's status cell; empty when idle so the footer keeps its width."""
        if self.kind is TurnStatusKind.IDLE:
            return ""
        elapsed = self.elapsed_seconds(now)
        if isinstance(elapsed, StartTime):
            return _LABELS[self.kind]
        minutes, seconds = divmod(elapsed, _SECONDS_PER_MINUTE)
        duration = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
        return f"{_LABELS[self.kind]} · {duration}"


IDLE = TurnStatus(TurnStatusKind.IDLE)
RECONNECTING = TurnStatus(TurnStatusKind.RECONNECTING)


def turn_status(
    live: LiveTurns,
    turn: str | None,
    timeline: Sequence[RenderEvent],
    *,
    awaiting_approval: bool,
    connection: JournalConnection,
) -> TurnStatus:
    """Classify `turn`; precedence is reconnecting > stopping > approval > retrying > tool >
    writing > thinking. Reconnecting shows with or without a turn: the link is down."""
    if connection.reconnecting:
        return RECONNECTING
    if turn is None or turn not in live.active:
        return IDLE
    state = live.active[turn]
    started = state["started_at"]
    started_at = started if isinstance(started, float) else StartTime.UNKNOWN
    if turn_phase(turn, timeline) is TurnPhase.STOPPING:
        kind = TurnStatusKind.STOPPING
    elif awaiting_approval:
        kind = TurnStatusKind.AWAITING_APPROVAL
    elif turn in live.retrying:
        kind = TurnStatusKind.RETRYING
    elif state["tools"]:
        kind = TurnStatusKind.RUNNING_TOOL
    elif live.transcript.has_message(turn):
        kind = TurnStatusKind.WRITING
    else:
        kind = TurnStatusKind.THINKING
    return TurnStatus(kind, started_at)
