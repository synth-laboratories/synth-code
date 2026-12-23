"""Core `AuthSessionService` orchestrating the 6 typed client auth operations."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import codex_sub, shoal
from .classify import classify_error, evaluate_model_eligibility
from .locking import AccountGenerationStore, AuthCoalescer, ClientNotificationBus, InFlightAttempt
from .oauth_flow import decide_interaction_mode
from .profiles import (
    AuthProfile,
    read_chatgpt_profile_choice,
    resolve_chatgpt_auth_path,
    resolve_profile,
    write_chatgpt_profile_choice,
)
from .schema import (
    SHARED_SDK_LOGOUT_SCOPE,
    AttemptStartedEvent,
    AuthContractError,
    AuthOperation,
    AuthProvider,
    AuthSessionRequest,
    AuthSurface,
    BeginRequest,
    CancelRequest,
    ChatGPTProfileChoice,
    DoctorRequest,
    EnsureRequest,
    FinalAuthEvent,
    FundingKind,
    NotificationEvent,
    ProviderSnapshot,
    ReasonCategory,
    RevocationState,
    SignOutRequest,
    StatusRequest,
)
from .snapshots import (
    CHATGPT_ORIGIN,
    AuthSessionPorts,
    chatgpt_local_snapshot,
    doctor_live_chatgpt,
    doctor_live_synth,
    failed_event,
    synth_local_snapshot,
)
from .synth_ops import begin_synth, ensure_synth, sign_out_synth, signed_out_event

__all__ = ["AuthSessionPorts", "AuthSessionService"]

_CONNECTED = "Connected"


class AuthSessionService:
    """Unified typed auth-session controller shared by Desktop, TUI, CLI, and isolated runners."""

    def __init__(
        self,
        *,
        profile: AuthProfile | None = None,
        ports: AuthSessionPorts | None = None,
        coalescer: AuthCoalescer | None = None,
        notifications: ClientNotificationBus | None = None,
        launcher_config: Mapping[str, Any] | None = None,
        config_root: Path | None = None,
    ) -> None:
        self._default_profile = profile
        self._ports = ports or AuthSessionPorts()
        self._coalescer = coalescer or AuthCoalescer()
        self._notifications = notifications or ClientNotificationBus()
        self._launcher_config = launcher_config
        self._config_root = config_root

    @property
    def notifications(self) -> ClientNotificationBus:
        return self._notifications

    @property
    def coalescer(self) -> AuthCoalescer:
        return self._coalescer

    def _profile(self, requested: str | None = None) -> AuthProfile:
        if requested is None and self._default_profile is not None:
            return self._default_profile
        return resolve_profile(
            profile_name=requested,
            launcher_config=self._launcher_config,
            config_root=self._config_root,
        )

    def _store(self, profile: AuthProfile) -> AccountGenerationStore:
        return AccountGenerationStore(
            profile.state_dir,
            lock_target=profile.synth_credential_file,
            profile_name=profile.name,
        )

    def execute(
        self,
        request: AuthSessionRequest,
        *,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> FinalAuthEvent:
        if isinstance(request, StatusRequest):
            return self.status(request)
        if isinstance(request, BeginRequest):
            return self.begin(request, emit=emit)
        if isinstance(request, CancelRequest):
            return self.cancel(request)
        if isinstance(request, EnsureRequest):
            return self.ensure(request)
        if isinstance(request, SignOutRequest):
            return self.sign_out(request)
        if isinstance(request, DoctorRequest):
            return self.doctor(request)
        raise AuthContractError("unknown_operation", "Unsupported auth operation.")

    def status(self, request: StatusRequest) -> FinalAuthEvent:
        """Local read-only snapshot per provider without network calls."""
        profile = self._profile(request.profile)
        store = self._store(profile)
        providers: dict[str, ProviderSnapshot] = {}
        if request.provider in (None, AuthProvider.SYNTH):
            providers[AuthProvider.SYNTH.value] = synth_local_snapshot(profile, store, self._ports)
        if request.provider in (None, AuthProvider.CHATGPT):
            providers[AuthProvider.CHATGPT.value] = chatgpt_local_snapshot(
                profile, store, self._ports, config_root=self._config_root
            )
        primary = (
            providers[request.provider.value]
            if request.provider is not None
            else providers[AuthProvider.SYNTH.value]
        )
        return FinalAuthEvent(
            operation=AuthOperation.STATUS,
            provider=request.provider,
            authenticated=primary.authenticated,
            inference_grant=primary.inference_grant,
            effective_model_eligibility=list(primary.effective_model_eligibility),
            funding=primary.funding,
            reason_category=primary.reason_category,
            core_reason_category=primary.core_reason_category,
            request_id=primary.request_id,
            retry_action=primary.retry_action,
            ready=primary.ready if request.provider is not None else all(p.ready for p in providers.values()),
            account_generation=primary.account_generation,
            organization_id=primary.organization_id,
            shared_sdk_logout_scope=(
                dict(SHARED_SDK_LOGOUT_SCOPE) if request.provider in (None, AuthProvider.SYNTH) else None
            ),
            providers=providers,
        )

    def begin(
        self,
        request: BeginRequest,
        *,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> FinalAuthEvent:
        """Start interactive sign-in with per-(issuer, profile) coalescing and lock-free wait."""
        profile = self._profile(request.profile)
        issuer = profile.oauth_base if request.provider is AuthProvider.SYNTH else CHATGPT_ORIGIN
        key = (request.provider.value, issuer, profile.name)
        attempt, is_leader = self._coalescer.acquire_begin(key)

        effective_mode = decide_interaction_mode(
            request.surface,
            request.interaction_mode,
            browser_available=self._ports.browser_available(),
            stdin_isatty=self._ports.stdin_isatty(),
            stderr_isatty=self._ports.stderr_isatty(),
        )
        if emit is not None:
            emit(
                AttemptStartedEvent(
                    attempt_id=attempt.attempt_id,
                    provider=request.provider,
                    surface=request.surface,
                    interaction_mode=effective_mode,
                    coalesced=not is_leader,
                ).model_dump(mode="json")
            )
            if not is_leader and attempt.device_challenge is not None:
                emit(attempt.device_challenge.model_dump(mode="json"))

        if not is_leader:
            attempt.done_event.wait()
            if attempt.result is not None:
                return attempt.result.model_copy(update={"coalesced": True})
            return failed_event(
                AuthOperation.BEGIN,
                request.provider,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                cancelled=self._coalescer.is_cancelled(attempt.attempt_id),
            ).model_copy(update={"coalesced": True})

        store = self._store(profile)
        try:
            if request.provider is AuthProvider.SYNTH:
                final = begin_synth(
                    profile, store, self._coalescer, self._ports, request, attempt, effective_mode, emit=emit
                )
            else:
                final = self._begin_chatgpt(profile, store, request, attempt)
        except Exception as error:
            self._coalescer.finish_begin(attempt, error=error)
            raise
        self._coalescer.finish_begin(attempt, result=final)
        return final

    def _begin_chatgpt(
        self,
        profile: AuthProfile,
        store: AccountGenerationStore,
        request: BeginRequest,
        attempt: InFlightAttempt,
    ) -> FinalAuthEvent:
        initial = store.read(AuthProvider.CHATGPT)
        choice = request.chatgpt_profile_choice
        if choice is not None and not profile.isolated:
            write_chatgpt_profile_choice(choice, config_root=self._config_root)

        # The app signs in to its own profile only; it never rewrites the owner's Codex sign-in.
        login_choice = choice
        if login_choice is None and request.surface is AuthSurface.DESKTOP:
            login_choice = ChatGPTProfileChoice.SYNTH_PROFILE
        auth_file, _ = resolve_chatgpt_auth_path(
            profile=profile,
            explicit_choice=login_choice,
            config_root=self._config_root,
            for_login=True,
        )
        need_login, outcome = True, _CONNECTED
        if choice is ChatGPTProfileChoice.EXTERNAL_CODEX:
            try:
                self._ports.read_codex_auth(auth_file)
                need_login = False
            except shoal.ShoalError:
                need_login = True

        if need_login:
            if self._coalescer.is_cancelled(attempt.attempt_id):
                return failed_event(
                    AuthOperation.BEGIN,
                    AuthProvider.CHATGPT,
                    attempt_id=attempt.attempt_id,
                    role=request.role,
                    model=request.model,
                    tier=request.tier,
                    generation=initial.account_generation,
                    inference_grant="cancelled",
                    cancelled=True,
                )
            # Only a terminal can answer the CLI; the app waits on a private pipe that its output would break.
            waits = {} if request.surface is not AuthSurface.DESKTOP else {
                "cancelled": lambda: self._coalescer.is_cancelled(attempt.attempt_id)}
            outcome = self._ports.codex_login(codex_dir=auth_file.parent, **waits)

        if self._coalescer.is_cancelled(attempt.attempt_id):
            return failed_event(
                AuthOperation.BEGIN,
                AuthProvider.CHATGPT,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                generation=store.read(AuthProvider.CHATGPT).account_generation,
                inference_grant="cancelled",
                cancelled=True,
            )

        try:
            if outcome != _CONNECTED:  # An older sign-in file may still lie there; it is not this one's result.
                raise shoal.ShoalError("codex_auth_missing")
            codex_auth = self._ports.read_codex_auth(auth_file)
        except shoal.ShoalError as error:
            reason, action = classify_error(error.code)
            return failed_event(
                AuthOperation.BEGIN,
                AuthProvider.CHATGPT,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                generation=store.read(AuthProvider.CHATGPT).account_generation,
                reason=reason,
                action=action,
                detail=outcome if outcome != _CONNECTED else "ChatGPT sign-in did not produce a valid session.",
            )
        if login_choice is ChatGPTProfileChoice.SYNTH_PROFILE and not profile.isolated and (
                read_chatgpt_profile_choice(config_root=self._config_root) is ChatGPTProfileChoice.EXTERNAL_CODEX):
            # The new sign-in is the one to use. The saved choice would go on reading the old one.
            write_chatgpt_profile_choice(login_choice, config_root=self._config_root)

        committed, _, updated = store.commit_under_lock(
            AuthProvider.CHATGPT,
            expected_generation=initial.account_generation,
            expected_profile=profile.name,
            expected_org_id=initial.organization_id,
            new_org_id=codex_auth.account_id,
            account_only_consent=False,
            identity_label=f"ChatGPT {codex_auth.plan or 'subscription'}",
            plan=codex_auth.plan,
            commit_fn=lambda: None,
            is_cancelled=lambda: self._coalescer.is_cancelled(attempt.attempt_id),
        )
        if not committed:
            return failed_event(
                AuthOperation.BEGIN,
                AuthProvider.CHATGPT,
                attempt_id=attempt.attempt_id,
                role=request.role,
                model=request.model,
                tier=request.tier,
                generation=updated.account_generation,
                reason=ReasonCategory.REVOKED,
                inference_grant="discarded_stale",
                discarded_stale=True,
            )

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
        return FinalAuthEvent(
            operation=AuthOperation.BEGIN,
            provider=AuthProvider.CHATGPT,
            attempt_id=attempt.attempt_id,
            authenticated=True,
            inference_grant="chatgpt_subscription",
            effective_model_eligibility=models,
            funding=FundingKind.CHATGPT_SUBSCRIPTION,
            reason_category=reason,
            retry_action=action,
            ready=ready,
            requested_role=request.role,
            requested_model=request.model or codex_sub.DEFAULT_MODEL,
            requested_tier=request.tier or "standard",
            account_generation=updated.account_generation,
            organization_id=codex_auth.account_id,
        )

    def cancel(self, request: CancelRequest) -> FinalAuthEvent:
        """Stop polling for `attempt_id` and invalidate late callbacks."""
        found, provider = self._coalescer.cancel(request.attempt_id)
        return failed_event(
            AuthOperation.CANCEL,
            provider,
            attempt_id=request.attempt_id,
            inference_grant="cancelled",
            cancelled=True,
            detail="Attempt cancelled." if found else "Attempt marked cancelled.",
        )

    def ensure(self, request: EnsureRequest) -> FinalAuthEvent:
        """Resolve `(role, model, tier, provider)` under current consent without a browser prompt."""
        profile = self._profile(request.profile)
        store = self._store(profile)
        if request.provider is AuthProvider.CHATGPT:
            snap = chatgpt_local_snapshot(profile, store, self._ports, config_root=self._config_root)
            ready, models, reason, action = evaluate_model_eligibility(
                provider=AuthProvider.CHATGPT,
                role=request.role,
                model=request.model,
                tier=request.tier,
                authenticated=snap.authenticated,
                inference_grant=snap.inference_grant,
                eligible_models=snap.effective_model_eligibility,
                funding=snap.funding,
            )
            return FinalAuthEvent(
                operation=AuthOperation.ENSURE,
                provider=AuthProvider.CHATGPT,
                authenticated=snap.authenticated,
                inference_grant=snap.inference_grant,
                effective_model_eligibility=models,
                funding=snap.funding,
                reason_category=reason,
                retry_action=action,
                ready=ready,
                requested_role=request.role,
                requested_model=request.model or codex_sub.DEFAULT_MODEL,
                requested_tier=request.tier or "standard",
                account_generation=snap.account_generation,
                organization_id=snap.organization_id,
            )
        return ensure_synth(profile, store, self._coalescer, self._ports, request)

    def cancel_all(self) -> None:
        """End each sign-in that still waits: nobody is left to finish it."""
        for attempt_id in self._coalescer.waiting():
            self._coalescer.cancel(attempt_id)

    def sign_out(self, request: SignOutRequest) -> FinalAuthEvent:
        """Provider-specific logout preserving threads, unrelated providers, and external Codex."""
        profile = self._profile(request.profile)
        store = self._store(profile)
        if request.provider is AuthProvider.SYNTH:
            return sign_out_synth(profile, store, self._notifications, self._ports)

        auth_file, source = resolve_chatgpt_auth_path(profile=profile, config_root=self._config_root)
        with store.short_lock(create=True):
            if source == "external_codex":
                if not profile.isolated:
                    write_chatgpt_profile_choice(
                        ChatGPTProfileChoice.SYNTH_PROFILE, config_root=self._config_root
                    )
                local_cleaned = True
                remote_state = RevocationState.NOT_APPLICABLE
            else:
                local_cleaned = bool(self._ports.codex_logout(codex_dir=auth_file.parent))
                remote_state = RevocationState.CONFIRMED if local_cleaned else RevocationState.INCOMPLETE
            updated = store.increment_generation(
                AuthProvider.CHATGPT, revocation_state=remote_state, already_locked=True
            )

        self._notifications.notify(
            NotificationEvent(
                provider=AuthProvider.CHATGPT,
                account_generation=updated.account_generation,
                reason="sign_out",
                revocation_state=remote_state,
            )
        )
        return signed_out_event(
            AuthProvider.CHATGPT,
            generation=updated.account_generation,
            remote=remote_state,
            kept=None if local_cleaned else "credential_still_stored",
            detail="Signed out of ChatGPT; unrelated providers and external Codex sessions preserved.",
        )

    def doctor(self, request: DoctorRequest) -> FinalAuthEvent:
        """Local read-only diagnosis by default; optional non-billable live check."""
        profile = self._profile(request.profile)
        store = self._store(profile)
        if not request.live:
            status_event = self.status(StatusRequest(provider=request.provider, profile=request.profile))
            target = request.provider or AuthProvider.SYNTH
            snap = (status_event.providers or {})[target.value]
            ready, models, reason, action = evaluate_model_eligibility(
                provider=target,
                role=request.role,
                model=request.model,
                tier=request.tier,
                authenticated=snap.authenticated,
                inference_grant=snap.inference_grant,
                eligible_models=snap.effective_model_eligibility,
                funding=snap.funding,
            )
            return FinalAuthEvent(
                operation=AuthOperation.DOCTOR,
                provider=request.provider,
                authenticated=snap.authenticated,
                inference_grant=snap.inference_grant,
                effective_model_eligibility=models,
                funding=snap.funding,
                reason_category=reason,
                retry_action=action,
                ready=ready,
                requested_role=request.role,
                requested_model=request.model,
                requested_tier=request.tier,
                account_generation=snap.account_generation,
                organization_id=snap.organization_id,
                inference_verified=False,
                live_check=False,
                providers=status_event.providers,
            )

        providers: dict[str, ProviderSnapshot] = {}
        inference_verified = False
        if request.provider in (None, AuthProvider.SYNTH):
            synth_snap, synth_verified = doctor_live_synth(profile, store, self._ports, request)
            providers[AuthProvider.SYNTH.value] = synth_snap
            if request.provider in (None, AuthProvider.SYNTH):
                inference_verified = synth_verified
        if request.provider in (None, AuthProvider.CHATGPT):
            cg_snap, cg_verified = doctor_live_chatgpt(
                profile, store, self._ports, request, config_root=self._config_root
            )
            providers[AuthProvider.CHATGPT.value] = cg_snap
            if request.provider is AuthProvider.CHATGPT:
                inference_verified = cg_verified

        target = request.provider or AuthProvider.SYNTH
        primary = providers[target.value]
        return FinalAuthEvent(
            operation=AuthOperation.DOCTOR,
            provider=request.provider,
            authenticated=primary.authenticated,
            inference_grant=primary.inference_grant,
            effective_model_eligibility=list(primary.effective_model_eligibility),
            funding=primary.funding,
            reason_category=primary.reason_category,
            core_reason_category=primary.core_reason_category,
            request_id=primary.request_id,
            retry_action=primary.retry_action,
            ready=primary.ready,
            requested_role=request.role,
            requested_model=request.model,
            requested_tier=request.tier,
            account_generation=primary.account_generation,
            organization_id=primary.organization_id,
            inference_verified=inference_verified,
            live_check=True,
            providers=providers,
        )
