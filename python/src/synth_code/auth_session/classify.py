"""Reason-category classification and requested `(role, model, tier, provider)` readiness."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from .. import codex_sub
from ..account_check import sign_in_undecided
from ..account_http import INKLING, SERVICE_HTTP, AdapterCode
from ..shoal import EXPIRED_SESSION_CODES
from .schema import (
    AuthProvider,
    FundingKind,
    ReasonCategory,
    RecoveryState,
    RetryAction,
)

__all__ = [
    "SIDE_ROLES",
    "classify_error",
    "evaluate_model_eligibility",
    "recovery_state_for_reason",
]

SIDE_ROLES: frozenset[str] = frozenset({"side", "manager", "visualizer", "advisor"})
_SUPPORTED_TIERS: frozenset[str] = frozenset({"standard", "default", "fast", "priority", "ultrafast"})

_VERIFY_EMAIL_CODES = frozenset(
    {
        "verify_email",
        "email_unverified",
        "email_verification_required",
        "free_usage_email_unverified",
    }
)
_SELECT_ORG_CODES = frozenset(
    {
        "select_eligible_org",
        "free_usage_account_ineligible",
        "account_ineligible",
        "plan_ineligible",
        "shoal_side_session_unavailable",
        "account_org_mismatch",
        "funding_org_mismatch",
        "included_funding_unconfirmed",
        "org_ineligible",
        "organization_ineligible",
    }
)
_MISSING_SCOPE_CODES = frozenset(
    {
        "missing_scope",
        "inference_consent_required",
        "scope_not_granted",
        "insufficient_scope",
        "denied_scope",
        "shoal_session_scope_refused",
    }
)
_WAIT_FOR_RESET_CODES = frozenset(
    {
        "wait_for_reset",
        "weekly_allowance_exhausted",
        "shoal_allowance_exhausted",
        "included_allowance_reset_pending",
        "usage_limit_reached",
        "upstream_usage_limit_reached",
        "free_allowance_exhausted",
        "shoal_budget_limit_exceeded",
        "budget_conflict",
    }
)
_RETRY_LATER_CODES = frozenset(
    {
        "retry_later",
        "rate_limit_exceeded",
        "upstream_rate_limit_exceeded",
        "too_many_requests",
        "credential_store_busy",
        "service_unavailable",
        "service_overloaded",
        "login_timed_out",
    }
)
_ACCOUNT_ONLY_CODES = frozenset({"account_only", "account_only_consent"})
_REVOKED_CODES = frozenset(
    {
        "revoked",
        "unauthenticated",
        "logged_out",
        "api_key_revoked",
        "api_key_expired",
        "api_key_invalid",
        "token_refresh_rejected",
        "token_not_refreshable",
        "codex_auth_expired",
        "codex_auth_missing",
        "codex_auth_invalid",
        *EXPIRED_SESSION_CODES,
        "shoal_enrollment_revoked",
        "shoal_inference_grant_required",
        "interactive_account_grant_required",
        "customer_grant_required",
        "customer_credential_unavailable",
        "inference_principal_changed",
        "side_route_credential_missing",
    }
)
_NETWORK_CODES = frozenset(
    {
        "network_failure",
        "service_unreachable",
        "inference_transport_error",
        "token_refresh_unavailable",
        "service_response_limit",
        "authority_unavailable",
    }
)
_UNAVAILABLE_MODEL_CODES = frozenset(
    {
        "unavailable_model",
        "inkling_unavailable",
        "model_unavailable",
        "model_disallowed",
        "entitlement_denied",
        "unsupported_model",
        "shoal_model_catalog_invalid",
    }
)
_CORE_REASON_CATEGORY_MAP: dict[str, tuple[ReasonCategory, RetryAction]] = {
    ReasonCategory.OK.value: (ReasonCategory.OK, RetryAction.NONE),
    ReasonCategory.VERIFY_EMAIL.value: (ReasonCategory.VERIFY_EMAIL, RetryAction.VERIFY_EMAIL),
    ReasonCategory.SELECT_ELIGIBLE_ORG.value: (ReasonCategory.SELECT_ELIGIBLE_ORG, RetryAction.SELECT_ORG),
    ReasonCategory.MISSING_SCOPE.value: (ReasonCategory.MISSING_SCOPE, RetryAction.RECONSENT_SCOPES),
    ReasonCategory.WAIT_FOR_RESET.value: (ReasonCategory.WAIT_FOR_RESET, RetryAction.WAIT_FOR_RESET),
    ReasonCategory.RETRY_LATER.value: (ReasonCategory.RETRY_LATER, RetryAction.RETRY),
    ReasonCategory.ACCOUNT_ONLY_CONSENT.value: (
        ReasonCategory.ACCOUNT_ONLY_CONSENT,
        RetryAction.ENABLE_INFERENCE_GRANT,
    ),
    ReasonCategory.REVOKED.value: (ReasonCategory.REVOKED, RetryAction.SIGN_IN),
    ReasonCategory.NETWORK_FAILURE.value: (ReasonCategory.NETWORK_FAILURE, RetryAction.RETRY),
    ReasonCategory.UNAVAILABLE_MODEL.value: (ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL),
    "plan_ineligible": (ReasonCategory.SELECT_ELIGIBLE_ORG, RetryAction.SELECT_ORG),
    "account_ineligible": (ReasonCategory.SELECT_ELIGIBLE_ORG, RetryAction.SELECT_ORG),
    "budget_conflict": (ReasonCategory.WAIT_FOR_RESET, RetryAction.WAIT_FOR_RESET),
    "model_disallowed": (ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL),
    "authority_unavailable": (ReasonCategory.NETWORK_FAILURE, RetryAction.RETRY),
}


def classify_error(
    code: str | None,
    *,
    status: int | None = None,
    uncertain: bool = False,
    reason_category: str | None = None,
) -> tuple[ReasonCategory, RetryAction]:
    """Map any Core, Shoal, OAuth, or Codex refusal code to a stable `(reason_category, retry_action)`."""
    parsed = AdapterCode.parse(code) if code else None
    base = parsed.base.lower() if parsed is not None else ""
    effective_status = status if status is not None else (parsed.status if parsed is not None else None)

    # Expired Shoal session/credential codes always require sign-in recovery even when
    # Core attaches a coarse `retry_later` reason_category on eligibility or side-session routes.
    if base in EXPIRED_SESSION_CODES:
        return ReasonCategory.REVOKED, RetryAction.SIGN_IN

    if isinstance(reason_category, str) and reason_category.strip():
        mapped = _CORE_REASON_CATEGORY_MAP.get(reason_category.strip().lower())
        if mapped is not None:
            return mapped

    if parsed is None:
        if uncertain or (status is not None and status >= 500):
            return ReasonCategory.NETWORK_FAILURE, RetryAction.RETRY
        if status == 401:
            return ReasonCategory.REVOKED, RetryAction.SIGN_IN
        if status == 403:
            return ReasonCategory.MISSING_SCOPE, RetryAction.RECONSENT_SCOPES
        if status == 429:
            return ReasonCategory.RETRY_LATER, RetryAction.RETRY
        return ReasonCategory.RETRY_LATER, RetryAction.RETRY

    if base in _VERIFY_EMAIL_CODES:
        return ReasonCategory.VERIFY_EMAIL, RetryAction.VERIFY_EMAIL
    if base in _SELECT_ORG_CODES:
        return ReasonCategory.SELECT_ELIGIBLE_ORG, RetryAction.SELECT_ORG
    if base in _MISSING_SCOPE_CODES:
        return ReasonCategory.MISSING_SCOPE, RetryAction.RECONSENT_SCOPES
    if base in _WAIT_FOR_RESET_CODES:
        return ReasonCategory.WAIT_FOR_RESET, RetryAction.WAIT_FOR_RESET
    if base in _ACCOUNT_ONLY_CODES:
        return ReasonCategory.ACCOUNT_ONLY_CONSENT, RetryAction.ENABLE_INFERENCE_GRANT
    if base in _UNAVAILABLE_MODEL_CODES:
        return ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL
    if base not in _RETRY_LATER_CODES and sign_in_undecided(parsed):
        return ReasonCategory.NETWORK_FAILURE, RetryAction.RETRY
    if base in _REVOKED_CODES:
        return ReasonCategory.REVOKED, RetryAction.SIGN_IN
    if base in _NETWORK_CODES:
        return ReasonCategory.NETWORK_FAILURE, RetryAction.RETRY
    if base in _RETRY_LATER_CODES:
        return ReasonCategory.RETRY_LATER, RetryAction.RETRY

    if base == SERVICE_HTTP:
        if effective_status == 401:
            return ReasonCategory.REVOKED, RetryAction.SIGN_IN
        if effective_status == 403:
            return ReasonCategory.MISSING_SCOPE, RetryAction.RECONSENT_SCOPES
        if effective_status == 429:
            return ReasonCategory.RETRY_LATER, RetryAction.RETRY
        if effective_status is not None and effective_status >= 500:
            return ReasonCategory.NETWORK_FAILURE, RetryAction.RETRY
    if uncertain or (effective_status is not None and effective_status >= 500):
        return ReasonCategory.NETWORK_FAILURE, RetryAction.RETRY
    return ReasonCategory.RETRY_LATER, RetryAction.RETRY


# The inference session has ended, and the saved sign-in opens the next one with the next message.
RENEWS_ON_USE: Final = "renews_on_use"


def recovery_state_for_reason(reason: ReasonCategory, *, authenticated: bool) -> RecoveryState:
    if reason is ReasonCategory.OK:
        return RecoveryState.NONE
    if reason is ReasonCategory.REVOKED:
        return RecoveryState.SIGN_IN_REQUIRED
    if reason is ReasonCategory.ACCOUNT_ONLY_CONSENT:
        return RecoveryState.GRANT_REQUIRED
    if reason is ReasonCategory.MISSING_SCOPE:
        return RecoveryState.RECONSENT_REQUIRED
    if reason is ReasonCategory.WAIT_FOR_RESET:
        return RecoveryState.WAIT_FOR_RESET
    if reason in (ReasonCategory.VERIFY_EMAIL, ReasonCategory.SELECT_ELIGIBLE_ORG):
        return RecoveryState.ACCOUNT_ACTION_REQUIRED
    if reason in (ReasonCategory.NETWORK_FAILURE, ReasonCategory.RETRY_LATER):
        return RecoveryState.TRANSIENT_FAILURE
    if not authenticated:
        return RecoveryState.SIGN_IN_REQUIRED
    return RecoveryState.GRANT_REQUIRED


def evaluate_model_eligibility(
    *,
    provider: AuthProvider,
    role: str,
    model: str | None,
    tier: str | None,
    authenticated: bool,
    inference_grant: str,
    eligible_models: Iterable[str] | None,
    funding: FundingKind,
) -> tuple[bool, list[str], ReasonCategory, RetryAction]:
    """Compute readiness strictly for the requested `(role, model, tier, provider)` combination."""
    if tier is not None and tier.lower() not in _SUPPORTED_TIERS:
        return False, [], ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL

    if provider is AuthProvider.CHATGPT:
        if not authenticated:
            return False, [], ReasonCategory.REVOKED, RetryAction.SIGN_IN
        catalog = list(eligible_models) if eligible_models is not None else list(codex_sub.MODELS)
        requested_model = model or codex_sub.DEFAULT_MODEL
        if requested_model == INKLING or requested_model not in catalog:
            return False, catalog, ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL
        if tier is not None and tier.lower() not in ("standard", "default"):
            return False, catalog, ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL
        return True, catalog, ReasonCategory.OK, RetryAction.NONE

    # Synth provider
    if not authenticated:
        return False, [], ReasonCategory.REVOKED, RetryAction.SIGN_IN
    if inference_grant == "account_only":
        return False, [], ReasonCategory.ACCOUNT_ONLY_CONSENT, RetryAction.ENABLE_INFERENCE_GRANT
    if inference_grant not in ("verified", "configured_unverified", RENEWS_ON_USE):
        reason, action = classify_error(inference_grant)
        return False, [], reason, action

    models = list(eligible_models) if eligible_models is not None else [INKLING]
    requested_model = model or INKLING
    if role in SIDE_ROLES and funding is FundingKind.SYNTH_PAID:
        return False, models, ReasonCategory.SELECT_ELIGIBLE_ORG, RetryAction.SELECT_ORG
    if requested_model not in models:
        return False, models, ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL
    if tier is not None and tier.lower() not in ("standard", "default"):
        return False, models, ReasonCategory.UNAVAILABLE_MODEL, RetryAction.CHOOSE_MODEL
    return True, models, ReasonCategory.OK, RetryAction.NONE
