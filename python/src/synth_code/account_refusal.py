"""The typed CLI refusal for a Synth sign-in or account authority failure.

``AuthorityRefused`` (the sign-in authority) and ``AdapterError`` (the account and
inference HTTP authorities) reach the CLI directly or wrapped (``account.lifecycle``
re-raises them as ``RuntimeError`` with the refusal as ``__cause__``). This module finds
the refusal in the exception chain and renders one ``{"error": {...}}`` object with the
code, service, stage, upstream status, cause and next action. It never carries token
values: ``AuthorityRefused.cause`` and ``AdapterError.code`` are token-free by contract.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypedDict

from .account_http import AdapterError
from .provider_fault import Code, exception_fault
from .synth_authority import AuthorityRefusal, AuthorityRefused

__all__ = ["AccountRefusalPayload", "account_refusal"]

SERVICE = "synth-account"
LOGIN_HINT = "Your Synth sign-in has expired or cannot be used; run `synth-code login --device` to sign in again"
_HINTS = {
    Code.SIGNED_OUT: LOGIN_HINT,
    Code.ACCESS_DENIED: "Your Synth account is not authorized for this; check the signed-in account with `synth-code account` or sign in again with `synth-code login --device`",
    Code.QUOTA: "Your Synth allowance or balance is exhausted; check `synth-code account`",
    Code.PROVIDER_UNAVAILABLE: "The Synth account service is unreachable; check the network and retry",
}
# Authority refusals whose next action is not signing in again.
_AUTHORITY_HINTS = {
    AuthorityRefusal.CREDENTIAL_FILE_PERMISSIONS: "The Synth credential file is readable by other users; restrict it with `chmod 600 ~/.config/synth/credentials.json`",
    AuthorityRefusal.CREDENTIAL_STORE_BUSY: "Wait for the other Synth sign-in or credential refresh to finish, then retry",
    AuthorityRefusal.SIGN_IN_CHANGED: "Another sign-in replaced the one that this work began with; start it again",
    AuthorityRefusal.TOKEN_REFRESH_UNAVAILABLE: "The Synth sign-in service is unreachable; check the network and retry",
}
# The account client raises one class for both; `account_refusal` tells them apart.
_SDK_HINTS = {
    "invalid_api_base_url": "SYNTH_API_BASE_URL is not a usable address; correct it or remove it",
    "account_sdk_error": "You are not signed in to Synth; run `synth-code login`",
}
_DEFAULT_HINT = "The Synth account service refused the request; retry, or sign in again with `synth-code login --device`"


class AccountRefusalPayload(TypedDict):
    code: str
    service: str
    stage: str
    upstream_status: int | None
    cause: str
    hint: str


def _chain(error: BaseException):
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def account_refusal(error: BaseException) -> AccountRefusalPayload | None:
    """The typed refusal for a sign-in/account failure in ``error``'s chain, else ``None``."""
    chain = list(_chain(error))
    adapter = next((e for e in chain if isinstance(e, AdapterError)), None)
    authority = next((e for e in chain if isinstance(e, AuthorityRefused)), None)
    if adapter is None and authority is None:
        sdk_err = next(
            (
                e
                for e in chain
                if type(e).__name__ == "SynthError"
                and (type(e).__module__ or "").startswith("synth_ai")
            ),
            None,
        )
        if sdk_err is None:
            return None
        detail = str(sdk_err)
        low = detail.lower()
        code = (
            "invalid_api_base_url"
            if any(k in low for k in ("url", "scheme", "host", "invalid"))
            else "account_sdk_error"
        )
        return {
            "code": code,
            "service": SERVICE,
            "stage": "account_client",
            "upstream_status": None,
            "cause": detail,
            "hint": _SDK_HINTS[code],
        }
    if adapter is not None:
        code = adapter.code
        hint = _HINTS.get(exception_fault(adapter).code, _DEFAULT_HINT)
    else:
        code = f"customer_credential_unavailable:{authority.code.value}"
        hint = LOGIN_HINT
    if authority is not None:
        hint = _AUTHORITY_HINTS.get(authority.code, hint)
        stage, status, cause = authority.stage, authority.status, f"{authority.code.value}: {authority.cause}"
    else:
        stage, status, cause = "account_authority", adapter.kind.status, adapter.code
    return {
        "code": code,
        "service": SERVICE,
        "stage": stage,
        "upstream_status": status,
        "cause": cause,
        "hint": hint,
    }


def signed_out_line(receipt: Mapping[str, object]) -> str:
    """The receipt of `logout` as one line; what is still open is named with its command."""
    if receipt.get("source") == "customer_environment":
        return "Signed out · your own provider key is still set"
    grant = receipt.get("side_grant")
    later = grant.get("revoke_later") if isinstance(grant, Mapping) else None
    return f"Signed out · side agent access ends with `{later}`" if later else "Signed out"
