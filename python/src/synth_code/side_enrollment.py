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
from pathlib import Path

from . import account, enrollment
from .account_http import AdapterCode, AdapterError, api
from .lease_renewal import LeaseRenewer, session_renewer
from .limits import LIMITS
from .side_model_bindings import atomic_write_json

__all__ = ["active_side_credential", "forget_side_lease"]

_FILENAME = "synth-code-side-session.json"
_SESSION_SCHEMA = 1
_MAX_SESSION_SECONDS = LIMITS.side_session_lifetime_seconds_max
_MAX_PAUSE_SECONDS = LIMITS.side_session_retry_seconds_max
_EXHAUSTED = "weekly_allowance_exhausted"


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


def _included_lease() -> tuple[str, dict]:
    """The main lease, included allowance only; takes no lock (the renewer may hold it)."""
    record, consent = enrollment.own_record()
    if record is None:
        _refuse("shoal_inference_grant_required")
    base, bearer, binding = enrollment.scoped_identity()
    return enrollment.verified_active(record, consent, base, bearer, binding, included_only=True)


@dataclass(frozen=True, slots=True)
class SideSeams:
    """What the side route calls outside itself; defaults resolve the live modules, tests inject fakes."""

    issue: Callable[..., tuple] = lambda *args, **kwargs: api(*args, **kwargs)
    lock: Callable[[], AbstractContextManager] = lambda: enrollment.changing_credentials(create=False)
    renewer: Callable[[], LeaseRenewer] = lambda: session_renewer()
    included_lease: Callable[[], tuple[str, dict]] = _included_lease


def active_side_credential(seams: SideSeams | None = None) -> tuple[str, str]:
    """Use a private side lease, or the ordinary included lease after explicit ineligibility.

    The fallback reads the main lease through the session renewer, so it renews near expiry
    like any inference call (SYN-6704). It runs after the credential lock is released:
    renewal takes that lock itself, and holding it here would deadlock.
    """
    seams = seams or SideSeams()
    with seams.lock():
        side = _side_lease(seams.issue)
    if side is not None:
        return side
    token, meta = seams.renewer().credential(seams.included_lease)
    return token, meta["binding"]["org_id"]


def _side_lease(issue) -> tuple[str, str] | None:
    """Under the credential lock: the side lease, or None after explicit ineligibility."""
    record, consent = enrollment.own_record()
    if record is None:
        _refuse("shoal_inference_grant_required")
    base, bearer, binding = enrollment.scoped_identity()
    if consent.get("binding") != binding:
        _refuse("inference_principal_changed")
    server_free = enrollment.is_server_free(consent)
    cap = consent.get("ceiling_micros")
    if not server_free and (type(cap) is not int or not 1 <= cap <= 1_000_000):
        _refuse("invalid_inference_ceiling")
    path = account.authority().token_path().with_name(_FILENAME)
    funding = enrollment.FundingAuthority.SYNTH_FREE if server_free else cap
    principal = hashlib.sha256(json.dumps([binding, funding], sort_keys=True).encode()).hexdigest()

    def expiry_for(lease: Mapping, now: float) -> float:
        if server_free:
            return enrollment.free_lease_expiry(lease, now)
        return _lease_expiry(lease, cap, now)
    state = _read(path)
    now = time.time()
    if state is not None and state["principal"] == principal:
        if now < state["paused_until"]:
            raise AdapterError(AdapterCode(_EXHAUSTED, status=429), uncertain=False)
        if state["lease"] is not None and now < expiry_for(state["lease"], now):
            return state["lease"]["session_token"], binding["org_id"]
    if state is None or state["principal"] != principal or state["lease"] is not None:
        state = {
            "schema": _SESSION_SCHEMA, "principal": principal,
            "request_id": uuid.uuid4().hex, "lease": None, "paused_until": 0,
        }
        _save(path, state)
    try:
        if server_free:
            lease = enrollment.request_free_session(base, bearer, state["request_id"], issue=issue)
        else:
            lease, _ = issue(
                base + "/v1/synth-code/inference/side-session", bearer,
                payload={"request_id": state["request_id"], "ceiling_micros": cap},
                typed_core_errors=True,
            )
    except AdapterError as error:
        if server_free and (error.kind.status, error.kind.base) == (401, "shoal_session_expired"):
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
        _refuse("side_session_unconfirmed")
    expiry = expiry_for(lease, now)
    # A delayed idempotent replay may return an expired but valid issuance.
    # Record its outcome before any later adapter can start a new issuance.
    keys = ("session_token", "budget_scope_id", "ceiling_micros", "expires_at")
    state.update(lease={key: lease[key] for key in keys}, paused_until=0)
    _save(path, state)
    if expiry <= now:
        _refuse("side_session_expired")
    return lease["session_token"], binding["org_id"]
