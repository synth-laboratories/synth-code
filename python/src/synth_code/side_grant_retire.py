"""Sign-out also ends the side grant of this machine (SUB-304).

Actor: the person who signs out, or who names a grant to revoke. Operation: ask Core to revoke the
grant, then delete its file here. Resource: the balance the grant holds. Authority: that person's own
sign-in; Core checks that they own the grant's organization. The grant's token is never sent for this.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .account_http import AdapterError, api
from .side_grant import ENDED_FILENAME, FILENAME, GrantRefused, is_grant_id, read

__all__ = ["Local", "Remote", "Retired", "account_revoke", "retire", "revoke"]


class Local(StrEnum):
    REMOVED = "removed"
    NOT_REMOVED = "not_removed"


class Remote(StrEnum):
    REVOKED = "revoked"
    SIGNED_OUT = "signed_out"
    """No sign-in was left to ask Core with."""
    UNREACHABLE = "unreachable"
    REFUSED = "refused"
    UNREADABLE = "unreadable"
    """The file names no grant, so there was nothing to ask Core for."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Retired:
    grant_id: str | None
    local: Local
    remote: Remote
    code: str | None = None
    """Core's refusal code, with `refused` only."""

    def receipt(self) -> dict[str, str]:
        row = {"local": self.local.value, "remote_revocation": self.remote.value}
        if self.grant_id is not None:
            row["grant_id"] = self.grant_id
        if self.code is not None:
            row["code"] = self.code
        if self.later is not None:
            row["revoke_later"] = self.later
        return row

    @property
    def later(self) -> str | None:
        """The command that revokes the grant after the next sign-in."""
        if self.remote is Remote.REVOKED or self.grant_id is None:
            return None
        return f"synth-code account --revoke-side-grant {self.grant_id}"


def retire(sign_in: Path, credentials: Callable[[], tuple[str | None, str | None]]) -> Retired | None:
    """End the grant beside the `sign_in` file. `None`: no grant is installed, and nothing was asked.

    `credentials` gives Core's address and the person's token, and runs only when there is a grant.
    The file goes last: a stop before that leaves a grant that Core already refuses.
    """
    path = sign_in.with_name(FILENAME)
    try:
        grant = read(path)
    except GrantRefused:
        return Retired(grant_id=None, local=_remove(path), remote=Remote.UNREADABLE)
    if grant is None:
        return None
    base, bearer = credentials()
    remote, code = revoke(grant.grant_id, base, bearer)
    return Retired(grant_id=grant.grant_id, local=_remove(path), remote=remote, code=code)


def revoke(grant_id: str, base: str | None, bearer: str | None) -> tuple[Remote, str | None]:
    """Ask Core to revoke one grant. Only Core's own answer for this grant counts as revoked."""
    if not is_grant_id(grant_id):
        raise ValueError("side_grant_id_invalid")
    if not base or not bearer:
        return Remote.SIGNED_OUT, None
    try:
        answer: Any
        answer, _ = api(
            f"{base.rstrip('/')}/v1/synth-code/inference/side-grants/{grant_id}/revoke", bearer,
            method="POST", typed_core_errors=True,
        )
    except AdapterError as error:
        return (Remote.UNREACHABLE, None) if error.uncertain else (Remote.REFUSED, error.code)
    except ValueError:
        return Remote.REFUSED, "service_response_invalid"
    if not isinstance(answer, Mapping) or (answer.get("grant_id"), answer.get("state")) != (grant_id, "revoked"):
        return Remote.REFUSED, "service_response_invalid"
    return Remote.REVOKED, None


def account_revoke(grant_id: str) -> dict[str, str]:
    """`account --revoke-side-grant`: revoke with this machine's sign-in, or raise what stopped it."""
    from .account import customer

    if not is_grant_id(grant_id):
        raise AdapterError("side_grant_id_invalid", uncertain=False)
    remote, code = revoke(grant_id, *customer())
    if remote is not Remote.REVOKED:
        raise AdapterError(code or f"side_grant_{remote.value}", uncertain=remote is Remote.UNREACHABLE)
    return {"grant_id": grant_id, "remote_revocation": remote.value}


def _remove(path: Path) -> Local:
    try:
        path.unlink(missing_ok=True)
        path.with_name(ENDED_FILENAME).unlink(missing_ok=True)
    except OSError:
        return Local.NOT_REMOVED
    return Local.REMOVED
