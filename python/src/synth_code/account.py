"""Use the public SDK's origin-bound OAuth session and credential storage."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any

from . import edition
from .account_http import AdapterCode, AdapterError, api
from .edition import beta_env
from .limits import LIMITS

if TYPE_CHECKING:
    from synth_ai import SynthClient

    from .synth_authority import SynthAuthority

__all__ = [
    "PRODUCTION",
    "SDK_REDIRECT_VARIABLES",
    "USAGE_PERIODS",
    "AccountPayloadError",
    "AccountPrincipal",
    "AccountReceipt",
    "BrowserLoginRequiresTTY",
    "account_receipt",
    "account_status",
    "account_usage",
    "authority",
    "customer",
    "lifecycle",
    "local_status",
    "reauthenticate",
    "signed_out_usage",
    "usage_window",
]

PRODUCTION = "https://api.usesynth.ai"
USAGE_PERIODS = ("current", "7d", "30d", "90d")
_VALID_ACTIONS = frozenset({"login", "logout", "status"})
_RETIRED_TOP_LEVEL_FIELDS = frozenset({"org_id", "plan"})
_PRINCIPAL_STRING_FIELDS = ("email", "user_id", "credential_kind", "principal_class")
_PRINCIPAL_LIST_FIELDS = ("scopes", "permissions")


CREDENTIAL_UNAVAILABLE = "customer_credential_unavailable"


def _credential_unavailable(detail: str) -> AdapterError:
    return AdapterError(AdapterCode(CREDENTIAL_UNAVAILABLE, detail), uncertain=False)


class BrowserLoginRequiresTTY(ValueError):
    """Browser sign-in needs an interactive caller to complete OAuth consent."""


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
        raise _credential_unavailable(error.code.value) from error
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
        return {
            **result,
            "usage_state": "denied_scope",
            "usage_message": "Synth usage requires account:usage:read.",
            "usage_error": error.code,
        }
    except (AccountPayloadError, SynthError) as error:
        return {
            **result,
            "usage_state": "partial",
            "usage_message": "Synth usage could not be fully read.",
            "usage_error": error.code,
        }
    return {**result, "usage_state": "ok"}


def signed_out_usage() -> dict[str, str]:
    return {"usage_state": "signed_out", "usage_message": "Sign in to view Synth usage."}


def account_status(
    *,
    period: str = "current",
    include_records: bool = False,
    cursor: str | None = None,
    bounds: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Local credentials, Core's account receipt, and Console's usage summary."""
    from synth_ai import SynthClient

    from .limits import LIMITS

    result = local_status()
    if not result["authenticated"] and not beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return {**result, **signed_out_usage()}
    try:
        base, token = customer()
        receipt = account_receipt(base, token)
    except AdapterError as error:
        if error.kind.status == 401:
            return {**result, **signed_out_usage(), "authenticated": False}
        return {
            **result,
            "usage_state": "denied_scope" if error.kind.status == 403 else "partial",
            "usage_message": (
                "Synth account access was denied."
                if error.kind.status == 403
                else "Synth account could not be verified."
            ),
            "usage_error": error.code,
        }
    except JSONDecodeError:
        return {
            **result,
            "usage_state": "partial",
            "usage_message": "Synth account returned invalid JSON.",
            "usage_error": "account_payload_invalid",
        }
    with SynthClient(
        api_key=token, base_url=base, timeout=LIMITS.synth_client_timeout_seconds, retries=0
    ) as sdk:
        result.update(
            account_usage(
                sdk, period=period, include_records=include_records, cursor=cursor, bounds=bounds
            )
        )
    result.update(authenticated=result["usage_state"] != "signed_out", account=receipt)
    return result

def reauthenticate(device: bool | None = None) -> str:
    """Renew the SDK session without changing inference enrollment.

    ``device=None`` signs in through the browser when one can open and falls back
    to the RFC 8628 device flow (the CLI's ``login --device``) when none can.
    """
    from . import oauth
    from .enrollment import changing_credentials
    from .synth_authority import AuthorityRefused, sdk_error

    SynthError = sdk_error("login")

    if beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return (
            "Synth uses SYNTH_CODE_CUSTOMER_KEY · update or unset it to change accounts"
        )
    try:
        with changing_credentials():
            sdk = authority()
            if device is None:
                device = not oauth.browser_available()
            if device:
                oauth.login_device(sdk, show=oauth.show_device_code)
            else:
                oauth.login_pkce(sdk)
            account_receipt(*customer())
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
    return "sdk_error"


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


def lifecycle(
    action: str,
    device: bool = False,
    *,
    account_only: bool = False,
    ceiling_micros: int = 50000,
    allow_paid: bool = False,
    renew: bool = False,
    with_index: bool = False,
    allow_browser_login: bool = True,
) -> dict[str, Any]:
    if action not in _VALID_ACTIONS:
        raise ValueError(f"unknown_account_action:{action}")
    if with_index and not edition.feature_available(edition.Feature.INDEX):
        raise edition.EditionUnavailable(edition.Feature.INDEX)
    from .synth_authority import AuthorityRefused, sdk_error

    SynthError = sdk_error(action if action != "status" else "account")

    try:
        from .enrollment import changing_credentials

        with changing_credentials(create=action == "login"):
            return _lifecycle(
                action, device, account_only, ceiling_micros, allow_paid, renew, with_index,
                allow_browser_login=allow_browser_login,
            )
    except (SynthError, AuthorityRefused) as error:
        raise RuntimeError(f"Synth account request failed: {_refusal_code(error)}") from error


def _lifecycle(
    action: str,
    device: bool,
    account_only: bool,
    ceiling_micros: int,
    allow_paid: bool,
    renew: bool,
    with_index: bool,
    *,
    allow_browser_login: bool,
) -> dict[str, Any]:
    from . import enrollment

    if action == "login" and (
        type(ceiling_micros) is not int
        or not 1 <= ceiling_micros <= 1000000
        or (account_only and allow_paid)
    ):
        raise InvalidInferenceConsent("invalid_inference_consent")
    removed = None
    sdk = authority()
    if action == "login" and with_index and beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        raise ValueError("index_consent_requires_interactive_signin")
    if action == "login" and (renew or with_index or sdk.status().source != "oauth"):
        if not device and not allow_browser_login:
            raise BrowserLoginRequiresTTY("Browser sign-in requires an interactive terminal (TTY).")
        from . import oauth

        # Index permissions are requested only on explicit opt-in, never by default.
        options = (
            {"scopes": oauth.SYNTH_CODE_OAUTH_SCOPES + oauth.INDEX_OAUTH_SCOPES}
            if with_index
            else {}
        )
        if device:
            oauth.login_device(sdk, show=oauth.show_device_code, **options)
        else:
            oauth.login_pkce(sdk, **options)
    elif action == "logout":
        # Revoke the parent checkout key server-side while the OAuth grant is still
        # active so even a copied local Shoal session lease is invalidated immediately.
        if sdk.status().base_url == PRODUCTION:
            logout_base = logout_bearer = None
            if sdk.status().source == "oauth" and not beta_env(
                "SYNTH_CODE_CUSTOMER_KEY"
            ):
                try:
                    logout_base, logout_bearer = customer()
                except AdapterError:
                    logout_base = logout_bearer = None
            removed = enrollment.forget(base=logout_base, bearer=logout_bearer)
        sdk.logout()
    status = sdk.status().model_dump(mode="json")
    if beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        status.update(authenticated=True, source="customer_environment")
    if action == "logout":
        status["account_state"] = "logged_out"
        status["inference_grant"] = "logged_out"
        if removed:
            status["inference_logout"] = removed
        return status
    account: dict[str, Any] | AdapterError | None = None
    if not status["authenticated"]:
        status["account_state"] = "unauthenticated"
    else:
        try:
            account = status["account"] = account_receipt(*customer())
            status["account_state"] = "verified"
        except AdapterError as error:
            account = error
            status["account_state"] = str(error)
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
                    account_base, account_bearer = customer()
                except AdapterError:
                    account_base = account_bearer = None
            enrollment.forget(base=account_base, bearer=account_bearer)
        status["inference_grant"] = "account_only"
    elif status["account_state"] != "verified":
        status["inference_grant"] = "account_unverified"
    else:
        try:
            if action == "login":
                lease = enrollment.enroll(ceiling_micros, allow_paid, renew=renew)
            else:
                lease = enrollment.active()[1]
            status.update(inference_grant="verified", inference=lease)
        except AdapterError as error:
            status["inference_grant"] = str(error)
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
    return status
