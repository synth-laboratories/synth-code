"""Typed faults at the provider boundary."""

from dataclasses import dataclass, replace
from enum import StrEnum
from urllib.error import URLError

from .account_http import AdapterError, FreeUsageRefusal
from .lease_renewal import LeaseRenewalFailed
from .limits import LIMITS
from .omission import clip_chars
from .shoal import AttemptCustodyLost, ShoalError


class Code(StrEnum):
    ACCESS_DENIED = "access_denied"
    API_KEY_SPEND_LIMIT_EXCEEDED = "api_key_spend_limit_exceeded"
    BAD_REQUEST = "bad_request"
    CANCEL_REQUESTED = "cancel_requested"
    BIO_POLICY = "bio_policy"
    CONTEXT_WINDOW_EXCEEDED = "context_window_exceeded"
    CYBER_POLICY = "cyber_policy"
    DEADLINE = "deadline"
    FLEX_UNAVAILABLE = "flex_unavailable"
    HTTP_CONNECTION_FAILED = "http_connection_failed"
    IMAGE_PROVIDER_UNSUPPORTED = "image_provider_unsupported"
    INCOMPLETE = "incomplete"
    INFERENCE_HOOK_DENIED = "inference_hook_denied"
    INTERNAL_SERVER_ERROR = "internal_server_error"
    INTERRUPTED = "interrupted"
    MISALIGNMENT_POLICY_VIOLATION = "misalignment_policy_violation"
    MODEL_NOT_FOUND = "model_not_found"
    MODEL_PROVIDER_MISMATCH = "model_provider_mismatch"
    OUTPUT_BUDGET_EXCEEDED = "output_budget_exceeded"
    STEP_BUDGET_EXHAUSTED = "step_budget_exhausted"
    ORGANIZATION_SPEND_LIMIT_EXCEEDED = "organization_spend_limit_exceeded"
    POLICY_CAPACITY_UNAVAILABLE = "policy_capacity_unavailable"
    PROJECT_SPEND_LIMIT_EXCEEDED = "project_spend_limit_exceeded"
    PROVIDER_DISCONNECTED = "provider_disconnected"
    PROVIDER_ERROR = "provider_error"
    UPSTREAM_PROVIDER_FUNDING_UNAVAILABLE = "upstream_provider_funding_unavailable"
    UPSTREAM_PROVIDER_SPEND_LIMIT_EXCEEDED = "upstream_provider_spend_limit_exceeded"
    PROVIDER_PROTOCOL = "provider_protocol"
    PROVIDER_RETIRED = "provider_retired"
    PROVIDER_START_FAILED = "provider_start_failed"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    QUEUE_DEADLINE_EXCEEDED = "queue_deadline_exceeded"
    QUOTA = "quota"
    RATE_LIMIT_EXCEEDED = "rate_limit_exceeded"
    RESPONSE_STREAM_CONNECTION_FAILED = "response_stream_connection_failed"
    RESPONSE_STREAM_DISCONNECTED = "response_stream_disconnected"
    RESPONSE_TOO_MANY_FAILED_ATTEMPTS = "response_too_many_failed_attempts"
    SANDBOX_ERROR = "sandbox_error"
    SERVER_OVERLOADED = "server_overloaded"
    SESSION_BUDGET_EXCEEDED = "session_budget_exceeded"
    SIDE_ROUTE_BUDGET_EXHAUSTED = "side_route_budget_exhausted"
    SIGNED_OUT = "signed_out"
    THREAD_ROLLBACK_FAILED = "thread_rollback_failed"
    TOO_MANY_DENIALS = "too_many_denials"
    UNAUTHORIZED = "unauthorized"
    USAGE_LIMIT_EXCEEDED = "usage_limit_exceeded"
    ACTIVE_TURN_NOT_STEERABLE = "active_turn_not_steerable"


_ENTITLEMENT = {
    **dict.fromkeys(
        (
            "api_key_invalid",
            "api_key_expired",
            "api_key_revoked",
            "interactive_account_grant_required",
            "shoal_inference_grant_required",
            FreeUsageRefusal.SESSION_EXPIRED,
            FreeUsageRefusal.CREDENTIAL_EXPIRED,
            "customer_grant_required",
            "customer_credential_unavailable",
            "side_route_credential_missing",
            "inference_grant_expired",
            "codex_auth_missing",
            "codex_auth_invalid",
            "codex_auth_expired",
        ),
        Code.SIGNED_OUT,
    ),
    **dict.fromkeys(
        (
            "paid_inference_not_authorized",
            "side_route_paid_opt_in_refused",
            "account_org_mismatch",
            "inference_principal_changed",
            "shoal_session_scope_refused",
            "insufficient_scope",
            "inkling_unavailable",
            FreeUsageRefusal.ACCOUNT_INELIGIBLE,
            "inference_grant_scope_mismatch",
            "inference_grant_organization_mismatch",
            "inference_grant_origin_mismatch",
        ),
        Code.ACCESS_DENIED,
    ),
    **dict.fromkeys(
        (
            "shoal_allowance_exhausted",
            "shoal_session_budget_exhausted",
            "free_allowance_exhausted",
            FreeUsageRefusal.ALLOWANCE_EXHAUSTED,
            FreeUsageRefusal.LEASE_CAP_REACHED,
            "run_budget_below_call_bound",
            "credit_balance_exhausted",
            "spend_entitlement_exceeded",
            "insufficient_balance",
            "budget_exhausted",
            "budget_exceeded",
            "insufficient_credits",
            "insufficient_funds",
        ),
        Code.QUOTA,
    ),
    **dict.fromkeys(
        (
            "service_unreachable",
            # Synth Responses gateway capacity refusals: the shared pool, not the customer's quota.
            "quota_reading_stale",
            "pool_credits_exhausted",
        ),
        Code.PROVIDER_UNAVAILABLE,
    ),
    "rate_limit_exceeded": Code.RATE_LIMIT_EXCEEDED,
    "queue_deadline_exceeded": Code.QUEUE_DEADLINE_EXCEEDED,
    # Shoal's codes for a model supplier's 429. The throttle was already re-sent (shoal.py
    # `UPSTREAM_THROTTLES`) when it reaches here; Shoal replays a same-key re-send, so it is
    # not retryable. A usage limit is not a throttle and is never retried.
    "upstream_rate_limit_exceeded": Code.RATE_LIMIT_EXCEEDED,
    "upstream_usage_limit_reached": Code.USAGE_LIMIT_EXCEEDED,
    "usage_limit_reached": Code.USAGE_LIMIT_EXCEEDED,
    Code.UPSTREAM_PROVIDER_FUNDING_UNAVAILABLE: Code.UPSTREAM_PROVIDER_FUNDING_UNAVAILABLE,
    Code.UPSTREAM_PROVIDER_SPEND_LIMIT_EXCEEDED: Code.UPSTREAM_PROVIDER_SPEND_LIMIT_EXCEEDED,
    "session_turn_in_flight": Code.RATE_LIMIT_EXCEEDED,
    # Gateway single-flights calls per reservation; admission refuses a concurrent call (503).
    "prior_call_in_flight": Code.RATE_LIMIT_EXCEEDED,
    # The same pre-dispatch concurrent-call hold, as the slot Gateway names it.
    "rate_hold": Code.RATE_LIMIT_EXCEEDED,
    # Shoal refuses, before dispatch, a request whose rendered input plus the output reserve
    # does not fit the model's context window (shoal/v2/context.py); observed on staging
    # 2026-12-11 as HTTP 400. Turns have no step limit, so this is how a long turn ends.
    "context_budget_exceeded": Code.CONTEXT_WINDOW_EXCEEDED,
    # The same check at dispatch, when the window changed after admission (shoal/v2/service.py).
    "dispatch_context_limit_changed": Code.CONTEXT_WINDOW_EXCEEDED,
    "max_tool_calls_exceeded": Code.OUTPUT_BUDGET_EXCEEDED,
    "incomplete_stream": Code.INCOMPLETE,
    "incomplete_response": Code.INCOMPLETE,
    "shoal_response_cancelled": Code.INTERRUPTED,
    "response_too_large": Code.INCOMPLETE,
}

# Refusals made before dispatch that a later attempt with the same key can pass.
_RETRYABLE = frozenset({"prior_call_in_flight", "rate_hold", "session_turn_in_flight"})

# Gateway refusals at call admission that a later attempt with the same key can pass: the
# admission budget ran out on a slow dependency (live ee561e02). Only this stage and code.
_GATEWAY_ADMISSION_REFUSALS = frozenset({("dependency_unavailable", "call_admission")})

_HTTP = {
    400: Code.BAD_REQUEST,
    401: Code.SIGNED_OUT,
    402: Code.QUOTA,
    403: Code.ACCESS_DENIED,
    429: Code.RATE_LIMIT_EXCEEDED,
    500: Code.INTERNAL_SERVER_ERROR,
    502: Code.HTTP_CONNECTION_FAILED,
    503: Code.PROVIDER_UNAVAILABLE,
    504: Code.DEADLINE,
}


@dataclass(frozen=True, slots=True)
class Fault:
    code: Code
    cause: str
    upstream_status: int | None = None
    retryable: bool = False
    stage: str = "provider"
    shoal_response_id: str | None = None

    def wire(self):
        payload = {
            "code": self.code,
            "cause": self.cause,
            "stage": self.stage,
            "upstream_status": self.upstream_status,
            "retryable": self.retryable,
        }
        if self.shoal_response_id is not None:
            payload["shoal_response_id"] = self.shoal_response_id
        return payload


class ProviderFault(RuntimeError):
    def __init__(self, fault: Fault | Code):
        self.fault = fault if isinstance(fault, Fault) else Fault(fault, fault.value)
        self.partial_receipt = None
        super().__init__(self.fault.cause)


_SIGN_IN_HINT = {
    "inference_consent_required": "/login synth and allow inference",
    "inference_principal_changed": "/login synth with the original account",
    "inference_consent_conflict": "/login synth and confirm the funding choice",
    "account_org_mismatch": "check SYNTH_CODE_ORG and /login synth",
    "shoal_credential_slot_occupied": "check the existing Shoal credential before /login synth",
    **dict.fromkeys(
        (
            "interactive_account_grant_required",
            "shoal_inference_grant_required",
            "side_route_credential_missing",
            FreeUsageRefusal.SESSION_EXPIRED,
            FreeUsageRefusal.CREDENTIAL_EXPIRED,
            "inference_grant_expired",
        ),
        "/login synth or synth-code login",
    ),
    **dict.fromkeys(
        (
            "codex_auth_missing",
            "codex_auth_invalid",
            "codex_auth_expired",
        ),
        "/login codex",
    ),
}


_RENEWAL_CODE = {
    "allowance": Code.QUOTA,
    "sign_in": Code.SIGNED_OUT,
    "unreachable": Code.PROVIDER_UNAVAILABLE,
}


def _http_fault(base: str, status: int | None, cause: str) -> Fault:
    """Classify by the refusal's base code; fall back to the HTTP status."""
    classification = _ENTITLEMENT.get(base)
    if classification is None:
        classification = _HTTP.get(status, Code.PROVIDER_ERROR)
    refusal = FreeUsageRefusal.parse(base)
    if refusal is FreeUsageRefusal.LEASE_CAP_REACHED:
        # The runtime matches this upstream code to wait for sibling calls to settle.
        formatted_cause = base
    elif refusal is not None:
        formatted_cause = refusal.message
    else:
        hint = _SIGN_IN_HINT.get(base)
        formatted_cause = f"{cause} ({hint})" if hint and hint not in cause else cause
    return Fault(
        classification,
        clip_chars(formatted_cause, LIMITS.provider_fault_cause_chars),
        status,
        retryable=base in _RETRYABLE,
    )


def side_route_fault(fault: Fault) -> Fault:
    """Keep a side-step budget refusal out of the provider-wide pause path."""
    if fault.code in {
        Code.QUOTA,
        Code.SESSION_BUDGET_EXCEEDED,
        Code.USAGE_LIMIT_EXCEEDED,
        Code.API_KEY_SPEND_LIMIT_EXCEEDED,
        Code.PROJECT_SPEND_LIMIT_EXCEEDED,
        Code.ORGANIZATION_SPEND_LIMIT_EXCEEDED,
    }:
        return replace(fault, code=Code.SIDE_ROUTE_BUDGET_EXHAUSTED, retryable=False)
    return fault


def exception_fault(error: Exception) -> Fault:
    if isinstance(error, ProviderFault):
        return error.fault
    if isinstance(error, AttemptCustodyLost):
        return Fault(
            Code.INTERRUPTED,
            clip_chars(f"{error.code}: {error.reason}", LIMITS.provider_fault_cause_chars),
            stage="adapter",
            retryable=False,
        )
    if isinstance(error, ShoalError):
        if not error.response_started and (error.code, error.stage) in _GATEWAY_ADMISSION_REFUSALS:
            # Refused at Gateway call admission: nothing dispatched; the runtime re-sends it.
            return Fault(Code.PROVIDER_UNAVAILABLE, f"{error.code} at {error.stage}", error.status,
                         retryable=True, stage="admission")
        fault = _http_fault(error.code, error.status, error.code)
        if error.response_started:
            return replace(fault, retryable=False, shoal_response_id=error.shoal_response_id)
        return fault
    if isinstance(error, LeaseRenewalFailed):
        # One plain line with a next step; not retryable, so the runtime does not loop.
        return Fault(
            _RENEWAL_CODE[error.reason],
            # The full message once; later turns name the code so the line is not repeated.
            clip_chars(error.message if error.first else error.code, LIMITS.provider_fault_cause_chars),
            stage=error.stage,
            retryable=False,
        )
    if isinstance(error, AdapterError):
        return _http_fault(error.kind.base, error.kind.status, error.code)
    if isinstance(error, TimeoutError):
        return Fault(Code.DEADLINE, type(error).__name__)
    if isinstance(error, (ConnectionError, URLError)):
        return Fault(Code.PROVIDER_DISCONNECTED, type(error).__name__)
    if isinstance(error, (KeyError, TypeError, ValueError)):
        return Fault(Code.PROVIDER_PROTOCOL, type(error).__name__)
    return Fault(Code.PROVIDER_ERROR, type(error).__name__)


def swarms_fault(error):
    from synth_ai.errors import SwarmsAPIError

    if isinstance(error, SwarmsAPIError):
        return _http_fault(error.code, error.status, error.code)
    return _http_fault(error.code, None, error.code)
