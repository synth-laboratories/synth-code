"""Which turn a newly sent prompt may steer, read from typed journal events (SYN-6444)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum

from .renderer_events import EventKind, RenderEvent


class TurnPhase(StrEnum):
    """The current turn's lifecycle as far as steering is concerned."""

    # Named absence: no turn is current, so there is nothing to steer.
    NO_TURN = "no_turn"
    # The turn is running and may take a steer.
    RUNNING = "running"
    # A cancel was recorded (`turn.cancel_requested`): the turn is dying and must not be
    # named as a steering target. The daemon binds steers only to running turns, so the id
    # would be stale at best.
    STOPPING = "stopping"


# The runtime's answers to `cancel` that end the turn: a running step is told to stop, and a
# turn that waits for the owner has nothing running, so it is over at once.
_STOP_ANSWERS = frozenset({"stopping", "cancelled"})


def stop_taken(reply: Mapping[str, object]) -> bool:
    """Whether the runtime's reply to `cancel` means the named turn is ending or has ended."""
    return reply["outcome"] in _STOP_ANSWERS


def _event_turn(event: RenderEvent) -> str | None:
    # Same identity derivation as `LiveTurns.observe`.
    return event.turn or event["payload"].get("id")


def turn_phase(turn: str | None, timeline: Sequence[RenderEvent]) -> TurnPhase:
    """Classify `turn` from the journal timeline, newest event first."""
    if turn is None:
        return TurnPhase.NO_TURN
    for event in reversed(timeline):
        if event.kind not in (EventKind.TURN_CANCEL_REQUESTED, EventKind.TURN_RESERVED):
            continue
        if _event_turn(event) != turn:
            continue
        if event.kind is EventKind.TURN_CANCEL_REQUESTED:
            return TurnPhase.STOPPING
        # Reached the turn's reservation without a cancel after it.
        return TurnPhase.RUNNING
    return TurnPhase.RUNNING


def _reservation_steerable(event: RenderEvent) -> bool:
    """True only when a `turn.reserved` fact explicitly advertises steering."""
    payload = event["payload"]
    steerable = payload.get("steerable")
    if isinstance(steerable, bool):
        return steerable
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, dict) and isinstance(capabilities.get("steerable"), bool):
        return capabilities["steerable"]
    return False


def turn_steerable(turn: str | None, timeline: Sequence[RenderEvent]) -> bool:
    """Whether `turn` is currently running and its reservation advertised steering."""
    if turn is None:
        return False
    for event in reversed(timeline):
        if event.kind not in (EventKind.TURN_CANCEL_REQUESTED, EventKind.TURN_RESERVED):
            continue
        if _event_turn(event) != turn:
            continue
        if event.kind is EventKind.TURN_CANCEL_REQUESTED:
            return False
        return _reservation_steerable(event)
    return False


def steering_target(turn: str | None, timeline: Sequence[RenderEvent]) -> str | None:
    """The `expected_turn_id` for a prompt sent now: the turn only while it is running and steerable."""
    return turn if turn_steerable(turn, timeline) else None


OWNER_STEERING_NEXT_STEP = "next_provider_step"


def owner_steering(payload: object) -> str | None:
    """The explicit owner control is separate from automatic composer steering.

    The runtime offers it on the turns that read a message at their next step: Core's and a subagent's.
    """
    if not isinstance(payload, Mapping):
        return None
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, Mapping) and capabilities.get("owner_steering") == OWNER_STEERING_NEXT_STEP:
        return OWNER_STEERING_NEXT_STEP
    return None
