"""Renew the Inkling lease silently before it expires while the user stays signed in (SYN-6704).

A Shoal lease lasts about an hour. During a session the renewer swaps it for a fresh
one from the existing OAuth grant shortly before expiry, with no browser and no user
action. Renew a server-managed Free lease through its issuer, and preserve the explicit
ceiling on a legacy lease. When renewal cannot succeed the user sees one plain
message with a next step, once, and the renewer stops trying until the stored lease
changes (for example after a new login).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .account_check import AccountCheck
from .account_http import SERVICE_HTTP, AdapterError, FreeUsageRefusal
from .limits import LIMITS
from .shoal import EXPIRED_SESSION_CODES
from .sign_in_token import AuthorityRefusal

# Renew this many seconds before the lease expires; earlier calls use the current lease.
RENEW_BEFORE_SECONDS = LIMITS.lease_renewal_threshold_seconds
# Waits between renewal attempts after a transient failure; len + 1 attempts in all.
BACKOFF_SECONDS = (1.0, 2.0, 4.0)
# After a transient failure, wait this long before the next renewal round.
RETRY_COOLDOWN_SECONDS = LIMITS.lease_renewal_cooldown_seconds

RENEWAL_FAILED = "inkling_renewal_failed"

_EXHAUSTED = frozenset({
    "shoal_allowance_exhausted", "included_allowance_reset_pending",
    FreeUsageRefusal.ALLOWANCE_EXHAUSTED,
})
_SIGN_IN_AGAIN = frozenset(
    {
        "interactive_account_grant_required",
        "inference_consent_required",
        "inference_principal_unconfirmed",
        "inference_principal_changed",
        "account_org_mismatch",
        "inference_origin_unpaired",
        "api_key_revoked",
        "api_key_expired",
        "api_key_invalid",
        *EXPIRED_SESSION_CODES,
    }
)

# Reasons that end by themselves, with the same sign-in.
_PASSING = frozenset({"busy", "unreachable"})

MESSAGES = {
    "allowance": (
        "Your Inkling usage is used up for now, so the session could not be renewed. "
        "Wait for your allowance to reset, then run /login synth."
    ),
    "sign_in": (
        "Your Synth sign-in no longer allows renewing the Inkling session. "
        "Run /login synth or synth-code login to continue."
    ),
    "busy": (
        "Another Synth Code program was using your Synth sign-in, so the Inkling session was not renewed yet. "
        "You are still signed in. Next step: send your message again."
    ),
    "unreachable": (
        "Synth Code could not reach Synth to renew your Inkling session. "
        "You are still signed in. Next step: check your connection and send your message again."
    ),
}


@dataclass(frozen=True, slots=True)
class StoredLease:
    """What the renewer needs from the stored lease; never the token."""

    expires_at: float
    ceiling_micros: int
    paid_opt_in: bool
    server_free: bool = False


class LeaseSource(Protocol):
    def stored(self) -> StoredLease | None:
        """The stored lease, or None when signed out of Inkling."""

    def active(self) -> tuple[str, dict]:
        """The verified current lease token and its metadata."""

    def renew(self, observed: StoredLease) -> dict:
        """Replace ``observed`` with a fresh lease from the OAuth grant at the same ceiling.

        When the stored lease is no longer ``observed`` (another process renewed it),
        keep the stored one instead of issuing another.
        """


@dataclass(frozen=True, slots=True)
class Clock:
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep


class LeaseRenewalFailed(AdapterError):
    """Renewal is impossible for now; ``message`` is the one plain line for the user.

    ``first`` is True only on the raise that should be shown; later raises for the
    same lease carry ``first=False`` so callers do not repeat the message.
    """

    def __init__(self, reason: str, cause: AdapterError | OSError, *, first: bool):
        detail = cause.code if isinstance(cause, AdapterError) else type(cause).__name__
        super().__init__(f"{RENEWAL_FAILED}:{reason}.{detail}", uncertain=False)
        self.reason = reason
        self.stage = "lease_renewal"
        self.message = MESSAGES[reason]
        self.first = first
        self.passes = reason in _PASSING
        self.__cause__ = cause


def _reason(error: AdapterError | OSError) -> str | None:
    """The user-facing reason for a definite refusal, or None when worth retrying."""
    if isinstance(error, OSError):
        return None
    base = error.kind.base
    if base in _EXHAUSTED:
        return "allowance"
    if base in _SIGN_IN_AGAIN or (base == SERVICE_HTTP and error.kind.status in (401, 403)):
        return "sign_in"
    if error.uncertain or base == SERVICE_HTTP and error.kind.status is None or AccountCheck.of(error.kind).passes:
        return None
    return "sign_in"


@dataclass(slots=True)
class _Failure:
    expires_at: float
    error: LeaseRenewalFailed
    latched: bool
    retry_at: float
    shown: bool = False


class LeaseRenewer:
    """Hands out the current Inkling lease, renewing it near expiry without user action.

    A failed renewal does not end a lease that is still valid: the call proceeds on it.
    A transient failure retries after ``RETRY_COOLDOWN_SECONDS``; a definite refusal is
    not retried until the stored lease changes. The error is raised only once the lease
    has ended, and only its first raise is marked to be shown.
    """

    def __init__(self, source: LeaseSource, clock: Clock | None = None):
        self._source = source
        self._clock = clock or Clock()
        self._failure: _Failure | None = None

    def credential(
        self,
        read: Callable[[], tuple[str, dict]] | None = None,
        *,
        renew_free_only: bool = False,
        allow_paid_renewal: bool = True,
    ) -> tuple[str, dict]:
        """The current lease, renewed first when it is within ``RENEW_BEFORE_SECONDS`` of expiry.

        ``read`` replaces the source's own lease read (the side route reads the included
        lease only); it must not take the credential lock, which renewal takes itself.
        """
        read = read or self._source.active
        stored = self._source.stored()
        if stored is None:
            # Signed out: nothing to renew; the source reports the sign-in refusal.
            return read()
        # Side-route recovery must never renew or touch a paid opt-in lease.
        if not allow_paid_renewal and stored.paid_opt_in:
            raise AdapterError("side_route_paid_opt_in_refused", uncertain=False)
        # Catalog reads may renew only a pre-existing Free lease. The source
        # rechecks this exact observation under lock before replacing it.
        if renew_free_only and (not stored.server_free or stored.paid_opt_in):
            return read()
        self._forget_stale_failure(stored)
        now = self._clock.now()
        if stored.expires_at - now <= RENEW_BEFORE_SECONDS and self._may_try(now):
            if self._renew(stored):
                return read()
        if stored.expires_at <= now:
            return self._raise_failure()
        try:
            return read()
        except AdapterError as error:
            if error.kind.base not in EXPIRED_SESSION_CODES:
                raise
        # The lease ended early (server clock or revocation): renew once, retry once.
        if self._may_try(now) and self._renew(stored):
            return read()
        return self._raise_failure()

    def renew_refused(self) -> tuple[str, dict]:
        """Shoal refused the current lease as expired: renew it once and return the fresh one.

        Raises ``LeaseRenewalFailed`` (or the source's sign-in refusal) when renewal is not
        possible, so the caller surfaces the plain message instead of resending.
        """
        stored = self._source.stored()
        if stored is None:
            return self._source.active()
        self._forget_stale_failure(stored)
        if self._may_try(self._clock.now()) and self._renew(stored):
            return self._source.active()
        return self._raise_failure()

    def _forget_stale_failure(self, stored: StoredLease) -> None:
        if self._failure is not None and self._failure.expires_at != stored.expires_at:
            self._failure = None  # a new login or another process replaced the lease

    def _may_try(self, now: float) -> bool:
        failure = self._failure
        return failure is None or (not failure.latched and now >= failure.retry_at)

    def _raise_failure(self):
        failure = self._failure
        if failure is None:
            raise AdapterError("shoal_session_expired", uncertain=False)
        first = not failure.shown
        failure.shown = True
        raise LeaseRenewalFailed(failure.error.reason, failure.error.__cause__, first=first)

    def _renew(self, stored: StoredLease) -> bool:
        last: AdapterError | OSError | None = None
        for wait in (*BACKOFF_SECONDS, None):
            try:
                self._source.renew(stored)
                self._failure = None
                return True
            except (AdapterError, OSError) as error:
                last = error
                reason = _reason(error)
                if reason is not None:
                    self._record(stored, reason, error, latched=True)
                    return False
                if isinstance(error, AdapterError) and error.kind.base == AuthorityRefusal.CREDENTIAL_STORE_BUSY:
                    # The lock was already waited for; a second wait would only hold up the call.
                    self._record(stored, "busy", error, latched=False)
                    return False
            if wait is not None:
                self._clock.sleep(wait)
        assert last is not None
        self._record(stored, "unreachable", last, latched=False)
        return False

    def _record(self, stored, reason, cause, *, latched):
        shown = self._failure.shown if self._failure is not None else False
        self._failure = _Failure(
            expires_at=stored.expires_at,
            error=LeaseRenewalFailed(reason, cause, first=True),
            latched=latched,
            retry_at=self._clock.now() + RETRY_COOLDOWN_SECONDS,
            shown=shown,
        )


@dataclass(frozen=True, slots=True)
class EnrollmentSeams:
    """The enrollment calls the real source makes; tests inject fakes."""

    own_record: Callable[[], tuple[object, dict]]
    active: Callable[[], tuple[str, dict]]
    enroll: Callable[..., dict]
    lock: Callable[[], contextlib.AbstractContextManager]

    @classmethod
    def default(cls) -> EnrollmentSeams:
        from . import enrollment

        def enroll_lease(cap: int | None, paid: bool, *, renew: bool) -> dict:
            if renew and cap is None and not paid:
                return enrollment.renew_free_lease()
            return enrollment.enroll(cap, paid, renew=renew)

        # Resolved at call time, so the process-wide renewer always uses the live module.
        return cls(
            own_record=lambda: enrollment.own_record(),
            active=lambda: enrollment.active(),
            enroll=enroll_lease,
            lock=lambda: enrollment.changing_credentials(create=False),
        )


class EnrollmentLeaseSource:
    """The real lease store: the SDK token file guarded by the credential lock."""

    def __init__(self, seams: EnrollmentSeams | None = None):
        self._seams = seams

    @property
    def seams(self) -> EnrollmentSeams:
        if self._seams is None:
            self._seams = EnrollmentSeams.default()
        return self._seams

    def stored(self) -> StoredLease | None:
        record, meta = self.seams.own_record()
        if record is None:
            return None
        from .enrollment import is_server_free

        return StoredLease(
            expires_at=float(record.expires_at),
            ceiling_micros=meta["ceiling_micros"],
            paid_opt_in=bool(meta["paid_opt_in"]),
            server_free=is_server_free(meta),
        )

    def active(self) -> tuple[str, dict]:
        return self.seams.active()

    def renew(self, observed: StoredLease) -> dict:
        with self.seams.lock():
            current = self.stored()
            if current != observed:
                # Credentials changed while this process waited for the lock.
                return self.seams.active()[1]
            cap = None if observed.server_free else observed.ceiling_micros
            return self.seams.enroll(cap, observed.paid_opt_in, renew=True)


_SESSION: LeaseRenewer | None = None


def session_renewer() -> LeaseRenewer:
    """The process-wide renewer shared by every inference call in this session."""
    global _SESSION
    if _SESSION is None:
        _SESSION = LeaseRenewer(EnrollmentLeaseSource())
    return _SESSION


def session_credential(read: Callable[[], tuple[str, dict]] | None = None) -> tuple[str, dict]:
    """The process-wide renewing lease used by inference calls during a session."""
    return session_renewer().credential(read)


def renew_refused_session() -> tuple[str, dict]:
    """Renew the session lease after Shoal refused it as expired (see ``LeaseRenewer.renew_refused``)."""
    return session_renewer().renew_refused()
