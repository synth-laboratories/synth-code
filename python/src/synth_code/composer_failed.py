"""Owner actions on the oldest failed composer input: `/failed retry|edit|discard` (SYN-6444)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .composer_delivery import AuthoredInput, ComposerDelivery, FailureReason

FAILED_USAGE = "/failed retry|edit|discard"

_REASON_LABEL = {
    FailureReason.REJECTED: "refused",
    FailureReason.RETRIES_EXHAUSTED: "retries exhausted",
    FailureReason.INVALID: "invalid",
}


class FailedAction(StrEnum):
    RETRY = "retry"
    EDIT = "edit"
    DISCARD = "discard"

    @classmethod
    def parse(cls, rest: str) -> FailedAction:
        try:
            return cls(rest.strip())
        except ValueError:
            raise ValueError(f"Usage: {FAILED_USAGE}") from None


class NoFailedInput(LookupError):
    """`/failed` ran while no input is parked as failed."""

    def __init__(self) -> None:
        super().__init__("No failed input")


@dataclass(frozen=True, slots=True)
class FailedOutcome:
    action: FailedAction
    entry: AuthoredInput
    status: str


def failed_hint(deliveries: ComposerDelivery) -> str:
    """Status-line hint: count and action first, the failure detail last (it clips)."""
    if not deliveries.failed:
        return ""
    oldest = deliveries.failed[0]
    return (
        f"{len(deliveries.failed)} failed · {_REASON_LABEL[oldest.failure_reason]} · "
        f"{FAILED_USAGE} · {oldest.failure}"
    )


def act_on_oldest(
    deliveries: ComposerDelivery, action: FailedAction, expected_turn: str | None
) -> FailedOutcome:
    """Apply `action` to the oldest failed input; `EDIT` hands the entry back for the draft."""
    if not deliveries.failed:
        raise NoFailedInput()
    oldest = deliveries.failed[0]
    if action is FailedAction.RETRY:
        deliveries.retry_failed(oldest.identity, expected_turn)
        return FailedOutcome(action, oldest, "Retrying failed input")
    entry = deliveries.discard_failed(oldest.identity)
    if action is FailedAction.EDIT:
        return FailedOutcome(action, entry, "Failed input restored to the draft")
    return FailedOutcome(action, entry, "Failed input discarded")
