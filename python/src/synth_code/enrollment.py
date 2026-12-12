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
from typing import NoReturn

from . import account
from .account_http import INKLING, SERVICE_HTTP, AdapterCode, AdapterError, api
from .edition import beta_env
from .limits import LIMITS
from .side_model_bindings import atomic_write_json
from .synth_authority import AuthorityRefusal, AuthorityRefused, credential_file_lock

SHOAL = "https://shoal.usesynth.ai"
MARKER = "synth-code-shoal-v1/"
_FREE_SESSION_ROUTE = "/v1/synth-code/inference/free-session"
_FREE_REQUEST_FILENAME = "synth-code-free-session-pending.json"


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


def scoped_identity():
    sdk = account.authority()
    if sdk.status().source != "oauth" or beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        refuse("interactive_account_grant_required")
    base = sdk.status().base_url
    if base != account.PRODUCTION or sdk.oauth_base(base) != sdk.DEFAULT_OAUTH_BASE_URL:
        refuse("inference_origin_unpaired")
    credential_origin, bearer = account.customer()
    # The stored credential must belong to the origin the SDK reported, or the
    # inference lease would bind one account's grant to another's origin.
    if credential_origin != base:
        refuse("inference_origin_unpaired")
    facts, _ = api(base + "/v1/hillclimb/auth/whoami", bearer)
    if (
        facts.get("credential_kind") != "oauth"
        or facts.get("credential_purpose") != "oauth"
        or not {"swarms:run", "synth:action"}.intersection(facts.get("scopes", []))
    ):
        refuse("inference_consent_required")
    org = facts.get("org_id")
    if not all(
        isinstance(facts.get(k), str) and facts[k]
        for k in ("org_id", "user_id", "credential_id")
    ):
        refuse("inference_principal_unconfirmed")
    if beta_env("SYNTH_CODE_ORG", org) != org:
        refuse("account_org_mismatch")
    binding = {k: facts[k] for k in ("org_id", "user_id", "credential_id")}
    return base, bearer, {"origin": base, **binding}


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


def own_record():
    record = account.authority().read_tokens().get(SHOAL)
    if record is None:
        return None, {}
    marker = record.client_id or ""
    if not marker.startswith(MARKER):
        refuse("shoal_credential_slot_occupied")
    return record, json.loads(marker[len(MARKER) :])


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


def forget(*, base=None, bearer=None):
    from .side_enrollment import forget_side_lease

    sdk = account.authority()
    sdk.token_path().with_name(_FREE_REQUEST_FILENAME).unlink(missing_ok=True)
    records = sdk.read_tokens()
    record = records.get(SHOAL)
    if record and (record.client_id or "").startswith(MARKER):
        meta = json.loads(record.client_id[len(MARKER) :])
        del records[SHOAL]
        sdk.save_tokens(records)
        forget_side_lease(sdk.token_path())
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
    forget_side_lease(sdk.token_path())
    return {"local": "absent"}


def enroll(cap: int | None, paid: bool, *, renew: bool = False):
    if cap is None and not paid:
        return _enroll_server_free(renew=renew)
    if type(cap) is not int or not 1 <= cap <= 1000000:
        refuse("invalid_inference_ceiling")
    base, bearer, binding = scoped_identity()
    record, old = own_record()
    if (
        not renew
        and record is not None
        and record.expires_at > time.time()
        and old.get("binding") == binding
    ):
        if is_server_free(old) or old["ceiling_micros"] != cap or old["paid_opt_in"] != paid:
            refuse("inference_consent_conflict")
        try:
            return active()[1]
        except AdapterError as error:
            if not (
                error.kind.base == "shoal_session_expired"
                or (error.kind.base == SERVICE_HTTP and error.kind.status in (401, 403))
            ):
                raise
    check_funding(base, bearer, binding, cap, paid, reserved=False)
    if old.get("parent_key_id"):
        revoke_parent_key(base, bearer, old["parent_key_id"])
    # Each fresh lease issuance uses a unique single-use request_id so re-enrollment
    # after a 1-hour Shoal expiry or logout succeeds within a 30-day OAuth grant.
    request_id = uuid.uuid4()
    try:
        parent, _ = api(
            base + "/v1/hillclimb/auth/checkout-key",
            bearer,
            key=str(request_id),
            payload={
                "label": "Synth Code Inkling",
                "request_id": str(request_id),
                "ttl_days": 1,
            },
            typed_core_errors=True,
        )
    except AdapterError as error:
        # A definite 404 means this deployment has no checkout route, not a lost key.
        if error.kind == AdapterCode(SERVICE_HTTP, status=404) and not error.uncertain:
            raise AdapterError("inference_checkout_unavailable", uncertain=False) from error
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
        payload={"request_id": request_id.hex, "ceiling_micros": cap},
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
    sdk = account.authority()
    records = sdk.read_tokens()
    if records.get(SHOAL) != record:
        refuse("shoal_credential_changed")
    records[SHOAL] = {
        "client_id": MARKER + json.dumps(meta, sort_keys=True),
        "access_token": lease["session_token"],
        "expires_at": expiry,
    }
    sdk.save_tokens(records)
    return active()[1]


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
    lease, _ = issue(
        base + _FREE_SESSION_ROUTE, bearer,
        payload={"request_id": request_id}, key=request_id, typed_core_errors=True,
    )
    if not isinstance(lease, dict):
        refuse("shoal_lease_unconfirmed")
    return lease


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


def _enroll_server_free(*, renew: bool):
    base, bearer, binding = scoped_identity()
    record, old = own_record()
    sdk = account.authority()
    pending = sdk.token_path().with_name(_FREE_REQUEST_FILENAME)
    recipient = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    request_id = _read_pending_request(pending, recipient)
    if (
        not renew and (request_id is None or request_id == old.get("free_session_request_id"))
        and record is not None and record.expires_at > time.time()
        and old.get("binding") == binding and is_server_free(old)
    ):
        try:
            return verified_active(record, old, base, bearer, binding)[1]
        except AdapterError as error:
            if error.kind.base != "shoal_session_expired":
                raise
    if request_id is None or request_id == old.get("free_session_request_id"):
        request_id = uuid.uuid4().hex
        atomic_write_json(
            pending.parent, pending.name, {"recipient": recipient, "request_id": request_id},
            prefix="free_session_pending",
        )
    try:
        lease = request_free_session(base, bearer, request_id, issue=api)
    except AdapterError as error:
        if not error.uncertain and error.kind.status in (400, 401, 403, 404, 422):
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
    records = sdk.read_tokens()
    if records.get(SHOAL) != record:
        refuse("shoal_credential_changed")
    records[SHOAL] = {
        "client_id": MARKER + json.dumps(meta, sort_keys=True),
        "access_token": lease["session_token"],
        "expires_at": expiry,
    }
    sdk.save_tokens(records)
    pending.unlink(missing_ok=True)
    if old.get("parent_key_id") and old.get("binding") == binding:
        revoke_parent_key(base, bearer, old["parent_key_id"])
    return active()[1]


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


def active(*, include_model_catalog: bool = False):
    record, meta = own_record()
    if record is None:
        refuse("shoal_inference_grant_required")
    if record.expires_at <= time.time():
        refuse("shoal_session_expired")
    base, bearer, binding = scoped_identity()
    return verified_active(
        record, meta, base, bearer, binding, include_model_catalog=include_model_catalog,
    )


def _catalog_rows(response: object) -> list[Mapping[str, object]]:
    rows = response.get("data") if isinstance(response, Mapping) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, Mapping) or not isinstance(row.get("id"), str) or not row["id"]
        for row in rows
    ):
        refuse("shoal_model_catalog_invalid")
    return rows


def _eligible_model_ids(rows: list[Mapping[str, object]]) -> tuple[str, ...]:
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
    if meta.get("binding") != binding:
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
    rows = _catalog_rows(models)
    if not any(row["id"] == INKLING for row in rows):
        refuse("inkling_unavailable")
    observed = {
        **meta,
        "remaining_micros": budget["remaining_micros"],
        "settled_micros": budget.get("settled_micros"),
        "model": INKLING,
    }
    if include_model_catalog:
        observed["eligible_model_ids"] = _eligible_model_ids(rows)
    return record.access_token, observed
