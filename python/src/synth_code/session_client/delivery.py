"""Reliable message delivery, operation IDs, and duplicate prevention (SUB-621).

Separates authored operation IDs from ephemeral transport request IDs, mints a fresh
operation ID whenever draft text or target changes, reconciles lost replies via
``lookup_input`` before any retry, and refuses to auto-replay uncertain paid or
non-idempotent actions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any
from uuid import uuid4

from ..client import Rejected
from ..session import validate_message
from .delivery_types import (
    AuthoredDraft,
    DeliveryTransport,
    IdempotencyClass,
    InputPhase,
    LookupOutcome,
    TrackedInput,
    advance_phase,
    validate_operation_id,
    validate_target,
)
from .errors import DeliveryReconciliationError, OperationConflictError

__all__ = [
    "AuthoredDraft",
    "DeliveryTransport",
    "IdempotencyClass",
    "InputPhase",
    "InputTracker",
    "LookupOutcome",
    "TrackedInput",
]


def _given_back(record: TrackedInput) -> TrackedInput:
    """The provider paused before the message was answered: the runtime queues it again, and a later turn answers it."""
    return replace(record, phase=InputPhase.QUEUED, outcome_reason=None) if record.phase is InputPhase.FAILED else record


def _failed(result: object) -> bool:
    return isinstance(result, Mapping) and result.get("outcome") == "failed"


class InputTracker:
    """Manages authored drafts, operation IDs, reconciliation, and duplicate prevention."""

    def __init__(
        self,
        transport: DeliveryTransport,
        *,
        operation_factory: Callable[[], str] | None = None,
    ) -> None:
        self._transport = transport
        self._operation_factory = operation_factory or (lambda: uuid4().hex)
        self._next_request_id = 0
        self._records: dict[str, TrackedInput] = {}
        self._turn_to_operation: dict[str, str] = {}
        self._seq_to_operation: dict[int, str] = {}

    def _mint_request_id(self) -> int:
        self._next_request_id += 1
        return self._next_request_id

    def _mint_operation_id(self) -> str:
        return validate_operation_id(self._operation_factory())

    def prepare_draft(
        self,
        target: str,
        text: str,
        *,
        expected_turn_id: str | None = None,
        target_revision: str | None = None,
        idempotency: IdempotencyClass = IdempotencyClass.IDEMPOTENT_INPUT,
        previous: AuthoredDraft | None = None,
    ) -> AuthoredDraft:
        """Create or revise an authored draft.

        Keeps the same ``operation`` ID ONLY when target, text, expected turn, and
        idempotency class are unchanged. Any text edit or target change mints a
        fresh ``operation`` ID.
        """
        cleaned_target = validate_target(target)
        validate_message(text)
        if (
            previous is not None
            and previous.target == cleaned_target
            and previous.text == text
            and previous.expected_turn_id == expected_turn_id
            and previous.idempotency is idempotency
        ):
            operation = previous.operation
        else:
            operation = self._mint_operation_id()
        draft = AuthoredDraft(
            operation=operation,
            target=cleaned_target,
            text=text,
            expected_turn_id=expected_turn_id,
            target_revision=target_revision,
            idempotency=idempotency,
        )
        if operation not in self._records:
            self._records[operation] = TrackedInput(
                operation=operation,
                target=draft.target,
                text=draft.text,
                expected_turn_id=draft.expected_turn_id,
                target_revision=draft.target_revision,
                idempotency=draft.idempotency,
                phase=InputPhase.AUTHORED,
            )
        return draft

    def get(self, operation: str) -> TrackedInput | None:
        return self._records.get(operation)

    def all_records(self) -> tuple[TrackedInput, ...]:
        return tuple(self._records.values())

    def submit(self, draft: AuthoredDraft) -> TrackedInput:
        """Submit an authored draft with duplicate prevention and lost-reply reconciliation.

        - Conflicting reuse of an operation ID with edited text or target fails immediately.
        - Already-confirmed operations return their tracked state with zero duplicate sends.
        - Lost/in-doubt replies reconcile via ``lookup_input`` before any retry.
        - Uncertain paid or non-idempotent actions are NEVER auto-replayed.
        """
        if not isinstance(draft, AuthoredDraft):
            raise TypeError("draft must be an AuthoredDraft")
        existing = self._records.get(draft.operation)
        if existing is not None:
            self._assert_no_conflict(existing, draft)
            if existing.phase in {InputPhase.QUEUED, InputPhase.RUNNING} or existing.phase.is_terminal:
                return existing
            if existing.in_doubt:
                if not existing.idempotency.allows_reconciled_retry:
                    raise OperationConflictError(
                        "uncertain_non_idempotent_replay",
                        f"Cannot replay uncertain {existing.idempotency.value} operation {draft.operation}",
                        in_doubt=True,
                        ids={"operation": draft.operation, "idempotency": existing.idempotency.value},
                    )
                outcome = self.lookup_input(draft.operation)
                if outcome.found:
                    return outcome.record
                if not outcome.safe_to_retry:
                    raise DeliveryReconciliationError(
                        "reconciliation_unresolved",
                        f"Operation {draft.operation} remains in doubt after lookup",
                        in_doubt=True,
                        ids={"operation": draft.operation},
                    )
                existing = outcome.record
        else:
            existing = TrackedInput(
                operation=draft.operation,
                target=draft.target,
                text=draft.text,
                expected_turn_id=draft.expected_turn_id,
                target_revision=draft.target_revision,
                idempotency=draft.idempotency,
                phase=InputPhase.AUTHORED,
            )

        request_id = self._mint_request_id()
        self._records[draft.operation] = replace(
            existing,
            phase=advance_phase(existing.phase, InputPhase.SUBMITTED),
            in_doubt=False,
            uncertainty_reason=None,
            transport_request_ids=(*existing.transport_request_ids, request_id),
            submit_attempts=existing.submit_attempts + 1,
        )

        try:
            receipt = self._transport.submit_input(
                request_id,
                operation=draft.operation,
                target=draft.target,
                text=draft.text,
                expected_turn_id=draft.expected_turn_id,
                target_revision=draft.target_revision,
            )
        except Rejected as error:
            detail = error.refusal or error.fault or {}
            if detail.get("retryable") is True:
                self._records[draft.operation] = replace(
                    self._records[draft.operation],
                    in_doubt=True,
                    uncertainty_reason=f"retryable_refusal:{error}",
                )
                raise DeliveryReconciliationError(
                    "submit_retryable_refusal",
                    f"Submit {draft.operation} returned retryable refusal: {error}",
                    retryable=True,
                    in_doubt=True,
                    ids={"operation": draft.operation, "request_id": request_id},
                ) from error
            refused = replace(
                self._records[draft.operation],
                phase=advance_phase(self._records[draft.operation].phase, InputPhase.REFUSED),
                in_doubt=False,
                uncertainty_reason=None,
                outcome_reason=str(error),
            )
            self._records[draft.operation] = refused
            return refused
        except (TimeoutError, EOFError, ConnectionError, OSError) as error:
            self._records[draft.operation] = replace(
                self._records[draft.operation],
                in_doubt=True,
                uncertainty_reason=f"reply_lost:{type(error).__name__}",
            )
            raise DeliveryReconciliationError(
                "submit_reply_lost",
                f"Lost submit reply for operation {draft.operation}: {error}",
                retryable=draft.idempotency.allows_reconciled_retry,
                in_doubt=True,
                ids={"operation": draft.operation, "request_id": request_id},
            ) from error

        return self._apply_submit_receipt(draft.operation, request_id, receipt)

    def lookup_input(self, operation: str) -> LookupOutcome:
        """Query the runtime by authored ``operation`` ID to reconcile uncertain delivery."""
        validate_operation_id(operation)
        existing = self._records.get(operation)
        if existing is None:
            raise OperationConflictError(
                "unknown_operation",
                f"Operation {operation} is not tracked by this InputTracker",
                ids={"operation": operation},
            )
        request_id = self._mint_request_id()
        existing = replace(existing, transport_request_ids=(*existing.transport_request_ids, request_id))
        self._records[operation] = existing
        try:
            info = self._transport.get_input(request_id, operation=operation)
        except (TimeoutError, EOFError, ConnectionError, OSError, Rejected) as error:
            self._records[operation] = replace(
                existing, in_doubt=True, uncertainty_reason=f"lookup_failed:{type(error).__name__}"
            )
            raise DeliveryReconciliationError(
                "lookup_input_failed",
                f"Could not reconcile operation {operation}: {error}",
                retryable=True,
                in_doubt=True,
                ids={"operation": operation, "request_id": request_id},
            ) from error

        if info is None or info.get("status") == "not_found":
            if existing.idempotency.allows_reconciled_retry:
                reconciled = replace(
                    existing,
                    phase=InputPhase.AUTHORED if not existing.phase.is_terminal else existing.phase,
                    in_doubt=False,
                    uncertainty_reason=None,
                )
                self._records[operation] = reconciled
                return LookupOutcome(
                    operation=operation,
                    found=False,
                    safe_to_retry=not reconciled.phase.is_terminal,
                    record=reconciled,
                    request_id=request_id,
                )
            retained = replace(
                existing,
                in_doubt=existing.submit_attempts > 0,
                uncertainty_reason="non_idempotent_unconfirmed" if existing.submit_attempts > 0 else None,
            )
            self._records[operation] = retained
            return LookupOutcome(
                operation=operation, found=False, safe_to_retry=False, record=retained, request_id=request_id
            )

        reconciled = self._reconcile_from_runtime_record(existing, info)
        if not reconciled.phase.is_terminal and reconciled.phase in {InputPhase.QUEUED, InputPhase.RUNNING}:
            res_req_id = self._mint_request_id()
            reconciled = replace(
                reconciled, transport_request_ids=(*reconciled.transport_request_ids, res_req_id)
            )
            try:
                result_info = self._transport.get_input_result(res_req_id, operation=operation)
            except (TimeoutError, EOFError, ConnectionError, OSError, Rejected):
                result_info = None
            if isinstance(result_info, Mapping):
                reconciled = self._reconcile_from_result_record(reconciled, result_info)
        self._records[operation] = reconciled
        return LookupOutcome(
            operation=operation, found=True, safe_to_retry=False, record=reconciled, request_id=request_id
        )

    def withdraw(self, operation: str) -> TrackedInput:
        """Withdraw a queued authored operation using a fresh transport request ID."""
        validate_operation_id(operation)
        existing = self._records.get(operation)
        if existing is None:
            raise OperationConflictError(
                "unknown_operation",
                f"Operation {operation} is not tracked by this InputTracker",
                ids={"operation": operation},
            )
        if existing.phase.is_terminal:
            return existing
        request_id = self._mint_request_id()
        updated = replace(existing, transport_request_ids=(*existing.transport_request_ids, request_id))
        self._records[operation] = updated
        try:
            reply = self._transport.withdraw_input(request_id, operation=operation)
        except (TimeoutError, EOFError, ConnectionError, OSError) as error:
            self._records[operation] = replace(
                updated, in_doubt=True, uncertainty_reason=f"withdraw_reply_lost:{type(error).__name__}"
            )
            raise DeliveryReconciliationError(
                "withdraw_reply_lost",
                f"Withdraw reply lost for operation {operation}: {error}",
                retryable=True,
                in_doubt=True,
                ids={"operation": operation, "request_id": request_id},
            ) from error
        except Rejected as error:
            raise DeliveryReconciliationError(
                "withdraw_refused",
                f"Withdraw refused for operation {operation}: {error}",
                retryable=False,
                in_doubt=False,
                ids={"operation": operation, "request_id": request_id},
            ) from error

        status = str(reply.get("status") or "")
        if status == "withdrawn" or reply.get("withdrawn") is True:
            cancelled = replace(
                updated,
                phase=advance_phase(updated.phase, InputPhase.CANCELLED),
                in_doubt=False,
                uncertainty_reason=None,
                outcome_reason="withdrawn",
            )
            self._records[operation] = cancelled
            return cancelled
        raise DeliveryReconciliationError(
            "withdraw_unconfirmed",
            f"Withdraw for operation {operation} returned unconfirmed status {status!r}",
            retryable=False,
            in_doubt=True,
            ids={"operation": operation, "request_id": request_id, "status": status},
        )

    def observe_event(self, event: Mapping[str, Any]) -> TrackedInput | None:
        """Advance tracked operations from durable journal events."""
        if not isinstance(event, Mapping):
            return None
        kind, payload, seq = event.get("kind"), event.get("payload"), event.get("seq")
        turn_id = event.get("turn") if isinstance(event.get("turn"), str) else None
        if not isinstance(kind, str) or not isinstance(payload, Mapping):
            return None

        op = payload.get("id") or payload.get("operation")
        if kind == "turn.reserved":
            trigger = payload.get("trigger") if isinstance(payload.get("trigger"), Mapping) else {}
            cause_seq = trigger.get("seq")
            if type(cause_seq) is int and cause_seq in self._seq_to_operation:
                op = self._seq_to_operation[cause_seq]
            elif isinstance(turn_id, str) and turn_id in self._records:
                op = turn_id
        elif (not isinstance(op, str) or op not in self._records) and isinstance(turn_id, str):
            op = self._turn_to_operation.get(turn_id)

        if not isinstance(op, str) or op not in self._records:
            return None
        record = self._records[op]

        if kind == "input.queued" and turn_id is not None and turn_id == record.turn_id:
            record = _given_back(record)
        if kind in {"input.received", "input.queued"}:
            receipt_seq = seq if type(seq) is int else record.receipt_seq
            if receipt_seq is not None:
                self._seq_to_operation[receipt_seq] = op
            updated = replace(
                record,
                phase=advance_phase(record.phase, InputPhase.QUEUED),
                in_doubt=False,
                uncertainty_reason=None,
                receipt_seq=receipt_seq,
            )
        elif kind in {"input.admitted", "input.steered", "turn.reserved"}:
            bound_turn = turn_id or (payload.get("turn") if isinstance(payload.get("turn"), str) else None)
            if kind == "turn.reserved" and bound_turn is None and isinstance(payload.get("id"), str):
                bound_turn = payload["id"]
            if bound_turn:
                self._turn_to_operation[bound_turn] = op
            updated = replace(
                record,
                phase=advance_phase(record.phase, InputPhase.RUNNING),
                in_doubt=False,
                uncertainty_reason=None,
                turn_id=bound_turn or record.turn_id,
            )
        elif kind == "message.completed" and payload.get("phase") == "final":
            updated = replace(
                record,
                phase=advance_phase(record.phase, InputPhase.ANSWERED),
                in_doubt=False,
                uncertainty_reason=None,
                answer_seq=seq if type(seq) is int else record.answer_seq,
                outcome_reason="answered",
            )
        elif kind == "side.outcome" and payload.get("outcome") == "quiet":
            updated = replace(
                record,
                phase=advance_phase(record.phase, InputPhase.QUIET),
                in_doubt=False,
                uncertainty_reason=None,
                answer_seq=seq if type(seq) is int else record.answer_seq,
                outcome_reason="quiet",
            )
        elif kind == "input.withdrawn":
            updated = replace(
                record,
                phase=advance_phase(record.phase, InputPhase.CANCELLED),
                in_doubt=False,
                uncertainty_reason=None,
                outcome_reason=str(payload.get("outcome") or "withdrawn"),
            )
        elif kind in {"input.not_delivered", "input.quarantined"}:
            updated = replace(
                record,
                phase=advance_phase(record.phase, InputPhase.REFUSED),
                in_doubt=False,
                uncertainty_reason=None,
                outcome_reason=str(payload.get("reason") or kind),
            )
        elif kind == "turn.finished":
            outcome_obj = payload.get("outcome") if isinstance(payload.get("outcome"), Mapping) else {}
            outcome_kind = str(outcome_obj.get("kind") or "completed")
            if outcome_kind == "cancelled":
                next_phase = InputPhase.CANCELLED
            elif outcome_kind == "refused":
                next_phase = InputPhase.REFUSED
            elif outcome_kind in {"failed", "timed_out", "budget_exceeded"}:
                next_phase = InputPhase.FAILED
            elif record.phase is InputPhase.ANSWERED:
                next_phase = InputPhase.ANSWERED
            else:
                next_phase = InputPhase.QUIET
            updated = replace(
                record,
                phase=advance_phase(record.phase, next_phase),
                in_doubt=False,
                uncertainty_reason=None,
                outcome_reason=record.outcome_reason or outcome_kind,
            )
        else:
            return None

        self._records[op] = updated
        return updated

    # ---- internal helpers -------------------------------------------------------------

    @staticmethod
    def _assert_no_conflict(existing: TrackedInput, draft: AuthoredDraft) -> None:
        if (
            existing.target != draft.target
            or existing.text != draft.text
            or existing.expected_turn_id != draft.expected_turn_id
        ):
            raise OperationConflictError(
                "operation_payload_conflict",
                f"Operation {draft.operation} already bound to different target/text; mint a fresh operation ID",
                ids={
                    "operation": draft.operation,
                    "existing_target": existing.target,
                    "requested_target": draft.target,
                },
            )

    def _apply_submit_receipt(
        self, operation: str, request_id: int, receipt: Mapping[str, Any]
    ) -> TrackedInput:
        current = self._records[operation]
        receipt_id = receipt.get("id") or receipt.get("operation")
        if receipt_id != operation:
            self._records[operation] = replace(
                current, in_doubt=True, uncertainty_reason="receipt_operation_mismatch"
            )
            raise DeliveryReconciliationError(
                "receipt_operation_mismatch",
                f"Receipt operation {receipt_id!r} did not match submitted {operation!r}",
                retryable=False,
                in_doubt=True,
                ids={"operation": operation, "receipt_id": receipt_id, "request_id": request_id},
            )
        seq = receipt.get("seq") if type(receipt.get("seq")) is int else receipt.get("receiptSeq")
        if type(seq) is int:
            self._seq_to_operation[seq] = operation
        state_str = str(receipt.get("state") or receipt.get("status") or "queued")
        next_phase = InputPhase.RUNNING if state_str in {"admitted", "running", "steered"} else InputPhase.QUEUED
        turn_id = receipt.get("turn") if isinstance(receipt.get("turn"), str) else current.turn_id
        if turn_id:
            self._turn_to_operation[turn_id] = operation
        updated = replace(
            current,
            phase=advance_phase(current.phase, next_phase),
            in_doubt=False,
            uncertainty_reason=None,
            receipt_seq=seq if type(seq) is int else current.receipt_seq,
            turn_id=turn_id,
        )
        self._records[operation] = updated
        return updated

    def _reconcile_from_runtime_record(
        self, existing: TrackedInput, info: Mapping[str, Any]
    ) -> TrackedInput:
        status = str(info.get("status") or info.get("state") or "queued")
        seq = info.get("seq") if type(info.get("seq")) is int else existing.receipt_seq
        if type(seq) is int:
            self._seq_to_operation[seq] = existing.operation
        turn_id = info.get("turn") if isinstance(info.get("turn"), str) else existing.turn_id
        if turn_id:
            self._turn_to_operation[turn_id] = existing.operation
        phase_map = {
            "queued": InputPhase.QUEUED, "received": InputPhase.QUEUED,
            "admitted": InputPhase.RUNNING, "steered": InputPhase.RUNNING, "running": InputPhase.RUNNING,
            "answered": InputPhase.ANSWERED, "quiet": InputPhase.QUIET,
            "withdrawn": InputPhase.CANCELLED, "cancelled": InputPhase.CANCELLED,
            "not_delivered": InputPhase.REFUSED, "quarantined": InputPhase.REFUSED,
            "refused": InputPhase.REFUSED, "failed": InputPhase.FAILED,
        }
        next_phase = phase_map.get(status, InputPhase.QUEUED)
        if status == "queued" or turn_id != existing.turn_id:
            existing = _given_back(existing)
        return replace(
            existing,
            phase=advance_phase(existing.phase, next_phase),
            in_doubt=False,
            uncertainty_reason=None,
            receipt_seq=seq,
            turn_id=turn_id,
            outcome_reason=(
                str(info.get("outcome") or status) if next_phase.is_terminal else existing.outcome_reason
            ),
        )

    def _reconcile_from_result_record(
        self, existing: TrackedInput, result_info: Mapping[str, Any]
    ) -> TrackedInput:
        disposition = result_info.get("input") if isinstance(result_info.get("input"), Mapping) else {}
        if disposition:
            existing = self._reconcile_from_runtime_record(existing, disposition)
        if existing.phase is InputPhase.QUEUED and _failed(result_info.get("result")):
            return existing  # The receipt is of the turn that met a provider pause.
        result = result_info.get("result")
        if not isinstance(result, Mapping):
            return existing
        outcome, messages = str(result.get("outcome") or ""), result.get("messages")
        if outcome == "quiet":
            next_phase = InputPhase.QUIET
        elif outcome == "cancelled":
            next_phase = InputPhase.CANCELLED
        elif outcome == "refused":
            next_phase = InputPhase.REFUSED
        elif outcome in {"failed", "timed_out", "budget_exceeded"}:
            next_phase = InputPhase.FAILED
        elif (isinstance(messages, list) and len(messages) > 0) or outcome == "answered":
            next_phase = InputPhase.ANSWERED
        else:
            return existing
        answer_seq = result.get("seq") if type(result.get("seq")) is int else existing.answer_seq
        return replace(
            existing,
            phase=advance_phase(existing.phase, next_phase),
            in_doubt=False,
            uncertainty_reason=None,
            answer_seq=answer_seq,
            outcome_reason=outcome or next_phase.value,
        )
