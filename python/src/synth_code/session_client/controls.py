"""Reliable Stop, Steer, and Queue turn controls across long sessions (SUB-622).

Uses the authoritative active-turn table sourced from runtime snapshots and live turn
events (never a 180-event transcript tail window). Preserves explicit ``stopping``
state until confirmed, enforces exact turn fencing across 250+ unrelated events and
history scrolling, and rejects stale clicks after turn completion or replacement.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Protocol

from ..client import Rejected
from ..history_wire import owner_steer_rpc_status
from ..paste_blob import paste_tokens
from ..session import validate_message
from .attachment import (
    AttachmentHandle,
    AttachmentScope,
    SessionAttachmentManager,
    normalize_role_name,
)
from .errors import TurnControlError
from .reducer import ActiveTurnRecord, ExecutionPhase, SessionStateReducer

__all__ = [
    "ControlTransport",
    "QueueReceipt",
    "SteerOutcome",
    "SteerReceipt",
    "StopReceipt",
    "StopStatus",
    "TurnController",
]

_HEX_CHARS = frozenset("0123456789abcdef")
_ACCEPTED_STEER_OUTCOMES = frozenset({"pending", "accepted", "applied"})


class StopStatus(StrEnum):
    """Explicit stop control state."""

    STOPPING = "stopping"


class SteerOutcome(StrEnum):
    """Accepted runtime outcomes for strict turn steering."""

    PENDING = "pending"
    CLAIMED = "claimed"
    ACCEPTED = "accepted"
    APPLIED = "applied"


@dataclass(frozen=True, slots=True)
class StopReceipt:
    """Typed receipt returned by ``stop_turn``."""

    turn_id: str
    role: str
    status: StopStatus
    already_stopping: bool = False
    in_doubt: bool = False


@dataclass(frozen=True, slots=True)
class SteerReceipt:
    """Typed receipt returned by ``steer``."""

    turn_id: str
    expected_turn_id: str
    operation: str
    outcome: SteerOutcome


@dataclass(frozen=True, slots=True)
class QueueReceipt:
    """Typed receipt returned by ``queue``."""

    operation: str
    target: str
    expected_turn_id: str | None
    receipt_seq: int | None
    state: str


class ControlTransport(Protocol):
    """Transport boundary for Stop, Steer, and Queue commands."""

    def cancel_turn(self, *, turn_id: str) -> Mapping[str, Any]: ...

    def steer_turn(
        self,
        *,
        turn_id: str,
        expected_turn_id: str,
        operation: str,
        text: str,
    ) -> Mapping[str, Any]: ...

    def queue_input(
        self,
        *,
        target: str,
        operation: str,
        text: str,
        expected_turn_id: str | None = None,
    ) -> Mapping[str, Any]: ...


def _validate_operation(operation: str) -> str:
    if (
        not isinstance(operation, str)
        or len(operation) != 32
        or any(ch not in _HEX_CHARS for ch in operation)
    ):
        raise TurnControlError(
            "invalid_operation_id",
            "Operation ID must be a 32-character lowercase hexadecimal string",
            ids={"operation": operation},
        )
    return operation


def _validate_turn_id(turn_id: object, field_name: str) -> str:
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise TurnControlError(
            "invalid_turn_id",
            f"{field_name} must be a non-empty string",
            ids={"field": field_name},
        )
    return turn_id.strip()


class TurnController:
    """Authoritative Stop, Steer, and Queue controller backed by ``SessionStateReducer``.

    Because active turns come from ``SessionStateReducer.active_turns`` (seeded from
    runtime snapshot ``active_turns`` + ``side_activity`` and updated by live turn
    events), turn controls remain exact after arbitrarily many unrelated events and
    ``older`` history pagination.
    """

    def __init__(
        self,
        reducer: SessionStateReducer,
        attachments: SessionAttachmentManager,
        transport: ControlTransport,
    ) -> None:
        self._reducer = reducer
        self._attachments = attachments
        self._transport = transport
        # Local in-flight or confirmed stopping state keyed by turn_id -> in_doubt.
        # Retained until the reducer observes terminal `turn.finished`.
        self._stopping: dict[str, bool] = {}

    def _prune_confirmed_stops(self) -> None:
        active = self._reducer.active_turns
        for turn_id in tuple(self._stopping):
            if turn_id not in active:
                del self._stopping[turn_id]

    def active_turns(self) -> dict[str, ActiveTurnRecord]:
        """Authoritative active turns reflecting explicit local ``stopping`` state."""
        self._prune_confirmed_stops()
        result: dict[str, ActiveTurnRecord] = {}
        for turn_id, record in self._reducer.active_turns.items():
            if turn_id in self._stopping and record.phase is not ExecutionPhase.STOPPING:
                result[turn_id] = replace(record, phase=ExecutionPhase.STOPPING)
            else:
                result[turn_id] = record
        return result

    def active_turn_for_role(self, role: str) -> ActiveTurnRecord | None:
        canonical = normalize_role_name(role)
        for record in self.active_turns().values():
            if record.role == canonical:
                return record
        return None

    def is_stopping(self, turn_id: str) -> bool:
        """Whether ``turn_id`` is currently in explicit ``stopping`` state."""
        self._prune_confirmed_stops()
        record = self._reducer.active_turns.get(turn_id)
        if record is None:
            return False
        return record.phase is ExecutionPhase.STOPPING or turn_id in self._stopping

    def stop_turn(self, turn_id: str, attachment: AttachmentHandle) -> StopReceipt:
        """Stop an active turn, keeping explicit ``stopping`` state until confirmed.

        Rejects stale clicks after a turn completes or is replaced by a newer turn.
        """
        self._assert_owner_attachment(attachment)
        cleaned_turn = _validate_turn_id(turn_id, "turn_id")
        self._prune_confirmed_stops()

        record = self._require_active_turn(cleaned_turn, action="stop")
        was_in_doubt = self._stopping.get(cleaned_turn) is True
        if record.phase is ExecutionPhase.STOPPING:
            self._stopping[cleaned_turn] = False
            return StopReceipt(
                turn_id=cleaned_turn,
                role=record.role,
                status=StopStatus.STOPPING,
                already_stopping=True,
                in_doubt=False,
            )
        if cleaned_turn in self._stopping and not was_in_doubt:
            return StopReceipt(
                turn_id=cleaned_turn,
                role=record.role,
                status=StopStatus.STOPPING,
                already_stopping=True,
                in_doubt=False,
            )

        # Enter explicit "stopping" immediately before transport I/O.
        self._stopping[cleaned_turn] = False
        try:
            reply = self._transport.cancel_turn(turn_id=cleaned_turn)
        except Rejected as error:
            self._stopping.pop(cleaned_turn, None)
            detail = error.refusal or error.fault or {}
            code = str(detail.get("code") or "stop_refused")
            raise TurnControlError(
                code,
                f"Stop refused for turn {cleaned_turn}: {error}",
                retryable=detail.get("retryable") is True,
                ids={"turn_id": cleaned_turn, "role": record.role},
            ) from error
        except (TimeoutError, EOFError, ConnectionError, OSError) as error:
            # Keep explicit "stopping" with in_doubt=True until runtime journal confirms
            # or a retry reconciles the lost acknowledgement.
            self._stopping[cleaned_turn] = True
            raise TurnControlError(
                "stop_unconfirmed",
                f"Stop reply lost for turn {cleaned_turn}; retaining stopping state pending confirmation",
                retryable=True,
                in_doubt=True,
                ids={"turn_id": cleaned_turn, "role": record.role},
            ) from error

        outcome = str(reply.get("outcome") or "")
        if outcome != StopStatus.STOPPING.value:
            self._stopping.pop(cleaned_turn, None)
            raise TurnControlError(
                "stale_turn_click",
                f"Turn {cleaned_turn} could not be stopped (runtime outcome: {outcome!r})",
                ids={"turn_id": cleaned_turn, "role": record.role, "outcome": outcome},
            )
        return StopReceipt(
            turn_id=cleaned_turn,
            role=record.role,
            status=StopStatus.STOPPING,
            already_stopping=was_in_doubt,
            in_doubt=False,
        )

    def steer(
        self,
        turn_id: str,
        expected_turn_id: str,
        operation: str,
        text: str,
        *,
        attachment: AttachmentHandle,
    ) -> SteerReceipt:
        """Strictly steer ``turn_id`` with exact ``expected_turn_id`` fencing."""
        self._assert_owner_attachment(attachment)
        cleaned_turn = _validate_turn_id(turn_id, "turn_id")
        cleaned_expected = _validate_turn_id(expected_turn_id, "expected_turn_id")
        _validate_operation(operation)
        if cleaned_turn != cleaned_expected:
            raise TurnControlError(
                "expected_turn_mismatch",
                f"Steer target {cleaned_turn!r} does not match expected_turn_id {cleaned_expected!r}",
                ids={"turn_id": cleaned_turn, "expected_turn_id": cleaned_expected},
            )
        if not isinstance(text, str):
            raise TurnControlError("invalid_steer_text", "Steering message must be a string")
        try:
            validate_message(text)
        except ValueError as error:
            raise TurnControlError("invalid_steer_text", str(error)) from error
        if paste_tokens(text):
            raise TurnControlError(
                "steering_requires_plain_text",
                "Steering takes plain text only; send pasted attachments as a queued message",
                ids={"turn_id": cleaned_turn, "operation": operation},
            )

        self._prune_confirmed_stops()
        record = self._require_active_turn(cleaned_turn, action="steer")
        if record.phase is ExecutionPhase.STOPPING or cleaned_turn in self._stopping:
            raise TurnControlError(
                "turn_stopping",
                f"Turn {cleaned_turn} is already stopping and cannot be steered",
                ids={"turn_id": cleaned_turn, "role": record.role},
            )
        if not record.steerable and record.owner_steering is None:
            raise TurnControlError(
                "turn_not_steerable",
                f"Turn {cleaned_turn} does not support live steering",
                ids={"turn_id": cleaned_turn, "role": record.role},
            )

        try:
            reply = self._transport.steer_turn(
                turn_id=cleaned_turn,
                expected_turn_id=cleaned_expected,
                operation=operation,
                text=text,
            )
        except Rejected as error:
            detail = error.refusal or error.fault or {}
            raise TurnControlError(
                str(detail.get("code") or "steer_refused"),
                f"Steer refused for turn {cleaned_turn}: {error}",
                retryable=detail.get("retryable") is True,
                ids={"turn_id": cleaned_turn, "operation": operation},
            ) from error
        except (TimeoutError, EOFError, ConnectionError, OSError) as error:
            raise TurnControlError(
                "steer_reply_lost",
                f"Lost steer reply for turn {cleaned_turn}: {error}",
                retryable=True,
                in_doubt=True,
                ids={"turn_id": cleaned_turn, "operation": operation},
            ) from error

        outcome = str(reply.get("outcome") or "")
        if record.owner_steering is not None:
            status = owner_steer_rpc_status(outcome)
            accepted = status is not None
            if status is not None:
                outcome = status.value
        else:
            accepted = outcome in _ACCEPTED_STEER_OUTCOMES
        if not accepted:
            raise TurnControlError(
                "steer_refused",
                f"Steer for turn {cleaned_turn} returned non-accepted outcome {outcome!r}",
                ids={"turn_id": cleaned_turn, "operation": operation, "outcome": outcome},
            )
        return SteerReceipt(
            turn_id=cleaned_turn,
            expected_turn_id=cleaned_expected,
            operation=operation,
            outcome=SteerOutcome(outcome),
        )

    def queue(
        self,
        target: str,
        operation: str,
        text: str,
        *,
        attachment: AttachmentHandle,
        expected_turn_id: str | None = None,
    ) -> QueueReceipt:
        """Queue an input for ``target``, optionally fenced to ``expected_turn_id``."""
        self._assert_owner_attachment(attachment)
        canonical_target = normalize_role_name(target)
        _validate_operation(operation)
        if not isinstance(text, str):
            raise TurnControlError("invalid_queue_text", "Queued message must be a string")
        try:
            validate_message(text)
        except ValueError as error:
            raise TurnControlError("invalid_queue_text", str(error)) from error

        self._prune_confirmed_stops()
        cleaned_expected: str | None = None
        if expected_turn_id is not None:
            cleaned_expected = _validate_turn_id(expected_turn_id, "expected_turn_id")
            record = self._require_active_turn(cleaned_expected, action="queue_fenced")
            if record.role != canonical_target:
                raise TurnControlError(
                    "expected_turn_mismatch",
                    f"Expected turn {cleaned_expected!r} belongs to role {record.role!r}, not {canonical_target!r}",
                    ids={
                        "expected_turn_id": cleaned_expected,
                        "expected_role": canonical_target,
                        "actual_role": record.role,
                    },
                )
            if record.phase is ExecutionPhase.STOPPING or cleaned_expected in self._stopping:
                raise TurnControlError(
                    "turn_stopping",
                    f"Expected turn {cleaned_expected!r} is stopping",
                    ids={"expected_turn_id": cleaned_expected, "role": record.role},
                )

        try:
            reply = self._transport.queue_input(
                target=canonical_target,
                operation=operation,
                text=text,
                expected_turn_id=cleaned_expected,
            )
        except Rejected as error:
            detail = error.refusal or error.fault or {}
            raise TurnControlError(
                str(detail.get("code") or "queue_refused"),
                f"Queue input refused for target {canonical_target}: {error}",
                retryable=detail.get("retryable") is True,
                ids={"target": canonical_target, "operation": operation},
            ) from error
        except (TimeoutError, EOFError, ConnectionError, OSError) as error:
            raise TurnControlError(
                "queue_reply_lost",
                f"Lost queue reply for operation {operation}: {error}",
                retryable=True,
                in_doubt=True,
                ids={"target": canonical_target, "operation": operation},
            ) from error

        receipt_seq = reply.get("seq") if type(reply.get("seq")) is int else reply.get("receiptSeq")
        state = str(reply.get("state") or reply.get("status") or "queued")
        return QueueReceipt(
            operation=operation,
            target=canonical_target,
            expected_turn_id=cleaned_expected,
            receipt_seq=receipt_seq if type(receipt_seq) is int else None,
            state=state,
        )

    # ---- internal guards --------------------------------------------------------------

    def _assert_owner_attachment(self, attachment: AttachmentHandle) -> None:
        current = self._attachments.require_current(attachment)
        if current.scope is not AttachmentScope.OWNER:
            raise TurnControlError(
                "owner_scope_required",
                f"Turn control requires owner scope, got {current.scope.value!r}",
                ids={"attachment_id": current.attachment_id, "scope": current.scope.value},
            )
        if current.run_id != self._reducer.run_id:
            raise TurnControlError(
                "attachment_run_mismatch",
                f"Attachment run {current.run_id!r} does not match reducer run {self._reducer.run_id!r}",
                ids={"attachment_run_id": current.run_id, "reducer_run_id": self._reducer.run_id},
            )

    def _require_active_turn(self, turn_id: str, *, action: str) -> ActiveTurnRecord:
        active = self._reducer.active_turns
        record = active.get(turn_id)
        if record is not None:
            return record
        completed = self._reducer.completed_turns.get(turn_id)
        if completed is not None:
            role, outcome = completed
            replacement = next((t.turn_id for t in active.values() if t.role == role), None)
            if replacement is not None:
                raise TurnControlError(
                    "stale_turn_click",
                    f"Cannot {action} turn {turn_id!r}: it already ended ({outcome}) and was replaced by {replacement!r}",
                    ids={
                        "turn_id": turn_id,
                        "role": role,
                        "outcome": outcome,
                        "replacement_turn_id": replacement,
                    },
                )
            raise TurnControlError(
                "stale_turn_click",
                f"Cannot {action} turn {turn_id!r}: it already ended ({outcome})",
                ids={"turn_id": turn_id, "role": role, "outcome": outcome},
            )
        raise TurnControlError(
            "turn_not_active",
            f"Cannot {action} turn {turn_id!r}: turn is not active",
            ids={"turn_id": turn_id},
        )
