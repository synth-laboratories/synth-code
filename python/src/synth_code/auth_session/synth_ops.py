"""Synth provider lifecycle operations (`begin`, `ensure`, `sign-out`) with generation guards."""

from __future__ import annotations

import errno
from collections.abc import Callable, Mapping
from typing import Any

from .. import account, oauth
from ..account_http import INKLING, AdapterError, FreeUsageRefusal
from ..account_summary import free_usage_resumes_at
from ..edition import beta_env
from ..shoal import EXPIRED_SESSION_CODES
from ..side_grant_retire import retire
from ..synth_authority import AuthorityRefused, SynthAuthority
from .classify import SIDE_ROLES, classify_error, evaluate_model_eligibility
from .locking import AccountGenerationStore, AuthCoalescer, ClientNotificationBus, InFlightAttempt
from .oauth_flow import OAuthCancelled, OAuthResult
from .profiles import AuthProfile
from .schema import (
    SHARED_SDK_LOGOUT_SCOPE,
    AuthOperation,
    AuthProvider,
    BeginRequest,
    DeviceChallengeEvent,
    EnsureRequest,
    FinalAuthEvent,
    FundingKind,
    InteractionMode,
    NotificationEvent,
    ReasonCategory,
    RetryAction,
    RevocationState,
)
from .snapshots import AuthSessionPorts, failed_event, safe_identity_label, synth_lease_model_ids

__all__ = ["begin_synth", "ensure_synth", "sign_out_synth", "signed_out_event"]


def begin_synth(
    profile: AuthProfile,
    store: AccountGenerationStore,
    coalescer: AuthCoalescer,
    ports: AuthSessionPorts,
    request: BeginRequest,
    attempt: InFlightAttempt,
    effective_mode: InteractionMode,
    *,
    emit: Callable[[dict[str, Any]], None] | None,
) -> FinalAuthEvent:
    """Run Synth OAuth outside the credential lock, then verify generation and commit under lock."""
    initial = store.read(AuthProvider.SYNTH)
    sdk = ports.authority_for_profile(profile)
    scopes = (
        oauth.SYNTH_CODE_OAUTH_SCOPES + oauth.INDEX_OAUTH_SCOPES
        if request.with_index
        else oauth.SYNTH_CODE_OAUTH_SCOPES
    )

    def emit_challenge(challenge: DeviceChallengeEvent) -> None:
        coalescer.record_device_challenge(attempt, challenge)
        if emit is not None:
            emit(challenge.model_dump(mode="json"))

    need_oauth = request.renew or request.with_index or sdk.status().source != "oauth"
    oauth_result: OAuthResult | None = None

    if need_oauth:
        try:
            if effective_mode is InteractionMode.BROWSER_PKCE:
                try:
                    oauth_result = ports.pkce_login(
                        sdk, profile.api_base, scopes=scopes, cancel_event=attempt.cancel_event
                    )
                except oauth.BrowserUnavailable:
                    if request.interaction_mode is InteractionMode.BROWSER_PKCE:
                        return failed_event(
                            AuthOperation.BEGIN,
                            AuthProvider.SYNTH,
                            attempt_id=attempt.attempt_id,
                            role=request.role,
                            model=request.model,
                            tier=request.tier,
                            generation=initial.account_generation,
                            reason=ReasonCategory.RETRY_LATER,
                            action=RetryAction.SIGN_IN,
                            detail="Browser unavailable for PKCE sign-in.",
                        )
                    oauth_result = ports.device_login(
                        sdk,
                        profile.api_base,
                        attempt_id=attempt.attempt_id,
                        emit_challenge=emit_challenge,
                        scopes=scopes,
                        cancel_event=attempt.cancel_event,
                    )
            else:
                oauth_result = ports.device_login(
                    sdk,
                    profile.api_base,
                    attempt_id=attempt.attempt_id,
                    emit_challenge=emit_challenge,
                    scopes=scopes,
                    cancel_event=attempt.cancel_event,
                )
        except OAuthCancelled:
            return failed_event(
                AuthOperation.BEGIN,
                AuthProvider.SYNTH,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                generation=store.read(AuthProvider.SYNTH).account_generation,
                inference_grant="cancelled",
                cancelled=True,
            )
        except oauth.SignInTimedOut:
            return failed_event(
                AuthOperation.BEGIN,
                AuthProvider.SYNTH,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                generation=store.read(AuthProvider.SYNTH).account_generation,
                reason=ReasonCategory.RETRY_LATER,
                action=RetryAction.SIGN_IN,
                detail="Sign-in timed out.",
            )
        except Exception as error:  # noqa: BLE001 - the sign-in library's failures are classified by code
            reason, action = classify_error(
                getattr(error, "code", None),
                reason_category=getattr(error, "reason_category", None),
            )
            return failed_event(
                AuthOperation.BEGIN,
                AuthProvider.SYNTH,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                generation=store.read(AuthProvider.SYNTH).account_generation,
                reason=reason,
                core_reason_category=getattr(error, "reason_category", None),
                request_id=getattr(error, "request_id", None),
                action=action,
                detail="OAuth sign-in did not complete.",
            )

    if coalescer.is_cancelled(attempt.attempt_id):
        return failed_event(
            AuthOperation.BEGIN,
            AuthProvider.SYNTH,
            attempt_id=attempt.attempt_id,
            role=request.role,
            model=request.model,
            tier=request.tier,
            generation=store.read(AuthProvider.SYNTH).account_generation,
            inference_grant="cancelled",
            cancelled=True,
        )

    if oauth_result is not None:
        committed, _, current = store.commit_under_lock(
            AuthProvider.SYNTH,
            expected_generation=initial.account_generation,
            expected_profile=profile.name,
            expected_org_id=initial.organization_id,
            new_org_id=None,
            account_only_consent=bool(request.account_only),
            commit_fn=lambda: ports.commit_oauth(sdk, oauth_result),
            is_cancelled=lambda: coalescer.is_cancelled(attempt.attempt_id),
        )
        if not committed:
            return failed_event(
                AuthOperation.BEGIN,
                AuthProvider.SYNTH,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                generation=current.account_generation,
                reason=ReasonCategory.REVOKED,
                action=RetryAction.SIGN_IN,
                inference_grant="discarded_stale",
                cancelled=coalescer.is_cancelled(attempt.attempt_id),
                discarded_stale=True,
                detail="Discarded stale callback after cancel, sign-out, or profile switch.",
            )

    return _finalize_synth_post_oauth(
        profile,
        store,
        coalescer,
        ports,
        sdk,
        operation=AuthOperation.BEGIN,
        attempt_id=attempt.attempt_id,
        expected_generation=initial.account_generation,
        account_only=request.account_only,
        renew=request.renew,
        role=request.role,
        model=request.model,
        tier=request.tier,
    )


def _finalize_synth_post_oauth(
    profile: AuthProfile,
    store: AccountGenerationStore,
    coalescer: AuthCoalescer,
    ports: AuthSessionPorts,
    sdk: Any,
    *,
    operation: AuthOperation,
    attempt_id: str | None,
    expected_generation: int,
    account_only: bool,
    renew: bool,
    role: str,
    model: str | None,
    tier: str | None,
) -> FinalAuthEvent:
    base, bearer = sdk.credentials()
    if not bearer:
        return failed_event(
            operation,
            AuthProvider.SYNTH,
            attempt_id=attempt_id,
            role=role,
            model=model,
            tier=tier,
            generation=store.read(AuthProvider.SYNTH).account_generation,
            reason=ReasonCategory.REVOKED,
            action=RetryAction.SIGN_IN,
            detail="Synth credentials unavailable.",
        )
    try:
        receipt = ports.account_receipt(base, bearer)
    except AdapterError as error:
        reason, action = classify_error(
            error.code,
            status=error.kind.status,
            uncertain=error.uncertain,
            reason_category=error.reason_category,
        )
        return failed_event(
            operation,
            AuthProvider.SYNTH,
            attempt_id=attempt_id,
            role=role,
            model=model,
            tier=tier,
            generation=store.read(AuthProvider.SYNTH).account_generation,
            reason=reason,
            core_reason_category=error.reason_category,
            request_id=error.request_id,
            action=action,
            inference_grant="account_unverified",
            authenticated=error.kind.status != 401,
            detail="Account verification did not succeed.",
        )

    org_id = receipt.get("org_id") or receipt.get("principal", {}).get("org_id")
    org_name = receipt.get("organization")
    plan = receipt.get("plan")
    label = safe_identity_label(receipt, None)
    cancel_check = (lambda: coalescer.is_cancelled(attempt_id)) if attempt_id else None

    if account_only:
        committed, _, updated = store.commit_under_lock(
            AuthProvider.SYNTH,
            expected_generation=expected_generation,
            expected_profile=profile.name,
            expected_org_id=None,
            new_org_id=org_id,
            account_only_consent=True,
            identity_label=label,
            organization_name=org_name,
            plan=plan,
            commit_fn=lambda: ports.forget_leases(base=base, bearer=bearer),
            is_cancelled=cancel_check,
        )
        if not committed:
            return failed_event(
                operation,
                AuthProvider.SYNTH,
                attempt_id=attempt_id,
                role=role,
                model=model,
                tier=tier,
                generation=updated.account_generation,
                reason=ReasonCategory.REVOKED,
                inference_grant="discarded_stale",
                discarded_stale=True,
            )
        return FinalAuthEvent(
            operation=operation,
            provider=AuthProvider.SYNTH,
            attempt_id=attempt_id,
            authenticated=True,
            inference_grant="account_only",
            effective_model_eligibility=[],
            funding=FundingKind.NONE,
            reason_category=ReasonCategory.ACCOUNT_ONLY_CONSENT,
            retry_action=RetryAction.ENABLE_INFERENCE_GRANT,
            ready=False,
            requested_role=role,
            requested_model=model,
            requested_tier=tier,
            account_generation=updated.account_generation,
            organization_id=org_id,
            shared_sdk_logout_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
        )

    failure_error: AdapterError | None = None
    grant = "verified"
    try:
        committed, enrolled, updated = store.commit_under_lock(
            AuthProvider.SYNTH,
            expected_generation=expected_generation,
            expected_profile=profile.name,
            expected_org_id=None,
            new_org_id=org_id,
            account_only_consent=False,
            identity_label=label,
            organization_name=org_name,
            plan=plan,
            commit_fn=lambda: ports.enroll_free(renew=renew),
            is_cancelled=cancel_check,
        )
    except AdapterError as error:
        failure_error = error
        refusal = FreeUsageRefusal.parse(error.kind.base)
        grant = refusal.value if refusal is not None else error.code
        committed, enrolled, updated = True, None, store.read(AuthProvider.SYNTH)

    if not committed:
        return failed_event(
            operation,
            AuthProvider.SYNTH,
            attempt_id=attempt_id,
            role=role,
            model=model,
            tier=tier,
            generation=updated.account_generation,
            reason=ReasonCategory.REVOKED,
            inference_grant="discarded_stale",
            discarded_stale=True,
        )

    if failure_error is not None:
        reason, action = classify_error(
            failure_error.code,
            status=failure_error.kind.status,
            uncertain=failure_error.uncertain,
            reason_category=failure_error.reason_category,
        )
        return FinalAuthEvent(
            operation=operation,
            provider=AuthProvider.SYNTH,
            attempt_id=attempt_id,
            authenticated=True,
            inference_grant=grant,
            effective_model_eligibility=[],
            funding=FundingKind.NONE,
            reason_category=reason,
            core_reason_category=failure_error.reason_category,
            request_id=failure_error.request_id,
            retry_action=action,
            ready=False,
            requested_role=role,
            requested_model=model,
            requested_tier=tier,
            account_generation=updated.account_generation,
            organization_id=org_id,
            shared_sdk_logout_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
        )

    funding = FundingKind.SYNTH_FREE
    eligible_models = synth_lease_model_ids(enrolled if isinstance(enrolled, Mapping) else {})
    if isinstance(enrolled, Mapping) and enrolled.get("paid_opt_in") is True:
        funding = FundingKind.SYNTH_PAID

    receipt_usage = receipt.get("usage") if isinstance(receipt, Mapping) else None
    receipt_funding = receipt_usage.get("funding") if isinstance(receipt_usage, Mapping) else None
    if free_usage_resumes_at(receipt_funding if isinstance(receipt_funding, Mapping) else None) is not None:
        return FinalAuthEvent(
            operation=operation,
            provider=AuthProvider.SYNTH,
            attempt_id=attempt_id,
            authenticated=True,
            inference_grant="weekly_allowance_exhausted",
            effective_model_eligibility=[],
            funding=funding,
            reason_category=ReasonCategory.WAIT_FOR_RESET,
            retry_action=RetryAction.WAIT_FOR_RESET,
            ready=False,
            requested_role=role,
            requested_model=model,
            requested_tier=tier,
            account_generation=updated.account_generation,
            organization_id=org_id,
            shared_sdk_logout_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
        )

    ready, final_models, reason, action = evaluate_model_eligibility(
        provider=AuthProvider.SYNTH,
        role=role,
        model=model,
        tier=tier,
        authenticated=True,
        inference_grant=grant,
        eligible_models=eligible_models,
        funding=funding,
    )
    return FinalAuthEvent(
        operation=operation,
        provider=AuthProvider.SYNTH,
        attempt_id=attempt_id,
        authenticated=True,
        inference_grant=grant,
        effective_model_eligibility=final_models,
        funding=funding,
        reason_category=reason,
        retry_action=action,
        ready=ready,
        requested_role=role,
        requested_model=model or INKLING,
        requested_tier=tier or "standard",
        account_generation=updated.account_generation,
        organization_id=org_id,
        shared_sdk_logout_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
    )


def ensure_synth(
    profile: AuthProfile,
    store: AccountGenerationStore,
    coalescer: AuthCoalescer,
    ports: AuthSessionPorts,
    request: EnsureRequest,
) -> FinalAuthEvent:
    """Resolve Synth `(role, model, tier)` under current consent without opening a browser."""
    state = store.read(AuthProvider.SYNTH)
    sdk = ports.authority_for_profile(profile)
    auth = sdk.status()
    if not auth.authenticated and not beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return failed_event(
            AuthOperation.ENSURE,
            AuthProvider.SYNTH,
            role=request.role,
            model=request.model,
            tier=request.tier,
            generation=state.account_generation,
            reason=ReasonCategory.REVOKED,
            action=RetryAction.SIGN_IN,
            detail="Interactive sign-in required; ensure never opens a browser prompt.",
        )

    if state.account_only_consent and request.respect_account_only:
        return FinalAuthEvent(
            operation=AuthOperation.ENSURE,
            provider=AuthProvider.SYNTH,
            authenticated=True,
            inference_grant="account_only",
            effective_model_eligibility=[],
            funding=FundingKind.NONE,
            reason_category=ReasonCategory.ACCOUNT_ONLY_CONSENT,
            retry_action=RetryAction.ENABLE_INFERENCE_GRANT,
            ready=False,
            requested_role=request.role,
            requested_model=request.model,
            requested_tier=request.tier,
            account_generation=state.account_generation,
            organization_id=state.organization_id,
        )

    effective_paid = bool(request.allow_paid and request.role not in SIDE_ROLES)
    refresh_key = (AuthProvider.SYNTH.value, profile.oauth_base, profile.name)

    def _run() -> FinalAuthEvent:
        record, meta = ports.own_lease()
        if record is not None and meta.get("paid_opt_in") is True and request.role in SIDE_ROLES:
            return FinalAuthEvent(
                operation=AuthOperation.ENSURE,
                provider=AuthProvider.SYNTH,
                authenticated=True,
                inference_grant="side_route_paid_opt_in_refused",
                effective_model_eligibility=[],
                funding=FundingKind.SYNTH_PAID,
                reason_category=ReasonCategory.SELECT_ELIGIBLE_ORG,
                retry_action=RetryAction.SELECT_ORG,
                ready=False,
                requested_role=request.role,
                requested_model=request.model,
                requested_tier=request.tier,
                account_generation=state.account_generation,
                organization_id=state.organization_id,
            )
        try:
            _, lease_info = ports.active_lease(include_model_catalog=True)
            eligible = synth_lease_model_ids(lease_info)
            funding = (
                FundingKind.SYNTH_PAID if lease_info.get("paid_opt_in") is True else FundingKind.SYNTH_FREE
            )
            binding = lease_info.get("binding")
            org_id = binding.get("org_id") if isinstance(binding, Mapping) else state.organization_id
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
            return FinalAuthEvent(
                operation=AuthOperation.ENSURE,
                provider=AuthProvider.SYNTH,
                authenticated=True,
                inference_grant="verified",
                effective_model_eligibility=models,
                funding=funding,
                reason_category=reason,
                retry_action=action,
                ready=ready,
                requested_role=request.role,
                requested_model=request.model or INKLING,
                requested_tier=request.tier or "standard",
                account_generation=store.read(AuthProvider.SYNTH).account_generation,
                organization_id=org_id,
            )
        except AdapterError as error:
            if error.kind.base not in ("shoal_inference_grant_required", *EXPIRED_SESSION_CODES):
                reason, action = classify_error(
                    error.code,
                    status=error.kind.status,
                    uncertain=error.uncertain,
                    reason_category=error.reason_category,
                )
                return FinalAuthEvent(
                    operation=AuthOperation.ENSURE,
                    provider=AuthProvider.SYNTH,
                    authenticated=error.kind.status != 401,
                    inference_grant=error.code,
                    effective_model_eligibility=[],
                    funding=FundingKind.NONE,
                    reason_category=reason,
                    core_reason_category=error.reason_category,
                    request_id=error.request_id,
                    retry_action=action,
                    ready=False,
                    requested_role=request.role,
                    requested_model=request.model,
                    requested_tier=request.tier,
                    account_generation=store.read(AuthProvider.SYNTH).account_generation,
                    organization_id=state.organization_id,
                )

        if effective_paid:
            return _ensure_paid(profile, store, ports, state.account_generation, request)
        return _finalize_synth_post_oauth(
            profile,
            store,
            coalescer,
            ports,
            sdk,
            operation=AuthOperation.ENSURE,
            attempt_id=None,
            expected_generation=state.account_generation,
            account_only=False,
            renew=False,
            role=request.role,
            model=request.model,
            tier=request.tier,
        )

    event, coalesced = coalescer.coalesce_refresh(refresh_key, _run)
    return event.model_copy(update={"coalesced": coalesced})


def _ensure_paid(
    profile: AuthProfile,
    store: AccountGenerationStore,
    ports: AuthSessionPorts,
    expected_generation: int,
    request: EnsureRequest,
) -> FinalAuthEvent:
    try:
        committed, enrolled, updated = store.commit_under_lock(
            AuthProvider.SYNTH,
            expected_generation=expected_generation,
            expected_profile=profile.name,
            expected_org_id=None,
            new_org_id=None,
            account_only_consent=False,
            commit_fn=lambda: ports.enroll_paid(account.DEFAULT_INFERENCE_CEILING_MICROS, renew=False),
        )
    except AdapterError as error:
        reason, action = classify_error(
            error.code,
            status=error.kind.status,
            uncertain=error.uncertain,
            reason_category=error.reason_category,
        )
        return FinalAuthEvent(
            operation=AuthOperation.ENSURE,
            provider=AuthProvider.SYNTH,
            authenticated=True,
            inference_grant=error.code,
            effective_model_eligibility=[],
            funding=FundingKind.NONE,
            reason_category=reason,
            core_reason_category=error.reason_category,
            request_id=error.request_id,
            retry_action=action,
            ready=False,
            requested_role=request.role,
            requested_model=request.model,
            requested_tier=request.tier,
            account_generation=store.read(AuthProvider.SYNTH).account_generation,
        )
    if not committed:
        return failed_event(
            AuthOperation.ENSURE,
            AuthProvider.SYNTH,
            role=request.role,
            model=request.model,
            tier=request.tier,
            generation=updated.account_generation,
            reason=ReasonCategory.REVOKED,
            inference_grant="discarded_stale",
            discarded_stale=True,
        )
    eligible = synth_lease_model_ids(enrolled if isinstance(enrolled, Mapping) else {})
    ready, models, reason, action = evaluate_model_eligibility(
        provider=AuthProvider.SYNTH,
        role=request.role,
        model=request.model,
        tier=request.tier,
        authenticated=True,
        inference_grant="verified",
        eligible_models=eligible,
        funding=FundingKind.SYNTH_PAID,
    )
    return FinalAuthEvent(
        operation=AuthOperation.ENSURE,
        provider=AuthProvider.SYNTH,
        authenticated=True,
        inference_grant="verified",
        effective_model_eligibility=models,
        funding=FundingKind.SYNTH_PAID,
        reason_category=reason,
        retry_action=action,
        ready=ready,
        requested_role=request.role,
        requested_model=request.model or INKLING,
        requested_tier=request.tier or "standard",
        account_generation=updated.account_generation,
    )


def signed_out_event(
    provider: AuthProvider,
    *,
    generation: int,
    remote: RevocationState,
    kept: str | None,
    detail: str,
    shared_scope: dict[str, Any] | None = None,
    side_grant: dict[str, Any] | None = None,
) -> FinalAuthEvent:
    """What a sign-out reached. ``kept`` is the code of what left the sign-in on this computer."""
    revoked = remote in (RevocationState.CONFIRMED, RevocationState.NOT_APPLICABLE)
    if kept is not None:
        reason = ReasonCategory.SIGN_IN_NOT_REMOVED
        detail = f"The stored sign-in is still on this computer: {kept}."
    else:
        reason = ReasonCategory.OK if revoked else ReasonCategory.NETWORK_FAILURE
    return FinalAuthEvent(
        operation=AuthOperation.SIGN_OUT,
        provider=provider,
        authenticated=kept is not None,
        inference_grant="logged_out",
        effective_model_eligibility=[],
        funding=FundingKind.NONE,
        reason_category=reason,
        retry_action=RetryAction.NONE if reason is ReasonCategory.OK else RetryAction.RETRY_SIGN_OUT,
        ready=False,
        account_generation=generation,
        local_cleaned_up=kept is None,
        remote_revocation=remote,
        revocation_complete=revoked,
        shared_sdk_logout_scope=shared_scope,
        detail=detail,
        side_grant=side_grant,
    )


def _remove_stored_sign_in(sdk: SynthAuthority, base: str) -> str | None:
    """Take the sign-in out of the shared file and read it back. None when it is gone, else why not."""
    try:
        records = sdk.read_tokens()
        if base in records:
            records.pop(base)
            sdk.save_tokens(records)
        return "credential_still_stored" if base in sdk.read_tokens() else None
    except AuthorityRefused as refusal:
        return refusal.code.value
    except OSError as error:
        return f"credential_file_{errno.errorcode.get(error.errno or 0, 'unwritable').lower()}"


def sign_out_synth(
    profile: AuthProfile,
    store: AccountGenerationStore,
    notifications: ClientNotificationBus,
    ports: AuthSessionPorts,
) -> FinalAuthEvent:
    """Sign out of Synth: bump generation, clear local leases, request remote revocation, notify clients."""
    sdk = ports.authority_for_profile(profile)
    remote_state = RevocationState.NOT_APPLICABLE
    with store.short_lock(create=True):
        status = sdk.status()
        logout_base: str | None = None
        logout_bearer: str | None = None
        # A key in the environment hides a stored sign-in from the status, and must not keep it alive.
        stored = status.base_url in sdk.read_tokens()
        if stored and not beta_env("SYNTH_CODE_CUSTOMER_KEY"):
            try:
                logout_base, logout_bearer = sdk.credentials(oauth_only=True)
            except Exception:  # noqa: BLE001 - without a usable bearer the leases end here, not at the server
                logout_base = logout_bearer = None

        removed = ports.forget_leases(base=logout_base, bearer=logout_bearer)
        retired = retire(sdk.token_path(), lambda: (logout_base, logout_bearer))
        if stored:
            try:
                sdk.logout()
                lease_rev = removed.get("remote_revocation") if isinstance(removed, Mapping) else None
                remote_state = (
                    RevocationState.UNCERTAIN if lease_rev == "uncertain" else RevocationState.CONFIRMED
                )
            except Exception:  # noqa: BLE001 - recorded as incomplete, and the file is read back below
                remote_state = RevocationState.INCOMPLETE
        kept = _remove_stored_sign_in(sdk, status.base_url)

        updated = store.increment_generation(
            AuthProvider.SYNTH,
            revocation_state=remote_state,
            clear_account_only=True,
            clear_identity=True,
            already_locked=True,
        )

    notifications.notify(
        NotificationEvent(
            provider=AuthProvider.SYNTH,
            account_generation=updated.account_generation,
            reason="sign_out",
            revocation_state=remote_state,
        )
    )
    complete = remote_state in (RevocationState.CONFIRMED, RevocationState.NOT_APPLICABLE)
    return signed_out_event(
        AuthProvider.SYNTH,
        generation=updated.account_generation,
        remote=remote_state,
        kept=kept,
        detail=(
            "Signed out of Synth locally and confirmed remote revocation."
            if complete
            else "Cleared local Synth credentials, but remote revocation could not be confirmed."
        ),
        shared_scope=dict(SHARED_SDK_LOGOUT_SCOPE),
        side_grant=None if retired is None else retired.receipt(),
    )
