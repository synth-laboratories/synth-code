"""Who a pinned Index citation belongs to, and what may be done with it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypeAlias

__all__ = ("AccountGap", "PinAccess", "PinCustody", "PinReader", "PinRetention", "UnknownAccount")


class AccountGap(StrEnum):
    """Why nobody can say which account is signed in now."""

    OFFLINE = "offline"
    NOT_LINKED = "not_linked"
    COMMAND_MISSING = "command_missing"
    COMMAND_UNSAFE = "command_unsafe"
    COMMAND_FAILED = "command_failed"
    TIMED_OUT = "timed_out"
    SIGNED_OUT = "signed_out"
    NO_INDEX_ACCESS = "no_index_access"
    UNREADABLE = "unreadable"
    UNREACHABLE = "unreachable"

    @property
    def why(self) -> str:
        return _GAP_WHY[self]


_GAP_WHY = {
    AccountGap.OFFLINE: "Synth Code is offline, so the account could not be checked",
    AccountGap.NOT_LINKED: "this notebook is set up apart from your Synth account",
    AccountGap.COMMAND_MISSING: "the synth-code command that checks the account is not installed",
    AccountGap.COMMAND_UNSAFE: "the synth-code command that checks the account is not in a safe place",
    AccountGap.COMMAND_FAILED: "the installed synth-code could not check the account; update it",
    AccountGap.TIMED_OUT: "checking the account took too long",
    AccountGap.SIGNED_OUT: "no Synth account is signed in",
    AccountGap.NO_INDEX_ACCESS: "the signed-in account may not use Synth Index",
    AccountGap.UNREADABLE: "the saved Synth sign-in could not be read",
    AccountGap.UNREACHABLE: "Synth could not be reached to check the account",
}


@dataclass(frozen=True, slots=True)
class UnknownAccount:
    """The account was asked for and is not known. It never reads the text of a pin."""

    gap: AccountGap


# Who reads the pins now: the mark of an account that was just checked, why there is none, or
# ``None`` when the caller did not ask.
PinReader: TypeAlias = str | UnknownAccount | None


class PinAccess(StrEnum):
    """What Synth Index last said about this account's right to read the cited source."""

    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"
    REVOKED = "revoked"


class PinRetention(StrEnum):
    """Whether the source allows a local copy of its text."""

    PERMITTED = "permitted"
    NOT_PERMITTED = "not_permitted"
    # A pin from before this field. Its saved text stays in the file.
    UNSTATED = "unstated"


@dataclass(frozen=True, slots=True)
class PinCustody:
    """Whose pin this is and what may be done with it. ``released_at``: the owner approved its release."""

    account: str | None = None
    access: PinAccess = PinAccess.UNCONFIRMED
    retention: PinRetention = PinRetention.UNSTATED
    released_at: str | None = None

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> PinCustody:
        raw = entry.get("custody")
        if raw is None:
            return cls()
        try:
            return cls(raw["account"], PinAccess(raw["access"]), PinRetention(raw["retention"]), raw["released_at"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("a pinned index citation has invalid custody fields") from error

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account, "access": self.access.value,
            "retention": self.retention.value, "released_at": self.released_at,
        }
