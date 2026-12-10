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

from .live_turns import LiveRetry, LiveTurns, RetryState, format_retry_label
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
    APPLYING_DECISION = "applying_decision"
    STOPPING = "stopping"
    RETRYING = "retrying"
    LOADING_SESSION = "loading_session"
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
    TurnStatusKind.APPLYING_DECISION: "Applying decision",
    TurnStatusKind.STOPPING: "Stopping…",
    TurnStatusKind.RETRYING: "Retrying",
    TurnStatusKind.LOADING_SESSION: "Loading session…",
    TurnStatusKind.RECONNECTING: "Reconnecting…",
}


class StartTime(StrEnum):
    """Named absence for a turn whose reservation carried no timestamp."""

    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class TurnStatus:
    kind: TurnStatusKind
    started_at: float | StartTime = StartTime.UNKNOWN
    # Disconnect/resync episodes seen on this journal attach.
    gaps: int = 0
    # True while a disconnect/resync gap is still unrecovered; None derives from `kind`.
    gap_active: bool | None = None
    # Observed retry/admission-backoff state and deadline while `kind` is RETRYING.
    retry_state: RetryState | None = None
    retry_cause: str | None = None
    retry_at: float | None = None
    retry_after_seconds: float | None = None

    def __post_init__(self) -> None:
        if type(self.gaps) is not int or self.gaps < 0:
            raise ValueError("TurnStatus.gaps must be a non-negative integer")
        if self.gap_active is not None and type(self.gap_active) is not bool:
            raise ValueError("TurnStatus.gap_active must be a bool or None")

    @property
    def has_active_gap(self) -> bool:
        """Whether `gaps` reflects an active, unrecovered interruption rather than past reconnects."""
        if self.gaps == 0:
            return False
        if self.gap_active is not None:
            return self.gap_active
        return self.kind in (TurnStatusKind.RECONNECTING, TurnStatusKind.LOADING_SESSION)

    def _gap_tag(self) -> str:
        if not self.gaps:
            return ""
        label = "gaps" if self.has_active_gap else "reconnects"
        return f"{label} {self.gaps}"

    def elapsed_seconds(self, now: float) -> int | StartTime:
        """Wall-clock seconds since the turn started; ticks with no tokens arriving."""
        if isinstance(self.started_at, StartTime):
            return self.started_at
        return max(0, int(now - self.started_at))

    def next_tick_ms(self, now: float) -> int | None:
        """Milliseconds until the elapsed or retry-countdown label changes.

        `None` (no deadline) when nothing ticks: idle, or no known start or retry deadline.
        """
        if self.kind is TurnStatusKind.IDLE:
            return None
        waits: list[int] = []
        if not isinstance(self.started_at, StartTime):
            into_second = max(0.0, now - self.started_at) % 1
            waits.append(max(1, math.ceil((1 - into_second) * _MS_PER_SECOND)))
        if self.kind is TurnStatusKind.RETRYING and self.retry_at is not None and self.retry_at > now:
            remaining = self.retry_at - now
            fraction = remaining % 1
            waits.append(max(1, math.ceil((fraction if fraction > 0 else 1.0) * _MS_PER_SECOND)))
        return min(waits) if waits else None

    def label(self, now: float) -> str:
        """The footer's status cell; empty when idle so the footer keeps its width.

        Active disconnect/resync gaps render as ``gaps N`` while replay is incomplete;
        recovered interruption episodes remain visible distinctly as ``reconnects N``.
        """
        tag = self._gap_tag()
        if self.kind is TurnStatusKind.IDLE:
            return tag
        retry = LiveRetry(
            turn=None,
            attempt=None,
            limit=None,
            state=self.retry_state,
            cause=self.retry_cause,
            retry_after_seconds=self.retry_after_seconds,
            retry_at=self.retry_at,
        )
        if self.kind is TurnStatusKind.RETRYING and retry.has_backoff_detail:
            base = format_retry_label(retry, (None, None), now, default_head=_LABELS[self.kind])
            return f"{base} · {tag}" if tag else base
        elapsed = self.elapsed_seconds(now)
        if isinstance(elapsed, StartTime):
            base = _LABELS[self.kind]
        else:
            minutes, seconds = divmod(elapsed, _SECONDS_PER_MINUTE)
            duration = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
            base = f"{_LABELS[self.kind]} · {duration}"
        return f"{base} · {tag}" if tag else base


IDLE = TurnStatus(TurnStatusKind.IDLE)
RECONNECTING = TurnStatus(TurnStatusKind.RECONNECTING)
LOADING_SESSION = TurnStatus(TurnStatusKind.LOADING_SESSION)


def turn_status(
    live: LiveTurns,
    turn: str | None,
    timeline: Sequence[RenderEvent],
    *,
    awaiting_approval: bool,
    connection: JournalConnection,
    delivery_gaps: int = 0,
    applying_decision: bool = False,
) -> TurnStatus:
    """Classify `turn`; precedence is reconnecting > stopping > applying decision > approval > retrying > tool >
    writing > thinking. Reconnecting shows with or without a turn: the link is down."""
    if type(delivery_gaps) is not int or delivery_gaps < 0:
        raise ValueError("delivery_gaps must be a non-negative integer")
    if connection.reconnecting:
        return (
            RECONNECTING
            if delivery_gaps == 0
            else TurnStatus(TurnStatusKind.RECONNECTING, gaps=delivery_gaps, gap_active=True)
        )
    if connection is JournalConnection.CONNECTING:
        return (
            LOADING_SESSION
            if delivery_gaps == 0
            else TurnStatus(TurnStatusKind.LOADING_SESSION, gaps=delivery_gaps, gap_active=True)
        )
    if turn is None or turn not in live.active:
        return (
            IDLE
            if delivery_gaps == 0
            else TurnStatus(TurnStatusKind.IDLE, gaps=delivery_gaps, gap_active=False)
        )
    state = live.active[turn]
    started = state["started_at"]
    started_at = started if isinstance(started, float) else StartTime.UNKNOWN
    retry_detail = None
    if turn_phase(turn, timeline) is TurnPhase.STOPPING:
        kind = TurnStatusKind.STOPPING
    elif applying_decision:
        return TurnStatus(TurnStatusKind.APPLYING_DECISION)
    elif awaiting_approval:
        kind = TurnStatusKind.AWAITING_APPROVAL
    elif turn in live.retrying:
        kind = TurnStatusKind.RETRYING
        retry_detail = live.retry_details.get(turn)
    elif state["tools"]:
        kind = TurnStatusKind.RUNNING_TOOL
    elif live.transcript.has_message(turn):
        kind = TurnStatusKind.WRITING
    else:
        kind = TurnStatusKind.THINKING
    return TurnStatus(
        kind,
        started_at,
        gaps=delivery_gaps,
        gap_active=False,
        retry_state=retry_detail.state if retry_detail is not None else None,
        retry_cause=retry_detail.cause if retry_detail is not None else None,
        retry_at=retry_detail.retry_at if retry_detail is not None else None,
        retry_after_seconds=retry_detail.retry_after_seconds if retry_detail is not None else None,
    )
