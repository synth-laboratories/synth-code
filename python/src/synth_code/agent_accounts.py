"""The accounts whose models an agent may use: one typed description for each, and the only list of them.

A person connects each of these in Synth Code. A key that only lies in a file or in the environment is no
account. The clients, the sign-in choice, the adapters and the runtime's question (`core_accounts.standing`)
all read this table; `DispatchProvider` (src/roles.rs) names the same providers.

One more provider that speaks OpenAI Chat Completions is one more entry here and its models in
`schema/model_routes.json` and `schema/model_records.json`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from urllib.parse import urlsplit

from .model_routes import ProviderRoutes, provider_routes

__all__ = [
    "ACCOUNTS",
    "CHATGPT",
    "PROVIDER_BINDINGS",
    "PROVIDER_ROUTES",
    "REFLECTION",
    "SYNTH",
    "AgentAccount",
    "Connection",
    "by_key",
    "by_provider",
    "key_accounts",
    "route_by_key",
    "route_by_provider",
]


class Connection(StrEnum):
    """How a person connects an account, and so where its credential is kept."""

    SYNTH_SIGN_IN = "synth_sign_in"  # the credential file of the Synth sign-in (`synth_authority`)
    CHATGPT_SIGN_IN = "chatgpt_sign_in"  # `auth.json` of the ChatGPT profile (`auth_session.profiles`)
    API_KEY = "api_key"  # a key in the owner's private folder, switched on for agents (`notebook_agent_keys`)


@dataclass(frozen=True, slots=True)
class AgentAccount:
    """One account. `origin` is the only address that gets its credential for a model step."""

    key: str  # what a person types: `/login KEY`
    provider: str  # the provider id in profiles, journals and model lists
    label: str
    terminal_label: str
    wire: str  # its name in the app's sign-in rows
    connection: Connection
    origin: str

    def __post_init__(self) -> None:
        address = urlsplit(self.origin)
        if address.scheme != "https" or not address.hostname or address.username or address.query or address.fragment:
            raise ValueError(f"agent account {self.key}: the origin is not a plain https address")

    @property
    def sign_in_required(self) -> str:
        """The code of a refusal while this account is not connected."""
        return f"{self.wire}_sign_in_required"

    @property
    def absent(self) -> str:
        """Its state while it is not connected. A key is not a sign-in, so nobody signs out of one."""
        return "Not connected" if self.connection is Connection.API_KEY else "Signed out"

    @property
    def models(self) -> ProviderRoutes:
        """Its built-in models. What the provider lists for the account decides which are offered."""
        routes = provider_routes(self.provider)
        if routes is None:
            raise ValueError(f"agent account {self.key}: no models in schema/model_routes.json")
        return routes


SYNTH: Final = AgentAccount("synth", "inkling-2-mini", "Synth", "Synth", "synth", Connection.SYNTH_SIGN_IN,
                            "https://shoal.usesynth.ai")
CHATGPT: Final = AgentAccount("codex", "chatgpt-subscription", "ChatGPT", "Codex", "chatgpt",
                              Connection.CHATGPT_SIGN_IN, "https://chatgpt.com/backend-api/codex")
_MORPH: Final = AgentAccount("morph", "morph-subscription", "Morph", "Morph", "morph", Connection.API_KEY,
                             "https://api.morphllm.com/v1")
REFLECTION: Final = AgentAccount("reflection", "reflection-subscription", "Reflection", "Reflection", "reflection",
                                 Connection.API_KEY, "https://api.reflection.ai/openai/v1")

# In the order in which they are shown, and in which Core looks for one when its own is signed out.
ACCOUNTS: Final[tuple[AgentAccount, ...]] = (
    SYNTH,
    CHATGPT,
    _MORPH,  # release:notebook
)
_ROUTE_ACCOUNTS: Final[tuple[AgentAccount, ...]] = (*ACCOUNTS, REFLECTION)
_BY_KEY: Final[Mapping[str, AgentAccount]] = MappingProxyType({account.key: account for account in ACCOUNTS})
_BY_PROVIDER: Final[Mapping[str, AgentAccount]] = MappingProxyType({account.provider: account for account in ACCOUNTS})
_ROUTE_BY_KEY: Final[Mapping[str, AgentAccount]] = MappingProxyType({account.key: account for account in _ROUTE_ACCOUNTS})
_ROUTE_BY_PROVIDER: Final[Mapping[str, AgentAccount]] = MappingProxyType(
    {account.provider: account for account in _ROUTE_ACCOUNTS}
)
# Single authoritative provider/route binding tables shared by CLI, TUI, Desktop picker, and runtime checks.
PROVIDER_BINDINGS: Final[Mapping[str, str]] = MappingProxyType(
    {account.key: account.provider for account in _ROUTE_ACCOUNTS}
)
PROVIDER_ROUTES: Final[Mapping[str, str]] = MappingProxyType(
    {
        **{account.key: account.provider for account in ACCOUNTS},
        "local": "on-device",
        REFLECTION.key: REFLECTION.provider,
    }
)


def by_key(key: str) -> AgentAccount | None:
    return _BY_KEY.get(key)


def by_provider(provider: object) -> AgentAccount | None:
    """The account behind PROVIDER; None for one that no person signs in to here."""
    return _BY_PROVIDER.get(provider) if isinstance(provider, str) else None


def route_by_key(key: str) -> AgentAccount | None:
    """The routed account behind KEY, including Reflection AI."""
    return _ROUTE_BY_KEY.get(key)


def route_by_provider(provider: object) -> AgentAccount | None:
    """The routed account behind PROVIDER, including Reflection AI."""
    return _ROUTE_BY_PROVIDER.get(provider) if isinstance(provider, str) else None


def key_accounts() -> tuple[AgentAccount, ...]:
    return tuple(account for account in ACCOUNTS if account.connection is Connection.API_KEY)
