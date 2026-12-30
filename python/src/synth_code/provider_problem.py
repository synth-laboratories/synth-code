"""The error a model provider sent, decoded from each wire shape that can carry one."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .limits import LIMITS
from .omission import clip_chars

__all__ = ["GATEWAY_FULL", "OVERLOADS", "TRANSIENT", "ProviderProblem", "TransientCode"]


class GrantCode(StrEnum):
    """Why a side grant was refused. The last two are the issuer's answers."""

    UNREADABLE = "side_grant_unreadable"
    INVALID = "side_grant_invalid"
    ORIGIN_MISMATCH = "side_grant_origin_mismatch"
    EXPIRED = "side_grant_expired"
    REVOKED = "side_grant_revoked"
    EXHAUSTED = "side_grant_exhausted"


# The issuer ended the grant; its answer does not say which one.
GRANT_ENDED = frozenset({GrantCode.EXPIRED, GrantCode.REVOKED, GrantCode.EXHAUSTED})


class TransientCode(StrEnum):
    """Provider refusals that a later identical request can pass.

    Whether a request may be sent again is the caller's decision: it depends on what the
    provider already produced and on whether the request is stateless.
    """

    RATE_LIMIT = "rate_limit_exceeded"
    UPSTREAM_RATE_LIMIT = "upstream_rate_limit_exceeded"
    TOO_MANY_REQUESTS = "too_many_requests"
    SERVER_IS_OVERLOADED = "server_is_overloaded"
    SLOW_DOWN = "slow_down"
    OVERLOADED = "overloaded_error"
    SERVICE_UNAVAILABLE = "service_unavailable_error"
    SERVER_ERROR = "server_error"


TRANSIENT = frozenset(TransientCode)
OVERLOADS = frozenset(
    {
        TransientCode.SERVER_IS_OVERLOADED,
        TransientCode.SLOW_DOWN,
        TransientCode.OVERLOADED,
        TransientCode.SERVICE_UNAVAILABLE,
    }
)
# The gateway's own words for a service that has no room: its limits, not the customer's rate.
GATEWAY_FULL = frozenset({"overloaded", "queue_full", "session_capacity_saturated", "model_capacity_limit"})

# Shoal took the request, and cannot say whether the model answered or what was charged
# (`shoal/v2/errors.py`, `service.py`). The runtime asks again a few times when
# nothing was shown (`src/step_transport.rs` `answer_lost`); after that only the person does.
ANSWER_LOST = frozenset(
    {
        "worker_execution_uncertain",
        "execution_reconciling",
        "attempt_lease_lost",
        "controller_shutdown_during_execution",
        "upstream_provider_error",
        "serverless_cancellation_unconfirmed",
        "abandoned_unconfirmed",
        "foreground_deadline_exceeded",
        "store_commit_unconfirmed",
        "accepted_state_unavailable",
        "kept_answer_limit",
        "worker_termination_unconfirmed",
        "dispatch_outcome_requires_reconciliation",
        "permit_expired_or_uncertain",
    }
)

# Shoal refused the request before any model saw it.
NOT_DISPATCHED = frozenset(
    {
        "controller_shutdown_before_dispatch",
        "admission_unavailable_before_dispatch",
        "store_unavailable",
        "model_unavailable",
        "shoal_model_unavailable",
        "no_compatible_capacity",
        "tokenizer_unavailable",
        "session_owner_unavailable",
        "session_budgets_unavailable",
        "authority_unavailable",
        "shoal_authority_unavailable",
        "authority_invalid_response",
        "fleet_not_ready",
        "pool_paused",
        "deployment_not_qualified",
        "worker_endpoint_unavailable",
        "provider_workspace_disabled",
        "provider_resource_exhausted",
    }
)


@dataclass(frozen=True, slots=True)
class ProviderProblem:
    """`code` is the provider's code, or its error type when it sent only a type."""

    code: str | None
    status: int | None
    message: str | None

    @classmethod
    def from_error_event(cls, event: Mapping[str, object]) -> ProviderProblem:
        """`{"type": "error", ...}`: the Responses API is flat, the Codex backend nests `error`.

        The event's own `type` is always `error`, so only a nested type names the problem.
        """
        nested = event.get("error")
        if isinstance(nested, Mapping):
            return cls._from_error_object(nested, status=_status(event.get("status")))
        return cls(_text(event.get("code")), _status(event.get("status")), _message(event))

    @classmethod
    def from_failed_response(cls, response: object) -> ProviderProblem:
        """The `response` of a `response.failed` event; its `error` is null when unexplained."""
        return cls._from_error_object(
            response.get("error") if isinstance(response, Mapping) else None, status=None
        )

    @classmethod
    def from_http_body(cls, body: object, *, status: int) -> ProviderProblem:
        """An HTTP refusal body, `{"error": {...}}`; a proxy's HTML page carries no code."""
        return cls._from_error_object(
            body.get("error") if isinstance(body, Mapping) else None, status=status
        )

    @classmethod
    def _from_error_object(cls, error: object, *, status: int | None) -> ProviderProblem:
        if not isinstance(error, Mapping):
            return cls(None, status, None)
        return cls(_text(error.get("code")) or _text(error.get("type")), status, _message(error))


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _status(value: object) -> int | None:
    return value if type(value) is int and 400 <= value <= 599 else None


def _message(source: Mapping[str, object]) -> str | None:
    text = _text(source.get("message"))
    return None if text is None else clip_chars(text, LIMITS.provider_fault_cause_chars)
