"""An owner makes and lists side grants with this machine's sign-in (SUB-304).

Actor: the signed-in person. Operation: ask Core to hold money for one grant and save it as a file, or
read the organization's grants. Resource: that organization's balance. Authority: the person's own
sign-in; Core checks that they own the organization. The token goes from Core's answer into the file and
into nothing else: no refusal, receipt or list here can carry it.
"""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO, Final
from uuid import uuid4

from .account import PRODUCTION
from .account_http import AdapterError, api
from .account_summary import parse_instant
from .enrollment import SHOAL
from .side_grant import GrantRefused, SideGrant, is_grant_id
from .side_grant import from_wire as grant_from_wire
from .side_grant_retire import Remote, revoke

__all__ = ["GrantState", "OwnerCode", "OwnerRefused", "SideGrantRow", "Terms", "listed", "make", "not_as_asked",
           "refusal", "require_private"]

_PATH: Final = "/v1/synth-code/inference/side-grants"


class GrantState(StrEnum):
    ACTIVE = "active"
    EXHAUSTED = "exhausted"
    EXPIRED = "expired"
    REVOKED = "revoked"


class OwnerCode(StrEnum):
    """Why a grant was not made, listed or revoked. The first six are Core's own codes."""

    OWNER_REQUIRED = "side_grant_owner_required"
    UNKNOWN = "side_grant_unknown"
    REQUEST_INVALID = "side_grant_request_invalid"
    CREDITS = "shoal_insufficient_credits"
    ALLOWANCE = "weekly_allowance_exhausted"
    SIGN_IN_SCOPE = "shoal_session_scope_refused"
    ID_INVALID = "side_grant_id_invalid"
    NOT_OFFERED = "side_grant_not_offered"
    UNCONFIRMED = "side_grant_unconfirmed"
    ANSWER_INVALID = "side_grant_answer_invalid"
    FILE_EXISTS = "side_grant_file_exists"
    FILE_NOT_PRIVATE = "side_grant_file_not_private"
    FILE_UNWRITABLE = "side_grant_file_unwritable"


_CORE_LINES: Final = {
    OwnerCode.OWNER_REQUIRED: "Only an owner of the organization can manage side grants",
    OwnerCode.UNKNOWN: "Your organization has no side grant with this ID",
    OwnerCode.REQUEST_INVALID: "Synth refused the limit or the expiry; a side grant lasts 90 days at most",
    OwnerCode.ID_INVALID: "This is not the ID of a side grant",
    OwnerCode.CREDITS: "The organization's credits do not cover this limit",
    OwnerCode.ALLOWANCE: "The organization's weekly allowance is used up",
    OwnerCode.SIGN_IN_SCOPE: "This sign-in cannot manage side grants",
}


class OwnerRefused(RuntimeError):
    """One plain line, the typed code, and Core's HTTP status when Core gave the reason."""

    def __init__(self, code: OwnerCode, line: str, *, status: int | None = None, grant_id: str | None = None) -> None:
        self.code, self.line, self.status, self.grant_id = code, line, status, grant_id
        super().__init__(line)


def refusal(error: AdapterError, *, invalid: OwnerCode = OwnerCode.REQUEST_INVALID) -> OwnerRefused | None:
    """Core's answer about side grants, or None when the error is about the sign-in or the connection.

    Core has one code for every unusable request; INVALID says what this request could get wrong.
    """
    base, status = error.kind.base, error.kind.status
    if base in _CORE_LINES:
        code = invalid if base == OwnerCode.REQUEST_INVALID else OwnerCode(base)
        return OwnerRefused(code, _CORE_LINES[code], status=status)
    if status == 404:
        # A Core without these routes. An unknown grant has its own code above.
        return OwnerRefused(OwnerCode.NOT_OFFERED, "This Synth service does not offer side grants", status=status)
    return None


@dataclass(frozen=True, slots=True)
class Terms:
    """What the owner allows. Neither has a default."""

    spend_ceiling_micros: int
    lasts_seconds: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SideGrantRow:
    """One grant as Core lists it (`sideGrantView`)."""

    grant_id: str
    organization: str
    model: str
    scope: str
    state: GrantState
    spend_ceiling_micros: int
    settled_micros: int
    held_micros: int
    remaining_micros: int
    created_at: str
    created_by: str
    expires_at: int
    revoked_at: str | None
    revoked_by: str | None


_ROW_FIELDS: Final = frozenset(SideGrantRow.__dataclass_fields__)
_ROW_IDS: Final = ("grant_id", "organization", "created_by")
_ROW_AMOUNTS: Final = ("spend_ceiling_micros", "settled_micros", "held_micros", "remaining_micros", "expires_at")


def _row(value: object) -> SideGrantRow:
    if type(value) is not dict or value.keys() != _ROW_FIELDS:
        raise ValueError("fields")
    if any(type(value[name]) is not str for name in (*_ROW_IDS, "model", "scope", "state", "created_at")):
        raise ValueError("text")
    if any(type(value[name]) is not int or value[name] < 0 for name in _ROW_AMOUNTS):
        raise ValueError("amount")
    row = SideGrantRow(**(value | {"state": GrantState(value["state"])}))
    if not all(is_grant_id(name) for name in (row.grant_id, row.organization, row.created_by)):
        raise ValueError("identifier")
    if row.scope != "side_agents" or not is_grant_id(row.model) or parse_instant(row.created_at) is None:
        raise ValueError("terms")
    revoked = row.state is GrantState.REVOKED
    if revoked != (parse_instant(row.revoked_at) is not None) or revoked != (type(row.revoked_by) is str):
        raise ValueError("revocation")
    if not revoked and (row.revoked_at is not None or row.revoked_by is not None):
        raise ValueError("revocation")
    return row


def _rows(answer: object) -> tuple[SideGrantRow, ...]:
    if type(answer) is not dict or answer.keys() != {"grants"} or type(answer["grants"]) is not list:
        raise ValueError("list")
    rows = tuple(_row(value) for value in answer["grants"])
    if len({row.grant_id for row in rows}) != len(rows) or len({row.organization for row in rows}) > 1:
        raise ValueError("rows")
    return rows


def listed(base: str, bearer: str) -> tuple[SideGrantRow, ...]:
    """The organization's grants, newest first. Core lists the newest 200."""
    try:
        answer, _ = api(base.rstrip("/") + _PATH, bearer, method="GET", typed_core_errors=True)
        return _rows(answer)
    except AdapterError as error:
        raise refusal(error) or error from error
    except ValueError:
        raise OwnerRefused(OwnerCode.ANSWER_INVALID, "Synth sent a list of side grants that cannot be read") from None


def require_private(path: Path, mode: int) -> None:
    """Some mounted file systems give every new file to everybody, whatever mode was asked for."""
    if stat.S_IMODE(mode) & 0o077:
        raise OwnerRefused(OwnerCode.FILE_NOT_PRIVATE, f"{path} would be readable by other users")


@contextmanager
def _new_private_file(path: Path) -> Iterator[BinaryIO]:
    """A file that did not exist and that only its owner can read. It is gone again unless the block succeeds."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        raise OwnerRefused(OwnerCode.FILE_EXISTS, f"{path} already exists") from None
    except OSError as error:
        raise OwnerRefused(OwnerCode.FILE_UNWRITABLE, f"{path} cannot be written: {error.strerror}") from None
    try:
        with os.fdopen(descriptor, "wb") as stream:
            require_private(path, os.fstat(stream.fileno()).st_mode)
            yield stream
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _unconfirmed() -> OwnerRefused:
    line = "Synth did not confirm the side grant; one may exist without a file · `synth-code account --side-grants`"
    return OwnerRefused(OwnerCode.UNCONFIRMED, line)


def _asked(base: str, bearer: str, terms: Terms, expires_at: int) -> object:
    """Core's answer, asked once: Core shows a token once, so a second request could not return it."""
    request = {"request_id": uuid4().hex, "spend_ceiling_micros": terms.spend_ceiling_micros, "expires_at": expires_at}
    try:
        return api(base.rstrip("/") + _PATH, bearer, payload=request, typed_core_errors=True)[0]
    except AdapterError as error:
        if error.uncertain:
            raise _unconfirmed() from error
        raise refusal(error) or error from error
    except (ValueError, KeyboardInterrupt):
        raise _unconfirmed() from None


def _end(answer: object, base: str, bearer: str, code: OwnerCode, line: str) -> OwnerRefused:
    """Revoke a grant that was made and could not be kept, and say what became of it."""
    grant_id = answer.get("grant_id") if type(answer) is dict else None
    if type(grant_id) is not str or not is_grant_id(grant_id):
        return _unconfirmed()
    if revoke(grant_id, base, bearer)[0] is Remote.REVOKED:
        return OwnerRefused(code, f"{line}; the grant was revoked", grant_id=grant_id)
    later = f"{line}; the grant is still active · `synth-code account --revoke-side-grant {grant_id}`"
    return OwnerRefused(code, later, grant_id=grant_id)


def not_as_asked(grant: SideGrant, terms: Terms, expires_at: int, base: str) -> str | None:
    """What is wrong with the grant Core at BASE sent, or None."""
    if (grant.spend_ceiling_micros, grant.expires_at) != (terms.spend_ceiling_micros, expires_at):
        return "Synth sent a side grant with other terms"
    if base.rstrip("/") == PRODUCTION and grant.origin.rstrip("/") != SHOAL:
        return f"Synth sent a side grant for {grant.origin}"
    return None


def make(target: Path, terms: Terms, base: str, bearer: str) -> SideGrant:
    """Make one grant and save it at TARGET, which must be new. Nothing is asked before the file is ours."""
    expires_at = int(time.time()) + terms.lasts_seconds
    with _new_private_file(target) as stream:
        answer = _asked(base, bearer, terms, expires_at)
        try:
            grant = grant_from_wire(answer)
        except GrantRefused:
            raise _end(answer, base, bearer, OwnerCode.ANSWER_INVALID, "Synth sent a side grant that cannot be read") from None
        if (wrong := not_as_asked(grant, terms, expires_at, base)) is not None:
            raise _end(answer, base, bearer, OwnerCode.ANSWER_INVALID, wrong)
        try:
            stream.write(json.dumps(asdict(grant)).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        except OSError as error:
            line = f"{target} cannot be written: {error.strerror}"
            raise _end(answer, base, bearer, OwnerCode.FILE_UNWRITABLE, line) from None
    return grant
