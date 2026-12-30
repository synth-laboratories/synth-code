"""Core `AuthSessionService` orchestrating the 6 typed client auth operations."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import codex_sub, shoal
from ..edition import beta_env
from ..side_grant_retire import retire
from ..sign_in_token import AuthorityRefused, person_asks
from .classify import classify_error, evaluate_model_eligibility
from .locking import AccountGenerationStore, AuthCoalescer, ClientNotificationBus, InFlightAttempt
from .oauth_flow import decide_interaction_mode
from .profiles import (
    AuthProfile,
    disconnect_chatgpt_profile,
    external_codex_dir,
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
    RetryAction,
    RevocationState,
    SignOutRequest,
    StatusRequest,
)
from .snapshots import (
    CHATGPT_ORIGIN,
    AuthSessionPorts,
    call_with_sdk,
    chatgpt_local_snapshot,
    doctor_live_chatgpt,
    doctor_live_synth,
    failed_event,
    refused_event,
    synth_local_snapshot,
)
from .synth_ops import _remove_stored_sign_in, begin_synth, ensure_synth, signed_out_event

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
        offline: bool = False,
    ) -> None:
        self._default_profile = profile
        self._ports = ports or AuthSessionPorts()
        self._coalescer = coalescer or AuthCoalescer()
        self._notifications = notifications or ClientNotificationBus()
        self._launcher_config = launcher_config
        self._config_root = config_root
        self._offline = bool(offline)

    @property
    def offline(self) -> bool:
        return self._offline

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
        """Answer REQUEST. A saved sign-in that gives no token is an answer too, never an error."""
        asks = person_asks() if isinstance(request, BeginRequest | DoctorRequest) else contextlib.nullcontext()
        try:
            with asks:
                return self._execute(request, emit)
        except AuthorityRefused as refusal:
            return refused_event(refusal, AuthOperation(request.operation), getattr(request, "provider", None))

    def _execute(
        self, request: AuthSessionRequest, emit: Callable[[dict[str, Any]], None] | None
    ) -> FinalAuthEvent:
        if isinstance(request, StatusRequest):
            return self.status(request)
        if isinstance(request, CancelRequest):
            return self.cancel(request)
        if self._offline:
            if isinstance(request, BeginRequest):
                return failed_event(
                    AuthOperation.BEGIN,
                    request.provider,
                    role=request.role,
                    model=request.model,
                    tier=request.tier,
                    reason=ReasonCategory.NETWORK_FAILURE,
                    action=RetryAction.RETRY,
                    inference_grant="offline",
                    detail="Offline mode disables remote sign-in.",
                )
            if isinstance(request, EnsureRequest):
                return failed_event(
                    AuthOperation.ENSURE,
                    request.provider,
                    role=request.role,
                    model=request.model,
                    tier=request.tier,
                    reason=ReasonCategory.NETWORK_FAILURE,
                    action=RetryAction.RETRY,
                    inference_grant="offline",
                    detail="Offline mode disables remote grant refresh.",
                )
            if isinstance(request, DoctorRequest) and request.live:
                return failed_event(
                    AuthOperation.DOCTOR,
                    request.provider,
                    role=request.role,
                    model=request.model,
                    tier=request.tier,
                    reason=ReasonCategory.NETWORK_FAILURE,
                    action=RetryAction.RETRY,
                    inference_grant="offline",
                    detail="Offline mode disables live network diagnostics.",
                )
        if isinstance(request, BeginRequest):
            return self.begin(request, emit=emit)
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
        assert auth_file is not None  # for_login always supplies a target
        external = not profile.isolated and auth_file.parent.resolve() == external_codex_dir().resolve()
        # Live codex_sub.login runs an external process that writes auth.json directly; stage it in
        # a private 0o700 temporary directory and atomically promote only inside commit_under_lock
        # after generation/cancellation fencing passes. Injected test doubles keep their contract.
        stage_login = (not external) and (self._ports.codex_login is codex_sub.login)
        stage_parent: Path | None = None
        staging_dir: Path | None = None
        read_target = auth_file
        try:
            # An external profile is read-only, even when absent or expired.
            outcome = _CONNECTED
            if choice is not None and not profile.isolated and external != (choice is ChatGPTProfileChoice.EXTERNAL_CODEX):
                outcome = "Selected ChatGPT profile unavailable"
            elif not external:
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
                if stage_login:
                    stage_parent = auth_file.parent.parent
                    stage_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    staging_dir = Path(tempfile.mkdtemp(prefix=".chatgpt-stage-", dir=stage_parent))
                    os.chmod(staging_dir, 0o700)
                    read_target = staging_dir / "auth.json"
                    outcome = self._ports.codex_login(codex_dir=staging_dir, **waits)
                else:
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
                codex_auth = self._ports.read_codex_auth(read_target)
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

            def select_verified_profile() -> None:
                if staging_dir is not None:
                    staged_auth = staging_dir / "auth.json"
                    dest_dir = auth_file.parent
                    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                    dest_fd = os.open(dest_dir, dir_flags)
                    try:
                        dest_info = os.fstat(dest_fd)
                        if not stat.S_ISDIR(dest_info.st_mode) or dest_info.st_uid != os.getuid():
                            raise shoal.ShoalError("codex_auth_invalid")
                        if dest_info.st_mode & 0o077:
                            os.chmod(dest_dir, 0o700)
                        os.chmod(staged_auth, 0o600)
                        os.replace(staged_auth, auth_file)
                        os.fsync(dest_fd)
                    finally:
                        os.close(dest_fd)
                if not profile.isolated:
                    selected = ChatGPTProfileChoice.EXTERNAL_CODEX if external else ChatGPTProfileChoice.SYNTH_PROFILE
                    write_chatgpt_profile_choice(selected, config_root=self._config_root)

            committed, _, updated = store.commit_under_lock(
                AuthProvider.CHATGPT,
                expected_generation=initial.account_generation,
                expected_profile=profile.name,
                expected_org_id=initial.organization_id,
                new_org_id=codex_auth.account_id,
                account_only_consent=False,
                identity_label=f"ChatGPT {codex_auth.plan or 'subscription'}",
                plan=codex_auth.plan,
                commit_fn=select_verified_profile,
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
        finally:
            if (
                staging_dir is not None
                and stage_parent is not None
                and staging_dir.exists()
                and staging_dir.resolve().is_relative_to(stage_parent.resolve())
            ):
                shutil.rmtree(staging_dir, ignore_errors=True)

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

    def _offline_sign_out_synth(
        self, profile: AuthProfile, store: AccountGenerationStore
    ) -> FinalAuthEvent:
        """Local-only Synth sign-out while offline (never opens a remote network call)."""
        sdk = self._ports.authority_for_profile(profile)
        with store.short_lock(create=True):
            status_before = sdk.status()
            stored = status_before.source == "oauth"
            read_tokens = getattr(sdk, "read_tokens", None)
            save_tokens = getattr(sdk, "save_tokens", None)
            if callable(read_tokens):
                try:
                    stored = status_before.base_url in read_tokens()
                except (AuthorityRefused, OSError):
                    stored = status_before.source == "oauth"
            with contextlib.suppress(Exception):
                call_with_sdk(self._ports.forget_leases, sdk, base=None, bearer=None)
            # Side agents spend from this file without a sign-in, so it goes too. Nobody is asked: no bearer is given.
            retired = retire(sdk.token_path(), lambda: (None, None))
            kept: str | None = None
            if callable(read_tokens) and callable(save_tokens):
                try:
                    records = dict(read_tokens())
                    if status_before.base_url in records:
                        records.pop(status_before.base_url, None)
                        save_tokens(records)
                    if status_before.base_url in read_tokens():
                        kept = "credential_still_stored"
                except (AuthorityRefused, OSError) as error:
                    kept = getattr(getattr(error, "code", None), "value", None) or type(error).__name__
            remote_state = RevocationState.INCOMPLETE if stored else RevocationState.NOT_APPLICABLE
            updated = store.increment_generation(
                AuthProvider.SYNTH, revocation_state=remote_state, already_locked=True
            )
        self._notifications.notify(
            NotificationEvent(
                provider=AuthProvider.SYNTH,
                account_generation=updated.account_generation,
                reason="sign_out",
                revocation_state=remote_state,
            )
        )
        return signed_out_event(
            AuthProvider.SYNTH,
            generation=updated.account_generation,
            remote=remote_state,
            kept=kept,
            detail="Signed out locally while offline; remote token revocation pending reconnect.",
            side_grant=None if retired is None else retired.receipt(),
        )

    def _online_sign_out_synth(
        self, profile: AuthProfile, store: AccountGenerationStore
    ) -> FinalAuthEvent:
        """Sign out of Synth without holding the credential lock across remote revocation I/O."""
        sdk = self._ports.authority_for_profile(profile)
        remote_state = RevocationState.NOT_APPLICABLE
        # Phase 1: capture local credential state under the short lock, then release before network I/O.
        with store.short_lock(create=True):
            status = sdk.status()
            # A key in the environment hides a stored sign-in from the status, and must not keep it alive.
            stored = status.base_url in sdk.read_tokens()

        # Phase 2: perform remote lease revocation, side-grant retirement, and OAuth logout outside lock.
        logout_base: str | None = None
        logout_bearer: str | None = None
        if stored and not beta_env("SYNTH_CODE_CUSTOMER_KEY"):
            try:
                logout_base, logout_bearer = sdk.credentials(oauth_only=True)
            except Exception:  # noqa: BLE001 - without a usable bearer the leases end here, not at the server
                logout_base = logout_bearer = None

        removed = call_with_sdk(self._ports.forget_leases, sdk, base=logout_base, bearer=logout_bearer)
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

        # Phase 3: re-acquire lock to commit local cleanup and generation bump.
        with store.short_lock(create=True):
            kept = _remove_stored_sign_in(sdk, status.base_url)
            updated = store.increment_generation(
                AuthProvider.SYNTH,
                revocation_state=remote_state,
                clear_account_only=True,
                clear_identity=True,
                already_locked=True,
            )

        self._notifications.notify(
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

    def sign_out(self, request: SignOutRequest) -> FinalAuthEvent:
        """Provider-specific logout preserving threads, unrelated providers, and external Codex."""
        profile = self._profile(request.profile)
        store = self._store(profile)
        if request.provider is AuthProvider.SYNTH:
            if self._offline:
                return self._offline_sign_out_synth(profile, store)
            return self._online_sign_out_synth(profile, store)

        codex_logout_dir: Path | None = None
        local_cleaned = False
        remote_state = RevocationState.NOT_APPLICABLE
        updated = None
        # Phase 1: capture and fence profile state under the short lock; never hold lock across subprocess I/O.
        with store.short_lock(create=True):
            auth_file, _ = resolve_chatgpt_auth_path(profile=profile, config_root=self._config_root)
            if auth_file is None:
                local_cleaned = True
                remote_state = RevocationState.NOT_APPLICABLE
                updated = store.increment_generation(
                    AuthProvider.CHATGPT, revocation_state=remote_state, already_locked=True
                )
            elif not profile.isolated and (
                auth_file.parent.resolve() == external_codex_dir().resolve()
                or auth_file.parent.resolve() != profile.chatgpt_codex_dir.resolve()
            ):
                disconnect_chatgpt_profile(config_root=self._config_root)
                local_cleaned = True
                remote_state = RevocationState.NOT_APPLICABLE
                updated = store.increment_generation(
                    AuthProvider.CHATGPT, revocation_state=remote_state, already_locked=True
                )
            else:
                if not profile.isolated:
                    # Persist before removal. A crash cannot expose a second account by discovery.
                    write_chatgpt_profile_choice(ChatGPTProfileChoice.SYNTH_PROFILE, config_root=self._config_root)
                if self._offline:
                    try:
                        auth_file.unlink(missing_ok=True)
                        local_cleaned = not auth_file.exists()
                    except OSError:
                        local_cleaned = False
                    if local_cleaned and not profile.isolated:
                        disconnect_chatgpt_profile(config_root=self._config_root)
                    remote_state = RevocationState.INCOMPLETE
                    updated = store.increment_generation(
                        AuthProvider.CHATGPT, revocation_state=remote_state, already_locked=True
                    )
                else:
                    codex_logout_dir = auth_file.parent

        # Phase 2 & 3: run codex_logout outside the lock, then re-acquire lock for local cleanup and generation bump.
        if codex_logout_dir is not None:
            local_cleaned = bool(self._ports.codex_logout(codex_dir=codex_logout_dir))
            remote_state = RevocationState.CONFIRMED if local_cleaned else RevocationState.INCOMPLETE
            with store.short_lock(create=True):
                if local_cleaned and not profile.isolated:
                    disconnect_chatgpt_profile(config_root=self._config_root)
                updated = store.increment_generation(
                    AuthProvider.CHATGPT, revocation_state=remote_state, already_locked=True
                )

        assert updated is not None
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
