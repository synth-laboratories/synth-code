"""The accounts to sign in to, on a terminal, before a session starts. The Mac app shows the same rows."""

from __future__ import annotations

from collections.abc import Callable

from . import subscriptions
from .agent_accounts import ACCOUNTS
from .core_accounts import AccountRow, SignInRequired, account_row, require_account
from .terminal_output import print_text

__all__ = ["sign_in_first"]


def _accounts() -> dict[str, AccountRow]:
    return {account.key: account_row(account.provider, account.models.models) for account in ACCOUNTS}


def _line(number: int, row: AccountRow) -> str:
    return " · ".join(part for part in (f"  {number}  {row.account.label}", ", ".join(row.models), row.missing) if part)


def sign_in_first(read: Callable[[str], str] = input, sign_in: Callable[[str], str] = subscriptions.synth_login) -> None:
    """Returns once an account is signed in. Raises `SignInRequired` when the person leaves the choice."""
    while True:
        try:
            require_account()
            return
        except SignInRequired:
            accounts = _accounts()
        keys = dict(enumerate(accounts, start=1))
        print_text("\n".join(["Sign in", *(_line(number, accounts[key]) for number, key in keys.items())]))
        try:
            answer = read("> ").strip()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if not answer:
            raise SignInRequired
        chosen = keys.get(int(answer)) if answer.isdecimal() else None
        if chosen is not None:
            try:
                print_text(sign_in(chosen))
            except (ValueError, OSError) as error:
                print_text(str(error))
