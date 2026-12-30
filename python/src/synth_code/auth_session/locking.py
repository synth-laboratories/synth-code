"""Short credential locking, account generation guards, coalescing, and invalidation."""

from __future__ import annotations

import json
import os
import stat
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from ..limits import LIMITS
from ..side_model_bindings import atomic_write_json
from ..synth_authority import credential_file_lock
from .schema import (
    AuthContractError,
    AuthProvider,
    DeviceChallengeEvent,
    FinalAuthEvent,
    NotificationEvent,
    RevocationState,
)

__all__ = [
    "AccountGenerationStore",
    "AuthCoalescer",
    "ClientNotificationBus",
    "InFlightAttempt",
    "ProviderStateRecord",
]

T = TypeVar("T")
_STATE_FILENAME = "auth-session-state.json"
_STATE_SCHEMA = 1


@dataclass(frozen=True, slots=True)
class ProviderStateRecord:
    """Persisted non-secret local metadata for one provider and profile."""

    provider: AuthProvider
    account_generation: int = 1
    organization_id: str | None = None
    profile_name: str = "production"
    last_verified_at: str | None = None
    account_only_consent: bool = False
    revocation_state: str | None = None
    identity_label: str | None = None
    organization_name: str | None = None
    plan: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider.value,
            "account_generation": self.account_generation,
            "organization_id": self.organization_id,
            "profile_name": self.profile_name,
            "last_verified_at": self.last_verified_at,
            "account_only_consent": self.account_only_consent,
            "revocation_state": self.revocation_state,
            "identity_label": self.identity_label,
            "organization_name": self.organization_name,
            "plan": self.plan,
        }

    @classmethod
    def from_dict(cls, provider: AuthProvider, profile_name: str, raw: Mapping[str, Any]) -> ProviderStateRecord:
        gen = raw.get("account_generation", 1)
        if type(gen) is not int or gen < 1:
            gen = 1
        return cls(
            provider=provider,
            account_generation=gen,
            organization_id=raw.get("organization_id") if isinstance(raw.get("organization_id"), str) else None,
            profile_name=raw.get("profile_name") if isinstance(raw.get("profile_name"), str) else profile_name,
            last_verified_at=raw.get("last_verified_at") if isinstance(raw.get("last_verified_at"), str) else None,
            account_only_consent=bool(raw.get("account_only_consent", False)),
            revocation_state=raw.get("revocation_state") if isinstance(raw.get("revocation_state"), str) else None,
            identity_label=raw.get("identity_label") if isinstance(raw.get("identity_label"), str) else None,
            organization_name=raw.get("organization_name") if isinstance(raw.get("organization_name"), str) else None,
            plan=raw.get("plan") if isinstance(raw.get("plan"), str) else None,
        )


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class AccountGenerationStore:
    """Tracks per-provider `account_generation` and verifies commits under a short write lock."""

    def __init__(
        self,
        state_dir: Path,
        *,
        lock_target: Path,
        profile_name: str,
        lock_factory: Callable[[Path, bool], AbstractContextManager[None]] | None = None,
    ) -> None:
        self._state_dir = state_dir
        self._state_path = state_dir / _STATE_FILENAME
        self._lock_target = lock_target
        self._profile_name = profile_name
        self._lock_factory = lock_factory or (lambda path, create: credential_file_lock(path, create=create))

    def short_lock(self, *, create: bool = True) -> AbstractContextManager[None]:
        return self._lock_factory(self._lock_target, create)

    def _read_all_unlocked(self) -> dict[str, Any]:
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self._state_path, flags)
        except FileNotFoundError:
            return {"schema": _STATE_SCHEMA, "providers": {}}
        except OSError as error:
            raise AuthContractError("auth_state_unreadable", "Could not open auth session state.") from error
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
                raise AuthContractError("auth_state_not_private", "Auth state file must be user-private.")
            cap = LIMITS.runtime_registry_credential_bytes_max
            raw = stream.read(cap + 1)
            if len(raw) > cap:
                raise AuthContractError("auth_state_invalid", "Auth state file exceeds size limit.")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            raise AuthContractError("auth_state_invalid", "Auth state file is corrupt JSON.") from error
        if not isinstance(doc, dict) or not isinstance(doc.get("providers"), dict):
            return {"schema": _STATE_SCHEMA, "providers": {}}
        return doc

    def _write_all_unlocked(self, doc: Mapping[str, Any]) -> None:
        self._state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_json(
            self._state_dir,
            _STATE_FILENAME,
            dict(doc),
            prefix="auth_session_state",
        )

    def read(self, provider: AuthProvider) -> ProviderStateRecord:
        doc = self._read_all_unlocked()
        raw = doc.get("providers", {}).get(provider.value)
        if not isinstance(raw, Mapping):
            return ProviderStateRecord(provider=provider, profile_name=self._profile_name)
        return ProviderStateRecord.from_dict(provider, self._profile_name, raw)

    def increment_generation(
        self,
        provider: AuthProvider,
        *,
        revocation_state: RevocationState | None = None,
        clear_account_only: bool = True,
        clear_identity: bool = True,
        already_locked: bool = False,
    ) -> ProviderStateRecord:
        """Atomically bump `account_generation` to invalidate late callbacks and stale leases."""
        ctx: AbstractContextManager[None] = nullcontext() if already_locked else self.short_lock(create=True)
        with ctx:
            doc = self._read_all_unlocked()
            providers = dict(doc.get("providers") or {})
            raw = providers.get(provider.value)
            current = (
                ProviderStateRecord.from_dict(provider, self._profile_name, raw)
                if isinstance(raw, Mapping)
                else ProviderStateRecord(provider=provider, profile_name=self._profile_name)
            )
            updated = ProviderStateRecord(
                provider=provider,
                account_generation=current.account_generation + 1,
                organization_id=None if clear_identity else current.organization_id,
                profile_name=self._profile_name,
                last_verified_at=None if clear_identity else current.last_verified_at,
                account_only_consent=False if clear_account_only else current.account_only_consent,
                revocation_state=revocation_state.value if revocation_state is not None else current.revocation_state,
                identity_label=None if clear_identity else current.identity_label,
                organization_name=None if clear_identity else current.organization_name,
                plan=None if clear_identity else current.plan,
            )
            providers[provider.value] = updated.to_dict()
            self._write_all_unlocked({"schema": _STATE_SCHEMA, "providers": providers})
            return updated

    def sync_signed_in(
        self,
        provider: AuthProvider,
        *,
        organization_id: str | None,
        identity_label: str | None = None,
        organization_name: str | None = None,
        plan: str | None = None,
        account_only_consent: bool | None = None,
        bump_on_principal_change: bool = True,
        identity_changed: bool = False,
        already_locked: bool = False,
    ) -> ProviderStateRecord:
        """Record a direct CLI sign-in/reauthentication under the credential lock."""
        ctx: AbstractContextManager[None] = nullcontext() if already_locked else self.short_lock(create=True)
        with ctx:
            doc = self._read_all_unlocked()
            providers = dict(doc.get("providers") or {})
            raw = providers.get(provider.value)
            current = (
                ProviderStateRecord.from_dict(provider, self._profile_name, raw)
                if isinstance(raw, Mapping)
                else ProviderStateRecord(provider=provider, profile_name=self._profile_name)
            )
            # A reauthentication receipt can distinguish two users of the same organization.
            principal_changed = identity_changed or (
                bump_on_principal_change
                and organization_id is not None
                and current.organization_id is not None
                and current.organization_id != organization_id
            )
            generation = (
                current.account_generation + 1
                if (principal_changed or current.revocation_state is not None)
                else current.account_generation
            )
            updated = ProviderStateRecord(
                provider=provider,
                account_generation=generation,
                organization_id=organization_id if identity_changed or organization_id is not None else current.organization_id,
                profile_name=self._profile_name,
                last_verified_at=_utc_now_iso(),
                account_only_consent=(
                    current.account_only_consent
                    if account_only_consent is None
                    else account_only_consent
                ),
                revocation_state=None,
                identity_label=(
                    identity_label
                    if identity_label is not None
                    else (None if principal_changed else current.identity_label)
                ),
                organization_name=(
                    organization_name
                    if organization_name is not None
                    else (None if principal_changed else current.organization_name)
                ),
                plan=(
                    plan
                    if plan is not None
                    else (None if principal_changed else current.plan)
                ),
            )
            providers[provider.value] = updated.to_dict()
            self._write_all_unlocked({"schema": _STATE_SCHEMA, "providers": providers})
            return updated

    def commit_under_lock(
        self,
        provider: AuthProvider,
        *,
        expected_generation: int,
        expected_profile: str,
        expected_org_id: str | None,
        new_org_id: str | None,
        account_only_consent: bool | None,
        identity_label: str | None = None,
        organization_name: str | None = None,
        plan: str | None = None,
        commit_fn: Callable[[], T],
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[bool, T | None, ProviderStateRecord]:
        """Re-verify generation, profile, organization, and cancellation under the write lock.

        Discards stale or late completions (after cancel, sign-out, or profile switch)
        without invoking `commit_fn`.
        """
        with self.short_lock(create=True):
            if is_cancelled is not None and is_cancelled():
                return False, None, self.read(provider)
            doc = self._read_all_unlocked()
            providers = dict(doc.get("providers") or {})
            raw = providers.get(provider.value)
            current = (
                ProviderStateRecord.from_dict(provider, self._profile_name, raw)
                if isinstance(raw, Mapping)
                else ProviderStateRecord(provider=provider, profile_name=self._profile_name)
            )
            if current.account_generation != expected_generation:
                return False, None, current
            if current.profile_name != expected_profile or self._profile_name != expected_profile:
                return False, None, current
            if (
                expected_org_id is not None
                and current.organization_id is not None
                and current.organization_id != expected_org_id
            ):
                return False, None, current
            result = commit_fn()
            updated = ProviderStateRecord(
                provider=provider,
                account_generation=current.account_generation,
                organization_id=new_org_id if new_org_id is not None else current.organization_id,
                profile_name=self._profile_name,
                last_verified_at=_utc_now_iso(),
                account_only_consent=(
                    current.account_only_consent
                    if account_only_consent is None
                    else account_only_consent
                ),
                revocation_state=None,
                identity_label=identity_label if identity_label is not None else current.identity_label,
                organization_name=organization_name if organization_name is not None else current.organization_name,
                plan=plan if plan is not None else current.plan,
            )
            providers[provider.value] = updated.to_dict()
            self._write_all_unlocked({"schema": _STATE_SCHEMA, "providers": providers})
            return True, result, updated


@dataclass
class InFlightAttempt:
    """State for one coalesced interactive sign-in attempt."""

    attempt_id: str
    key: tuple[str, str, str]
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    result: FinalAuthEvent | None = None
    error: BaseException | None = None
    device_challenge: DeviceChallengeEvent | None = None


@dataclass
class _InFlightRefresh:
    done_event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None


class AuthCoalescer:
    """Coalesces concurrent `begin` and `refresh` operations per `(provider, issuer, profile)`."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._begins: dict[tuple[str, str, str], InFlightAttempt] = {}
        self._by_attempt_id: dict[str, InFlightAttempt] = {}
        self._cancelled_ids: set[str] = set()
        self._refreshes: dict[tuple[str, str, str], _InFlightRefresh] = {}

    def acquire_begin(self, key: tuple[str, str, str]) -> tuple[InFlightAttempt, bool]:
        with self._guard:
            existing = self._begins.get(key)
            if existing is not None and not existing.done_event.is_set() and not existing.cancel_event.is_set():
                return existing, False
            attempt = InFlightAttempt(attempt_id=f"auth_{uuid.uuid4().hex}", key=key)
            self._begins[key] = attempt
            self._by_attempt_id[attempt.attempt_id] = attempt
            return attempt, True

    def finish_begin(
        self,
        attempt: InFlightAttempt,
        *,
        result: FinalAuthEvent | None = None,
        error: BaseException | None = None,
    ) -> None:
        with self._guard:
            attempt.result = result
            attempt.error = error
            attempt.done_event.set()
            if self._begins.get(attempt.key) is attempt:
                self._begins.pop(attempt.key, None)

    def record_device_challenge(self, attempt: InFlightAttempt, challenge: DeviceChallengeEvent) -> None:
        with self._guard:
            attempt.device_challenge = challenge

    def cancel(self, attempt_id: str) -> tuple[bool, AuthProvider | None]:
        """Cancel an active or pending attempt and invalidate any late callback."""
        with self._guard:
            self._cancelled_ids.add(attempt_id)
            attempt = self._by_attempt_id.get(attempt_id)
            if attempt is None:
                return False, None
            attempt.cancel_event.set()
            if self._begins.get(attempt.key) is attempt:
                self._begins.pop(attempt.key, None)
            provider_raw = attempt.key[0]
            try:
                provider = AuthProvider(provider_raw)
            except ValueError:
                provider = None
            return True, provider

    def waiting(self) -> list[str]:
        """The attempts that have not ended."""
        with self._guard:
            return [attempt.attempt_id for attempt in self._begins.values()]

    def is_cancelled(self, attempt_id: str) -> bool:
        with self._guard:
            if attempt_id in self._cancelled_ids:
                return True
            attempt = self._by_attempt_id.get(attempt_id)
            return attempt.cancel_event.is_set() if attempt is not None else False

    def coalesce_refresh(self, key: tuple[str, str, str], fn: Callable[[], T]) -> tuple[T, bool]:
        """Execute `fn` once for concurrent callers sharing `key`; return `(result, coalesced)`."""
        with self._guard:
            existing = self._refreshes.get(key)
            if existing is not None and not existing.done_event.is_set():
                is_leader = False
                slot = existing
            else:
                slot = _InFlightRefresh()
                self._refreshes[key] = slot
                is_leader = True

        if not is_leader:
            slot.done_event.wait()
            if slot.error is not None:
                raise slot.error
            return slot.result, True

        try:
            value = fn()
        except BaseException as error:
            with self._guard:
                slot.error = error
                slot.done_event.set()
                if self._refreshes.get(key) is slot:
                    self._refreshes.pop(key, None)
            raise
        with self._guard:
            slot.result = value
            slot.done_event.set()
            if self._refreshes.get(key) is slot:
                self._refreshes.pop(key, None)
        return value, False


class ClientNotificationBus:
    """Notifies attached clients (Desktop, TUI, companion bridge) on provider invalidation."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._subscribers: dict[str, Callable[[NotificationEvent], None]] = {}

    def subscribe(self, client_id: str, callback: Callable[[NotificationEvent], None]) -> None:
        with self._guard:
            self._subscribers[client_id] = callback

    def unsubscribe(self, client_id: str) -> None:
        with self._guard:
            self._subscribers.pop(client_id, None)

    def notify(self, event: NotificationEvent) -> int:
        with self._guard:
            callbacks = list(self._subscribers.values())
        delivered = 0
        for callback in callbacks:
            # One disconnected client must not block notification of the others.
            # A callback failure may contain private account details.
            with suppress(Exception):
                callback(event)
                delivered += 1
        return delivered
