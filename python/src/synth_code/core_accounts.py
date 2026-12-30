"""The accounts whose models Core can use, and which of them wait for a sign-in. Local files answer, never a network.

`require_account` is the one gate of agent work: without an account no thread starts and no agent takes a message.
A side grant is no account here. `standing` names it for the runtime alone, which lets side agents work on it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import codex_sub, edition, enrollment, grant, side_grant, subscriptions
from .agent_accounts import ACCOUNTS, REFLECTION, AgentAccount, Connection, route_by_provider
from .agent_labels import SIGN_IN_REQUIRED
from .model_capabilities import documented_capability
from .model_list_view import still_sold

if TYPE_CHECKING:
    from .client import Client

__all__ = ["AccountRow", "SignInRequired", "account_row", "connected_key", "fallback_key", "has_account", "load", "require_account",
           "signed_out_providers", "stand_in", "standing", "use_connected_account"]


class SignInRequired(ValueError):
    """No account that can run an agent is signed in here. Nothing was started or sent."""

    code = SIGN_IN_REQUIRED

    def __init__(self) -> None:
        super().__init__(self.code)


def stand_in() -> bool:
    """A beta or qualification run can bring its own session in place of an account."""
    return (edition.qualification_shoal_origin() is not None or edition.beta_env("SYNTH_CODE_FIXTURE") == "1"
            or grant.available())


def has_account() -> bool:
    return bool(standing()["signed_in"])


def require_account() -> None:
    """Refuse agent work until an account is signed in."""
    if not has_account():
        raise SignInRequired


def load() -> None:
    """Load what the answer needs, for a process that waits for the question. Reads no sign-in."""
    from synth_ai import _auth_models  # noqa: F401

    from .agent_accounts import key_accounts
    from .auth_session import service  # noqa: F401

    if key_accounts():
        from . import notebook_agent_keys  # noqa: F401


def standing() -> dict[str, object]:
    """The answer to the runtime, which starts turns too and reads no sign-in file itself (src/accounts.rs)."""
    if stand_in():
        return {"signed_in": True, "signed_out": [], "side_grant": False}
    signed_out = signed_out_providers()
    available = (
        any(
            provider not in signed_out
            for provider in subscriptions.ROUTE_BINDINGS.values()
            if provider != REFLECTION.provider
        )
        or subscriptions.reflection_signed_in()
    )
    return {"signed_in": available, "signed_out": sorted(signed_out),
            "side_grant": side_grant.holds(enrollment.SHOAL)}


def use_connected_account(client: Client, owner: Mapping[str, Any]) -> bool:
    """Move Core off an account that is signed out before it gets work, as a new run starts. False if it can stay."""
    key = connected_key(owner["profile"])
    if key is None:
        return False
    scope = subscriptions.core_scope(owner["profile"], key)
    subscriptions.assign(client, f"set {key} {scope}", owner["profile"], owner["profile_revision"])
    return True


def _auto_fallback_allowed(provider: str) -> bool:
    """Paid BYOK API-key accounts (e.g. Morph, Reflection) require explicit user selection; never silent fallback."""
    account = route_by_provider(provider)
    return account is None or account.connection is not Connection.API_KEY


def connected_key(profile: Mapping[str, object]) -> str | None:
    """The account that Core moves to because its own is signed out. None while Core can stay, or has nowhere to go."""
    signed_out = signed_out_providers()
    if not subscriptions.reflection_signed_in():
        signed_out = signed_out | {REFLECTION.provider}
    # Switching this Mac off must never reroute an existing local thread to a service.
    if profile.get("core") == "on-device" or profile.get("core") not in signed_out:
        return None
    return fallback_key(signed_out)


def fallback_key(signed_out: frozenset[str]) -> str | None:
    """Use the same eligible account order for the desktop preview and the next send."""
    return next(
        (
            key
            for key, provider in subscriptions.ROUTE_BINDINGS.items()
            if provider not in signed_out and _auto_fallback_allowed(provider)
        ),
        None,
    )


@dataclass(frozen=True, slots=True)
class AccountRow:
    """One account and its sign-in. `missing` is what this Mac lacks for it."""

    account: AgentAccount
    models: tuple[str, ...]
    missing: str | None

    def to_wire(self) -> dict[str, object]:
        return {
            "provider": self.account.wire, "label": self.account.label, "connection": self.account.connection.value,
            "models": list(self.models), "missing": self.missing,
        }


def signed_out_providers() -> frozenset[str]:
    """The providers whose account is signed out here."""
    missing = frozenset(account.provider for account in ACCOUNTS if not subscriptions.signed_in(account.key))
    return missing if subscriptions.on_device_on() else missing | {"on-device"}


def account_row(provider: str, models: Iterable[str]) -> AccountRow:
    account = route_by_provider(provider)
    if account is None:
        raise ValueError(f"no account behind {provider}")
    named = ((model, documented_capability(model)) for model in still_sold(models))
    needs_codex = account.connection is Connection.CHATGPT_SIGN_IN and codex_sub.codex_binary() is None
    return AccountRow(account, tuple(model if known is None else known.display_name for model, known in named),
                      codex_sub.CODEX_MISSING if needs_codex else None)
