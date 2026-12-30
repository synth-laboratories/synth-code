"""Use the public SDK's origin-bound OAuth session and credential storage."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any

from . import edition
from .account_http import CREDENTIAL_UNAVAILABLE, AdapterCode, AdapterError, FreeUsageRefusal, api, sign_in_error
from .account_summary import free_usage_resumes_at, local_time_text, parse_instant
from .edition import beta_env
from .limits import LIMITS
from .sign_in_token import person_asks

if TYPE_CHECKING:
    from synth_ai import SynthClient

    from .synth_authority import SynthAuthority

__all__ = [
    "DEFAULT_INFERENCE_CEILING_MICROS",
    "PRODUCTION",
    "SDK_REDIRECT_VARIABLES",
    "USAGE_PERIODS",
    "AccountPayloadError",
    "AccountPrincipal",
    "AccountReceipt",
    "LoginPorts",
    "account_receipt",
    "account_status",
    "account_usage",
    "authority",
    "customer",
    "lifecycle",
    "local_status",
    "reauthenticate",
    "signed_out_usage",
    "usage_request_epoch",
    "usage_window",
]

PRODUCTION = "https://api.usesynth.ai"
USAGE_PERIODS = ("current", "7d", "30d", "90d")
_VALID_ACTIONS = frozenset({"login", "logout", "status"})
_RETIRED_TOP_LEVEL_FIELDS = frozenset({"org_id", "plan"})
_PRINCIPAL_STRING_FIELDS = ("email", "user_id", "credential_kind", "principal_class")
_PRINCIPAL_LIST_FIELDS = ("scopes", "permissions")



def _credential_unavailable(detail: str) -> AdapterError:
    return AdapterError(AdapterCode(CREDENTIAL_UNAVAILABLE, detail), uncertain=False)


class InvalidInferenceConsent(ValueError):
    """The requested Inkling consent is outside the supported login bounds."""


class AccountPayloadError(AdapterError):
    """Raised when an account or inference authority payload violates the canonical schema."""


def _require_non_empty_str(container: Mapping[str, Any], key: str, error_code: str) -> str:
    value = container.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AccountPayloadError(error_code, uncertain=False)
    return value


def _optional_non_empty_str(
    container: Mapping[str, Any], key: str, error_code: str
) -> str | None:
    if key not in container or container[key] is None:
        return None
    value = container[key]
    if not isinstance(value, str) or not value.strip():
        raise AccountPayloadError(error_code, uncertain=False)
    return value


def _optional_str_tuple(
    container: Mapping[str, Any], key: str, error_code: str
) -> tuple[str, ...] | None:
    if key not in container or container[key] is None:
        return None
    value = container[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise AccountPayloadError(error_code, uncertain=False)
    return tuple(value)


@dataclass(frozen=True, slots=True)
class AccountPrincipal:
    org_id: str
    email: str | None = None
    user_id: str | None = None
    credential_kind: str | None = None
    principal_class: str | None = None
    scopes: tuple[str, ...] | None = None
    permissions: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.org_id, str) or not self.org_id.strip():
            raise AccountPayloadError(
                "account_org_unconfirmed:missing_principal_org_id", uncertain=False
            )

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> AccountPrincipal:
        if not isinstance(raw, Mapping):
            raise AccountPayloadError(
                "account_payload_invalid:missing_principal", uncertain=False
            )
        org_id = _require_non_empty_str(
            raw, "org_id", "account_org_unconfirmed:missing_principal_org_id"
        )
        strings = {
            field: _optional_non_empty_str(
                raw, field, f"account_payload_invalid:invalid_principal_{field}"
            )
            for field in _PRINCIPAL_STRING_FIELDS
        }
        lists = {
            field: _optional_str_tuple(
                raw, field, f"account_payload_invalid:invalid_principal_{field}"
            )
            for field in _PRINCIPAL_LIST_FIELDS
        }
        return cls(
            org_id=org_id,
            email=strings["email"],
            user_id=strings["user_id"],
            credential_kind=strings["credential_kind"],
            principal_class=strings["principal_class"],
            scopes=lists["scopes"],
            permissions=lists["permissions"],
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"org_id": self.org_id}
        if self.email is not None:
            result["email"] = self.email
        if self.user_id is not None:
            result["user_id"] = self.user_id
        if self.credential_kind is not None:
            result["credential_kind"] = self.credential_kind
        if self.principal_class is not None:
            result["principal_class"] = self.principal_class
        if self.scopes is not None:
            result["scopes"] = list(self.scopes)
        if self.permissions is not None:
            result["permissions"] = list(self.permissions)
        return result


@dataclass(frozen=True, slots=True)
class AccountReceipt:
    origin: str
    org_id: str
    organization: str
    plan: str
    access_tier: str | None
    principal: AccountPrincipal
    limits: list[Any] | None = None
    usage: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.origin, str) or not self.origin.strip():
            raise AccountPayloadError("account_payload_invalid:missing_origin", uncertain=False)
        if not isinstance(self.org_id, str) or not self.org_id.strip():
            raise AccountPayloadError("account_org_unconfirmed:missing_org_id", uncertain=False)
        if self.principal.org_id != self.org_id:
            raise AccountPayloadError(
                "account_org_unconfirmed:principal_org_mismatch", uncertain=False
            )

    @classmethod
    def from_payload(cls, origin: str, raw: object) -> AccountReceipt:
        if not isinstance(raw, Mapping):
            raise AccountPayloadError(
                "account_payload_invalid:root_not_object", uncertain=False
            )
        retired = sorted(_RETIRED_TOP_LEVEL_FIELDS.intersection(raw.keys()))
        if retired:
            raise AccountPayloadError(
                "account_payload_ambiguous:retired_top_level_fields:" + ",".join(retired),
                uncertain=False,
            )
        org = raw.get("org")
        if not isinstance(org, Mapping):
            raise AccountPayloadError("account_payload_invalid:missing_org", uncertain=False)
        principal_raw = raw.get("principal")
        if not isinstance(principal_raw, Mapping):
            raise AccountPayloadError(
                "account_payload_invalid:missing_principal", uncertain=False
            )
        org_id = _require_non_empty_str(org, "id", "account_org_unconfirmed:missing_org_id")
        organization = _require_non_empty_str(
            org, "name", "account_payload_invalid:missing_org_name"
        )
        plan = _require_non_empty_str(org, "plan", "account_payload_invalid:missing_org_plan")
        access_tier = _optional_non_empty_str(
            org, "access_tier", "account_payload_invalid:invalid_access_tier"
        )
        principal = AccountPrincipal.from_payload(principal_raw)
        if principal.org_id != org_id:
            raise AccountPayloadError(
                "account_org_unconfirmed:principal_org_mismatch", uncertain=False
            )
        limits = raw.get("limits")
        if limits is not None and not isinstance(limits, list):
            raise AccountPayloadError("account_payload_invalid:invalid_limits", uncertain=False)
        usage = raw.get("usage")
        if usage is not None and not isinstance(usage, Mapping):
            raise AccountPayloadError("account_payload_invalid:invalid_usage", uncertain=False)
        return cls(
            origin=origin,
            org_id=org_id,
            organization=organization,
            plan=plan,
            access_tier=access_tier,
            principal=principal,
            limits=list(limits) if limits is not None else None,
            usage=dict(usage) if usage is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "org_id": self.org_id,
            "organization": self.organization,
            "plan": self.plan,
            "access_tier": self.access_tier,
            "principal": self.principal.to_dict(),
            "limits": self.limits,
            "usage": self.usage,
        }


# Variables the Synth SDK reads to move its API origin, OAuth origin and credential file
# (synth_ai.auth, synth_ai.environments). Synth Code never lets the SDK read them: the beta
# build applies the first three explicitly (synth_authority.SynthAuthority.for_build); the
# public build ignores all of them and always talks to production with the default file.
SDK_REDIRECT_VARIABLES = (
    "SYNTH_API_BASE_URL",
    "SYNTH_OAUTH_BASE_URL",
    "SYNTH_AUTH_FILE",
    "SYNTH_LOCAL_API_BASE_URL",
    "SYNTH_STAGING_API_BASE_URL",
    "SYNTH_PROD_API_BASE_URL",
)


def authority() -> SynthAuthority:
    from .synth_authority import SynthAuthority

    return SynthAuthority.for_build()


def customer() -> tuple[str, str]:
    token = beta_env("SYNTH_CODE_CUSTOMER_KEY")
    if token is not None:
        if not token:
            raise AdapterError("customer_grant_required", uncertain=False)
        if (beta_env("SYNTH_API_BASE_URL") or PRODUCTION).rstrip("/") != PRODUCTION:
            raise AdapterError("customer_token_origin_mismatch", uncertain=False)
        return PRODUCTION, token
    try:
        from synth_ai.errors import SynthError
    except ImportError as error:
        raise AdapterError("customer_sdk_unavailable", uncertain=False) from error
    from .synth_authority import AuthorityRefused

    try:
        base, token = authority().credentials()
    except AuthorityRefused as error:
        raise sign_in_error(error) from error
    except SynthError as error:
        raise _credential_unavailable("sdk") from error
    except OSError as error:
        raise _credential_unavailable("io") from error
    except ValueError as error:
        raise _credential_unavailable("invalid") from error
    if not token:
        raise AdapterError("customer_grant_required", uncertain=False)
    return base, token


def account_receipt(base: str, token: str) -> dict[str, Any]:
    raw, _ = api(base + "/v1/account", token)
    receipt = AccountReceipt.from_payload(base, raw)
    expected = beta_env("SYNTH_CODE_ORG")
    if expected and receipt.org_id != expected:
        raise AdapterError("account_org_mismatch", uncertain=False)
    return receipt.to_dict()


def local_status() -> dict[str, Any]:
    """SDK sign-in state and the local Inkling inference credential, without network calls."""
    import time

    from . import enrollment
    from .grant import available

    try:
        sdk = authority()
    except ImportError as error:
        raise AdapterError("customer_sdk_unavailable", uncertain=False) from error
    auth = sdk.status()
    result: dict[str, Any] = {
        "authenticated": auth.authenticated,
        "origin": auth.base_url,
        "credential_source": str(auth.source),
        "expires_at": auth.expires_at,
        "inference_credential_present": available(),
    }
    result["inference_authorization"] = (
        "preissued" if result["inference_credential_present"] else "no_customer_inference_grant"
    )
    if auth.authenticated and not result["inference_credential_present"]:
        lease, meta = enrollment.own_record()
        if lease is not None:
            if lease.expires_at <= time.time():
                result.update(
                    inference_credential_present=False,
                    inference_authorization="managed_expired",
                    inference_expires_at=lease.expires_at,
                )
            else:
                result.update(
                    inference_credential_present=True,
                    inference_authorization="managed_unverified",
                    inference_expires_at=lease.expires_at,
                    inference_ceiling_micros=meta.get("ceiling_micros"),
                )
    return result


def usage_window(period: str, *, now: datetime) -> dict[str, str]:
    """Use the Console's UTC period boundaries and whole-second cutoff."""
    until = now.astimezone(UTC).replace(microsecond=0)
    today = until.replace(hour=0, minute=0, second=0)
    if period == "current":
        since = today.replace(day=1)
    else:
        since = today - timedelta(days=int(period[:-1]) - 1)
    until = max(until, since + timedelta(seconds=1))
    return {
        "since": since.isoformat().replace("+00:00", "Z"),
        "until": until.isoformat().replace("+00:00", "Z"),
    }


def _account_usage_records(
    sdk: SynthClient,
    *,
    window: dict[str, str],
    cursor: str | None,
) -> dict[str, Any]:
    from asyncio import timeout

    from httpx import TransportError
    from pydantic import ValidationError
    from synth_ai._generated.models import UsageRecordPage
    from synth_ai.errors import (
        ResponseContractError,
        TransportFailureError,
        local_problem,
        raise_for_response,
    )

    # Read one response on the SDK's authenticated transport. Preserve funding
    # provenance and its refusal code across SDK models that omit or validate it.
    transport = sdk._async._transport
    operation = "listUsageRecords"

    async def read_page():
        headers = transport.headers()
        try:
            async with timeout(transport.timeout):
                response = await transport.client.get(
                    transport.base_url + "/v1/usage/records",
                    params={
                        **window,
                        "limit": LIMITS.receipt_usage_page_rows,
                        **({"cursor": cursor} if cursor is not None else {}),
                    },
                    headers=headers,
                    timeout=transport.timeout,
                    follow_redirects=False,
                )
        except (TransportError, TimeoutError) as error:
            raise TransportFailureError(
                local_problem("transport_failed", operation),
                request_id=headers["X-Request-Id"],
            ) from error
        raise_for_response(response)
        try:
            raw = response.json()
            items = raw.get("items") if isinstance(raw, dict) else None
            if isinstance(items, list):
                for entry in items:
                    if isinstance(entry, dict):
                        coverage = entry.get("platform_covered")
                        if coverage is not None and type(coverage) is not bool:
                            raise AccountPayloadError(
                                "usage_records_coverage_invalid", uncertain=False
                            )
            return UsageRecordPage.model_validate_json(response.content), raw
        except (ValidationError, ValueError) as error:
            raise ResponseContractError(
                local_problem("response_contract_invalid", operation),
                request_id=response.headers.get("x-request-id") or headers["X-Request-Id"],
            ) from error

    page, raw = sdk._runner.call(read_page())
    result = page.model_dump(mode="json")
    raw_items = raw["items"]
    if len(raw_items) != len(result["items"]):
        raise AccountPayloadError("usage_records_identity_mismatch", uncertain=False)
    for entry, raw in zip(result["items"], raw_items, strict=True):
        if raw["record_id"] != entry["record_id"]:
            raise AccountPayloadError("usage_records_identity_mismatch", uncertain=False)
        coverage = raw.get("platform_covered")
        if "platform_covered" in raw:
            entry["platform_covered"] = coverage
        else:
            entry.pop("platform_covered", None)
        entry["funding_source"] = {True: "covered", False: "ordinary", None: "unreported"}[coverage]
    return result


def _parse_usage_request_epoch(raw: str | int | None) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    text = raw.strip()
    if not text or not text.isdigit():
        return None
    return int(text)


def usage_request_epoch() -> int | None:
    """The epoch the Mac app numbered this request with; None from a shell."""
    return _parse_usage_request_epoch(os.environ.get("SYNTH_USAGE_REQUEST_EPOCH"))


def _usage_reason(code: object, *, fallback: str) -> str:
    if isinstance(code, str) and code.strip():
        return code.strip()
    return fallback


def _has_included_allowance(usage: object) -> bool:
    if not isinstance(usage, Mapping):
        return False
    funding = usage.get("funding")
    if not isinstance(funding, Mapping):
        return False
    return isinstance(funding.get("included_allowance"), Mapping)


def account_usage(
    sdk: SynthClient,
    *,
    period: str,
    include_records: bool,
    cursor: str | None = None,
    bounds: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Project the same Core summary and records as Console Usage."""
    from synth_ai.errors import ForbiddenError, SynthError, UnauthenticatedError

    window = (
        usage_window(period, now=datetime.now(UTC))
        if bounds is None
        else {"since": bounds[0], "until": bounds[1]}
    )
    result: dict[str, Any] = {}
    try:
        result["usage"] = sdk.account.usage_summary(**window).model_dump(mode="json")
        if include_records:
            result["usage_records"] = _account_usage_records(sdk, window=window, cursor=cursor)
    except UnauthenticatedError:
        return signed_out_usage()
    except ForbiddenError as error:
        reason = _usage_reason(error.code, fallback="insufficient_scope")
        return {
            **result,
            "usage_state": "denied_scope",
            "usage_message": "Synth usage requires account:usage:read.",
            "usage_error": reason,
            "partial": True,
            "reason": reason,
            "usage_label": "Usage unavailable",
        }
    except (AccountPayloadError, SynthError) as error:
        reason = _usage_reason(error.code, fallback="usage_unavailable")
        return {
            **result,
            "usage_state": "partial",
            "usage_message": "Synth usage could not be fully read.",
            "usage_error": reason,
            "partial": True,
            "reason": reason,
            "usage_label": "Usage unavailable",
        }
    if not _has_included_allowance(result.get("usage")):
        return {
            **result,
            "usage_state": "ok",
            "partial": True,
            "reason": "allowance_unavailable",
            "usage_label": "Usage unavailable",
        }
    return {**result, "usage_state": "ok", "partial": False}


def signed_out_usage() -> dict[str, str]:
    return {"usage_state": "signed_out", "usage_message": "Sign in to view Synth usage."}


def account_status(
    *,
    period: str = "current",
    include_records: bool = False,
    cursor: str | None = None,
    bounds: tuple[str, str] | None = None,
    account_epoch: int | None = None,
) -> dict[str, Any]:
    """Local credentials, Core's account receipt, and Console's usage summary."""
    from synth_ai import SynthClient

    from .limits import LIMITS
    from .sdk_sign_in import sdk_http_client

    resolved_epoch = (
        _parse_usage_request_epoch(account_epoch)
        if account_epoch is not None
        else usage_request_epoch()
    )

    def _with_epoch(payload: dict[str, Any]) -> dict[str, Any]:
        if resolved_epoch is not None:
            payload["account_epoch"] = resolved_epoch
        return payload

    result = local_status()
    if not result["authenticated"] and not beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return _with_epoch({**result, **signed_out_usage()})
    try:
        base, token = customer()
        receipt = account_receipt(base, token)
    except AdapterError as error:
        if error.kind.status == 401:
            return _with_epoch({**result, **signed_out_usage(), "authenticated": False})
        reason = _usage_reason(error.code, fallback="account_unavailable")
        from .account_check import AccountCheck

        return _with_epoch(
            {
                **result,
                "account_check": AccountCheck.of(error.kind).value,
                "usage_state": "denied_scope" if error.kind.status == 403 else "partial",
                "usage_message": (
                    "Synth account access was denied."
                    if error.kind.status == 403
                    else "Synth account could not be verified."
                ),
                "usage_error": reason,
                "partial": True,
                "reason": reason,
                "usage_label": "Usage unavailable",
            }
        )
    except JSONDecodeError:
        return _with_epoch(
            {
                **result,
                "usage_state": "partial",
                "usage_message": "Synth account returned invalid JSON.",
                "usage_error": "account_payload_invalid",
                "partial": True,
                "reason": "account_payload_invalid",
                "usage_label": "Usage unavailable",
            }
        )
    with SynthClient(
        api_key=token, base_url=base, timeout=LIMITS.synth_client_timeout_seconds, retries=0,
        http_client=sdk_http_client(token, timeout=LIMITS.synth_client_timeout_seconds),
    ) as sdk:
        result.update(
            account_usage(
                sdk, period=period, include_records=include_records, cursor=cursor, bounds=bounds
            )
        )
        if result["usage_state"] == "ok":
            from synth_ai.errors import SynthError

            try:
                result["auto_reload"] = {"enabled": sdk.billing.auto_reload().enabled}
            except SynthError as error:
                result["auto_reload_error"] = error.code
    authenticated = result["usage_state"] != "signed_out"
    result["authenticated"] = authenticated
    if authenticated:
        result["account"] = receipt
    else:
        result.pop("account", None)
    return _with_epoch(result)


def _account_identity(receipt: Mapping[str, Any] | None) -> tuple[str | None, str | None, str | None] | None:
    if not isinstance(receipt, Mapping):
        return None
    principal = receipt.get("principal") if isinstance(receipt.get("principal"), Mapping) else {}
    org_id = principal.get("org_id") or receipt.get("org_id")
    user_id = principal.get("user_id")
    email = principal.get("email")
    if org_id is None and user_id is None and email is None:
        return None
    return (
        str(org_id) if org_id is not None else None,
        str(user_id) if user_id is not None else None,
        str(email) if email is not None else None,
    )


def _retire_previous_account(
    sdk: Any, credentials: tuple[str | None, str | None], forget: Callable[..., object],
) -> None:
    """Retire grants against the old credentials, even after OAuth replaced them."""
    base, bearer = credentials
    try:
        try:
            if base == PRODUCTION:
                forget(base=base, bearer=bearer)
        finally:
            if hasattr(sdk, "token_path"):
                from .side_grant_retire import retire

                retire(sdk.token_path(), lambda: credentials)
    except Exception:
        _sync_auth_session_logout(sdk, None, remote_revocation="incomplete")
        raise


@person_asks()
def reauthenticate(device: bool | None = None) -> str:
    """Renew the SDK session without changing inference enrollment.

    ``device=None`` signs in through the browser when one can open and falls back
    to the RFC 8628 device flow (the CLI's ``login --device``) when none can.
    Browser/device interaction runs strictly outside the credential write lock.
    """
    from . import enrollment, oauth
    from .enrollment import changing_credentials
    from .synth_authority import AuthorityRefused, sdk_error

    SynthError = sdk_error("login")

    if beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return (
            "Synth uses SYNTH_CODE_CUSTOMER_KEY · update or unset it to change accounts"
        )
    try:
        sdk = authority()
        prev_base, prev_bearer = _logout_credentials(sdk, _default_ports())
        prev_identity = None
        if prev_base and prev_bearer:
            try:
                prev_identity = _account_identity(account_receipt(prev_base, prev_bearer))
            except (AdapterError, ValueError, TypeError, KeyError):
                prev_identity = None
        if device is None:
            device = not oauth.browser_available()
        # Keep interactive browser/device wait outside the credential write lock.
        _oauth_sign_in(sdk, device, {})
        with changing_credentials():
            try:
                new_receipt = account_receipt(*customer())
            except Exception:
                # OAuth already replaced the token. Without a receipt we cannot
                # establish that the old principal still owns this session.
                if prev_base:
                    _retire_previous_account(sdk, (prev_base, prev_bearer), enrollment.forget)
                    _sync_auth_session_logout(sdk, None, remote_revocation="incomplete")
                raise
            changed = bool(prev_base) and (
                prev_identity is None or _account_identity(new_receipt) != prev_identity
            )
            if changed:
                _retire_previous_account(sdk, (prev_base, prev_bearer), enrollment.forget)
            _sync_auth_session_login(sdk, new_receipt, account_only=False if changed else None, identity_changed=changed)
    except oauth.SignInTimedOut as error:
        raise RuntimeError("Synth account sign-in failed: login_timed_out") from error
    except (SynthError, AuthorityRefused, AdapterError) as error:
        raise RuntimeError(f"Synth account sign-in failed: {_refusal_code(error)}") from error
    return "Synth account verified"


def _refusal_code(error: Exception) -> str:
    """The stable code of an authority or adapter refusal; ``sdk_error`` for untyped SDK errors."""
    from .synth_authority import AuthorityRefused

    if isinstance(error, AuthorityRefused):
        return error.code.value
    if isinstance(error, AdapterError):
        return error.code
    from .oauth import SignInStop

    code = getattr(error, "code", None)
    return code if code in set(SignInStop) else "sdk_error"


class IndexAccess(StrEnum):
    VERIFIED = "verified"
    NO_ACCOUNT = "no_account"
    ACCOUNT_UNVERIFIED = "account_unverified"
    SCOPES_UNREPORTED = "scopes_unreported"
    SCOPE_NOT_GRANTED = "scope_not_granted"


def index_access(
    receipt: Mapping[str, Any] | AdapterError | None, required: Iterable[str]
) -> dict[str, Any]:
    """Index access from the account receipt.

    No account, an account whose verification failed, an account that did not report its
    scopes, and an account missing scopes are four different states.
    """
    if receipt is None:
        return {"index_access": IndexAccess.NO_ACCOUNT.value}
    if isinstance(receipt, AdapterError):
        return {"index_access": IndexAccess.ACCOUNT_UNVERIFIED.value, "index_cause": str(receipt)}
    scopes = receipt["principal"].get("scopes")
    if scopes is None:
        return {"index_access": IndexAccess.SCOPES_UNREPORTED.value}
    missing = sorted(set(required) - set(scopes))
    if missing:
        return {"index_access": IndexAccess.SCOPE_NOT_GRANTED.value, "index_missing_scopes": missing}
    return {"index_access": IndexAccess.VERIFIED.value}


# Client-side default Inkling cap. Owner (SYN-6699): the server cap is authoritative; the
# client keeps sending this until SYN-6705 enforces the cap on the server.
DEFAULT_INFERENCE_CEILING_MICROS = LIMITS.default_inference_ceiling_micros


@dataclass(frozen=True)
class LoginPorts:
    """The credential, account and Inkling-enrollment calls one lifecycle action makes.

    Production builds them from ``account`` and ``enrollment``; tests pass fakes.
    """

    credential_lock: Callable[[bool], AbstractContextManager[None]]
    authority: Callable[[], Any]
    oauth_sign_in: Callable[[Any, bool, Mapping[str, Any]], None]
    customer: Callable[[], tuple[str, str]]
    account_receipt: Callable[[str, str], dict[str, Any]]
    enroll: Callable[..., dict[str, Any]]
    forget: Callable[..., dict[str, Any]]
    active: Callable[[], tuple[Any, dict[str, Any]]]
    browser_available: Callable[[], bool] = lambda: _browser_available()
    # The usage summary's ``funding`` block, or None when it cannot be read (SYN-6701).
    funding: Callable[[], Mapping[str, Any] | None] = lambda: None


def current_funding() -> Mapping[str, Any] | None:
    """This week's funding from Core's usage summary; None when it cannot be read.

    Best effort: the login line falls back to "Inkling ready" rather than blocking sign-in.
    """
    from synth_ai import SynthClient
    from synth_ai.errors import SynthError

    from .sdk_sign_in import sdk_http_client

    try:
        base, token = customer()
        with SynthClient(
            api_key=token, base_url=base, timeout=LIMITS.synth_client_timeout_seconds, retries=0,
            http_client=sdk_http_client(token, timeout=LIMITS.synth_client_timeout_seconds),
        ) as sdk:
            window = usage_window("current", now=datetime.now(UTC))
            funding = sdk.account.usage_summary(**window).model_dump(mode="json").get("funding")
    except (AdapterError, SynthError, OSError, ValueError):
        return None
    return funding if isinstance(funding, Mapping) else None


def _browser_available() -> bool:
    from . import oauth

    return oauth.browser_available()


def sign_in_with_fallback(
    sdk: Any,
    device: bool,
    options: Mapping[str, Any],
    *,
    browser: Callable[..., None],
    device_code: Callable[..., None],
) -> None:
    """Browser sign-in, switching to a device code when the browser does not open (SYN-6700)."""
    from .oauth import BrowserUnavailable

    if not device:
        try:
            browser(sdk, **options)
            return
        except BrowserUnavailable:
            pass
    device_code(sdk, **options)


def _oauth_sign_in(sdk: Any, device: bool, options: Mapping[str, Any]) -> None:
    from . import oauth

    sign_in_with_fallback(
        sdk,
        device,
        options,
        browser=oauth.login_pkce,
        device_code=lambda sdk, **rest: oauth.login_device(
            sdk, show=oauth.show_device_code, **rest
        ),
    )


def _default_ports() -> LoginPorts:
    from . import enrollment

    return LoginPorts(
        credential_lock=lambda create: enrollment.changing_credentials(create=create),
        authority=authority,
        oauth_sign_in=_oauth_sign_in,
        customer=customer,
        account_receipt=account_receipt,
        enroll=enrollment.enroll,
        forget=enrollment.forget,
        active=enrollment.active,
        funding=current_funding,
    )


def _account_display(status: Mapping[str, Any]) -> str:
    """The email or organization name of the signed-in account; never an ID."""
    account = status.get("account")
    if isinstance(account, Mapping):
        principal = account.get("principal")
        if isinstance(principal, Mapping) and isinstance(principal.get("email"), str):
            return principal["email"]
        if isinstance(account.get("organization"), str):
            return account["organization"]
    return "your Synth account"


def login_line(status: Mapping[str, Any], *, tz: tzinfo | None = None) -> str:
    """One plain sentence for a finished ``synth-code login`` (SYN-6701).

    The full receipt (IDs, scopes, limits, usage) stays behind ``--json``.
    """
    if not status.get("authenticated"):
        return "Not signed in. Run `synth-code login` to try again."
    if status.get("account_state") != "verified":
        from .account_check import signed_in_unchecked_line

        return signed_in_unchecked_line(
            AdapterCode.parse(str(status.get("account_state"))), login="synth-code login"
        )
    signed_in = "Signed in to Synth as " + _account_display(status)
    grant = status.get("inference_grant")
    if grant == "verified":
        resumes = parse_instant(status.get("free_usage_resumes_at"))
        if resumes is not None:
            return f"{signed_in} \u00b7 Free usage used up until {local_time_text(resumes, tz)}"
        return signed_in + " \u00b7 Inkling ready"
    if grant == "account_only":
        return signed_in + " \u00b7 Inkling not set up (account only)"
    if grant == "configured_unverified":
        return signed_in + " \u00b7 Inkling uses the session configured for this machine"
    if isinstance(grant, str):
        return f"{signed_in} · {inference_login_hint(grant)}"
    return (
        signed_in
        + " \u00b7 Inkling isn't ready yet. Run `synth-code login` again to set it up."
    )


def inference_login_hint(grant: str) -> str:
    """A safe account or grant outcome for the terminal and the CLI."""
    base, _, _ = grant.partition(":")
    refusal = FreeUsageRefusal.parse(base)
    if base in {"shoal_allowance_exhausted", "included_allowance_reset_pending"}:
        refusal = FreeUsageRefusal.ALLOWANCE_EXHAUSTED
    if refusal is not None:
        return refusal.message
    return "Inkling isn't ready yet. Run `synth-code login` again to set it up."


def _read_account(ports: LoginPorts) -> dict[str, Any]:
    """The account receipt; a reply that is not JSON is a refusal, never a failed sign-in."""
    try:
        return ports.account_receipt(*ports.customer())
    except JSONDecodeError as error:
        raise AccountPayloadError("account_payload_invalid", uncertain=False) from error


@person_asks()
def _needs_sign_in(ports: LoginPorts, sdk: Any) -> bool:
    """Whether ``login`` must open a sign-in: none is stored, or Synth no longer accepts it.

    A check that failed for any other reason keeps the stored sign-in; it may still be good.
    """
    from .account_check import AccountCheck

    if sdk.status().source != "oauth":
        return True
    if beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return False
    try:
        _read_account(ports)
    except AdapterError as error:
        return not AccountCheck.of(error.kind).sign_in_holds
    return False


def _auth_generation_store_for_sdk(sdk: Any):
    """Return the active profile's `AccountGenerationStore` when `sdk` targets its credential file."""
    from pathlib import Path

    token_path_fn = getattr(sdk, "token_path", None)
    if not callable(token_path_fn):
        return None
    try:
        from .auth_session.locking import AccountGenerationStore
        from .auth_session.profiles import resolve_profile

        profile = resolve_profile()
        sdk_path = Path(token_path_fn()).resolve()
        if sdk_path != profile.synth_credential_file.resolve():
            return None
        return AccountGenerationStore(
            profile.state_dir,
            lock_target=profile.synth_credential_file,
            profile_name=profile.name,
        )
    except Exception:  # noqa: BLE001 - non-standard or mock SDK without profile state
        return None


def _sync_auth_session_login(
    sdk: Any,
    receipt: Mapping[str, Any] | None,
    *,
    account_only: bool | None,
    identity_changed: bool = False,
) -> None:
    """Keep `AccountGenerationStore` aligned after CLI `login` or `reauthenticate` (already locked)."""
    if not isinstance(receipt, Mapping):
        return
    store = _auth_generation_store_for_sdk(sdk)
    if store is None:
        return
    from .auth_session.schema import AuthProvider

    principal = receipt.get("principal")
    org_id = receipt.get("org_id") or (principal.get("org_id") if isinstance(principal, Mapping) else None)
    org_name = receipt.get("organization") if isinstance(receipt.get("organization"), str) else None
    plan = receipt.get("plan") if isinstance(receipt.get("plan"), str) else None
    label = org_name.strip() if isinstance(org_name, str) and org_name.strip() else None
    store.sync_signed_in(
        AuthProvider.SYNTH,
        organization_id=org_id if isinstance(org_id, str) and org_id else None,
        identity_label=label,
        organization_name=org_name,
        plan=plan,
        account_only_consent=account_only,
        identity_changed=identity_changed,
        already_locked=True,
    )


def _sync_auth_session_logout(
    sdk: Any,
    removed: Mapping[str, Any] | None,
    *,
    remote_revocation: str | None = None,
) -> None:
    """Bump `AccountGenerationStore` generation and clear stale org metadata after CLI `logout`."""
    store = _auth_generation_store_for_sdk(sdk)
    if store is None:
        return
    from .auth_session.schema import AuthProvider, RevocationState

    if remote_revocation == "incomplete":
        revocation = RevocationState.INCOMPLETE
    elif remote_revocation == "not_applicable":
        revocation = RevocationState.NOT_APPLICABLE
    else:
        lease_rev = removed.get("remote_revocation") if isinstance(removed, Mapping) else None
        revocation = (
            RevocationState.UNCERTAIN
            if (remote_revocation == "uncertain" or lease_rev == "uncertain")
            else RevocationState.CONFIRMED
        )
    store.increment_generation(
        AuthProvider.SYNTH,
        revocation_state=revocation,
        clear_account_only=True,
        clear_identity=True,
        already_locked=True,
    )


def _ensure_local_credentials_removed(sdk: Any, base: str) -> bool:
    """Guarantee the local credential record for `base` is gone even after failed remote logout."""
    read_tokens = getattr(sdk, "read_tokens", None)
    save_tokens = getattr(sdk, "save_tokens", None)
    if not callable(read_tokens) or not callable(save_tokens):
        return not sdk.status().authenticated
    from .synth_authority import AuthorityRefused

    try:
        records = read_tokens()
        if base in records:
            updated = dict(records)
            updated.pop(base, None)
            save_tokens(updated)
        return base not in read_tokens()
    except (AuthorityRefused, OSError):
        return False


def _logout_credentials(sdk: Any, ports: LoginPorts) -> tuple[str | None, str | None]:
    """Core's address and the person's own token, or `(None, None)` without a browser sign-in."""
    status = sdk.status()
    if status.source != "oauth" or beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return None, None
    try:
        return ports.customer()
    except AdapterError:
        # An expired OAuth record still owns local grants. Never revoke them
        # with the replacement user's token.
        if callable(getattr(sdk, "token_path", None)):
            return status.base_url, None
        return None, None


def lifecycle(
    action: str,
    device: bool = False,
    *,
    account_only: bool = False,
    ceiling_micros: int | None = None,
    allow_paid: bool = False,
    renew: bool = False,
    with_index: bool = False,
    allow_browser_login: bool = True,
    ports: LoginPorts | None = None,
) -> dict[str, Any]:
    """Run ``login``, ``logout`` or ``status``.

    ``login`` enrolls Inkling by default (SYN-6699). The local lease is forgotten and its
    parent key revoked only on ``logout`` or an explicit ``account_only`` login.
    """
    if action not in _VALID_ACTIONS:
        raise ValueError(f"unknown_account_action:{action}")
    if with_index and not edition.feature_available(edition.Feature.INDEX_TOOLS):
        raise edition.EditionUnavailable(edition.Feature.INDEX_TOOLS)
    from .synth_authority import AuthorityRefused, sdk_error

    SynthError = sdk_error(action if action != "status" else "account")

    ports = ports or _default_ports()
    try:
        if action == "login":
            if (account_only and allow_paid) or (
                ceiling_micros is not None
                and (type(ceiling_micros) is not int or not 1 <= ceiling_micros <= 1000000)
            ):
                raise InvalidInferenceConsent("invalid_inference_consent")
            if allow_paid and ceiling_micros is None:
                ceiling_micros = DEFAULT_INFERENCE_CEILING_MICROS
            if with_index and beta_env("SYNTH_CODE_CUSTOMER_KEY"):
                raise ValueError("index_consent_requires_interactive_signin")
            sdk = ports.authority()
            prev_creds: tuple[str | None, str | None] = (None, None)
            prev_identity: tuple[str | None, str | None, str | None] | None = None
            if renew or with_index or _needs_sign_in(ports, sdk):
                prev_creds = _logout_credentials(sdk, ports)
                if prev_creds[0] and prev_creds[1]:
                    try:
                        prev_identity = _account_identity(ports.account_receipt(prev_creds[0], prev_creds[1]))
                    except (AdapterError, ValueError, TypeError, KeyError):
                        prev_identity = None
                # Keep browser/device user interaction strictly outside the credential write lock
                # so concurrent clients never hit credential_store_busy while waiting on a browser.
                use_device = device or not allow_browser_login or not ports.browser_available()
                from . import oauth

                # Index permissions are requested only on explicit opt-in, never by default.
                options = (
                    {"scopes": oauth.SYNTH_CODE_OAUTH_SCOPES + oauth.INDEX_OAUTH_SCOPES}
                    if with_index
                    else {}
                )
                ports.oauth_sign_in(sdk, use_device, options)
        with ports.credential_lock(action == "login"):
            return _lifecycle(
                action, device, account_only, ceiling_micros, allow_paid, renew, with_index,
                allow_browser_login=allow_browser_login, ports=ports, oauth_completed=True,
                prev_creds=prev_creds if action == "login" else (None, None),
                prev_identity=prev_identity if action == "login" else None,
            )
    except (SynthError, AuthorityRefused) as error:
        raise RuntimeError(f"Synth account request failed: {_refusal_code(error)}") from error


def _lifecycle(
    action: str,
    device: bool,
    account_only: bool,
    ceiling_micros: int | None,
    allow_paid: bool,
    renew: bool,
    with_index: bool,
    *,
    allow_browser_login: bool,
    ports: LoginPorts,
    oauth_completed: bool = False,
    prev_creds: tuple[str | None, str | None] = (None, None),
    prev_identity: tuple[str | None, str | None, str | None] | None = None,
) -> dict[str, Any]:
    if action == "login":
        if (account_only and allow_paid) or (
            ceiling_micros is not None
            and (type(ceiling_micros) is not int or not 1 <= ceiling_micros <= 1000000)
        ):
            raise InvalidInferenceConsent("invalid_inference_consent")
        if allow_paid and ceiling_micros is None:
            ceiling_micros = DEFAULT_INFERENCE_CEILING_MICROS
    removed = None
    sdk = ports.authority()
    if action == "login" and with_index and beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        raise ValueError("index_consent_requires_interactive_signin")
    local_cleaned_up = True
    remote_revocation = "not_applicable"
    if not oauth_completed and action == "login" and (renew or with_index or sdk.status().source != "oauth"):
        # SYN-6700: no terminal or no browser means a device code, never a refusal.
        device = device or not allow_browser_login or not ports.browser_available()
        from . import oauth

        # Index permissions are requested only on explicit opt-in, never by default.
        options = (
            {"scopes": oauth.SYNTH_CODE_OAUTH_SCOPES + oauth.INDEX_OAUTH_SCOPES}
            if with_index
            else {}
        )
        ports.oauth_sign_in(sdk, device, options)
    elif action == "logout":
        # Revoke the parent checkout key server-side while the OAuth grant is still
        # active so even a copied local Shoal session lease is invalidated immediately.
        logout_base = logout_bearer = None
        status_before = sdk.status()
        from .side_grant_retire import retire

        grants_processed = False
        try:
            try:
                if status_before.base_url == PRODUCTION:
                    logout_base, logout_bearer = _logout_credentials(sdk, ports)
                    removed = ports.forget(base=logout_base, bearer=logout_bearer)
            finally:
                # Core can revoke the side grant only before SDK logout.
                retired = retire(sdk.token_path(), lambda: _logout_credentials(sdk, ports))
            grants_processed = True
        finally:
            stored = status_before.source == "oauth"
            read_tokens = getattr(sdk, "read_tokens", None)
            if callable(read_tokens):
                try:
                    stored = status_before.base_url in read_tokens()
                except Exception:  # noqa: BLE001 - fall back to status().source if token file cannot be read
                    stored = status_before.source == "oauth"
            try:
                sdk.logout()
                if stored:
                    lease_rev = removed.get("remote_revocation") if isinstance(removed, Mapping) else None
                    remote_revocation = "uncertain" if lease_rev == "uncertain" else "confirmed"
            except Exception:  # noqa: BLE001 - offline or remote revocation failure must never block local logout cleanup
                remote_revocation = "incomplete" if stored else "not_applicable"
            local_cleaned_up = _ensure_local_credentials_removed(sdk, status_before.base_url)
            # A failed grant cleanup still invalidates previously issued sessions.
            _sync_auth_session_logout(
                sdk, removed, remote_revocation=remote_revocation if grants_processed else "incomplete",
            )
        if removed and removed.get("remote_revocation") == "awaiting_oauth_revocation":
            if remote_revocation == "confirmed":
                removed["remote_revocation"] = "revoked" if logout_bearer else "expires_independently"
            else:
                removed["remote_revocation"] = "incomplete"
    status = sdk.status().model_dump(mode="json")
    if beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        status.update(authenticated=True, source="customer_environment")
    if action == "logout":
        status["account_state"] = "logged_out"
        status["inference_grant"] = "logged_out"
        status["local_cleaned_up"] = local_cleaned_up
        status["remote_revocation"] = remote_revocation
        if removed:
            status["inference_logout"] = removed
        if retired is not None:
            status["side_grant"] = retired.receipt()
        return status
    account: dict[str, Any] | AdapterError | None = None
    try:
        if not status["authenticated"]:
            status["account_state"] = "unauthenticated"
        else:
            from .account_check import AccountCheck

            try:
                account = status["account"] = _read_account(ports)
                status["account_state"] = "verified"
            except AdapterError as error:
                account = error
                status["account_state"] = str(error)
                status["account_check"] = AccountCheck.of(error.kind).value
    finally:
        # OAuth has already replaced the credentials, even if the receipt read failed.
        if action == "login":
            changed = bool(prev_creds[0]) and (
                prev_identity is None or not isinstance(account, Mapping) or _account_identity(account) != prev_identity
            )
            if changed:
                _retire_previous_account(sdk, prev_creds, ports.forget)
            if isinstance(account, Mapping):
                _sync_auth_session_login(sdk, account, account_only=account_only, identity_changed=changed)
            elif changed:
                _sync_auth_session_logout(sdk, None, remote_revocation="incomplete")
    if with_index:
        from .oauth import INDEX_OAUTH_SCOPES

        status.update(index_access(account, INDEX_OAUTH_SCOPES))
    explicit = bool(
        beta_env("SYNTH_CODE_INFERENCE_SESSION")
        or beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE")
    )
    if explicit:
        status["inference_grant"] = "configured_unverified"
    elif not status["authenticated"]:
        status["inference_grant"] = "unauthenticated"
    elif action == "login" and account_only:
        if status["base_url"] == PRODUCTION:
            account_base = account_bearer = None
            if sdk.status().source == "oauth" and not beta_env(
                "SYNTH_CODE_CUSTOMER_KEY"
            ):
                try:
                    account_base, account_bearer = ports.customer()
                except AdapterError:
                    account_base = account_bearer = None
            ports.forget(base=account_base, bearer=account_bearer)
        status["inference_grant"] = "account_only"
    elif status["account_state"] != "verified":
        status["inference_grant"] = "account_unverified"
    else:
        try:
            if action == "login":
                lease = ports.enroll(ceiling_micros, allow_paid, renew=renew)
            else:
                lease = ports.active()[1]
            status.update(inference_grant="verified", inference=lease)
        except AdapterError as error:
            refusal = FreeUsageRefusal.parse(error.kind.base)
            status["inference_grant"] = refusal.value if refusal is not None else str(error)
        except OSError as error:
            raise AdapterError(
                f"inference_transport_error:{type(error).__name__}",
                uncertain=action == "login",
            ) from error
        except (ValueError, TypeError, KeyError) as error:
            raise AccountPayloadError(
                f"inference_authority_corrupt:{type(error).__name__}",
                uncertain=action == "login",
            ) from error
    if status.get("inference_grant") == "verified":
        # SYN-6701: a still-valid lease does not mean Inkling can run this week.
        receipt_usage = account.get("usage") if isinstance(account, Mapping) else None
        funding = (
            receipt_usage.get("funding") if isinstance(receipt_usage, Mapping) else None
        )
        resumes = free_usage_resumes_at(
            funding if isinstance(funding, Mapping) else ports.funding()
        )
        if resumes is not None:
            status["free_usage_resumes_at"] = resumes.isoformat()
    return status
