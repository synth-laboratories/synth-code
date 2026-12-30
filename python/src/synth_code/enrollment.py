"""Bind explicit browser consent to one expiring Shoal budget in the public SDK store."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import time
import uuid
from collections.abc import Iterator, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

from . import account
from .account_http import (
    INKLING,
    SERVICE_HTTP,
    AdapterCode,
    AdapterError,
    api,
    extract_request_id,
    parse_eligibility_payload,
    sign_in_error,
)
from .edition import beta_env
from .limits import LIMITS
from .shoal import EXPIRED_SESSION_CODES
from .side_model_bindings import atomic_write_json
from .synth_authority import AuthorityRefusal, AuthorityRefused, credential_file_lock

SHOAL = "https://shoal.usesynth.ai"
MARKER = "synth-code-shoal-v1/"
_FREE_SESSION_ROUTE = "/v1/synth-code/inference/free-session"
_FREE_ELIGIBILITY_ROUTE = "/v1/synth-code/inference/free-session/eligibility"
_FREE_REQUEST_FILENAME = "synth-code-free-session-pending.json"
_PAID_REQUEST_FILENAME = "synth-code-paid-session-pending.json"
_PERSON = ("origin", "org_id", "user_id")


class FundingAuthority(StrEnum):
    SYNTH_FREE = "synth_free"


def is_server_free(lease: Mapping[str, object]) -> bool:
    return lease.get("funding_authority") == FundingAuthority.SYNTH_FREE


def refuse(code: str) -> NoReturn:
    raise AdapterError(code, uncertain=False)


@contextlib.contextmanager
def changing_credentials(*, create: bool = True) -> Iterator[None]:
    try:
        with credential_file_lock(account.authority().token_path(), create=create):
            yield
    except AuthorityRefused as error:
        if error.code not in (
            AuthorityRefusal.CREDENTIAL_STORE_BUSY,
            AuthorityRefusal.CREDENTIAL_LOCK_UNSAFE,
            AuthorityRefusal.CREDENTIAL_LOCK_UNAVAILABLE,
        ):
            raise
        raise AdapterError(error.code.value, uncertain=False) from error


def scoped_identity(*, sdk=None):
    explicit_sdk = sdk is not None
    sdk = sdk if explicit_sdk else account.authority()
    status = sdk.status()
    if status.source != "oauth" or beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        refuse("interactive_account_grant_required")
    base = status.base_url
    if base != account.PRODUCTION or sdk.oauth_base(base) != sdk.DEFAULT_OAUTH_BASE_URL:
        refuse("inference_origin_unpaired")
    if explicit_sdk:
        try:
            credential_origin, bearer = sdk.credentials()
        except AuthorityRefused as error:
            raise sign_in_error(error) from error
        if not bearer:
            refuse("customer_grant_required")
    else:
        credential_origin, bearer = account.customer()
    # The stored credential must belong to the origin the SDK reported, or the
    # inference lease would bind one account's grant to another's origin.
    if credential_origin != base:
        refuse("inference_origin_unpaired")
    return base, bearer, verify_scoped_identity(base, bearer)


def verify_scoped_identity(
    base: str, bearer: str, *, typed_core_errors: bool = False,
) -> dict[str, str]:
    """Read the inference principal for a caller's already resolved OAuth bearer."""
    options = {"typed_core_errors": True} if typed_core_errors else {}
    facts, _ = api(base + "/v1/hillclimb/auth/whoami", bearer, **options)
    if (
        facts.get("credential_kind") != "oauth"
        or facts.get("credential_purpose") != "oauth"
        or not {"swarms:run", "synth:action"}.intersection(facts.get("scopes", []))
    ):
        refuse("inference_consent_required")
    return _binding(base, facts)


def signed_in(base: str, bearer: str) -> dict[str, str]:
    """Whose sign-in BEARER is, whatever it allows."""
    return _binding(base, api(base + "/v1/hillclimb/auth/whoami", bearer)[0])


def _binding(base: str, facts: Mapping[str, object]) -> dict[str, str]:
    org = facts.get("org_id")
    if not all(
        isinstance(facts.get(k), str) and facts[k]
        for k in ("org_id", "user_id", "credential_id")
    ):
        refuse("inference_principal_unconfirmed")
    if beta_env("SYNTH_CODE_ORG", org) != org:
        refuse("account_org_mismatch")
    binding = {k: facts[k] for k in ("org_id", "user_id", "credential_id")}
    return {"origin": base, **binding}


def person(binding: Mapping[str, object]) -> dict[str, object]:
    """Who a binding is for: one person in one organization. A new sign-in changes only its credential."""
    return {name: binding.get(name) for name in _PERSON}


def same_person(one: Mapping[str, object] | None, other: Mapping[str, object]) -> bool:
    return bool(one and one.get("org_id")) and person(one) == person(other)


def seconds(value):
    d = datetime.fromisoformat(value)
    if d.tzinfo is None:
        refuse("inference_time_unconfirmed")
    return d.timestamp()


def money(obj):
    if not isinstance(obj, dict) or obj.get("currency") != "USD":
        refuse("inference_funding_unknown")
    try:
        amount = Decimal(obj["amount"])
        if not amount.is_finite():
            refuse("inference_funding_unknown")
        return amount * 1000000
    except (KeyError, InvalidOperation, TypeError, ValueError):
        refuse("inference_funding_unknown")


def check_funding(base, bearer, binding, cap, paid, *, reserved):
    funds, _ = api(base + "/v1/billing/balance", bearer)
    if funds.get("org_id") != binding["org_id"]:
        refuse("funding_org_mismatch")
    if not reserved and money(funds.get("available")) < cap:
        refuse("shoal_allowance_exhausted")
    if paid:
        return
    allowance = funds.get("included_allowance")
    if (
        funds.get("plan") != "free"
        or funds.get("payg_credits_active") is not False
        or not isinstance(allowance, dict)
        or any(
            money(funds.get(k)) != 0
            for k in (
                "purchased_credits",
                "promotional_credits",
                "operator_credits",
                "debt",
            )
        )
    ):
        refuse("included_funding_unconfirmed")
    # A hold already created for this lease counts in the organization's held amount.
    # Refuse near rollover so the admitted lease cannot span funding cycles.
    headroom = money(allowance.get("remaining")) - money(funds.get("held"))
    if headroom < (0 if reserved else cap) or money(allowance.get("remaining")) <= 0:
        refuse("shoal_allowance_exhausted")
    if seconds(allowance["reset_at"]) <= time.time() + (60 if reserved else 3660):
        refuse("included_allowance_reset_pending")


def inference_record():
    """Resolve a missing grant only for active inference under the credential lock."""
    record, consent = own_record()
    if record is not None:
        return record, consent
    status = account.authority().status()
    if (status.source != "oauth" or not status.authenticated
            or beta_env("SYNTH_CODE_CUSTOMER_KEY")):
        refuse("shoal_inference_grant_required")
    # enroll verifies origin, OAuth scopes and identity before issuing a free lease.
    enroll(None, False)
    record, consent = own_record()
    if record is None or not is_server_free(consent) or consent.get("paid_opt_in") is not False:
        refuse("inference_consent_conflict")
    return record, consent


def recover_free_inference_record(*, now: float | None = None):
    """Ensure a valid free-only Shoal record for side-route recovery without touching paid opt-in.

    Caller holds the credential lock. If a non-free (legacy or paid) record already exists,
    it is returned untouched so side-route recovery never mutates paid opt-in. If the stored
    record is absent or is an expired server-free lease, SDK OAuth status is re-checked and
    only free-only enrollment (``enroll(None, False, renew=...)``) is permitted.
    """
    current_now = time.time() if now is None else now
    record, consent = own_record()
    if record is not None:
        if not is_server_free(consent) or consent.get("paid_opt_in") is not False:
            return record, consent
        expires_at = getattr(record, "expires_at", None)
        if type(expires_at) not in (int, float) or expires_at > current_now:
            return record, consent
        status = account.authority().status()
        if (
            status.source != "oauth"
            or not status.authenticated
            or beta_env("SYNTH_CODE_CUSTOMER_KEY")
        ):
            raise AdapterError(
                AdapterCode("side_route_credential_missing", "oauth_signed_out"),
                uncertain=False,
            )
        enroll(None, False, renew=True)
        refreshed, refreshed_consent = own_record()
        if (
            refreshed is None
            or not is_server_free(refreshed_consent)
            or refreshed_consent.get("paid_opt_in") is not False
        ):
            refuse("inference_consent_conflict")
        return refreshed, refreshed_consent

    status = account.authority().status()
    if (
        status.source != "oauth"
        or not status.authenticated
        or beta_env("SYNTH_CODE_CUSTOMER_KEY")
    ):
        raise AdapterError(
            AdapterCode("side_route_credential_missing", "grant_required"),
            uncertain=False,
        )
    enroll(None, False)
    refreshed, refreshed_consent = own_record()
    if (
        refreshed is None
        or not is_server_free(refreshed_consent)
        or refreshed_consent.get("paid_opt_in") is not False
    ):
        refuse("inference_consent_conflict")
    return refreshed, refreshed_consent


def own_record(*, sdk=None):
    authority = sdk if sdk is not None else account.authority()
    return stored_lease(authority.read_tokens().get(SHOAL))


def stored_lease(record):
    """Read the issuer binding of an already loaded Shoal credential."""
    if record is None:
        return None, {}
    marker = record.client_id or ""
    if not marker.startswith(MARKER):
        refuse("shoal_credential_slot_occupied")
    return record, json.loads(marker[len(MARKER) :])


def has_valid_eligible_free_lease(*, now: float | None = None, sdk=None) -> bool:
    """Return True when a valid, unexpired, free-only Synth lease already exists locally."""
    current_now = time.time() if now is None else now
    try:
        authority = sdk if sdk is not None else account.authority()
        auth = authority.status()
        if not auth.authenticated or auth.source != "oauth" or beta_env("SYNTH_CODE_CUSTOMER_KEY"):
            return False
        record, meta = own_record() if sdk is None else own_record(sdk=authority)
    except Exception:  # noqa: BLE001 - no readable sign-in, no lease; the sign-in that follows names the cause
        return False
    if record is None:
        return False
    expires_at = getattr(record, "expires_at", None)
    if type(expires_at) not in (int, float) or expires_at <= current_now:
        return False
    if not is_server_free(meta) or meta.get("paid_opt_in") is not False:
        return False
    binding = meta.get("binding")
    if isinstance(binding, Mapping):
        pending = authority.token_path().with_name(_FREE_REQUEST_FILENAME)
        recipient = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        try:
            pending_id = _read_pending_request(pending, recipient)
        except AdapterError:
            return False
        if pending_id is not None and pending_id != meta.get("free_session_request_id"):
            return False
    return True


def canonical_key_uuid(raw_key_id):
    if not isinstance(raw_key_id, str) or not raw_key_id:
        return None
    try:
        parsed = uuid.UUID(raw_key_id)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == raw_key_id.lower() else None


def revoke_parent_key(base, bearer, raw_key_id):
    key_uuid = canonical_key_uuid(raw_key_id)
    if not base or not bearer or not key_uuid:
        return "expires_independently"
    try:
        api(
            f"{base.rstrip('/')}/v1/hillclimb/auth/checkout-key/{key_uuid}",
            bearer,
            method="DELETE",
        )
        return "revoked"
    except AdapterError as error:
        if error.uncertain:
            return "uncertain"
        return "expires_independently"


def forget(*, base=None, bearer=None, sdk=None):
    from .side_enrollment import forget_side_lease

    authority = sdk if sdk is not None else account.authority()
    for name in (_FREE_REQUEST_FILENAME, _PAID_REQUEST_FILENAME):
        authority.token_path().with_name(name).unlink(missing_ok=True)
    records = authority.read_tokens()
    record = records.get(SHOAL)
    if record and (record.client_id or "").startswith(MARKER):
        meta = json.loads(record.client_id[len(MARKER) :])
        del records[SHOAL]
        authority.save_tokens(records)
        forget_side_lease(authority.token_path())
        revocation = (
            "awaiting_oauth_revocation"
            if is_server_free(meta)
            else revoke_parent_key(base, bearer, meta.get("parent_key_id"))
        )
        return {
            "local": "removed",
            "remote_expires_at": record.expires_at,
            "remote_revocation": revocation,
        }
    forget_side_lease(authority.token_path())
    return {"local": "absent"}


def enroll(cap: int | None, paid: bool, *, renew: bool = False, sdk=None):
    if cap is None and not paid:
        return _enroll_server_free(renew=renew) if sdk is None else _enroll_server_free(renew=renew, sdk=sdk)
    if type(cap) is not int or not 1 <= cap <= 1000000:
        refuse("invalid_inference_ceiling")
    base, bearer, binding = scoped_identity() if sdk is None else scoped_identity(sdk=sdk)
    record, old = own_record() if sdk is None else own_record(sdk=sdk)
    if renew and not same_person(old.get("binding"), binding):
        # The paid session was allowed by another account, and only for itself.
        refuse("inference_principal_changed")
    if (
        not renew
        and record is not None
        and record.expires_at > time.time()
        and same_person(old.get("binding"), binding)
    ):
        if is_server_free(old) or old["ceiling_micros"] != cap or old["paid_opt_in"] != paid:
            refuse("inference_consent_conflict")
        try:
            return (active() if sdk is None else active(sdk=sdk))[1]
        except AdapterError as error:
            if not (
                error.kind.base in EXPIRED_SESSION_CODES
                or (error.kind.base == SERVICE_HTTP and error.kind.status in (401, 403))
            ):
                raise
    authority = sdk if sdk is not None else account.authority()
    pending = authority.token_path().with_name(_PAID_REQUEST_FILENAME)
    recipient = hashlib.sha256(json.dumps([binding, cap, paid], sort_keys=True).encode()).hexdigest()
    request_id = _read_pending_request(pending, recipient) if _is_recent(pending) else None
    asked_before = request_id is not None
    # A session whose answer was lost may hold its ceiling already.
    check_funding(base, bearer, binding, cap, paid, reserved=asked_before)
    if old.get("parent_key_id"):
        revoke_parent_key(base, bearer, old["parent_key_id"])
    try:
        if request_id is None:
            request_id = _new_request(pending, recipient)
        try:
            meta, token, expiry = _issue_paid(base, bearer, binding, cap, paid, request_id)
        except AdapterError as error:
            if not asked_before or not _is_answer(error):
                raise
            # Synth does not give the answer to that request again.
            meta, token, expiry = _issue_paid(base, bearer, binding, cap, paid, _new_request(pending, recipient))
    except AdapterError as error:
        if _is_answer(error):
            pending.unlink(missing_ok=True)
        raise
    pending.unlink(missing_ok=True)
    records = authority.read_tokens()
    if records.get(SHOAL) != record:
        refuse("shoal_credential_changed")
    records[SHOAL] = {
        "client_id": MARKER + json.dumps(meta, sort_keys=True),
        "access_token": token,
        "expires_at": expiry,
    }
    authority.save_tokens(records)
    return (active() if sdk is None else active(sdk=sdk))[1]


def _issue_paid(
    base: str, bearer: str, binding: Mapping[str, str], cap: int, paid: bool, request_id: str
) -> tuple[dict[str, object], str, float]:
    """A session of ceiling CAP: what is saved with it, its token and its end.

    REQUEST_ID stands for one session. It is sent again until there is a clear answer, so that an
    outage does not leave sessions behind, each of which holds its ceiling until it ends.
    """
    whole = str(uuid.UUID(request_id))
    try:
        parent, _ = api(
            base + "/v1/hillclimb/auth/checkout-key",
            bearer,
            key=whole,
            payload={
                "label": "Synth Code Inkling",
                "request_id": whole,
                "ttl_days": 1,
            },
            typed_core_errors=True,
        )
    except AdapterError as error:
        # A definite 404 means this deployment has no checkout route, not a lost key.
        if error.kind == AdapterCode(SERVICE_HTTP, status=404) and not error.uncertain:
            raise AdapterError(
                "inference_checkout_unavailable",
                uncertain=False,
                reason_category=error.reason_category,
                request_id=error.request_id,
            ) from error
        raise
    if (
        parent.get("purpose") != "automation"
        or "swarms:run" not in parent.get("scopes", [])
        or any(parent.get(k) != binding[k] for k in ("org_id", "user_id"))
        or not parent.get("api_key")
        or not parent.get("key_id")
    ):
        refuse("checkout_authority_mismatch")
    lease, _ = api(
        SHOAL + "/v1/sessions",
        parent.pop("api_key"),
        payload={"request_id": request_id, "ceiling_micros": cap},
        typed_core_errors=True,
    )
    expiry = seconds(lease["expires_at"])
    if (
        lease.get("ceiling_micros") != cap
        or not lease.get("budget_scope_id")
        or not isinstance(lease.get("session_token"), str)
        or not lease["session_token"]
        or not time.time() < expiry <= time.time() + 3660
    ):
        refuse("shoal_lease_unconfirmed")
    meta = {
        "binding": binding,
        "budget_scope_id": lease["budget_scope_id"],
        "ceiling_micros": cap,
        "expires_at": lease["expires_at"],
        "paid_opt_in": paid,
        "parent_key_id": parent["key_id"],
    }
    return meta, lease["session_token"], expiry


def _is_answer(error: AdapterError) -> bool:
    """Whether Synth answered, so that the request of ERROR is over. A lost answer may still have opened a session."""
    from .account_check import AccountCheck

    return not error.uncertain and not AccountCheck.of(error.kind).passes


def _is_recent(pending: Path) -> bool:
    """Whether the session that PENDING asks for could still be open."""
    try:
        return time.time() - pending.stat().st_mtime < LIMITS.side_session_lifetime_seconds_max
    except FileNotFoundError:
        return False


def _new_request(pending: Path, recipient: str) -> str:
    request_id = uuid.uuid4().hex
    atomic_write_json(
        pending.parent, pending.name, {"recipient": recipient, "request_id": request_id}, prefix="session_pending",
    )
    return request_id


def _read_pending_request(path, recipient: str) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise AdapterError("free_session_pending_unreadable", uncertain=False) from error
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            refuse("free_session_pending_not_private")
        maximum = LIMITS.runtime_registry_credential_bytes_max
        data = stream.read(maximum + 1)
        if len(data) > maximum:
            refuse("free_session_pending_invalid")
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise AdapterError("free_session_pending_invalid", uncertain=False) from error
    if (
        not isinstance(payload, dict)
        or payload.keys() != {"recipient", "request_id"}
        or not isinstance(payload["recipient"], str)
        or re.fullmatch(r"[0-9a-f]{64}", payload["recipient"]) is None
        or not isinstance(payload["request_id"], str)
        or re.fullmatch(r"[0-9a-f]{32}", payload["request_id"]) is None
    ):
        refuse("free_session_pending_invalid")
    return payload["request_id"] if payload["recipient"] == recipient else None


def request_free_session(base: str, bearer: str, request_id: str, *, issue=api) -> dict:
    lease, headers = issue(
        base + _FREE_SESSION_ROUTE, bearer,
        payload={"request_id": request_id}, key=request_id, typed_core_errors=True,
    )
    if not isinstance(lease, dict):
        raise AdapterError(
            "shoal_lease_unconfirmed",
            uncertain=False,
            request_id=extract_request_id(headers),
        )
    return lease


def check_free_eligibility(base: str, bearer: str, *, query=api) -> dict[str, object]:
    """Read-only Core free-session eligibility projection (never mints a lease or reserves funds)."""
    body, headers = query(
        base.rstrip("/") + _FREE_ELIGIBILITY_ROUTE,
        bearer,
        method="GET",
        typed_core_errors=True,
    )
    return parse_eligibility_payload(body, headers, expected_kind="free_session")


def free_lease_expiry(lease: Mapping[str, object], now: float) -> float:
    expiration, cap, budget, token = (
        lease.get(key) for key in ("expires_at", "ceiling_micros", "budget_scope_id", "session_token")
    )
    if (
        not isinstance(expiration, str)
        or type(cap) is not int
        or cap <= 0
        or not isinstance(budget, str)
        or not budget.strip()
        or not isinstance(token, str)
        or not token
        or any(ord(char) < 33 or ord(char) > 126 for char in token)
    ):
        refuse("shoal_lease_unconfirmed")
    try:
        expiry = seconds(expiration)
    except (ValueError, OverflowError) as error:
        raise AdapterError("shoal_lease_unconfirmed", uncertain=False) from error
    if expiry > now + LIMITS.side_session_lifetime_seconds_max:
        refuse("shoal_lease_unconfirmed")
    return expiry


def renew_free_lease() -> dict:
    """Replace an existing Free lease under the credential lock."""
    return _enroll_server_free(renew=True, verify_serving=False)


def _enroll_server_free(*, renew: bool, verify_serving: bool = True, sdk=None):
    base, bearer, binding = scoped_identity() if sdk is None else scoped_identity(sdk=sdk)
    record, old = own_record() if sdk is None else own_record(sdk=sdk)
    if not verify_serving and (
        record is None or not is_server_free(old) or old.get("paid_opt_in") is not False
    ):
        refuse("inference_consent_conflict")
    authority = sdk if sdk is not None else account.authority()
    pending = authority.token_path().with_name(_FREE_REQUEST_FILENAME)
    recipient = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    request_id = _read_pending_request(pending, recipient)
    if (
        not renew and (request_id is None or request_id == old.get("free_session_request_id"))
        and record is not None and record.expires_at > time.time()
        and same_person(old.get("binding"), binding) and is_server_free(old)
    ):
        try:
            return verified_active(record, old, base, bearer, binding)[1]
        except AdapterError as error:
            if error.kind.base not in EXPIRED_SESSION_CODES:
                raise
    if request_id is None or request_id == old.get("free_session_request_id"):
        request_id = _new_request(pending, recipient)
    try:
        lease = request_free_session(base, bearer, request_id, issue=api)
    except AdapterError as error:
        if not error.uncertain and error.kind.status in (400, 401, 403, 404, 409, 422):
            pending.unlink(missing_ok=True)
        raise
    now = time.time()
    expiry = free_lease_expiry(lease, now)
    if expiry <= now:
        pending.unlink(missing_ok=True)
        refuse("shoal_session_expired")
    meta = {
        "binding": binding,
        "budget_scope_id": lease["budget_scope_id"],
        "ceiling_micros": lease["ceiling_micros"],
        "expires_at": lease["expires_at"],
        "paid_opt_in": False,
        "funding_authority": FundingAuthority.SYNTH_FREE,
        "free_session_request_id": request_id,
    }
    records = authority.read_tokens()
    if records.get(SHOAL) != record:
        refuse("shoal_credential_changed")
    records[SHOAL] = {
        "client_id": MARKER + json.dumps(meta, sort_keys=True),
        "access_token": lease["session_token"],
        "expires_at": expiry,
    }
    authority.save_tokens(records)
    pending.unlink(missing_ok=True)
    if old.get("parent_key_id") and same_person(old.get("binding"), binding):
        revoke_parent_key(base, bearer, old["parent_key_id"])
    # A later read verifies budget and serving. Its failure cannot undo issuance.
    return (active() if sdk is None else active(sdk=sdk))[1] if verify_serving else meta


def session_budget(record, meta):
    """Read and verify the leased budget, including an exhausted lease."""
    cap = meta["ceiling_micros"]
    budget, _ = api(SHOAL + "/v1/session-budget", record.access_token)
    if (
        budget.get("currency") != "USD"
        or budget.get("root_budget_scope_id") != meta["budget_scope_id"]
        or budget.get("ceiling_micros") != cap
        or type(budget.get("remaining_micros")) is not int
    ):
        refuse("shoal_session_budget_mismatch")
    return budget


def active(*, include_model_catalog: bool = False, sdk=None):
    record, meta = own_record() if sdk is None else own_record(sdk=sdk)
    if record is None:
        refuse("shoal_inference_grant_required")
    if record.expires_at <= time.time():
        refuse("shoal_session_expired")
    base, bearer, binding = scoped_identity() if sdk is None else scoped_identity(sdk=sdk)
    return verified_active(
        record, meta, base, bearer, binding, include_model_catalog=include_model_catalog,
    )


def catalog_rows(response: object) -> list[Mapping[str, object]]:
    rows = response.get("data") if isinstance(response, Mapping) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, Mapping) or not isinstance(row.get("id"), str) or not row["id"]
        for row in rows
    ):
        refuse("shoal_model_catalog_invalid")
    return rows


def eligible_model_ids(rows: list[Mapping[str, object]]) -> tuple[str, ...]:
    eligible = []
    for row in rows:
        model = row["id"]
        details = row.get("shoal")
        if not isinstance(model, str) or not isinstance(details, Mapping):
            continue
        availability = details.get("availability")
        if (
            details.get("qualified") is True
            and isinstance(availability, Mapping)
            and availability.get("state") == "available"
        ):
            eligible.append(model)
    return tuple(eligible)


def verified_active(
    record, meta, base, bearer, binding, *, included_only=False, include_model_catalog=False,
):
    if record.expires_at <= time.time():
        refuse("shoal_session_expired")
    if not same_person(meta.get("binding"), binding):
        refuse("inference_principal_changed")
    cap = meta["ceiling_micros"]
    if is_server_free(meta):
        if meta.get("paid_opt_in") is not False:
            refuse("inference_funding_unknown")
    else:
        check_funding(
            base, bearer, binding, cap, meta["paid_opt_in"] and not included_only, reserved=True,
        )
    budget = session_budget(record, meta)
    if not 0 < budget["remaining_micros"] <= cap:
        refuse("shoal_allowance_exhausted")
    models, _ = api(SHOAL + "/v1/models", record.access_token)
    rows = catalog_rows(models)
    if not any(row["id"] == INKLING for row in rows):
        refuse("inkling_unavailable")
    observed = {
        **meta,
        "remaining_micros": budget["remaining_micros"],
        "settled_micros": budget.get("settled_micros"),
        "model": INKLING,
    }
    if include_model_catalog:
        observed["eligible_model_ids"] = eligible_model_ids(rows)
    return record.access_token, observed
