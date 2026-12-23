"""Why a turn ended without an answer: the one sentence that the terminal, the Mac app and the pill show."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from .account_http import FreeUsageRefusal
from .agent_incidents import SIGN_IN_NEEDED
from .provider_fault import REFUSALS, Code

__all__ = ["SERVICE_FAILED", "failed_turn", "fault_may_pass", "may_ask_again", "turn_failure_label"]

SERVICE_FAILED: Final = "The model service failed"
# Runtimes before 0.0.7 recorded this label with `provider_error`. It named our code, not what happened.
_RETIRED_LABEL: Final = "Provider reported an untyped error"
# What the agent could not do for want of a sign-in is a state with its next step. Nothing is broken.
_QUIET: Final[Mapping[str, str]] = {Code.SIGNED_OUT: SIGN_IN_NEEDED}
# The runtime pauses the provider for these (`FaultCode::pauses_provider`, src/fault.rs), and the red row of that
# pause names the way on. The turn's own row stays quiet beside it.
_PAUSES_PROVIDER: Final = frozenset({
    Code.QUOTA, Code.SESSION_BUDGET_EXCEEDED, Code.USAGE_LIMIT_EXCEEDED, Code.API_KEY_SPEND_LIMIT_EXCEEDED,
    Code.PROJECT_SPEND_LIMIT_EXCEEDED, Code.ORGANIZATION_SPEND_LIMIT_EXCEEDED,
})
# The same question fails the same way until something else is changed.
_FAILS_AGAIN: Final = REFUSALS | {
    Code.BAD_REQUEST, Code.CANCEL_REQUESTED, Code.IMAGE_PROVIDER_UNSUPPORTED, Code.MODEL_NOT_FOUND,
    Code.PROVIDER_RETIRED, Code.TOO_MANY_DENIALS,
}
_CAUSE_WORDS: Final = {
    "session_turn_in_flight": "Inkling grant already has a turn in flight",
    "prior_call_in_flight": "Gateway reservation still settling a prior call",
    "rate_hold": "Gateway reservation still settling a prior call",
    "upstream_rate_limit_exceeded": "Upstream inference rate limit reached",
    "shoal_cancel_confirmed": "Shoal confirmed cancellation",
    "shoal_cancel_already_finished": "Shoal request already finished",
    "shoal_cancel_pending": "Shoal cancellation pending",
    "shoal_cancel_refused": "Shoal refused cancellation",
    "shoal_cancel_unconfirmed": "Shoal cancellation unconfirmed",
    "max_tool_calls_exceeded": "Inkling tool-call budget exhausted",
    FreeUsageRefusal.LEASE_CAP_REACHED: FreeUsageRefusal.LEASE_CAP_REACHED.message,
}


def fault_may_pass(code: str) -> bool:
    """The same question may be answered when it is asked again."""
    return code not in _FAILS_AGAIN


def may_ask_again(data: Mapping) -> bool:
    """A `turn.finished` payload of a turn that failed on the way, not one that was refused or stopped."""
    match data:
        case {"outcome": {"kind": "failed"}, "fault": {"code": str(code)}}:
            return fault_may_pass(code)
    return False


def failed_turn(data: Mapping) -> tuple[str, str]:
    """The colour and the words of a failed turn's row."""
    fault = data.get("fault")
    code = fault.get("code") if isinstance(fault, Mapping) else None
    if (quiet := _QUIET.get(code)) is not None:
        return "status", quiet
    return "status" if code in _PAUSES_PROVIDER else "error", turn_failure_label(data)


def turn_failure_label(data: Mapping) -> str:
    """The sentence for a `turn.finished` payload.

    The runtime's label is a sentence of its own for every code, so a code that this version does
    not know still reads as words.
    """
    fault = data.get("fault")
    if fault is not None:
        from .policy_config import classify_policy_fault

        policy_label = classify_policy_fault(fault)
        if policy_label is not None:
            return policy_label
        cause = fault.get("cause")
        if isinstance(cause, str) and (words := _CAUSE_WORDS.get(cause.removeprefix("step_fault: "))) is not None:
            return words
        label = fault["label"]
        return SERVICE_FAILED if label == _RETIRED_LABEL else label
    # Older journals stored only the reason. Their cancellation label is kept
    # so replay preserves the status row shown when the turn originally stopped.
    reason = data.get("reason") or data.get("outcome")
    if reason == "cancel_requested":
        return "Turn stopped"
    return reason or "Turn did not complete"
