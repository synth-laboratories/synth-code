"""Typed faults at the provider boundary."""

import re
import traceback
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from urllib.error import URLError

from .account_check import sign_in_undecided, still_signed_in
from .account_http import AdapterCode, AdapterError, FreeUsageRefusal
from .lease_renewal import LeaseRenewalFailed
from .limits import LIMITS
from .omission import clip_chars
from .provider_problem import ANSWER_LOST, GATEWAY_FULL, NOT_DISPATCHED, OVERLOADS, GrantCode, TransientCode
from .shoal import AttemptCustodyLost, ShoalError
from .sign_in_token import AuthorityRefusal


class Code(StrEnum):
    ACCESS_DENIED = "access_denied"
    ANSWER_LOST = "answer_lost"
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
    MODEL_NOT_ALLOWED = "model_not_allowed"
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
    SECRETS_UNCHECKED = "secrets_unchecked"
    SERVER_OVERLOADED = "server_overloaded"
    SESSION_BUDGET_EXCEEDED = "session_budget_exceeded"
    SIDE_ROUTE_BUDGET_EXHAUSTED = "side_route_budget_exhausted"
    SIGNED_OUT = "signed_out"
    THREAD_ROLLBACK_FAILED = "thread_rollback_failed"
    TOO_MANY_DENIALS = "too_many_denials"
    UNAUTHORIZED = "unauthorized"
    USAGE_LIMIT_EXCEEDED = "usage_limit_exceeded"
    ACTIVE_TURN_NOT_STEERABLE = "active_turn_not_steerable"


# A turn that ends on one of these was refused, not failed (`FaultCode::is_refusal`, src/fault.rs).
REFUSALS = frozenset({
    Code.QUOTA, Code.SESSION_BUDGET_EXCEEDED, Code.USAGE_LIMIT_EXCEEDED, Code.API_KEY_SPEND_LIMIT_EXCEEDED,
    Code.PROJECT_SPEND_LIMIT_EXCEEDED, Code.ORGANIZATION_SPEND_LIMIT_EXCEEDED, Code.SIGNED_OUT,
    Code.SIDE_ROUTE_BUDGET_EXHAUSTED, Code.UPSTREAM_PROVIDER_FUNDING_UNAVAILABLE,
    Code.UPSTREAM_PROVIDER_SPEND_LIMIT_EXCEEDED, Code.ACCESS_DENIED, Code.MODEL_PROVIDER_MISMATCH, Code.UNAUTHORIZED,
    Code.MODEL_NOT_ALLOWED, Code.SECRETS_UNCHECKED, Code.CONTEXT_WINDOW_EXCEEDED, Code.CYBER_POLICY, Code.BIO_POLICY, Code.MISALIGNMENT_POLICY_VIOLATION,
    Code.INFERENCE_HOOK_DENIED,
})


_ENTITLEMENT = {
    "secrets_unchecked": Code.SECRETS_UNCHECKED,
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
            "morph_auth_missing",
            "morph_auth_expired",
            "on_device_off",
            "agent_key_missing",
            "agent_key_refused",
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
            GrantCode.UNREADABLE,
            GrantCode.INVALID,
            GrantCode.ORIGIN_MISMATCH,
            GrantCode.EXPIRED,
            GrantCode.REVOKED,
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
            GrantCode.EXHAUSTED,
        ),
        Code.QUOTA,
    ),
    **dict.fromkeys(
        (
            "service_unreachable",
            "morph_unreachable",
            "on_device_lock_unavailable",
            "on_device_unreachable",
            "on_device_failed",
            "inference_transport_error",
            *NOT_DISPATCHED,
            # Synth Responses gateway capacity refusals: the shared pool, not the customer's quota.
            "quota_reading_stale",
            "pool_credits_exhausted",
        ),
        Code.PROVIDER_UNAVAILABLE,
    ),
    **dict.fromkeys(ANSWER_LOST, Code.ANSWER_LOST),
    "model_not_found": Code.MODEL_NOT_FOUND,
    "upstream_model_unavailable": Code.MODEL_NOT_FOUND,
    "worker_rejected_request": Code.BAD_REQUEST,
    "invalid_response": Code.PROVIDER_PROTOCOL,
    TransientCode.RATE_LIMIT: Code.RATE_LIMIT_EXCEEDED,
    TransientCode.TOO_MANY_REQUESTS: Code.RATE_LIMIT_EXCEEDED,
    "queue_deadline_exceeded": Code.QUEUE_DEADLINE_EXCEEDED,
    "on_device_busy": Code.QUEUE_DEADLINE_EXCEEDED,
    # Shoal's codes for a model supplier's 429. The throttle was already re-sent (shoal.py
    # `UPSTREAM_THROTTLES`) when it reaches here; Shoal replays a same-key re-send, so it is
    # not retryable. A usage limit is not a throttle and is never retried.
    TransientCode.UPSTREAM_RATE_LIMIT: Code.RATE_LIMIT_EXCEEDED,
    "upstream_usage_limit_reached": Code.USAGE_LIMIT_EXCEEDED,
    "usage_limit_reached": Code.USAGE_LIMIT_EXCEEDED,
    "usage_not_included": Code.USAGE_LIMIT_EXCEEDED,
    "insufficient_quota": Code.QUOTA,
    **dict.fromkeys((*OVERLOADS, *GATEWAY_FULL), Code.SERVER_OVERLOADED),
    TransientCode.SERVER_ERROR: Code.INTERNAL_SERVER_ERROR,
    "context_length_exceeded": Code.CONTEXT_WINDOW_EXCEEDED,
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
    529: Code.SERVER_OVERLOADED,
}


@dataclass(frozen=True, slots=True)
class Fault:
    code: Code
    cause: str
    upstream_status: int | None = None
    retryable: bool = False
    stage: str = "provider"
    shoal_response_id: str | None = None
    said: str | None = None
    """The service's own sentence about a failure that has no code of ours."""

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
        if self.said is not None:
            payload["said"] = self.said
        return payload


SYNTH_UNREACHABLE = Fault(
    Code.PROVIDER_UNAVAILABLE, still_signed_in(AdapterCode("service_unreachable")), stage="admission"
)
ACCOUNT_CHANGED = Fault(
    Code.ACCESS_DENIED,
    "Account changed. This work began under another Synth sign-in and stopped before its next call. "
    "Send a new message to use the account that is signed in now.",
    stage="admission",
)
# The runtime knows this cause (`step_transport.rs` STOPPED_BEFORE_SENDING): nothing ran and nothing is charged.
STOPPED_BEFORE_SENDING = Fault(Code.CANCEL_REQUESTED, "step_stopped_before_sending", stage="admission")


class ProviderFault(RuntimeError):
    def __init__(self, fault: Fault | Code):
        self.fault = fault if isinstance(fault, Fault) else Fault(fault, fault.value)
        self.partial_receipt = None
        super().__init__(self.fault.cause)


_SIGN_IN_HINT = {
    "inference_consent_required": "/login synth and allow inference",
    "inference_principal_changed": "/login synth with the original account",
    "inference_consent_conflict": "/login synth and confirm the funding choice",
    "account_org_mismatch": "check the organization and /login synth",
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
    "on_device_off": "/login local",
    "morph_auth_missing": "/login morph",
    "morph_auth_expired": "/login morph",
    **dict.fromkeys(("agent_key_missing", "agent_key_refused"), "/login"),
}


_RENEWAL_CODE = {
    "busy": Code.PROVIDER_UNAVAILABLE,
    "allowance": Code.QUOTA,
    "sign_in": Code.SIGNED_OUT,
    "unreachable": Code.PROVIDER_UNAVAILABLE,
}


# One sentence of words and whole numbers. A name of a machine, an address, a quotation or an
# identifier is not plain: it stays in the cause.
_SENTENCE = re.compile(r"[A-Z][A-Za-z'’-]*(?:,? (?:[A-Za-z][A-Za-z'’-]*|\d+))+")


def plain_answer(said: str | None) -> str | None:
    """The first sentence the service wrote for people, else None."""
    if said is None or len(said) > LIMITS.provider_fault_cause_chars:
        return None
    first = said.strip().partition(". ")[0].removesuffix(".")
    return first if _SENTENCE.fullmatch(first) else None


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


def retry_code(code: str) -> Code:
    """Why a request is about to be sent again: the service is full or out of reach, or else a limit on the rate."""
    known = _ENTITLEMENT.get(code)
    return known if known in (Code.SERVER_OVERLOADED, Code.PROVIDER_UNAVAILABLE) else Code.RATE_LIMIT_EXCEEDED


def explained(code: str) -> bool:
    """Whether CODE says by itself what was refused, so that its HTTP status adds nothing."""
    return code in _ENTITLEMENT


def _broken_at(error: Exception) -> str:
    """The function of ours in which ERROR rose, for a failure whose own words are Python's."""
    ours = Path(__file__).parent
    frames = [frame for frame in traceback.extract_tb(error.__traceback__) if Path(frame.filename).parent == ours]
    return f" at {Path(frames[-1].filename).stem}.{frames[-1].name}" if frames else ""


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
        # A code we do not know explains nothing by itself; keep the provider's sentence with it.
        known = error.code in _ENTITLEMENT or FreeUsageRefusal.parse(error.code) is not None
        # A side grant's refusal names its grant: a new sign-in does not repair it.
        # An answer that was cut says what cut it.
        plain = known and error.code not in {*GrantCode, "incomplete_response"}
        cause = error.code if plain or error.detail is None else f"{error.code}: {error.detail}"
        fault = _http_fault(error.code, error.status, cause)
        if fault.code is Code.PROVIDER_ERROR:
            fault = replace(fault, said=plain_answer(error.detail))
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
    if isinstance(error, AdapterError) and sign_in_undecided(error.kind):
        return Fault(Code.PROVIDER_UNAVAILABLE, still_signed_in(error.kind), stage="admission")
    if isinstance(error, AdapterError) and error.kind.detail == AuthorityRefusal.SIGN_IN_CHANGED:
        return ACCOUNT_CHANGED
    if isinstance(error, AdapterError):
        return _http_fault(error.kind.base, error.kind.status, error.code)
    if isinstance(error, TimeoutError):
        return Fault(Code.DEADLINE, type(error).__name__)
    if isinstance(error, (ConnectionError, URLError)):
        return Fault(Code.PROVIDER_DISCONNECTED, type(error).__name__)
    if isinstance(error, (KeyError, TypeError)):
        # A shape that no check of ours named. The name of a Python error tells a person nothing.
        return Fault(Code.PROVIDER_PROTOCOL, f"unexpected value{_broken_at(error)}")
    if isinstance(error, ValueError):
        return Fault(Code.PROVIDER_PROTOCOL, type(error).__name__)
    # Our own adapter broke: the service may never have seen the request.
    return Fault(Code.PROVIDER_ERROR, type(error).__name__, stage="adapter")


def swarms_fault(error):
    from synth_ai.errors import SwarmsAPIError

    if isinstance(error, SwarmsAPIError):
        return _http_fault(error.code, error.status, error.code)
    return _http_fault(error.code, None, error.code)
