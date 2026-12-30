"""The models of every signed-in account in one list, and the move of Core to the account of a chosen one."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import model_refresh, subscriptions
from .agent_accounts import ACCOUNTS, REFLECTION, AgentAccount, Connection, by_provider, route_by_provider

__all__ = ("AccountModels", "ReadModels", "accounts_models", "move_core", "offered_models", "validate_choice")

ReadModels = Callable[..., Mapping[str, Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class AccountModels:
    """What the terminal's list shows: the models by the name a person types, and the accounts to sign in to."""

    models: Mapping[str, Mapping[str, Any]]
    sign_in: tuple[str, ...] = field(default=())


def offered_models(client: Any, provider: str, wanted: object = None) -> Mapping[str, Mapping[str, Any]]:
    """The rows the runtime keeps for PROVIDER. It asks the provider only if they do not offer WANTED, or any model."""
    if (account := by_provider(provider)) is not None and account.connection is Connection.API_KEY \
            and model_refresh.unasked(client, provider):
        return model_refresh.selectable_models(client, provider)
    rows = model_refresh.kept_models(client, provider)
    if any(row.get("selectable") and wanted in (None, model) for model, row in rows.items()):
        return rows
    return model_refresh.selectable_models(client, provider)


def _sign_in(account: AgentAccount) -> str:
    state = subscriptions.key_account(account).state if account.connection is Connection.API_KEY else "Signed out"
    return f"{account.label} · {state} · /login {account.key}"


def accounts_models(
    client: Any, read: ReadModels, target: Mapping[str, Any], typed: str | None = None,
) -> AccountModels:
    """TARGET's own models first, then those of each other signed-in account, named `account/model`.

    An account that cannot be read takes no other one away. One that is signed out has no models here.
    The account of a TYPED `account/model` is asked again when its kept list lacks that model.
    """
    from .core_accounts import signed_out_providers

    key, _, wanted = (typed or "").partition("/")
    signed_out, present = signed_out_providers(), target["provider"]
    supported = target.get("supported_by_provider") or {present: target.get("supported_model_ids")}
    models: dict[str, Mapping[str, Any]] = {}
    refused: ValueError | None = None
    for provider in dict.fromkeys((present, *supported)):
        if provider in signed_out:
            continue
        if provider == REFLECTION.provider and not subscriptions.reflection_signed_in():
            continue
        account = route_by_provider(provider)
        local = provider == "on-device"
        if account is None and not local and provider != present:
            continue
        label = "On-device" if local else (provider if account is None else account.label)
        route_key = "local" if local else account.key if account is not None else None
        try:
            rows = read(provider) if provider == present else offered_models(
                client, provider, wanted if route_key == key and wanted else None)
        except ValueError as error:
            refused = refused or error
            continue
        for model, row in rows.items():
            if provider == present:
                models[model] = {**row, "account": label}
            elif route_key is not None and row.get("selectable"):
                models[f"{route_key}/{model}"] = {**row, "account": label, "provider": provider, "model": model}
    if refused is not None and not models:
        raise refused
    waiting = (account for account in ACCOUNTS if account.provider in signed_out and account.provider in supported)
    return AccountModels(models, tuple(_sign_in(account) for account in waiting))


def validate_choice(row: Mapping[str, Any], effort: str | None, tier: str | None = None) -> None:
    """Check the entire selection against one offer before touching the conversation."""
    if not row.get("selectable", True):
        raise ValueError("model_unavailable")
    if effort is not None and effort not in row.get("efforts", ()):
        raise ValueError("effort_unavailable")
    if tier is not None and tier not in row.get("service_tiers", {}):
        raise ValueError("speed_unavailable")


def move_core(
    client: Any, owner: Mapping[str, Any], provider: str, model: object, *,
    effort: str | None = None, tier: str | None = None, before_assign: Callable[[], None] | None = None,
) -> tuple[str, Mapping[str, Any]]:
    """Move Core to the account PROVIDER, a key or a provider id, if it is signed in and offers MODEL."""
    key = next((k for k, v in subscriptions.ROUTE_BINDINGS.items() if provider in (k, v)), None)
    if not key:
        raise ValueError("provider_unavailable")
    subscriptions.require_signed_in(subscriptions.ROUTE_BINDINGS[key])
    details = offered_models(client, subscriptions.ROUTE_BINDINGS[key], model)
    if not details.get(model, {}).get("selectable", False):
        raise ValueError("model_unavailable")
    validate_choice(details[model], effort, tier)
    if not owner.get("profile_revision"):
        raise ValueError("No active profile")
    if before_assign is not None:
        before_assign()
        subscriptions.require_signed_in(subscriptions.ROUTE_BINDINGS[key])
    scope = subscriptions.core_scope(owner["profile"], key)
    subscriptions.assign(client, f"set {key} {scope}", owner["profile"], owner["profile_revision"])
    return subscriptions.ROUTE_BINDINGS[key], details


def checked_offer(client: Any, provider: str, model: str, effort: str | None) -> Mapping[str, Any]:
    """Resolve a desktop slash command against the runtime's current account list."""
    subscriptions.require_signed_in(provider)
    row = model_refresh.kept_models(client, provider).get(model)
    if not row or not row.get("selectable"):
        raise ValueError("model_unavailable")
    validate_choice(row, effort)
    return row


def slash_model(client: Any, token: str) -> tuple[str, str]:
    """Resolve an explicit route or an unambiguous catalog match without switching accounts."""
    routes = subscriptions.ROUTE_BINDINGS
    if "/" in token:
        key, model = token.split("/", 1)
        provider = routes.get(key.lower(), key)
        if not model or provider not in routes.values():
            raise ValueError("provider_unavailable")
        return provider, model
    providers = ["morph-subscription", "reflection-subscription", "chatgpt-subscription", "inkling-2-mini"]
    if subscriptions.on_device_on():
        providers.append("on-device")
    needle = token.casefold()
    exact, partial = [], []
    for provider in providers:
        for model, row in model_refresh.kept_models(client, provider).items():
            if needle in (model.casefold(), str(row.get("label") or "").casefold()):
                exact.append((provider, model))
            elif needle in model.casefold():
                partial.append((provider, model))
    matches = exact or partial
    if not matches:
        raise ValueError(f"Unknown model: {token}")
    if len(matches) != 1:
        raise ValueError("ambiguous_model")
    return matches[0]
