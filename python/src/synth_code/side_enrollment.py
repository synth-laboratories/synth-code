"""Resolve a separate, consent-bounded Shoal credential for side-agent steps."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import account, enrollment
from .account_check import sign_in_undecided
from .account_http import (
    INKLING,
    AdapterCode,
    AdapterError,
    api,
    extract_request_id,
    parse_eligibility_payload,
)
from .edition import beta_env
from .lease_renewal import LeaseRenewer, session_renewer
from .limits import LIMITS
from .shoal import EXPIRED_SESSION_CODES
from .side_model_bindings import atomic_write_json

__all__ = [
    "DEFAULT_SIDE_ROLES",
    "DualRouteAuthHealth",
    "RouteAuthState",
    "SideRouteAuthHealth",
    "SideRouteAuthLatch",
    "SideSeams",
    "active_side_credential",
    "check_side_eligibility",
    "diagnose_side_route_health",
    "existing_side_credential",
    "forget_side_lease",
    "recover_side_route_credential",
    "reset_side_route_auth_latch",
]

_FILENAME = "synth-code-side-session.json"
_SIDE_SESSION_ROUTE = "/v1/synth-code/inference/side-session"
_SIDE_ELIGIBILITY_ROUTE = "/v1/synth-code/inference/side-session/eligibility"
_SESSION_SCHEMA = 1
_MAX_SESSION_SECONDS = LIMITS.side_session_lifetime_seconds_max
_MAX_PAUSE_SECONDS = LIMITS.side_session_retry_seconds_max
_EXHAUSTED = "weekly_allowance_exhausted"
DEFAULT_SIDE_ROLES: tuple[str, ...] = ("manager", "visualizer", "advisor")
_MISSING_CREDENTIAL_BASES = frozenset(
    {
        "customer_credential_unavailable",
        "customer_grant_required",
        "interactive_account_grant_required",
        "shoal_inference_grant_required",
        "side_route_credential_missing",
    }
)
_SIDE_SIGN_IN_HINT = (
    "Run /login synth or synth-code login to restore Inkling Free auth for side roles "
    "(manager, visualizer, advisor)."
)


class RouteAuthState(StrEnum):
    """Explicit auth health state for side routes, independent of Core auth."""

    READY = "ready"
    CREDENTIAL_MISSING = "side_route_credential_missing"
    LEASE_EXPIRED = "lease_expired"
    ALLOWANCE_EXHAUSTED = "allowance_exhausted"
    PRINCIPAL_CHANGED = "principal_changed"
    PAID_OPT_IN_CONFLICT = "paid_opt_in_conflict"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class SideRouteAuthHealth:
    """Typed health diagnostic for Inkling Free side roles."""

    provider: str
    roles: tuple[str, ...]
    state: RouteAuthState
    ready: bool
    code: str | None
    actionable_hint: str | None
    paid_opt_in: bool
    recoverable_free_enrollment: bool
    retryable: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "roles": list(self.roles),
            "state": self.state.value,
            "ready": self.ready,
            "code": self.code,
            "actionable_hint": self.actionable_hint,
            "paid_opt_in": self.paid_opt_in,
            "recoverable_free_enrollment": self.recoverable_free_enrollment,
            "retryable": self.retryable,
        }


@dataclass(frozen=True, slots=True)
class DualRouteAuthHealth:
    """Separates Core provider auth health from Inkling Free side-route health."""

    core_provider: str
    core_ready: bool
    core_state: str
    side_route: SideRouteAuthHealth

    @property
    def side_route_broken_despite_core_ready(self) -> bool:
        return self.core_ready and not self.side_route.ready

    def to_dict(self) -> dict[str, object]:
        return {
            "core_provider": self.core_provider,
            "core_ready": self.core_ready,
            "core_state": self.core_state,
            "side_route": self.side_route.to_dict(),
            "side_route_broken_despite_core_ready": self.side_route_broken_despite_core_ready,
        }


class SideRouteAuthLatch:
    """Prevents silent failure loops when side-route credentials are definitely missing.

    Latches a ``side_route_credential_missing`` refusal against the observed credential
    store fingerprint and unlatches automatically as soon as the credential file or OAuth
    status changes (for example after ``/login synth``).
    """

    def __init__(self) -> None:
        self._fingerprint: tuple[object, ...] | None = None
        self._code: str | None = None
        self._reason_category: str | None = None
        self._request_id: str | None = None
        self._suppressed_retries: int = 0

    @property
    def latched(self) -> bool:
        return self._code is not None

    @property
    def suppressed_retries(self) -> int:
        return self._suppressed_retries

    def reset(self) -> None:
        self._fingerprint = None
        self._code = None
        self._reason_category = None
        self._request_id = None
        self._suppressed_retries = 0

    def check(self, fingerprint: tuple[object, ...]) -> None:
        if self._code is None:
            return
        if self._fingerprint != fingerprint:
            self.reset()
            return
        self._suppressed_retries += 1
        raise AdapterError(
            self._code,
            uncertain=False,
            reason_category=self._reason_category,
            request_id=self._request_id,
        )

    def record_missing(
        self,
        fingerprint: tuple[object, ...],
        code: str,
        *,
        reason_category: str | None = None,
        request_id: str | None = None,
    ) -> None:
        self._fingerprint = fingerprint
        self._code = code
        self._reason_category = reason_category
        self._request_id = request_id
        self._suppressed_retries = 0


_DEFAULT_AUTH_LATCH = SideRouteAuthLatch()


def reset_side_route_auth_latch() -> None:
    """Reset the process-wide side-route missing-credential latch."""
    _DEFAULT_AUTH_LATCH.reset()


def _credential_store_fingerprint() -> tuple[object, ...]:
    """Snapshot the local credential store state without network calls."""
    try:
        sdk = account.authority()
        token_path = sdk.token_path()
    except Exception:
        return ("authority_unavailable", None, None, None)
    try:
        info = os.stat(token_path)
        file_sig: tuple[object, ...] = (True, info.st_mtime_ns, info.st_size)
    except OSError:
        file_sig = (False, None, None)
    status_sig: tuple[object, ...] = (None, None)
    status_fn = getattr(sdk, "status", None)
    if callable(status_fn):
        try:
            st = status_fn()
            status_sig = (getattr(st, "source", None), bool(getattr(st, "authenticated", False)))
        except Exception:
            status_sig = ("status_error", False)
    try:
        record, consent = enrollment.own_record()
        record_sig = (
            record is not None,
            getattr(record, "expires_at", None),
            bool(consent.get("paid_opt_in")) if isinstance(consent, Mapping) else None,
            consent.get("funding_authority") if isinstance(consent, Mapping) else None,
        )
    except AdapterError as error:
        record_sig = ("error", error.code, None, None)
    return (str(token_path), file_sig, status_sig, record_sig)


def _side_missing_error(error: AdapterError) -> AdapterError:
    if error.kind.base == "side_route_credential_missing":
        return error
    detail = error.kind.base
    if error.kind.detail:
        detail = f"{detail}_{error.kind.detail}"
    wrapped = AdapterError(
        AdapterCode("side_route_credential_missing", detail),
        uncertain=False,
        reason_category=error.reason_category,
        request_id=error.request_id,
    )
    wrapped.__cause__ = error
    return wrapped


def check_side_eligibility(base: str, bearer: str, *, query=api) -> dict[str, object]:
    """Read-only Core side-session eligibility projection (never mints a lease or enrolls cohorts)."""
    body, headers = query(
        base.rstrip("/") + _SIDE_ELIGIBILITY_ROUTE,
        bearer,
        method="GET",
        typed_core_errors=True,
    )
    return parse_eligibility_payload(body, headers, expected_kind="covered_side")


def _invalidate_stale_side_cache(path: Path) -> None:
    """Clear a cached side lease on credential failure while preserving active pauses."""
    try:
        state = _read(path)
    except AdapterError:
        path.unlink(missing_ok=True)
        return
    if state is None:
        return
    if state["paused_until"] > time.time():
        return
    if state["lease"] is not None:
        state["lease"] = None
        try:
            _save(path, state)
        except OSError:
            path.unlink(missing_ok=True)


def diagnose_side_route_health(
    *,
    core_provider: str = "chatgpt-subscription",
    core_authenticated: bool = True,
    side_roles: tuple[str, ...] = DEFAULT_SIDE_ROLES,
    now: float | None = None,
) -> DualRouteAuthHealth:
    """Inspect Core and Inkling Free side-route auth health independently (no network calls).

    An authenticated Core (for example ChatGPT subscription) never masks a missing or broken
    Inkling Free side-route credential for ``manager``, ``visualizer``, or ``advisor``.
    """
    current_now = time.time() if now is None else now
    roles = tuple(side_roles)
    core_state = "Connected" if core_authenticated else "Signed out"

    def _build(side: SideRouteAuthHealth) -> DualRouteAuthHealth:
        return DualRouteAuthHealth(
            core_provider=core_provider,
            core_ready=bool(core_authenticated),
            core_state=core_state,
            side_route=side,
        )

    try:
        sdk = account.authority()
    except Exception:
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.CREDENTIAL_MISSING,
                ready=False,
                code="side_route_credential_missing:sdk_unavailable",
                actionable_hint=_SIDE_SIGN_IN_HINT,
                paid_opt_in=False,
                recoverable_free_enrollment=False,
                retryable=False,
            )
        )

    customer_key = beta_env("SYNTH_CODE_CUSTOMER_KEY")
    status_fn = getattr(sdk, "status", None)
    auth_status = status_fn() if callable(status_fn) else None
    oauth_ready = (
        auth_status is not None
        and getattr(auth_status, "source", None) == "oauth"
        and bool(getattr(auth_status, "authenticated", False))
        and not customer_key
    )

    try:
        record, consent = enrollment.own_record()
    except AdapterError as error:
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.UNAVAILABLE,
                ready=False,
                code=error.code,
                actionable_hint=_SIDE_SIGN_IN_HINT,
                paid_opt_in=False,
                recoverable_free_enrollment=False,
                retryable=False,
            )
        )

    if isinstance(consent, Mapping) and consent.get("paid_opt_in") is True:
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.PAID_OPT_IN_CONFLICT,
                ready=False,
                code="side_route_paid_opt_in_refused",
                actionable_hint="Side-route recovery requires free-only enrollment (paid_opt_in=False); run /login synth.",
                paid_opt_in=True,
                recoverable_free_enrollment=False,
                retryable=False,
            )
        )

    side_path = sdk.token_path().with_name(_FILENAME)
    try:
        cached = _read(side_path)
    except AdapterError as error:
        cached = None
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.UNAVAILABLE,
                ready=False,
                code=error.code,
                actionable_hint=_SIDE_SIGN_IN_HINT,
                paid_opt_in=False,
                recoverable_free_enrollment=False,
                retryable=False,
            )
        )

    if cached is not None and current_now < cached["paused_until"]:
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.ALLOWANCE_EXHAUSTED,
                ready=False,
                code=_EXHAUSTED,
                actionable_hint="Side-route free allowance is temporarily paused; wait for reset or run /login synth.",
                paid_opt_in=False,
                recoverable_free_enrollment=False,
                retryable=False,
            )
        )

    if not oauth_ready:
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.CREDENTIAL_MISSING,
                ready=False,
                code="side_route_credential_missing",
                actionable_hint=_SIDE_SIGN_IN_HINT,
                paid_opt_in=False,
                recoverable_free_enrollment=False,
                retryable=False,
            )
        )

    if record is None:
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.LEASE_EXPIRED,
                ready=False,
                code="shoal_inference_grant_required",
                actionable_hint="Free side-route lease is missing and can be re-enrolled via free-only enrollment.",
                paid_opt_in=False,
                recoverable_free_enrollment=True,
                retryable=True,
            )
        )

    expires_at = getattr(record, "expires_at", None)
    if type(expires_at) in (int, float) and expires_at <= current_now:
        recoverable = enrollment.is_server_free(consent) and consent.get("paid_opt_in") is False
        return _build(
            SideRouteAuthHealth(
                provider=INKLING,
                roles=roles,
                state=RouteAuthState.LEASE_EXPIRED,
                ready=False,
                code="shoal_session_expired",
                actionable_hint=(
                    "Free side-route lease expired and can be re-enrolled via free-only enrollment."
                    if recoverable
                    else _SIDE_SIGN_IN_HINT
                ),
                paid_opt_in=False,
                recoverable_free_enrollment=recoverable,
                retryable=recoverable,
            )
        )

    return _build(
        SideRouteAuthHealth(
            provider=INKLING,
            roles=roles,
            state=RouteAuthState.READY,
            ready=True,
            code=None,
            actionable_hint=None,
            paid_opt_in=False,
            recoverable_free_enrollment=False,
            retryable=False,
        )
    )


def _refuse(code):
    raise AdapterError(code, uncertain=False)


def _valid_hex(value, size):
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) is not None


def _read(path: Path) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AdapterError("side_session_state_unreadable", uncertain=False) from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        maximum = LIMITS.runtime_registry_credential_bytes_max
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            _refuse("side_session_state_not_private")
        raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            _refuse("side_session_state_invalid")
    try:
        row = json.loads(raw)
    except ValueError:
        raise AdapterError("side_session_state_invalid", uncertain=False) from None
    if (
        not isinstance(row, dict)
        or row.keys() != {"schema", "principal", "request_id", "lease", "paused_until"}
        or row["schema"] != _SESSION_SCHEMA
        or not _valid_hex(row["principal"], 64)
        or not _valid_hex(row["request_id"], 32)
        or type(row["paused_until"]) not in (int, float)
        or not math.isfinite(row["paused_until"])
        or row["paused_until"] < 0
        or (row["lease"] is not None and not isinstance(row["lease"], dict))
        or (row["lease"] is not None and row["paused_until"] != 0)
    ):
        _refuse("side_session_state_invalid")
    return row


def _lease_expiry(lease: Mapping, cap: int, now: float) -> float:
    try:
        expiry = enrollment.seconds(lease["expires_at"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise AdapterError("side_session_unconfirmed", uncertain=False) from None
    token, scope, granted = lease.get("session_token"), lease.get("budget_scope_id"), lease.get("ceiling_micros")
    if (
        not isinstance(token, str) or not token or not token.isascii()
        or any(ord(char) < 33 or ord(char) > 126 for char in token)
        or not isinstance(scope, str) or not scope.strip()
        or type(granted) is not int or not 1 <= granted <= cap
        or not math.isfinite(expiry) or expiry > now + _MAX_SESSION_SECONDS
    ):
        _refuse("side_session_unconfirmed")
    return expiry


def forget_side_lease(credential_path: Path) -> None:
    credential_path.with_name(_FILENAME).unlink(missing_ok=True)


def _save(path, state):
    atomic_write_json(path.parent, path.name, state, prefix="side_session")


def _sign_in_missing(error: AdapterError) -> bool:
    """Whether there is no usable sign-in. A renewal without an answer leaves the sign-in as it was."""
    return error.kind.base in _MISSING_CREDENTIAL_BASES and not sign_in_undecided(error.kind)


def _included_lease() -> tuple[str, dict]:
    """The main lease, included allowance only; takes no lock (the renewer may hold it)."""
    record, consent = enrollment.own_record()
    if record is None:
        raise AdapterError(AdapterCode("side_route_credential_missing", "grant_required"), uncertain=False)
    if consent.get("paid_opt_in") is True:
        _refuse("side_route_paid_opt_in_refused")
    try:
        base, bearer, binding = enrollment.scoped_identity()
    except AdapterError as error:
        if _sign_in_missing(error):
            raise _side_missing_error(error) from error
        raise
    return enrollment.verified_active(record, consent, base, bearer, binding, included_only=True)


@dataclass(frozen=True, slots=True)
class SideSeams:
    """What the side route calls outside itself; defaults resolve the live modules, tests inject fakes."""

    issue: Callable[..., tuple] = lambda *args, **kwargs: api(*args, **kwargs)
    lock: Callable[[], AbstractContextManager] = lambda: enrollment.changing_credentials(create=False)
    renewer: Callable[[], LeaseRenewer] = lambda: session_renewer()
    included_lease: Callable[[], tuple[str, dict]] = _included_lease
    latch: SideRouteAuthLatch | None = None


def active_side_credential(
    seams: SideSeams | None = None, *, force_refresh: bool = False, refused: str | None = None
) -> tuple[str, str]:
    """Use a private side lease, or the ordinary included lease after explicit ineligibility.

    The fallback reads the main lease through the session renewer with ``allow_paid_renewal=False``,
    so side-route recovery never touches paid opt-in (SYN-6704, SUB-581). It runs after the
    credential lock is released: renewal takes that lock itself, and holding it here would deadlock.
    """
    seams = seams or SideSeams()
    latch = seams.latch
    fingerprint = _credential_store_fingerprint() if latch is not None else None
    if latch is not None and fingerprint is not None:
        latch.check(fingerprint)
    try:
        with seams.lock():
            side = _side_lease(seams.issue, force_refresh=force_refresh, refused=refused)
        if side is not None:
            if latch is not None:
                latch.reset()
            return side
        token, meta = seams.renewer().credential(seams.included_lease, allow_paid_renewal=False)
        if latch is not None:
            latch.reset()
        return token, meta["binding"]["org_id"]
    except AdapterError as error:
        if _sign_in_missing(error):
            wrapped = _side_missing_error(error)
            if latch is not None:
                latch.record_missing(
                    _credential_store_fingerprint(),
                    wrapped.code,
                    reason_category=wrapped.reason_category,
                    request_id=wrapped.request_id,
                )
            if wrapped is not error:
                raise wrapped from error
        raise


def recover_side_route_credential(
    seams: SideSeams | None = None, *, force_refresh: bool = True, refused: str | None = None
) -> tuple[str, str]:
    """Recover a side-route Shoal credential via free-only enrollment with non-looping latching.

    Explicitly re-checks free-only enrollment without touching paid opt-in (``paid_opt_in=False``)
    and latches definite ``side_route_credential_missing`` failures against the credential store
    fingerprint so broken side routes fail fast with actionable diagnostics instead of looping.
    """
    base_seams = seams or SideSeams()
    if base_seams.latch is None:
        base_seams = SideSeams(
            issue=base_seams.issue,
            lock=base_seams.lock,
            renewer=base_seams.renewer,
            included_lease=base_seams.included_lease,
            latch=_DEFAULT_AUTH_LATCH,
        )
    return active_side_credential(base_seams, force_refresh=force_refresh, refused=refused)


def existing_side_credential() -> tuple[str, str]:
    """Read-only reconciliation. No renewal, fallback, reservation, or request ID creation."""
    with enrollment.changing_credentials(create=False):
        existing = _side_lease(None)
    if existing is None:
        _refuse("side_session_unavailable")
    return existing


def _principals(binding: Mapping[str, object], funding: object) -> tuple[str, str]:
    """The names of BINDING's person: the present one, and the one that 0.0.7 made of one sign-in of theirs."""
    return tuple(
        hashlib.sha256(json.dumps([who, funding], sort_keys=True).encode()).hexdigest()
        for who in (enrollment.person(binding), dict(binding))
    )


def _worker_name(principal: str) -> str:
    return principal[:32]


def worker_principals() -> tuple[str, str]:
    """Pin a delegated session to the signed-in Free identity without obtaining a token.

    Two names, the present one first: a session that 0.0.7 began goes on under the second.
    """
    record, consent = enrollment.own_record()
    if (record is None or not enrollment.is_server_free(consent) or consent.get("paid_opt_in") is not False
            or not isinstance(consent.get("binding"), dict) or not consent["binding"].get("org_id")):
        _refuse("manager_free_required")
    present, former = _principals(consent["binding"], enrollment.FundingAuthority.SYNTH_FREE)
    return _worker_name(present), _worker_name(former)


def worker_endpoint(principal: str, *, refused: str | None = None) -> tuple[str, str, str, bool]:
    """Resolve again under the credential lock. Neither paid nor supplied grants qualify.

    REFUSED is a lease that Shoal no longer takes; it is replaced once.
    """
    with enrollment.changing_credentials(create=False):
        if principal not in worker_principals():
            _refuse("manager_account_changed")
        route = _side_lease(api, worker=principal, refused=refused)
        if route is None:
            _refuse("manager_free_required")
        return enrollment.SHOAL, route[0], route[1], False


def _side_lease(
    issue, *, worker: str | None = None, force_refresh: bool = False, refused: str | None = None
) -> tuple[str, str] | None:
    """Under the credential lock: the side lease, or None after explicit ineligibility.

    REFUSED is replaced only while it is still the stored lease: another agent may have done it.
    """
    path: Path | None = None
    try:
        path = account.authority().token_path().with_name(_FILENAME)
    except Exception:
        path = None

    try:
        if issue is not None and worker is None:
            record, consent = enrollment.recover_free_inference_record(now=time.time())
        else:
            record, consent = enrollment.own_record()
        if record is None:
            _refuse("shoal_inference_grant_required")
        base, bearer, binding = enrollment.scoped_identity()
    except AdapterError as error:
        if worker is None and _sign_in_missing(error):
            if path is not None:
                _invalidate_stale_side_cache(path)
            wrapped = _side_missing_error(error)
            if wrapped is not error:
                raise wrapped from error
        raise

    if not enrollment.same_person(consent.get("binding"), binding):
        _refuse("inference_principal_changed")
    server_free = enrollment.is_server_free(consent)
    cap = consent.get("ceiling_micros")
    if not server_free and (type(cap) is not int or not 1 <= cap <= 1_000_000):
        _refuse("invalid_inference_ceiling")
    if path is None:
        path = account.authority().token_path().with_name(_FILENAME)
    funding = enrollment.FundingAuthority.SYNTH_FREE if server_free else cap
    # The lease of CONSENT is the same person's, so what either binding proves holds.
    names = {*_principals(binding, funding), *_principals(consent["binding"], funding)}
    principal = _principals(binding, funding)[0]

    if worker is not None and (not server_free or consent.get("paid_opt_in") is not False
                               or worker not in {_worker_name(principal) for principal in names}):
        _refuse("manager_account_changed")

    def expiry_for(lease: Mapping, now: float) -> float:
        if server_free:
            return enrollment.free_lease_expiry(lease, now)
        return _lease_expiry(lease, cap, now)
    state = _read(path)
    now = time.time()
    stored = None if state is None or state["lease"] is None else state["lease"]["session_token"]
    force_refresh = force_refresh or (refused is not None and stored == refused)
    if state is not None and state["principal"] in names:
        if now < state["paused_until"]:
            raise AdapterError(
                AdapterCode(_EXHAUSTED, status=429),
                uncertain=False,
                reason_category="wait_for_reset",
            )
        if not force_refresh and state["lease"] is not None and now < expiry_for(state["lease"], now):
            return state["lease"]["session_token"], binding["org_id"]
    if issue is None:
        return None
    if state is None or state["principal"] not in names or state["lease"] is not None or force_refresh:
        state = {
            "schema": _SESSION_SCHEMA, "principal": principal,
            "request_id": uuid.uuid4().hex, "lease": None, "paused_until": 0,
        }
        _save(path, state)
    headers = None
    try:
        if server_free:
            lease = enrollment.request_free_session(base, bearer, state["request_id"], issue=issue)
        else:
            lease, headers = issue(
                base + _SIDE_SESSION_ROUTE, bearer,
                payload={"request_id": state["request_id"], "ceiling_micros": cap},
                typed_core_errors=True,
            )
    except AdapterError as error:
        if error.kind.status == 401 and error.kind.base in EXPIRED_SESSION_CODES:
            path.unlink(missing_ok=True)
        if not server_free and (error.kind.status, error.kind.base) == (403, "shoal_side_session_unavailable"):
            return None
        if (error.kind.status, error.kind.base) == (429, _EXHAUSTED):
            delay = error.retry_after
            if delay is not None and re.fullmatch(r"[0-9]{1,6}", delay):
                seconds = int(delay)
                if 1 <= seconds <= _MAX_PAUSE_SECONDS:
                    state["paused_until"] = time.time() + seconds
                    _save(path, state)
        raise
    now = time.time()
    if not isinstance(lease, dict):
        raise AdapterError(
            "side_session_unconfirmed",
            uncertain=False,
            request_id=extract_request_id(headers),
        )
    expiry = expiry_for(lease, now)
    # A delayed idempotent replay may return an expired but valid issuance.
    # Record its outcome before any later adapter can start a new issuance.
    keys = ("session_token", "budget_scope_id", "ceiling_micros", "expires_at")
    state.update(lease={key: lease[key] for key in keys}, paused_until=0)
    _save(path, state)
    if expiry <= now:
        _refuse("side_session_expired")
    return lease["session_token"], binding["org_id"]
