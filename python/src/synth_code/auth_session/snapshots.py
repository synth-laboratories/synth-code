"""Ports, local read-only snapshots, and non-billable `doctor` diagnostics."""

from __future__ import annotations

import inspect
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import account, codex_sub, enrollment, oauth, shoal, side_enrollment
from ..account_check import AccountCheck, sign_in_undecided, still_signed_in
from ..account_http import (
    INKLING,
    SERVICE_HTTP,
    AdapterError,
    sanitize_error_code,
    sanitize_reason_category,
    sanitize_request_id,
    sign_in_error,
)
from ..edition import beta_env
from ..shoal import EXPIRED_SESSION_CODES, SESSION_EXPIRED
from ..sign_in_token import SIGN_IN_OVER, AuthorityRefused
from ..synth_authority import SynthAuthority, gives_a_token
from .classify import (
    RENEWS_ON_USE,
    SIDE_ROLES,
    classify_error,
    evaluate_model_eligibility,
    recovery_state_for_reason,
)
from .locking import AccountGenerationStore
from .oauth_flow import OAuthResult, commit_oauth_token, run_device_flow, run_pkce_flow
from .profiles import (
    AuthProfile,
    authority_for_profile,
    detect_external_codex_auth,
    resolve_chatgpt_auth_path,
)
from .schema import (
    SHARED_SDK_LOGOUT_SCOPE,
    AuthOperation,
    AuthProvider,
    ChatGPTProfileChoice,
    DoctorRequest,
    FinalAuthEvent,
    FundingKind,
    ProviderSnapshot,
    ReasonCategory,
    RecoveryState,
    RetryAction,
    RevocationState,
)

__all__ = [
    "CHATGPT_ORIGIN",
    "AuthSessionPorts",
    "call_with_sdk",
    "chatgpt_local_snapshot",
    "doctor_live_chatgpt",
    "doctor_live_synth",
    "failed_event",
    "refused_event",
    "safe_identity_label",
    "synth_lease_model_ids",
    "synth_local_snapshot",
]

CHATGPT_ORIGIN = codex_sub.CHATGPT_CODEX_ORIGIN


def _default_enroll_free(*, renew: bool = False, sdk: Any = None) -> dict[str, Any]:
    return enrollment.enroll(None, False, renew=renew, sdk=sdk)


def _default_enroll_paid(cap: int, *, renew: bool = False, sdk: Any = None) -> dict[str, Any]:
    return enrollment.enroll(cap, True, renew=renew, sdk=sdk)


def _default_active_lease(*, include_model_catalog: bool = True, sdk: Any = None) -> tuple[str, dict[str, Any]]:
    return enrollment.active(include_model_catalog=include_model_catalog, sdk=sdk)


def _default_own_lease(*, sdk: Any = None) -> tuple[Any, dict[str, Any]]:
    return enrollment.own_record(sdk=sdk)


def _default_forget_leases(*, base: str | None = None, bearer: str | None = None, sdk: Any = None) -> dict[str, Any]:
    return enrollment.forget(base=base, bearer=bearer, sdk=sdk)


def call_with_sdk(fn: Callable[..., Any], sdk: Any, *args: Any, **kwargs: Any) -> Any:
    """Pass profile-bound `sdk` when the port accepts it, preserving narrow test fakes."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if "sdk" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs, sdk=sdk)
    return fn(*args, **kwargs)


@dataclass(frozen=True, slots=True)
class AuthSessionPorts:
    """Injectable dependencies for `AuthSessionService`; production uses live modules."""

    authority_for_profile: Callable[[AuthProfile], Any] = authority_for_profile
    browser_available: Callable[[], bool] = oauth.browser_available
    pkce_login: Callable[..., OAuthResult] = run_pkce_flow
    device_login: Callable[..., OAuthResult] = run_device_flow
    commit_oauth: Callable[[Any, OAuthResult], None] = commit_oauth_token
    account_receipt: Callable[[str, str], dict[str, Any]] = account.account_receipt
    enroll_free: Callable[..., dict[str, Any]] = _default_enroll_free
    enroll_paid: Callable[..., dict[str, Any]] = _default_enroll_paid
    active_lease: Callable[..., tuple[str, dict[str, Any]]] = _default_active_lease
    own_lease: Callable[..., tuple[Any, dict[str, Any]]] = _default_own_lease
    forget_leases: Callable[..., dict[str, Any]] = _default_forget_leases
    check_free_eligibility: Callable[[str, str], Mapping[str, Any]] = enrollment.check_free_eligibility
    check_side_eligibility: Callable[[str, str], Mapping[str, Any]] = side_enrollment.check_side_eligibility
    read_codex_auth: Callable[[Path | None], codex_sub.CodexAuth] = codex_sub.read_auth
    codex_login: Callable[..., str] = codex_sub.login
    codex_logout: Callable[..., bool] = codex_sub.logout
    probe_codex_usage: Callable[[codex_sub.CodexAuth], tuple[str | None, Mapping[str, Any] | None]] = (
        codex_sub._usage_payload
    )
    stdin_isatty: Callable[[], bool] = lambda: bool(getattr(sys.stdin, "isatty", lambda: False)())
    stderr_isatty: Callable[[], bool] = lambda: bool(getattr(sys.stderr, "isatty", lambda: False)())
    clock: Callable[[], float] = time.time


def safe_identity_label(receipt: Mapping[str, Any] | None, stored: str | None) -> str | None:
    """Return a non-secret display label (organization name only; never emails or raw IDs)."""
    if isinstance(receipt, Mapping):
        org = receipt.get("organization")
        if isinstance(org, str) and org.strip():
            return org.strip()
    return stored


def failed_event(
    operation: AuthOperation,
    provider: AuthProvider | None,
    *,
    attempt_id: str | None = None,
    role: str | None = None,
    model: str | None = None,
    tier: str | None = None,
    generation: int = 1,
    reason: ReasonCategory = ReasonCategory.RETRY_LATER,
    core_reason_category: str | None = None,
    request_id: str | None = None,
    action: RetryAction = RetryAction.SIGN_IN,
    inference_grant: str = "unauthenticated",
    authenticated: bool = False,
    cancelled: bool | None = None,
    discarded_stale: bool | None = None,
    detail: str | None = None,
) -> FinalAuthEvent:
    return FinalAuthEvent(
        operation=operation,
        provider=provider,
        attempt_id=attempt_id,
        authenticated=authenticated,
        inference_grant=inference_grant,
        effective_model_eligibility=[],
        funding=FundingKind.NONE,
        reason_category=reason,
        core_reason_category=core_reason_category,
        request_id=request_id,
        retry_action=action,
        ready=False,
        requested_role=role,
        requested_model=model,
        requested_tier=tier,
        account_generation=generation,
        cancelled=cancelled,
        discarded_stale=discarded_stale,
        detail=detail,
    )


def refused_event(
    refusal: AuthorityRefused, operation: AuthOperation, provider: AuthProvider | None, **known: Any
) -> FinalAuthEvent:
    """The final answer when the saved sign-in gives no token: a new sign-in, or another try."""
    error = sign_in_error(refusal)
    reason, action = classify_error(error.code)
    return failed_event(
        operation, provider, reason=reason, action=action, authenticated=refusal.code not in SIGN_IN_OVER,
        detail=still_signed_in(error.kind) if sign_in_undecided(error.kind) else f"{AccountCheck.of(error.kind).cause}.",
        **known,
    )


def _ahead(moment: float | None, now: float) -> float | None:
    """MOMENT while it is still to come. The app takes a sign-in whose end has passed for none at all."""
    return moment if moment is not None and moment > now else None


def _local_synth_lease(
    ports: AuthSessionPorts, sdk: Any, now: float
) -> tuple[str, FundingKind, float | None, list[str], str | None]:
    explicit = bool(
        beta_env("SYNTH_CODE_INFERENCE_SESSION") or beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE")
    )
    if explicit:
        return "configured_unverified", FundingKind.CONFIGURED, None, [INKLING], None
    try:
        record, meta = call_with_sdk(ports.own_lease, sdk)
    except AdapterError as error:
        return error.code, FundingKind.UNKNOWN, None, [], None
    if record is None:
        return "unissued", FundingKind.NONE, None, [], None
    expires_at = getattr(record, "expires_at", None)
    funding = (
        FundingKind.SYNTH_FREE
        if enrollment.is_server_free(meta)
        else (FundingKind.SYNTH_PAID if meta.get("paid_opt_in") else FundingKind.SYNTH_FREE)
    )
    binding = meta.get("binding")
    org_id = binding.get("org_id") if isinstance(binding, Mapping) else None
    if type(expires_at) in (int, float) and expires_at <= now:
        # An hour's session ends in every pause. That is a reason to sign in again only when the sign-in is over too.
        base = sdk.status().base_url
        signed_in = sdk.read_tokens().get(base)
        if signed_in is not None and gives_a_token(signed_in, now):
            return RENEWS_ON_USE, funding, None, [INKLING], org_id
        return SESSION_EXPIRED, funding, None, [], org_id
    return (
        "verified",
        funding,
        float(expires_at) if type(expires_at) in (int, float) else None,
        [INKLING],
        org_id,
    )


def synth_local_snapshot(
    profile: AuthProfile,
    store: AccountGenerationStore,
    ports: AuthSessionPorts,
) -> ProviderSnapshot:
    """Build local-only Synth status snapshot without network calls."""
    state = store.read(AuthProvider.SYNTH)
    sdk = ports.authority_for_profile(profile)
    auth = sdk.local_status() if type(sdk) is SynthAuthority else sdk.status()
    authenticated = bool(auth.authenticated or beta_env("SYNTH_CODE_CUSTOMER_KEY"))
    now = ports.clock()

    if not authenticated:
        recovery = (
            RecoveryState.INCOMPLETE_REVOCATION
            if state.revocation_state
            in (RevocationState.INCOMPLETE.value, RevocationState.UNCERTAIN.value)
            else RecoveryState.SIGN_IN_REQUIRED
        )
        return ProviderSnapshot(
            provider=AuthProvider.SYNTH,
            authenticated=False,
            profile_name=profile.name,
            profile_mode=profile.mode,
            origin=auth.base_url,
            inference_grant="unauthenticated",
            effective_model_eligibility=[],
            funding=FundingKind.NONE,
            allowance_state="signed_out",
            last_verified_at=state.last_verified_at,
            account_generation=state.account_generation,
            recovery_state=recovery,
            reason_category=ReasonCategory.REVOKED,
            retry_action=(
                RetryAction.RETRY_SIGN_OUT
                if recovery is RecoveryState.INCOMPLETE_REVOCATION
                else RetryAction.SIGN_IN
            ),
            ready=False,
            account_only_consent=False,
            shared_sdk_logout_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
        )

    if state.account_only_consent:
        return ProviderSnapshot(
            provider=AuthProvider.SYNTH,
            authenticated=True,
            identity_label=state.identity_label,
            profile_name=profile.name,
            profile_mode=profile.mode,
            origin=auth.base_url,
            organization_id=state.organization_id,
            organization_name=state.organization_name,
            plan=state.plan,
            inference_grant="account_only",
            effective_model_eligibility=[],
            funding=FundingKind.NONE,
            allowance_state="account_only",
            expires_at=_ahead(auth.expires_at, now),
            last_verified_at=state.last_verified_at,
            account_generation=state.account_generation,
            recovery_state=RecoveryState.GRANT_REQUIRED,
            reason_category=ReasonCategory.ACCOUNT_ONLY_CONSENT,
            retry_action=RetryAction.ENABLE_INFERENCE_GRANT,
            ready=False,
            account_only_consent=True,
            shared_sdk_logout_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
        )

    grant, funding, lease_exp, models, lease_org = _local_synth_lease(ports, sdk, now)
    ready, eligible, reason, action = evaluate_model_eligibility(
        provider=AuthProvider.SYNTH,
        role="core",
        model=INKLING,
        tier="standard",
        authenticated=True,
        inference_grant=grant,
        eligible_models=models,
        funding=funding,
    )
    return ProviderSnapshot(
        provider=AuthProvider.SYNTH,
        authenticated=True,
        identity_label=state.identity_label,
        profile_name=profile.name,
        profile_mode=profile.mode,
        origin=auth.base_url,
        organization_id=lease_org or state.organization_id,
        organization_name=state.organization_name,
        plan=state.plan,
        inference_grant=grant,
        effective_model_eligibility=eligible,
        funding=funding,
        allowance_state="available" if ready and grant != RENEWS_ON_USE else "unverified",
        expires_at=lease_exp if lease_exp is not None else _ahead(auth.expires_at, now),
        last_verified_at=state.last_verified_at,
        account_generation=state.account_generation,
        recovery_state=recovery_state_for_reason(reason, authenticated=True),
        reason_category=reason,
        retry_action=action,
        ready=ready,
        account_only_consent=False,
        shared_sdk_logout_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
    )


def chatgpt_local_snapshot(
    profile: AuthProfile,
    store: AccountGenerationStore,
    ports: AuthSessionPorts,
    *,
    config_root: Path | None = None,
) -> ProviderSnapshot:
    """Build local-only ChatGPT status snapshot without network calls."""
    state = store.read(AuthProvider.CHATGPT)
    auth_file, source = resolve_chatgpt_auth_path(profile=profile, config_root=config_root)
    ext_detected, _ = detect_external_codex_auth()
    choices = (
        [ChatGPTProfileChoice.EXTERNAL_CODEX.value, ChatGPTProfileChoice.SYNTH_PROFILE.value]
        if (ext_detected and not profile.isolated)
        else None
    )
    try:
        if auth_file is None:
            raise shoal.ShoalError("codex_auth_missing")
        codex_auth = ports.read_codex_auth(auth_file)
    except shoal.ShoalError as error:
        reason, action = classify_error(error.code)
        return ProviderSnapshot(
            provider=AuthProvider.CHATGPT,
            authenticated=False,
            profile_name=profile.name,
            profile_mode=profile.mode,
            origin=CHATGPT_ORIGIN,
            inference_grant=error.code,
            effective_model_eligibility=[],
            funding=FundingKind.NONE,
            allowance_state="signed_out",
            last_verified_at=state.last_verified_at,
            account_generation=state.account_generation,
            recovery_state=RecoveryState.SIGN_IN_REQUIRED,
            reason_category=reason,
            retry_action=action,
            ready=False,
            chatgpt_profile_source=source,
            external_codex_detected=ext_detected if not profile.isolated else False,
            external_codex_choices=choices,
        )

    # An external profile may change independently of the saved login record.
    plan = codex_auth.plan or "ChatGPT"
    same_account = codex_auth.account_id is not None and codex_auth.account_id == state.organization_id
    return ProviderSnapshot(
        provider=AuthProvider.CHATGPT,
        authenticated=True,
        identity_label=f"ChatGPT {plan}",
        profile_name=profile.name,
        profile_mode=profile.mode,
        origin=CHATGPT_ORIGIN,
        # An external profile can switch without changing our account generation.
        # Only the current local status may identify the owner of a desktop draft.
        organization_id=codex_auth.account_id,
        plan=plan,
        inference_grant="chatgpt_subscription",
        effective_model_eligibility=list(codex_sub.MODELS),
        funding=FundingKind.CHATGPT_SUBSCRIPTION,
        allowance_state="available",
        last_verified_at=state.last_verified_at if same_account else None,
        account_generation=state.account_generation,
        recovery_state=RecoveryState.NONE,
        reason_category=ReasonCategory.OK,
        retry_action=RetryAction.NONE,
        ready=True,
        chatgpt_profile_source=source,
        external_codex_detected=ext_detected if not profile.isolated else False,
        external_codex_choices=choices,
    )


def _query_core_eligibility(
    ports: AuthSessionPorts,
    base: str,
    bearer: str,
    role: str,
) -> tuple[Mapping[str, Any] | None, AdapterError | None]:
    """Query Core's strictly read-only eligibility endpoint(s) without minting any lease."""
    is_side = role in SIDE_ROLES
    primary = ports.check_side_eligibility if is_side else ports.check_free_eligibility
    try:
        projection = primary(base, bearer)
    except AdapterError as error:
        if is_side and error.kind.status == 404:
            try:
                return ports.check_free_eligibility(base, bearer), None
            except AdapterError as fallback_error:
                return None, fallback_error
        return None, error

    if (
        is_side
        and isinstance(projection, Mapping)
        and projection.get("eligible") is False
        and projection.get("code") == "shoal_side_session_unavailable"
    ):
        try:
            return ports.check_free_eligibility(base, bearer), None
        except AdapterError as fallback_error:
            if fallback_error.kind.status == 404:
                return projection, None
            return None, fallback_error

    return projection, None


def _snapshot_from_eligibility(
    local_snap: ProviderSnapshot,
    request: DoctorRequest,
    *,
    label: str | None,
    org_id: str | None,
    org_name: str | None,
    plan: str | None,
    projection: Mapping[str, Any] | None,
    error: AdapterError | None,
    fallback_grant: str = "unissued",
    fallback_error: AdapterError | None = None,
) -> tuple[ProviderSnapshot, bool]:
    base_fields: dict[str, Any] = {
        "identity_label": label,
        "organization_id": org_id,
        "organization_name": org_name,
        "plan": plan,
    }
    if error is not None:
        if error.kind.status == 404:
            if fallback_error is not None:
                reason, action = classify_error(
                    fallback_error.code,
                    status=fallback_error.kind.status,
                    uncertain=fallback_error.uncertain,
                    reason_category=fallback_error.reason_category,
                )
                return local_snap.model_copy(
                    update={
                        **base_fields,
                        "inference_grant": fallback_error.code,
                        "effective_model_eligibility": [],
                        "funding": FundingKind.NONE,
                        "allowance_state": "unverified",
                        "recovery_state": recovery_state_for_reason(reason, authenticated=True),
                        "reason_category": reason,
                        "core_reason_category": fallback_error.reason_category,
                        "request_id": fallback_error.request_id or error.request_id,
                        "retry_action": action,
                        "ready": False,
                    }
                ), False
            return local_snap.model_copy(
                update={
                    **base_fields,
                    "inference_grant": fallback_grant,
                    "effective_model_eligibility": [],
                    "funding": FundingKind.NONE,
                    "allowance_state": "unverified",
                    "recovery_state": RecoveryState.GRANT_REQUIRED,
                    "reason_category": ReasonCategory.RETRY_LATER,
                    "core_reason_category": None,
                    "request_id": error.request_id,
                    "retry_action": RetryAction.ENABLE_INFERENCE_GRANT,
                    "ready": False,
                }
            ), False

        if error.kind.base == "service_unreachable":
            return local_snap.model_copy(
                update={
                    **base_fields,
                    "authenticated": True,
                    "inference_grant": fallback_grant,
                    "effective_model_eligibility": [],
                    "funding": FundingKind.NONE,
                    "allowance_state": "unverified",
                    "recovery_state": RecoveryState.TRANSIENT_FAILURE,
                    "reason_category": ReasonCategory.NETWORK_FAILURE,
                    "core_reason_category": error.reason_category,
                    "request_id": error.request_id,
                    "retry_action": RetryAction.RETRY,
                    "ready": False,
                }
            ), False

        reason, action = classify_error(
            error.code,
            status=error.kind.status,
            uncertain=error.uncertain,
            reason_category=error.reason_category,
        )
        authenticated = error.kind.status != 401
        grant_value = error.kind.base if error.kind.base != SERVICE_HTTP else error.code
        return local_snap.model_copy(
            update={
                **base_fields,
                "authenticated": authenticated,
                "inference_grant": grant_value,
                "effective_model_eligibility": [],
                "funding": FundingKind.NONE,
                "allowance_state": "unverified",
                "recovery_state": recovery_state_for_reason(reason, authenticated=authenticated),
                "reason_category": reason,
                "core_reason_category": error.reason_category,
                "request_id": error.request_id,
                "retry_action": action,
                "ready": False,
            }
        ), False

    assert projection is not None
    raw_code = sanitize_error_code(projection.get("code"))
    raw_reason = sanitize_reason_category(projection.get("reason_category"))
    req_id = sanitize_request_id(projection.get("request_id"))
    raw_reset = projection.get("reset_at")
    reset_at = raw_reset.strip() if isinstance(raw_reset, str) and raw_reset.strip() else None
    raw_models = projection.get("allowed_models", [INKLING])
    allowed_models = (
        [item.strip() for item in raw_models if isinstance(item, str) and item.strip()]
        if isinstance(raw_models, list)
        else []
    )

    if projection.get("eligible") is not True:
        reason, action = classify_error(raw_code or fallback_grant, reason_category=raw_reason)
        recovery = recovery_state_for_reason(reason, authenticated=True)
        allowance_state = "exhausted" if reason is ReasonCategory.WAIT_FOR_RESET else "ineligible"
        return local_snap.model_copy(
            update={
                **base_fields,
                "inference_grant": raw_code or raw_reason or fallback_grant,
                "effective_model_eligibility": [],
                "funding": FundingKind.NONE,
                "allowance_state": allowance_state,
                "allowance_resumes_at": reset_at,
                "recovery_state": recovery,
                "reason_category": reason,
                "core_reason_category": raw_reason,
                "request_id": req_id,
                "retry_action": action,
                "ready": False,
            }
        ), False

    eval_ready, eval_models, eval_reason, eval_action = evaluate_model_eligibility(
        provider=AuthProvider.SYNTH,
        role=request.role,
        model=request.model,
        tier=request.tier,
        authenticated=True,
        inference_grant="verified",
        eligible_models=allowed_models,
        funding=FundingKind.SYNTH_FREE,
    )
    reason = ReasonCategory.OK if eval_ready else eval_reason
    action = RetryAction.ENABLE_INFERENCE_GRANT if eval_ready else eval_action
    return local_snap.model_copy(
        update={
            **base_fields,
            "inference_grant": fallback_grant,
            "effective_model_eligibility": eval_models,
            "funding": FundingKind.SYNTH_FREE,
            "allowance_state": "available",
            "allowance_resumes_at": reset_at,
            "recovery_state": RecoveryState.GRANT_REQUIRED,
            "reason_category": reason,
            "core_reason_category": raw_reason,
            "request_id": req_id,
            "retry_action": action,
            "ready": False,
        }
    ), False


def synth_lease_model_ids(lease: Mapping[str, Any]) -> list[str]:
    """Retain an explicit empty catalog and accept the model field on legacy receipts."""
    if "eligible_model_ids" in lease:
        observed = lease["eligible_model_ids"]
        if isinstance(observed, (list, tuple)):
            return [model for model in observed if isinstance(model, str) and model]
        return []
    legacy_model = lease.get("model", INKLING)
    return [legacy_model] if isinstance(legacy_model, str) and legacy_model else []


def doctor_live_synth(
    profile: AuthProfile,
    store: AccountGenerationStore,
    ports: AuthSessionPorts,
    request: DoctorRequest,
) -> tuple[ProviderSnapshot, bool]:
    """Non-billable live Synth diagnosis; never issues a lease, reserves money, or dispatches inference."""
    local_snap = synth_local_snapshot(profile, store, ports)
    if not local_snap.authenticated:
        return local_snap, False

    sdk = ports.authority_for_profile(profile)
    try:
        try:
            base, bearer = sdk.credentials()
        except AuthorityRefused as refusal:
            raise sign_in_error(refusal) from refusal
        if not bearer:
            return local_snap.model_copy(
                update={
                    "authenticated": False,
                    "inference_grant": "unauthenticated",
                    "recovery_state": RecoveryState.SIGN_IN_REQUIRED,
                    "reason_category": ReasonCategory.REVOKED,
                    "retry_action": RetryAction.SIGN_IN,
                    "ready": False,
                }
            ), False
        receipt = ports.account_receipt(base, bearer)
    except AdapterError as error:
        reason, action = classify_error(
            error.code,
            status=error.kind.status,
            uncertain=error.uncertain,
            reason_category=error.reason_category,
        )
        authenticated = error.kind.status != 401 and error.kind.detail not in SIGN_IN_OVER
        return local_snap.model_copy(
            update={
                "authenticated": authenticated,
                "recovery_state": recovery_state_for_reason(reason, authenticated=authenticated),
                "reason_category": reason,
                "core_reason_category": error.reason_category,
                "request_id": error.request_id,
                "retry_action": action,
                "ready": False,
            }
        ), False

    org_id = receipt.get("org_id") or local_snap.organization_id
    org_name = receipt.get("organization") or local_snap.organization_name
    plan = receipt.get("plan") or local_snap.plan
    label = safe_identity_label(receipt, local_snap.identity_label)

    if local_snap.account_only_consent:
        return local_snap.model_copy(
            update={
                "identity_label": label,
                "organization_id": org_id,
                "organization_name": org_name,
                "plan": plan,
                "inference_grant": "account_only",
                "recovery_state": RecoveryState.GRANT_REQUIRED,
                "reason_category": ReasonCategory.ACCOUNT_ONLY_CONSENT,
                "retry_action": RetryAction.ENABLE_INFERENCE_GRANT,
                "ready": False,
            }
        ), False

    oauth_token_present = (
        sdk.status().source == "oauth" and not beta_env("SYNTH_CODE_CUSTOMER_KEY")
    )
    record, _ = call_with_sdk(ports.own_lease, sdk)
    if record is None:
        if oauth_token_present:
            projection, elig_error = _query_core_eligibility(ports, base, bearer, request.role)
            return _snapshot_from_eligibility(
                local_snap,
                request,
                label=label,
                org_id=org_id,
                org_name=org_name,
                plan=plan,
                projection=projection,
                error=elig_error,
                fallback_grant="unissued",
            )
        return local_snap.model_copy(
            update={
                "identity_label": label,
                "organization_id": org_id,
                "organization_name": org_name,
                "plan": plan,
                "inference_grant": "unissued",
                "effective_model_eligibility": [],
                "funding": FundingKind.NONE,
                "recovery_state": RecoveryState.GRANT_REQUIRED,
                "reason_category": ReasonCategory.RETRY_LATER,
                "retry_action": RetryAction.ENABLE_INFERENCE_GRANT,
                "ready": False,
            }
        ), False

    try:
        _, lease_info = call_with_sdk(ports.active_lease, sdk, include_model_catalog=True)
    except AdapterError as error:
        if oauth_token_present and error.kind.base in (
            *EXPIRED_SESSION_CODES,
            "shoal_inference_grant_required",
        ):
            projection, elig_error = _query_core_eligibility(ports, base, bearer, request.role)
            return _snapshot_from_eligibility(
                local_snap,
                request,
                label=label,
                org_id=org_id,
                org_name=org_name,
                plan=plan,
                projection=projection,
                error=elig_error,
                fallback_grant=error.code,
                fallback_error=error,
            )
        reason, action = classify_error(
            error.code,
            status=error.kind.status,
            uncertain=error.uncertain,
            reason_category=error.reason_category,
        )
        return local_snap.model_copy(
            update={
                "identity_label": label,
                "organization_id": org_id,
                "organization_name": org_name,
                "plan": plan,
                "inference_grant": error.code,
                "effective_model_eligibility": [],
                "recovery_state": recovery_state_for_reason(reason, authenticated=True),
                "reason_category": reason,
                "core_reason_category": error.reason_category,
                "request_id": error.request_id,
                "retry_action": action,
                "ready": False,
            }
        ), False

    eligible = synth_lease_model_ids(lease_info)
    funding = FundingKind.SYNTH_PAID if lease_info.get("paid_opt_in") is True else FundingKind.SYNTH_FREE
    if oauth_token_present and request.role in SIDE_ROLES and funding is FundingKind.SYNTH_PAID:
        projection, elig_error = _query_core_eligibility(ports, base, bearer, request.role)
        if elig_error is None and projection is not None:
            return _snapshot_from_eligibility(
                local_snap,
                request,
                label=label,
                org_id=org_id,
                org_name=org_name,
                plan=plan,
                projection=projection,
                error=None,
                fallback_grant="unissued",
            )
    ready, models, reason, action = evaluate_model_eligibility(
        provider=AuthProvider.SYNTH,
        role=request.role,
        model=request.model,
        tier=request.tier,
        authenticated=True,
        inference_grant="verified",
        eligible_models=eligible,
        funding=funding,
    )
    return local_snap.model_copy(
        update={
            "identity_label": label,
            "organization_id": org_id,
            "organization_name": org_name,
            "plan": plan,
            "inference_grant": "verified",
            "effective_model_eligibility": models,
            "funding": funding,
            "recovery_state": recovery_state_for_reason(reason, authenticated=True),
            "reason_category": reason,
            "retry_action": action,
            "ready": ready,
        }
    ), ready


def doctor_live_chatgpt(
    profile: AuthProfile,
    store: AccountGenerationStore,
    ports: AuthSessionPorts,
    request: DoctorRequest,
    *,
    config_root: Path | None = None,
) -> tuple[ProviderSnapshot, bool]:
    """Non-billable live ChatGPT diagnosis; a failed usage probe never marks an account signed out."""
    local_snap = chatgpt_local_snapshot(profile, store, ports, config_root=config_root)
    if not local_snap.authenticated:
        return local_snap, False
    auth_file, _ = resolve_chatgpt_auth_path(profile=profile, config_root=config_root)
    if auth_file is None:
        return chatgpt_local_snapshot(profile, store, ports, config_root=config_root), False
    codex_auth = ports.read_codex_auth(auth_file)
    plan, limits = ports.probe_codex_usage(codex_auth)
    allowance_state = "available" if limits is not None else "usage_unavailable"
    ready, models, reason, action = evaluate_model_eligibility(
        provider=AuthProvider.CHATGPT,
        role=request.role,
        model=request.model,
        tier=request.tier,
        authenticated=True,
        inference_grant="chatgpt_subscription",
        eligible_models=codex_sub.MODELS,
        funding=FundingKind.CHATGPT_SUBSCRIPTION,
    )
    return local_snap.model_copy(
        update={
            "authenticated": True,
            "plan": plan or local_snap.plan,
            "allowance_state": allowance_state,
            "effective_model_eligibility": models,
            "reason_category": reason,
            "retry_action": action,
            "ready": ready,
        }
    ), bool(limits is not None and ready)
