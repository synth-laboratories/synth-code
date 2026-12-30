"""What the model menu and its button show of the accounts: a model that can be chosen, or the sign-in that opens it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..core_accounts import account_row, fallback_key
from ..model_list_view import Remedy
from ..model_routes import provider_routes
from ..subscriptions import BINDINGS, ROUTE_BINDINGS

__all__ = ("ModelButton", "ModelMenu", "menu_of")


class ModelButton(StrEnum):
    """What the button of the message box stands for.

    STAND_IN is the model of a connected account that Core moves to with the next message, because its own
    account is signed out. With SIGN_IN there is no message box: only the accounts stand there.
    """

    MODEL = "model"
    STAND_IN = "stand_in"
    CHOOSE_MODEL = "choose_model"
    SIGN_IN = "sign_in"


@dataclass(frozen=True, slots=True)
class ModelMenu:
    options: tuple[Mapping[str, Any], ...]
    sign_in: tuple[Mapping[str, object], ...]
    button: ModelButton
    stand_in: Mapping[str, Any] | None = None


def _stand_in(rows: Iterable[Mapping[str, Any]], signed_out: frozenset[str]) -> Mapping[str, Any] | None:
    """The first model of the account that `core_accounts.use_connected_account` moves Core to."""
    key = fallback_key(signed_out)
    provider = ROUTE_BINDINGS[key] if key else None
    routes = None if provider is None else provider_routes(provider)
    return None if routes is None else next(
        (row for row in rows if row["selectable"]
         and (row["provider_id"], row["model_id"]) == (routes.id, routes.default_model)), None)


def _awaits_sign_in(rows: list[Mapping[str, Any]]) -> bool:
    """The provider no longer takes the sign-in of this account."""
    return any(row.get("remedy") == Remedy.SIGN_IN.value for row in rows) and not any(row["selectable"] for row in rows)


def menu_of(options: Iterable[Mapping[str, Any]], supported: Mapping[str, Iterable[str]], core: str,
            signed_out: frozenset[str]) -> ModelMenu:
    """Each account once: its models among the options, or one row that signs it in. CORE is Core's provider."""
    rows = list(options)
    waiting = {
        provider for provider in dict.fromkeys((core, *supported))
        if provider in signed_out or _awaits_sign_in([row for row in rows if row["provider_id"] == provider])
    }
    usable = tuple(row for row in rows if row["provider_id"] not in waiting)
    stand_in = _stand_in(usable, signed_out) if core in signed_out and core != "on-device" else None
    if core not in waiting:
        button = ModelButton.MODEL
    elif stand_in is not None:
        button = ModelButton.STAND_IN
    else:
        button = ModelButton.CHOOSE_MODEL if any(row["selectable"] for row in usable) else ModelButton.SIGN_IN
    accounts = tuple(account_row(provider, supported[provider]).to_wire()
                     for provider in BINDINGS.values() if provider in waiting and provider in supported)
    return ModelMenu(usable, accounts, button, stand_in)
