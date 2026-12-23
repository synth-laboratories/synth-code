"""Hand one prompt to the runtime at most once, whatever happened to an earlier attempt (SUB-603)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..session_client import (
    AuthoredDraft,
    DeliveryReconciliationError,
    DeliveryTransport,
    InputPhase,
    InputTracker,
    OperationConflictError,
    TrackedInput,
)
from .protocol import AcpErrorCode, AcpProtocolError, StopReason
from .translation import outcome_stop_reason, phase_to_stop_reason

__all__ = ["Admission", "find_delivered", "submit_prompt"]

_UNANSWERED = frozenset({"cancelled", "withdrawn", "refused", "not_delivered", "quarantined"})
_SETTLED = _UNANSWERED | {"answered", "quiet", "failed"}


@dataclass(frozen=True, slots=True)
class Admission:
    """Where a prompt stands: which turn has it, and how that turn ended if it has."""

    deduplicated: bool
    turn_id: str | None
    stop: StopReason | None


def find_delivered(transport: DeliveryTransport, *, operation: str, text: str) -> Admission | None:
    """The runtime's record of OPERATION from an earlier attempt; None when it has none."""
    record = transport.get_input(0, operation=operation)
    if record is None or record.get("status") == "not_found":
        return None
    recorded_text = record.get("text")
    if isinstance(recorded_text, str) and recorded_text != text:
        raise AcpProtocolError(
            AcpErrorCode.TURN_IN_FLIGHT_CONFLICT,
            "operation_payload_conflict",
            f"Operation {operation} is already bound to different prompt text",
            data={"operation": operation},
        )
    turn_id = record.get("turn")
    status = str(record.get("status") or "queued")
    if status in _SETTLED:
        return Admission(True, turn_id, outcome_stop_reason(status, None, turn_id=turn_id))
    receipt = transport.get_input_result(0, operation=operation)
    result = None if receipt is None else receipt.get("result")
    if not isinstance(result, Mapping):
        return Admission(True, turn_id, None)
    return Admission(
        True, turn_id, outcome_stop_reason(str(result["outcome"]), result.get("fault"), turn_id=turn_id)
    )


def submit_prompt(tracker: InputTracker, *, operation: str, text: str) -> Admission:
    """Send a prompt the runtime has no record of. A lost reply is looked up before any resend."""
    draft = AuthoredDraft(operation=operation, target="core", text=text)
    try:
        return _admitted(tracker.submit(draft), deduplicated=False)
    except OperationConflictError as error:
        raise AcpProtocolError(
            AcpErrorCode.TURN_IN_FLIGHT_CONFLICT, error.code, error.detail, data=dict(error.ids)
        ) from error
    except DeliveryReconciliationError as error:
        outcome = tracker.lookup_input(operation)
        if outcome.found:
            return _admitted(outcome.record, deduplicated=True)
        if not outcome.safe_to_retry:
            raise AcpProtocolError(
                AcpErrorCode.DELIVERY_IN_DOUBT, error.code, error.detail, data=dict(error.ids)
            ) from error
    return _admitted(tracker.submit(draft), deduplicated=False)


def _admitted(tracked: TrackedInput, *, deduplicated: bool) -> Admission:
    if tracked.phase is InputPhase.REFUSED:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_REQUEST,
            "prompt_refused",
            tracked.outcome_reason or "The runtime refused this prompt",
            data={"operation": tracked.operation},
        )
    stop = phase_to_stop_reason(tracked.phase) if tracked.phase.is_terminal else None
    return Admission(deduplicated, tracked.turn_id, stop)
