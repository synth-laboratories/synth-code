"""Typed contracts for reliable message delivery and duplicate prevention (SUB-621)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from ..session import validate_message

__all__ = [
    "AuthoredDraft",
    "DeliveryTransport",
    "IdempotencyClass",
    "InputPhase",
    "LookupOutcome",
    "TrackedInput",
    "advance_phase",
    "validate_operation_id",
    "validate_target",
]

_HEX_CHARS = frozenset("0123456789abcdef")


class InputPhase(StrEnum):
    """Explicit delivery lifecycle phases with durable evidence."""

    AUTHORED = "authored"
    SUBMITTED = "submitted"
    QUEUED = "queued"
    RUNNING = "running"
    ANSWERED = "answered"
    QUIET = "quiet"
    REFUSED = "refused"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {
            InputPhase.ANSWERED,
            InputPhase.QUIET,
            InputPhase.REFUSED,
            InputPhase.FAILED,
            InputPhase.CANCELLED,
        }


_PHASE_RANK: Mapping[InputPhase, int] = {
    InputPhase.AUTHORED: 0,
    InputPhase.SUBMITTED: 1,
    InputPhase.QUEUED: 2,
    InputPhase.RUNNING: 3,
    InputPhase.ANSWERED: 4,
    InputPhase.QUIET: 4,
    InputPhase.REFUSED: 4,
    InputPhase.FAILED: 4,
    InputPhase.CANCELLED: 4,
}


class IdempotencyClass(StrEnum):
    """Classifies whether read-back reconciliation may authorize a same-ID retry."""

    IDEMPOTENT_INPUT = "idempotent_input"
    PAID_ACTION = "paid_action"
    PERMISSION_DECISION = "permission_decision"
    COMPANION_SUBMISSION = "companion_submission"
    TOOL_EXECUTION = "tool_execution"

    @property
    def allows_reconciled_retry(self) -> bool:
        return self is IdempotencyClass.IDEMPOTENT_INPUT


def validate_operation_id(operation: str) -> str:
    if (
        not isinstance(operation, str)
        or len(operation) != 32
        or any(ch not in _HEX_CHARS for ch in operation)
    ):
        raise ValueError("Operation ID must be a 32-character lowercase hexadecimal string")
    return operation


def validate_target(target: str) -> str:
    if not isinstance(target, str) or not target.strip() or "\0" in target:
        raise ValueError("Target must be a non-empty string without NUL bytes")
    return target.strip()


def advance_phase(current: InputPhase, candidate: InputPhase) -> InputPhase:
    """Never regress a lifecycle phase when an out-of-order receipt arrives late."""
    if current.is_terminal:
        return current
    return candidate if _PHASE_RANK[candidate] >= _PHASE_RANK[current] else current


@dataclass(frozen=True, slots=True)
class AuthoredDraft:
    """Immutable authored message bound to a stable operation ID."""

    operation: str
    target: str
    text: str
    expected_turn_id: str | None = None
    target_revision: str | None = None
    idempotency: IdempotencyClass = IdempotencyClass.IDEMPOTENT_INPUT

    def __post_init__(self) -> None:
        validate_operation_id(self.operation)
        validate_target(self.target)
        if not isinstance(self.text, str):
            raise TypeError("AuthoredDraft.text must be a string")
        validate_message(self.text)
        if self.expected_turn_id is not None and (
            not isinstance(self.expected_turn_id, str) or not self.expected_turn_id
        ):
            raise ValueError("AuthoredDraft.expected_turn_id must be a non-empty string or None")
        if self.target_revision is not None and (
            not isinstance(self.target_revision, str) or not self.target_revision
        ):
            raise ValueError("AuthoredDraft.target_revision must be a non-empty string or None")
        if not isinstance(self.idempotency, IdempotencyClass):
            raise TypeError("AuthoredDraft.idempotency must be an IdempotencyClass")

    def same_intent(self, other: AuthoredDraft) -> bool:
        return (
            self.target == other.target
            and self.text == other.text
            and self.expected_turn_id == other.expected_turn_id
            and self.idempotency is other.idempotency
        )


@dataclass(frozen=True, slots=True)
class TrackedInput:
    """Authoritative client-side delivery state for one authored operation."""

    operation: str
    target: str
    text: str
    expected_turn_id: str | None
    target_revision: str | None
    idempotency: IdempotencyClass
    phase: InputPhase
    in_doubt: bool = False
    uncertainty_reason: str | None = None
    receipt_seq: int | None = None
    turn_id: str | None = None
    answer_seq: int | None = None
    outcome_reason: str | None = None
    transport_request_ids: tuple[int, ...] = ()
    submit_attempts: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "operation": self.operation,
            "target": self.target,
            "expected_turn_id": self.expected_turn_id,
            "target_revision": self.target_revision,
            "idempotency": self.idempotency.value,
            "phase": self.phase.value,
            "in_doubt": self.in_doubt,
            "uncertainty_reason": self.uncertainty_reason,
            "receipt_seq": self.receipt_seq,
            "turn_id": self.turn_id,
            "answer_seq": self.answer_seq,
            "outcome_reason": self.outcome_reason,
            "transport_request_ids": list(self.transport_request_ids),
            "submit_attempts": self.submit_attempts,
        }


@dataclass(frozen=True, slots=True)
class LookupOutcome:
    """Result of reconciling an authored operation via ``lookup_input``."""

    operation: str
    found: bool
    safe_to_retry: bool
    record: TrackedInput
    request_id: int


class DeliveryTransport(Protocol):
    """Transport boundary for submit, lookup, and withdraw calls.

    Every call receives an explicit monotonic ``request_id`` strictly separate from
    the authored ``operation`` ID.
    """

    def submit_input(
        self,
        request_id: int,
        *,
        operation: str,
        target: str,
        text: str,
        expected_turn_id: str | None = None,
        target_revision: str | None = None,
    ) -> Mapping[str, Any]: ...

    def get_input(
        self,
        request_id: int,
        *,
        operation: str,
    ) -> Mapping[str, Any] | None: ...

    def get_input_result(
        self,
        request_id: int,
        *,
        operation: str,
    ) -> Mapping[str, Any] | None: ...

    def withdraw_input(
        self,
        request_id: int,
        *,
        operation: str,
    ) -> Mapping[str, Any]: ...
