"""The saved sign-in's token, as the calls that carry it see it: whose it is, and what a refusal of it means.

Only the standard library: the file and the renewal are in ``synth_authority``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Protocol, Self
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .synth_authority import SynthAuthority

__all__ = [
    "AuthorityRefusal",
    "AuthorityRefused",
    "SIGN_IN_OVER",
    "SameSignIn",
    "SignInRecord",
    "StoredBearer",
    "bearer_after_refusal",
    "asked_by_a_person",
    "known_marks",
    "person_asks",
    "sign_in_mark",
]


class AuthorityRefusal(StrEnum):
    """Why the sign-in authority refused; stable codes callers surface verbatim."""

    CREDENTIAL_FILE_UNREADABLE = "credential_file_unreadable"
    CREDENTIAL_FILE_INVALID = "credential_file_invalid"
    CREDENTIAL_FILE_PERMISSIONS = "credential_file_permissions"
    CREDENTIAL_STORE_BUSY = "credential_store_busy"
    CREDENTIAL_LOCK_UNSAFE = "unsafe_credential_lock"
    CREDENTIAL_LOCK_UNAVAILABLE = "credential_lock_unavailable"
    TOKEN_NOT_REFRESHABLE = "token_not_refreshable"
    TOKEN_REFRESH_REJECTED = "token_refresh_rejected"
    TOKEN_REFRESH_UNAVAILABLE = "token_refresh_unavailable"
    SIGN_IN_CHANGED = "sign_in_changed"


# Only a new sign-in helps after these. Any other refusal may pass.
SIGN_IN_OVER: Final = frozenset({
    AuthorityRefusal.TOKEN_NOT_REFRESHABLE,
    AuthorityRefusal.TOKEN_REFRESH_REJECTED,
})


class AuthorityRefused(Exception):
    """A typed sign-in authority refusal. ``cause`` never carries token values.

    Not a ``SynthError``: that class lives in the optional extra. Callers catch both.
    """

    def __init__(
        self, code: AuthorityRefusal, *, stage: str, status: int | None = None, cause: str
    ) -> None:
        super().__init__(f"{code.value} at {stage}" + (f" (HTTP {status})" if status else "") + f": {cause}")
        self.code = code
        self.stage = stage
        self.status = status
        self.cause = cause


_ASKED: Final[ContextVar[Callable[[], bool]]] = ContextVar("asked_by_a_person", default=lambda: False)


@contextmanager
def person_asks(now: Callable[[], bool] = lambda: True) -> Iterator[None]:
    """A person asks for what runs in here, when NOW says so: it need not wait for the pace of renewals."""
    token = _ASKED.set(now)
    try:
        yield
    finally:
        _ASKED.reset(token)


def asked_by_a_person() -> bool:
    return _ASKED.get()()


# Synth's code for an access token that ended. Only this refusal is answered with a renewal.
_TOKEN_ENDED: Final = "oauth_token_invalid"
# The mark of a sign-in that an older program saved without one: the refresh token it was renewed from.
_RENEWED_FROM: Final = "from:"


class SignInRecord(Protocol):
    access_token: str
    refresh_token: str | None


def sign_in_mark(record: SignInRecord) -> str | None:
    """The mark that RECORD's sign-in has, or gets when it is renewed. The SDK builds the same one."""
    return getattr(record, "sign_in_id", None) or _derived_mark(record)


def _derived_mark(record: SignInRecord) -> str | None:
    if record.refresh_token is None:
        return None
    return _RENEWED_FROM + hashlib.sha256(record.refresh_token.encode()).hexdigest()


def known_marks(record: SignInRecord) -> frozenset[str]:
    """Every mark that RECORD's sign-in can have after its next renewal.

    An older program drops a mark that it does not know. The renewal after that names the sign-in
    by its refresh token, so who holds that token knows it still.
    """
    return frozenset(mark for mark in (sign_in_mark(record), _derived_mark(record)) if mark is not None)


class SameSignIn(StrEnum):
    """Whether the saved sign-in is the one that a token came from."""

    YES = "yes"
    UNPROVEN = "unproven"
    NO = "no"

    @classmethod
    def of(cls, held: StoredBearer, record: SignInRecord) -> SameSignIn:
        now = sign_in_mark(record)
        if record.access_token == held or now in held.marks:
            return cls.YES
        if now is None or now.startswith(_RENEWED_FROM):
            return cls.UNPROVEN
        return cls.NO


class StoredBearer(str):
    """An access token of the saved sign-in. It knows its origin and file, so a refused one can be renewed.

    An API key stays a plain ``str``: it is never renewed, and never replaced by a sign-in.
    """

    base: str
    authority: SynthAuthority
    marks: frozenset[str]

    def __new__(cls, token: str, base: str, authority: SynthAuthority, marks: frozenset[str] = frozenset()) -> Self:
        bearer = super().__new__(cls, token)
        bearer.base = base
        bearer.authority = authority
        bearer.marks = marks
        return bearer

    def __repr__(self) -> str:
        return f"StoredBearer(base={self.base!r})"

    def belongs_to(self, url: str) -> bool:
        """Whether URL is at the origin that this token is for."""
        target, own = urlsplit(url), urlsplit(self.base)
        return (target.scheme, target.netloc) == (own.scheme, own.netloc)


def bearer_after_refusal(url: str, refused: str, status: int, code: object, *, reads: bool) -> StoredBearer | None:
    """The token with which a refused request may be sent once more, or None to show the refusal.

    READS: the request starts nothing and pays nothing. None too when the sign-in is gone. A
    renewal that failed for another reason, and a call that belongs to another sign-in than the
    saved one, raise ``AuthorityRefused``, which says more than the refusal does.
    """
    if (
        status != HTTPStatus.UNAUTHORIZED
        or code != _TOKEN_ENDED
        or not isinstance(refused, StoredBearer)
        or not refused.belongs_to(url)
    ):
        return None
    try:
        return refused.authority.replace_refused(refused, reads=reads)
    except AuthorityRefused as failure:
        if failure.code in (AuthorityRefusal.TOKEN_REFRESH_REJECTED, AuthorityRefusal.TOKEN_NOT_REFRESHABLE):
            return None
        raise
