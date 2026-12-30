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

from .cells import cell_width
from .live_turns import LiveRetry, LiveTurns, RetryState, format_retry_label
from .renderer_events import RenderEvent
from .turn_phase import TurnPhase, turn_phase

_SECONDS_PER_MINUTE = 60
_MS_PER_SECOND = 1000
_FRAME_MS = 125
_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
STOP_HINT = "Ctrl+C stop"


class TurnStatusKind(StrEnum):
    IDLE = "idle"
    THINKING = "thinking"
    RUNNING_TOOL = "running_tool"
    # The only open call is one whose access the owner revoked: it waits to be settled (qha43).
    ACCESS_REVOKED = "access_revoked"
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


_WORKING = frozenset({TurnStatusKind.THINKING, TurnStatusKind.RUNNING_TOOL, TurnStatusKind.WRITING,
                      TurnStatusKind.APPLYING_DECISION})
NEEDS_YOU = "Needs you"
_LABELS = {
    TurnStatusKind.IDLE: "Idle",
    TurnStatusKind.THINKING: "Thinking",
    TurnStatusKind.RUNNING_TOOL: "Running tool",
    TurnStatusKind.ACCESS_REVOKED: "Access revoked",
    TurnStatusKind.WRITING: "Writing",
    TurnStatusKind.AWAITING_APPROVAL: NEEDS_YOU,
    # The talk says what was decided; the line says only that the turn goes on.
    TurnStatusKind.APPLYING_DECISION: "Working",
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
    # Approval cards open and undecided; the label counts them when more than one (qsb31).
    approvals: int = 0
    # The side agent that is working; empty for Core, whose work the row shows unnamed.
    actor: str = ""
    # Whether Ctrl+C stops this turn: not the one of a side agent that works beside an idle Core.
    stoppable: bool = True
    # What the open call does, in the words of its row (`Reading page`).
    work: str = ""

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
        # A recovered drop reads as a state in words (qfu27 D11: `reconnects 1` beside a `Reattached` header).
        if self.has_active_gap:
            return "" if self.kind in (TurnStatusKind.RECONNECTING, TurnStatusKind.LOADING_SESSION) else "Reconnecting"
        # A bare `Reconnected · 1` said nothing about what 1 counts (qia27): name it or drop it.
        return "Reconnected" if self.gaps == 1 else f"Reconnected {self.gaps} times"

    def elapsed_seconds(self, now: float) -> int | StartTime:
        """Wall-clock seconds since the turn started; ticks with no tokens arriving."""
        if isinstance(self.started_at, StartTime):
            return self.started_at
        return max(0, int(now - self.started_at))

    def work_frame(self, now: float) -> str:
        """One terminal cell while Core, or the side agent the owner asked, works or waits to try again."""
        if self.kind not in _WORKING and self.kind is not TurnStatusKind.RETRYING:
            return ""
        return _FRAMES[int(now * _MS_PER_SECOND) // _FRAME_MS % len(_FRAMES)]

    def next_tick_ms(self, now: float) -> int | None:
        """Wake for an animation frame, elapsed time or retry countdown."""
        if self.kind is TurnStatusKind.IDLE:
            return None
        waits: list[int] = []
        if self.work_frame(now):
            waits.append(_FRAME_MS - int(now * _MS_PER_SECOND) % _FRAME_MS)
        if not isinstance(self.started_at, StartTime):
            into_second = max(0.0, now - self.started_at) % 1
            waits.append(max(1, math.ceil((1 - into_second) * _MS_PER_SECOND)))
        if self.kind is TurnStatusKind.RETRYING and self.retry_at is not None and self.retry_at > now:
            remaining = self.retry_at - now
            fraction = remaining % 1
            waits.append(max(1, math.ceil((fraction if fraction > 0 else 1.0) * _MS_PER_SECOND)))
        return min(waits) if waits else None

    def working_label(self, now: float, room: int) -> str:
        """The line above the composer: what the turn does, for how long, and the key that stops it."""
        label = self.label(now)
        stoppable = f"{label} · {STOP_HINT}"
        return stoppable if label and self.stoppable and cell_width(stoppable) <= room else label

    @property
    def _word(self) -> str:
        return self.work if self.kind is TurnStatusKind.RUNNING_TOOL and self.work else _LABELS[self.kind]

    def label(self, now: float) -> str:
        """The footer's status cell; empty when idle so the footer keeps its width.

        An interruption reads as `Reconnecting` until the replay is complete, then as `Reconnected`.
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
            base = self._word
        else:
            minutes, seconds = divmod(elapsed, _SECONDS_PER_MINUTE)
            hours, rest = divmod(minutes, 60)
            # A card may wait overnight: `11h 05m`, not `665m 12s`.
            duration = (f"{hours}h {rest:02d}m" if hours else
                        f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s")
            base = f"{self._word} · {duration}"
        if self.kind is TurnStatusKind.AWAITING_APPROVAL and self.approvals > 1:
            base = base.replace(_LABELS[self.kind], f"{_LABELS[self.kind]} ({self.approvals})", 1)
        if self.actor and self.kind in _WORKING:
            base = f"{self.actor} · {base}"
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
    pending_approvals: int = 0,
    approval_since: float | None = None,
    actor: str = "",
    stoppable: bool = True,
    work: str = "",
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
    if (turn is None or turn not in live.active) and pending_approvals:
        # qsb31: the turn finished with a card still open and undecided; it still waits on the owner.
        # qya31 07B: the card's timer stays when the turn ends with it open.
        return TurnStatus(TurnStatusKind.AWAITING_APPROVAL,
                          approval_since if approval_since is not None else StartTime.UNKNOWN,
                          gaps=delivery_gaps, gap_active=False, approvals=pending_approvals)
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
        kind = TurnStatusKind.APPLYING_DECISION
    elif awaiting_approval or pending_approvals or live.asks_owner(turn):
        kind = TurnStatusKind.AWAITING_APPROVAL
        if approval_since is not None:
            started_at = approval_since  # time since the undecided card arrived (qve35, qve43)
        elif live.asks_owner(turn):
            started_at = StartTime.UNKNOWN  # the call's own clock is no waiting time
    elif turn in live.retrying:
        kind = TurnStatusKind.RETRYING
        retry_detail = live.retry_details.get(turn)
    elif state["tools"]:
        kind = TurnStatusKind.RUNNING_TOOL
    elif state.get("answered") and not live.transcript.has_message(turn):
        # The final answer is painted: no working line in the moment before `turn.finished`.
        return IDLE if delivery_gaps == 0 else TurnStatus(TurnStatusKind.IDLE, gaps=delivery_gaps, gap_active=False)
    elif state.get("revoked_tools"):
        kind = TurnStatusKind.ACCESS_REVOKED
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
        approvals=pending_approvals if kind is TurnStatusKind.AWAITING_APPROVAL else 0,
        actor=actor,
        stoppable=stoppable,
        work=work,
    )
