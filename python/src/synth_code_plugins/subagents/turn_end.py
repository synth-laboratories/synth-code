"""How a side agent's turn ended, in the one word both clients show (F2 and the Mac's agent rows).

The live event says `failed` or `cancelled` with its cause. The runtime's snapshot gives a phase and, since 0.0.7, the
event's own outcome in `progress.outcome`; an older one leaves the phase to say what it can.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from synth_code.wire import SideTurnPhase

from .member_waits import StopReason

__all__ = ["CANCELLED", "FAILED", "PHASE_STATES", "REFUSED", "TIMED_OUT", "UNKNOWN", "ended_state", "restored_state"]

CANCELLED: Final = "Cancelled"
FAILED: Final = "Failed"
REFUSED: Final = "Refused"
TIMED_OUT: Final = "Timed out"
UNKNOWN: Final = "Status unavailable"
# The ends a snapshot's phase knows. It does not say why a turn was cancelled, and calls a failed one unknown.
PHASE_STATES: Final[Mapping[SideTurnPhase, str]] = {
    SideTurnPhase.CANCELLED: CANCELLED,
    SideTurnPhase.REFUSED: REFUSED,
    SideTurnPhase.UNKNOWN: UNKNOWN,
}


def ended_state(data: Mapping) -> str:
    """The state after a `turn.finished` that did not complete."""
    outcome, fault = data["outcome"], data.get("fault")
    match outcome["kind"]:
        case "cancelled":
            return TIMED_OUT if outcome.get("reason") == StopReason.DEADLINE else CANCELLED
        case "failed":
            if not isinstance(fault, Mapping):
                return FAILED
            from synth_code.provider_fault import REFUSALS

            return REFUSED if fault.get("code") in REFUSALS else FAILED
        case "refused":
            return REFUSED
        case _:
            return UNKNOWN


def restored_state(phase: SideTurnPhase, progress: Mapping) -> str:
    """The state a snapshot gives a side agent whose last turn ended in PHASE."""
    outcome = progress.get("outcome")
    if phase is SideTurnPhase.REFUSED or not isinstance(outcome, Mapping):
        return PHASE_STATES[phase]
    return ended_state({"outcome": outcome})
