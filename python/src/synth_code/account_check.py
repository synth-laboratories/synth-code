"""Why an account read failed after a sign-in that worked (the owner's login of 21 December).

A sign-in and the account read behind it are two facts. ``login`` keeps a stored sign-in unless
Synth refuses it, so a slow or broken server is reported as an unfinished check, never as a
failed sign-in. ``AccountCheck`` is the one place that turns a refusal code into that cause.
"""

from __future__ import annotations

from enum import StrEnum

from .account_http import CREDENTIAL_UNAVAILABLE, SERVICE_HTTP, AdapterCode, AdapterError
from .sign_in_token import AuthorityRefusal

__all__ = ["AccountCheck", "sign_in_undecided", "signed_in_unchecked_line", "still_signed_in", "synth_unreachable"]


class AccountCheck(StrEnum):
    """What stopped the account read."""

    NO_ANSWER = "no_answer"
    SERVER_FAULT = "server_fault"
    RATE_LIMITED = "rate_limited"
    SIGN_IN_REFUSED = "sign_in_refused"
    ACCESS_DENIED = "access_denied"
    STORE_BUSY = "store_busy"
    UNREADABLE = "unreadable"

    @classmethod
    def of(cls, code: AdapterCode) -> AccountCheck:
        if code.base == "service_unreachable":
            return cls.NO_ANSWER
        if code.base == AuthorityRefusal.CREDENTIAL_STORE_BUSY:
            return cls.STORE_BUSY
        if code.base == CREDENTIAL_UNAVAILABLE:
            return _CREDENTIAL_CAUSES.get(code.detail or "", cls.UNREADABLE)
        if code.base == SERVICE_HTTP and code.status is not None:
            if code.status >= 500:
                return cls.SERVER_FAULT
            return _HTTP_CAUSES.get(code.status, cls.UNREADABLE)
        return cls.UNREADABLE

    @property
    def cause(self) -> str:
        return _CAUSES[self]

    @property
    def sign_in_holds(self) -> bool:
        """Whether the stored sign-in may still be good, so a new check needs no new sign-in."""
        return self is not AccountCheck.SIGN_IN_REFUSED

    @property
    def passes(self) -> bool:
        """Whether the same check can succeed later with nothing changed on this machine."""
        return self in _PASSING


_HTTP_CAUSES = {
    401: AccountCheck.SIGN_IN_REFUSED,
    403: AccountCheck.ACCESS_DENIED,
    429: AccountCheck.RATE_LIMITED,
}
_CREDENTIAL_CAUSES = {
    AuthorityRefusal.TOKEN_REFRESH_REJECTED.value: AccountCheck.SIGN_IN_REFUSED,
    AuthorityRefusal.TOKEN_NOT_REFRESHABLE.value: AccountCheck.SIGN_IN_REFUSED,
    AuthorityRefusal.TOKEN_REFRESH_UNAVAILABLE.value: AccountCheck.NO_ANSWER,
}
_CAUSES = {
    AccountCheck.NO_ANSWER: "Synth did not answer the account check",
    AccountCheck.SERVER_FAULT: "Synth answered the account check with a server fault",
    AccountCheck.RATE_LIMITED: "Synth is limiting account checks right now",
    AccountCheck.SIGN_IN_REFUSED: "Synth no longer accepts the saved sign-in",
    AccountCheck.ACCESS_DENIED: "Synth refused to show this account",
    AccountCheck.STORE_BUSY: "Another Synth Code process was changing the saved sign-in",
    AccountCheck.UNREADABLE: "The account reply could not be read",
}
_PASSING = frozenset(
    {
        AccountCheck.NO_ANSWER,
        AccountCheck.SERVER_FAULT,
        AccountCheck.RATE_LIMITED,
        AccountCheck.STORE_BUSY,
    }
)


def sign_in_undecided(code: AdapterCode) -> bool:
    """Whether no token could be had just now, while the saved sign-in still holds."""
    undecided = (CREDENTIAL_UNAVAILABLE, AuthorityRefusal.CREDENTIAL_STORE_BUSY)
    return code.base in undecided and AccountCheck.of(code).passes


def synth_unreachable(error: AdapterError) -> bool:
    """Whether an account call failed because Synth did not serve it, or another program held the sign-in."""
    check = AccountCheck.of(error.kind)
    return check.passes and check is not AccountCheck.RATE_LIMITED


def still_signed_in(code: AdapterCode) -> str:
    """What to say of a sign-in for which ``sign_in_undecided`` holds."""
    check = AccountCheck.of(code)
    said = "Synth cannot be reached" if check is AccountCheck.NO_ANSWER else check.cause
    return f"{said}. You are still signed in."


def signed_in_unchecked_line(code: AdapterCode, *, login: str) -> str:
    """One line: what is known, what is not, and the command that checks again.

    ``login`` is the sign-in command of the caller's surface. It finishes the account check and
    the Inkling setup with the saved sign-in, and opens a sign-in only when Synth refuses it.
    """
    check = AccountCheck.of(code)
    if not check.sign_in_holds:
        return f"{check.cause}. Run `{login}` to sign in again."
    known = "Signed in to Synth. The sign-in is saved."
    if check.passes:
        return (
            f"{known} {check.cause}, so your plan and Inkling are not confirmed yet. "
            f"Run `{login}` to check again. It uses the saved sign-in."
        )
    return (
        f"{known} {check.cause}, so your plan and Inkling are not confirmed. "
        "Run `synth-code account --json` for the reason."
    )
