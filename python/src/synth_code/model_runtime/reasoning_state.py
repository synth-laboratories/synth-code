"""Persistent reasoning sessions (SUB-632) and interleaved reasoning store (SUB-633).

``PersistentReasoningSession`` exposes persistent reasoning as a separate mode that
omits fixed effort, activates only on verified ``gpt-6.3-astra`` Responses routes,
tracks the 24-hour hosted deadline, pending tool calls, cancellation, remaining spend,
and explicit renewal, and keeps provider persistence distinct from local process liveness.

``InterleavedReasoningStore`` preserves ordered opaque/encrypted reasoning items
alongside tool calls and outputs scoped to ``(run_id, conversation_id, model_identity)``,
keeps opaque items strictly out of logs and UI projections, and supports current-turn
replay, compaction boundary clearing, and scope-verified reconnect recovery.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .interleaved_reasoning import (
    InterleavedItem,
    InterleavedReasoningStore,
    PersistentReasoningError,
    ReasoningContextKind,
    ReasoningItemKind,
    ReasoningScope,
    ReasoningScopeMismatchError,
    _require_non_empty,
    build_encrypted_reasoning_params,
)

__all__ = [
    "HOSTED_PERSISTENT_DEADLINE_SECONDS",
    "VERIFIED_PERSISTENT_MODELS",
    "CancellationReceipt",
    "ExplicitRenewalRequiredError",
    "InterleavedItem",
    "InterleavedReasoningStore",
    "LocalProcessLiveness",
    "PendingPersistentTool",
    "PersistentReasoningError",
    "PersistentReasoningRoute",
    "PersistentReasoningSession",
    "PersistentReasoningUnsupportedError",
    "PersistentSessionStatusView",
    "ProviderPersistenceState",
    "ReasoningContextKind",
    "ReasoningItemKind",
    "ReasoningScope",
    "ReasoningScopeMismatchError",
    "RenewalReceipt",
    "build_encrypted_reasoning_params",
]

HOSTED_PERSISTENT_DEADLINE_SECONDS: float = 24.0 * 3600.0
VERIFIED_PERSISTENT_MODELS: frozenset[str] = frozenset({"gpt-6.3-astra"})


class ProviderPersistenceState(StrEnum):
    """Hosted provider-side persistence lifecycle for a persistent reasoning session."""

    ACTIVE = "active"
    AWAITING_TOOLS = "awaiting_tools"
    RENEWAL_REQUIRED = "renewal_required"
    EXPIRED = "expired"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


class LocalProcessLiveness(StrEnum):
    """Local Synth Code process liveness, explicitly distinct from hosted provider persistence."""

    RUNNING = "running"
    DETACHED = "detached"
    STOPPED = "stopped"


class PersistentReasoningUnsupportedError(PersistentReasoningError):
    """Raised when persistent mode is requested on an unverified model or transport."""

    def __init__(self, model_id: str, transport: str, reason: str) -> None:
        super().__init__(
            "persistent_reasoning_unsupported",
            f"Persistent reasoning refused for model={model_id!r}, transport={transport!r}: {reason}",
        )
        self.model_id = model_id
        self.transport = transport


class ExplicitRenewalRequiredError(PersistentReasoningError):
    """Raised when persistent session renewal is attempted without explicit approval."""

    def __init__(self, session_id: str) -> None:
        super().__init__(
            "explicit_renewal_required",
            f"Persistent session {session_id!r} requires explicit approval to renew",
        )
        self.session_id = session_id


@dataclass(frozen=True, slots=True)
class PersistentReasoningRoute:
    """Verified route gate for Astra persistent reasoning."""

    model_id: str
    transport: str
    persistent_reasoning_verified: bool

    def validate(self) -> None:
        if not self.persistent_reasoning_verified:
            raise PersistentReasoningUnsupportedError(
                self.model_id,
                self.transport,
                "route has not been positively verified for persistent reasoning",
            )
        if self.transport != "responses":
            raise PersistentReasoningUnsupportedError(
                self.model_id,
                self.transport,
                "persistent reasoning requires Responses transport",
            )
        if self.model_id not in VERIFIED_PERSISTENT_MODELS:
            raise PersistentReasoningUnsupportedError(
                self.model_id,
                self.transport,
                f"model {self.model_id!r} is not in verified persistent set "
                f"{sorted(VERIFIED_PERSISTENT_MODELS)}",
            )


@dataclass(frozen=True, slots=True)
class PendingPersistentTool:
    """One tool call pending while a hosted persistent reasoning session waits."""

    call_id: str
    tool_name: str
    registered_at: float
    deadline_at: float

    def __post_init__(self) -> None:
        _require_non_empty("call_id", self.call_id)
        _require_non_empty("tool_name", self.tool_name)
        if self.deadline_at <= self.registered_at:
            raise PersistentReasoningError(
                "invalid_tool_deadline", "tool deadline_at must be after registered_at"
            )


@dataclass(frozen=True, slots=True)
class CancellationReceipt:
    """Explicit cancellation custody record for a persistent reasoning session."""

    requested_at: float
    reason: str
    provider_confirmed: bool = False
    confirmed_at: float | None = None


@dataclass(frozen=True, slots=True)
class RenewalReceipt:
    """Audit record for one explicitly approved persistent session renewal."""

    renewal_number: int
    renewed_at: float
    previous_deadline_at: float
    new_deadline_at: float
    approval_token: str


@dataclass(frozen=True, slots=True)
class PersistentSessionStatusView:
    """Read-only projection separating provider persistence from local process liveness."""

    session_id: str
    provider_session_id: str
    model_id: str
    provider_state: ProviderPersistenceState
    local_process_state: LocalProcessLiveness
    provider_persisted: bool
    local_process_alive: bool
    can_resume_without_local_restart: bool
    hosted_deadline_at: float
    seconds_until_deadline: float
    pending_tool_count: int
    spend_ceiling_micros: int
    spent_micros: int | None
    remaining_spend_micros: int | None
    cancellation_pending: bool
    renewal_count: int


class PersistentReasoningSession:
    """Lifecycle controller for verified Astra persistent reasoning sessions (SUB-632)."""

    def __init__(
        self,
        *,
        session_id: str,
        provider_session_id: str,
        route: PersistentReasoningRoute,
        spend_ceiling_micros: int,
        created_at: float | None = None,
        hosted_deadline_seconds: float = HOSTED_PERSISTENT_DEADLINE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        _require_non_empty("session_id", session_id)
        _require_non_empty("provider_session_id", provider_session_id)
        route.validate()
        if not isinstance(spend_ceiling_micros, int) or isinstance(spend_ceiling_micros, bool) or spend_ceiling_micros <= 0:
            raise PersistentReasoningError(
                "invalid_spend_ceiling", "spend_ceiling_micros must be a positive integer"
            )
        if hosted_deadline_seconds <= 0 or hosted_deadline_seconds > HOSTED_PERSISTENT_DEADLINE_SECONDS:
            raise PersistentReasoningError(
                "invalid_hosted_deadline",
                f"hosted_deadline_seconds must be in (0, {HOSTED_PERSISTENT_DEADLINE_SECONDS}]",
            )
        self._clock = clock
        now = self._clock() if created_at is None else created_at
        self._session_id = session_id
        self._provider_session_id = provider_session_id
        self._route = route
        self._created_at = now
        self._hosted_deadline_at = now + hosted_deadline_seconds
        self._provider_state = ProviderPersistenceState.ACTIVE
        self._local_process_state = LocalProcessLiveness.RUNNING
        self._local_stop_reason: str | None = None
        self._pending_tools: dict[str, PendingPersistentTool] = {}
        self._cancellation: CancellationReceipt | None = None
        self._spend_ceiling_micros = spend_ceiling_micros
        self._spent_micros: int | None = None
        self._renewals: list[RenewalReceipt] = []

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def provider_session_id(self) -> str:
        return self._provider_session_id

    @property
    def route(self) -> PersistentReasoningRoute:
        return self._route

    @property
    def hosted_deadline_at(self) -> float:
        return self._hosted_deadline_at

    @property
    def provider_state(self) -> ProviderPersistenceState:
        return self._provider_state

    @property
    def local_process_state(self) -> LocalProcessLiveness:
        return self._local_process_state

    @property
    def pending_tools(self) -> tuple[PendingPersistentTool, ...]:
        return tuple(self._pending_tools.values())

    @property
    def cancellation(self) -> CancellationReceipt | None:
        return self._cancellation

    @property
    def spent_micros(self) -> int | None:
        return self._spent_micros

    @property
    def renewal_history(self) -> tuple[RenewalReceipt, ...]:
        return tuple(self._renewals)

    def remaining_spend_micros(self) -> int | None:
        """Return remaining spend ceiling in micros, or ``None`` if spend has not been measured."""
        if self._spent_micros is None:
            return None
        return max(0, self._spend_ceiling_micros - self._spent_micros)

    def build_wire_params(
        self,
        *,
        fixed_effort: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Build Responses wire parameters for persistent mode, strictly omitting fixed effort."""
        if fixed_effort is not None:
            raise PersistentReasoningError(
                "fixed_effort_forbidden_in_persistent_mode",
                "Persistent reasoning is a separate mode and must omit fixed reasoning effort",
            )
        current_time = self._clock() if now is None else now
        self.evaluate_deadline(now=current_time)
        if self._provider_state in (
            ProviderPersistenceState.EXPIRED,
            ProviderPersistenceState.CANCELLED,
            ProviderPersistenceState.CANCEL_REQUESTED,
            ProviderPersistenceState.COMPLETED,
        ):
            raise PersistentReasoningError(
                "persistent_session_not_dispatchable",
                f"Cannot dispatch persistent session in provider_state={self._provider_state!r}",
            )
        if self._local_process_state != LocalProcessLiveness.RUNNING:
            raise PersistentReasoningError(
                "local_process_not_running",
                f"Local process is {self._local_process_state!r}; provider persistence alone cannot resume a stopped local process",
            )
        remaining = self.remaining_spend_micros()
        if remaining is not None and remaining <= 0:
            raise PersistentReasoningError(
                "persistent_spend_exhausted",
                f"Persistent session {self._session_id!r} exhausted spend ceiling "
                f"(${self._spend_ceiling_micros / 1_000_000:.6f})",
            )
        return {
            "model": self._route.model_id,
            "reasoning": {"mode": "persistent"},
            "persistent_session_id": self._provider_session_id,
            "context_kind": str(ReasoningContextKind.PERSISTENT_MODE),
        }

    def evaluate_deadline(
        self, *, now: float | None = None, renewal_warning_seconds: float = 3600.0
    ) -> ProviderPersistenceState:
        """Update provider state against the 24-hour hosted deadline."""
        current_time = self._clock() if now is None else now
        if self._provider_state in (
            ProviderPersistenceState.CANCELLED,
            ProviderPersistenceState.COMPLETED,
            ProviderPersistenceState.CANCEL_REQUESTED,
        ):
            return self._provider_state
        if current_time >= self._hosted_deadline_at:
            self._provider_state = ProviderPersistenceState.EXPIRED
        elif (self._hosted_deadline_at - current_time) <= renewal_warning_seconds:
            if not self._pending_tools:
                self._provider_state = ProviderPersistenceState.RENEWAL_REQUIRED
        return self._provider_state

    def register_pending_tool(
        self,
        call_id: str,
        tool_name: str,
        *,
        timeout_seconds: float,
        now: float | None = None,
    ) -> PendingPersistentTool:
        current_time = self._clock() if now is None else now
        self.evaluate_deadline(now=current_time)
        if self._provider_state in (
            ProviderPersistenceState.EXPIRED,
            ProviderPersistenceState.CANCELLED,
            ProviderPersistenceState.CANCEL_REQUESTED,
        ):
            raise PersistentReasoningError(
                "cannot_register_tool",
                f"Cannot register tool in state {self._provider_state!r}",
            )
        if call_id in self._pending_tools:
            raise PersistentReasoningError(
                "duplicate_pending_tool", f"Tool call_id {call_id!r} is already pending"
            )
        pending = PendingPersistentTool(
            call_id=call_id,
            tool_name=tool_name,
            registered_at=current_time,
            deadline_at=min(current_time + timeout_seconds, self._hosted_deadline_at),
        )
        self._pending_tools[call_id] = pending
        self._provider_state = ProviderPersistenceState.AWAITING_TOOLS
        return pending

    def resolve_pending_tool(self, call_id: str) -> PendingPersistentTool:
        if call_id not in self._pending_tools:
            raise PersistentReasoningError(
                "unknown_pending_tool", f"Pending tool call_id {call_id!r} not found"
            )
        resolved = self._pending_tools.pop(call_id)
        if not self._pending_tools and self._provider_state == ProviderPersistenceState.AWAITING_TOOLS:
            self._provider_state = ProviderPersistenceState.ACTIVE
        return resolved

    def record_spend(self, total_or_delta_micros: int, *, cumulative: bool = False) -> int:
        """Record measured spend in micros (never guesses missing spend)."""
        if not isinstance(total_or_delta_micros, int) or isinstance(total_or_delta_micros, bool) or total_or_delta_micros < 0:
            raise PersistentReasoningError(
                "invalid_spend_measurement", "Spend measurement must be a non-negative integer"
            )
        if cumulative or self._spent_micros is None:
            self._spent_micros = total_or_delta_micros
        else:
            self._spent_micros += total_or_delta_micros
        return self._spent_micros

    def renew(
        self,
        *,
        explicit_approval: bool,
        approval_token: str,
        extension_seconds: float = HOSTED_PERSISTENT_DEADLINE_SECONDS,
        now: float | None = None,
    ) -> RenewalReceipt:
        """Renew the hosted deadline ONLY with explicit approval and remaining spend."""
        if not explicit_approval:
            raise ExplicitRenewalRequiredError(self._session_id)
        _require_non_empty("approval_token", approval_token)
        if extension_seconds <= 0 or extension_seconds > HOSTED_PERSISTENT_DEADLINE_SECONDS:
            raise PersistentReasoningError(
                "invalid_renewal_extension",
                f"extension_seconds must be in (0, {HOSTED_PERSISTENT_DEADLINE_SECONDS}]",
            )
        if self._provider_state in (
            ProviderPersistenceState.CANCELLED,
            ProviderPersistenceState.CANCEL_REQUESTED,
            ProviderPersistenceState.COMPLETED,
        ):
            raise PersistentReasoningError(
                "cannot_renew_terminal_session",
                f"Cannot renew session in state {self._provider_state!r}",
            )
        remaining = self.remaining_spend_micros()
        if remaining is not None and remaining <= 0:
            raise PersistentReasoningError(
                "cannot_renew_exhausted_spend",
                "Cannot renew persistent session with zero remaining spend ceiling",
            )
        current_time = self._clock() if now is None else now
        prev_deadline = self._hosted_deadline_at
        new_deadline = current_time + extension_seconds
        self._hosted_deadline_at = new_deadline
        self._provider_state = (
            ProviderPersistenceState.AWAITING_TOOLS
            if self._pending_tools
            else ProviderPersistenceState.ACTIVE
        )
        receipt = RenewalReceipt(
            renewal_number=len(self._renewals) + 1,
            renewed_at=current_time,
            previous_deadline_at=prev_deadline,
            new_deadline_at=new_deadline,
            approval_token=approval_token,
        )
        self._renewals.append(receipt)
        return receipt

    def request_cancellation(self, *, reason: str, now: float | None = None) -> CancellationReceipt:
        current_time = self._clock() if now is None else now
        _require_non_empty("reason", reason)
        self._cancellation = CancellationReceipt(
            requested_at=current_time,
            reason=reason,
            provider_confirmed=False,
        )
        self._provider_state = ProviderPersistenceState.CANCEL_REQUESTED
        return self._cancellation

    def confirm_cancellation(self, *, now: float | None = None) -> CancellationReceipt:
        current_time = self._clock() if now is None else now
        if self._cancellation is None:
            raise PersistentReasoningError(
                "no_pending_cancellation", "Cannot confirm cancellation that was never requested"
            )
        self._cancellation = CancellationReceipt(
            requested_at=self._cancellation.requested_at,
            reason=self._cancellation.reason,
            provider_confirmed=True,
            confirmed_at=current_time,
        )
        self._provider_state = ProviderPersistenceState.CANCELLED
        self._pending_tools.clear()
        return self._cancellation

    def mark_local_process_state(
        self, state: LocalProcessLiveness, *, reason: str | None = None
    ) -> None:
        """Update local process liveness independently of hosted provider persistence."""
        self._local_process_state = state
        self._local_stop_reason = reason

    def status_view(self, *, now: float | None = None) -> PersistentSessionStatusView:
        """Project status distinguishing hosted provider persistence from local liveness."""
        current_time = self._clock() if now is None else now
        self.evaluate_deadline(now=current_time)
        provider_persisted = self._provider_state in (
            ProviderPersistenceState.ACTIVE,
            ProviderPersistenceState.AWAITING_TOOLS,
            ProviderPersistenceState.RENEWAL_REQUIRED,
        )
        local_alive = self._local_process_state == LocalProcessLiveness.RUNNING
        return PersistentSessionStatusView(
            session_id=self._session_id,
            provider_session_id=self._provider_session_id,
            model_id=self._route.model_id,
            provider_state=self._provider_state,
            local_process_state=self._local_process_state,
            provider_persisted=provider_persisted,
            local_process_alive=local_alive,
            can_resume_without_local_restart=provider_persisted and local_alive,
            hosted_deadline_at=self._hosted_deadline_at,
            seconds_until_deadline=max(0.0, self._hosted_deadline_at - current_time),
            pending_tool_count=len(self._pending_tools),
            spend_ceiling_micros=self._spend_ceiling_micros,
            spent_micros=self._spent_micros,
            remaining_spend_micros=self.remaining_spend_micros(),
            cancellation_pending=(
                self._cancellation is not None and not self._cancellation.provider_confirmed
            ),
            renewal_count=len(self._renewals),
        )
