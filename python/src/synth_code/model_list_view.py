"""What a person reads about the runtime's model list (SUB-611, SUB-613).

Where the list comes from, what a model costs, and why it cannot be used now with the way to
change that. The terminal, the Mac app and `synth-code model matrix` all read these words here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING, Any

from .agent_accounts import by_provider
from .model_privacy import privacy
from .model_routes import ProviderRoutes, provider_routes

if TYPE_CHECKING:
    from .model_catalog import (
        AvailabilityReason,
        FundingSource,
        ListFault,
        ModelCatalogEntry,
        ModelListResponse,
        PriceUnits,
    )

__all__ = ["Remedy", "Unavailable", "built_in_details", "choosable", "cost_label", "heading", "picker_details", "still_sold", "unavailable",
           "unknown_model"]


def __getattr__(name: str) -> Any:
    """Preserve direct access to deferred catalog/capability symbols without eager attach imports."""
    if name == "documented_capability":
        from .model_capabilities import documented_capability

        return documented_capability
    if name in {
        "AvailabilityReason", "CatalogOrigin", "FundingSource", "ListFault",
        "ModelCatalogEntry", "ModelLifecycle", "ModelListResponse", "PriceUnits",
    }:
        from . import model_catalog

        return getattr(model_catalog, name)
    if name == "Decimal":
        from decimal import Decimal

        return Decimal
    if name == "get_close_matches":
        from difflib import get_close_matches

        return get_close_matches
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_NOT_REPORTED = "not reported"


@cache
def _funding_labels() -> Mapping[FundingSource, str]:
    from .model_catalog import FundingSource

    return {
        FundingSource.SYNTH_FREE: "Free",
        FundingSource.SYNTH_ALLOWANCE: "Synth allowance",
        FundingSource.SYNTH_PAID: "Synth paid",
        FundingSource.CHATGPT_SUBSCRIPTION: "ChatGPT subscription",
        FundingSource.BYOK: "Your key",
        FundingSource.LOCAL: "Local",
        FundingSource.UNKNOWN: f"Price {_NOT_REPORTED}",
    }


@cache
def _fault_labels() -> Mapping[ListFault, str]:
    from .model_catalog import ListFault

    return {
        ListFault.SIGNED_OUT: "sign in needed",
        ListFault.NOT_ELIGIBLE: "account not eligible",
        ListFault.ALLOWANCE_EXHAUSTED: "allowance used up",
        ListFault.RENEWAL_DUE: "sign-in renews with the next message",
        ListFault.UNVERIFIED_ROUTE: "live list unavailable for this sign-in",
        ListFault.ACCOUNT_CHANGED: "account changed",
        ListFault.UNREACHABLE: "provider unreachable",
        ListFault.INVALID_LIST: "provider list unreadable",
        ListFault.DAMAGED: "kept list was damaged",
    }


class Remedy(StrEnum):
    """What a person can do about a model that cannot be used now."""

    SIGN_IN = "sign_in"
    USAGE = "usage"

    def command(self, provider: str) -> str:
        """The terminal's command for it."""
        if self is Remedy.USAGE:
            return "/usage"
        if provider == "on-device":
            return "/login local"
        account = by_provider(provider)
        return "/login" if account is None else f"/login {account.key}"


@dataclass(frozen=True, slots=True)
class Unavailable:
    label: str
    remedy: Remedy | None = None


@cache
def _unavailable_reasons() -> Mapping[AvailabilityReason, Unavailable]:
    from .model_catalog import AvailabilityReason

    return {
        AvailabilityReason.UNAVAILABLE: Unavailable("Not available to this account"),
        AvailabilityReason.UNHEALTHY: Unavailable("Provider reports a fault"),
        AvailabilityReason.EXCLUDED: Unavailable("Account not eligible"),
        AvailabilityReason.UPGRADE_REQUIRED: Unavailable("Plan upgrade needed", Remedy.USAGE),
        AvailabilityReason.ALLOWANCE_EXHAUSTED: Unavailable("Allowance used up", Remedy.USAGE),
        AvailabilityReason.DEPRECATED: Unavailable("Being retired"),
        AvailabilityReason.SHUT_DOWN: Unavailable("Retired"),
        AvailabilityReason.SIGN_IN_NEEDED: Unavailable("Sign in needed", Remedy.SIGN_IN),
    }


def choosable(entry: ModelCatalogEntry) -> bool:
    """Whether the runtime takes this model now. A built-in model nobody checked stays open."""
    from .model_catalog import AvailabilityReason

    grant = entry.authorization
    return grant.authorized or grant.availability is AvailabilityReason.NOT_CHECKED


def unavailable(entry: ModelCatalogEntry) -> Unavailable | None:
    """Why the model cannot be used now. None when it can be chosen."""
    if choosable(entry):
        return None
    from .model_catalog import AvailabilityReason

    reasons = _unavailable_reasons()
    return reasons.get(entry.authorization.availability, reasons[AvailabilityReason.UNAVAILABLE])


def _amount(micros: int, currency: str) -> str:
    from decimal import Decimal

    text = f"{Decimal(micros) / 1_000_000:.6f}".rstrip("0")
    whole, cents = text.split(".")
    return f"{'$' if currency == 'USD' else currency + ' '}{whole}.{cents:0<2}"


def cost_label(funding: FundingSource, price: PriceUnits | None) -> str:
    """Who pays, and the rate when the provider gave one. A missing rate is never shown as zero."""
    from .model_catalog import FundingSource

    labels = _funding_labels()
    if funding is FundingSource.SYNTH_FREE:
        return labels[funding]
    rates = [] if price is None else [
        f"{name} {_amount(micros, price.currency)}"
        for name, micros in (("in", price.input_micros_per_unit), ("out", price.output_micros_per_unit))
        if micros is not None
    ]
    if not rates:
        return labels[funding]
    unit = "1M tokens" if price.unit == "per_1m_tokens" else price.unit.replace("_", " ").removeprefix("per ")
    rate = f"{' · '.join(rates)} per {unit}"
    return rate if funding is FundingSource.UNKNOWN else f"{labels[funding]} · {rate}"


def _when(observed_at: str, now: datetime) -> str:
    at = datetime.fromisoformat(observed_at).astimezone(now.tzinfo)
    return f"{at:%H:%M}" if at.date() == now.date() else f"{at.day} {at:%b %Y, %H:%M}"


def heading(response: ModelListResponse, now: datetime | None = None) -> str:
    """Where the list comes from: fetched now, kept from when, or built in; and why it is not fresh."""
    from .model_catalog import CatalogOrigin

    now = now or datetime.now().astimezone()
    if response.origin is CatalogOrigin.BUNDLED or response.observed_at is None:
        source = "Built-in list"
    elif response.origin is CatalogOrigin.LIVE:
        source = f"Fetched {_when(response.observed_at, now)}"
    else:
        source = f"Kept from {_when(response.observed_at, now)}"
    return source if response.fault is None else f"{source} · {_fault_labels()[response.fault]}"


def picker_details(response: ModelListResponse) -> Mapping[str, Mapping[str, object]]:
    """The rows `/model` and the Mac app's model list show, from the runtime's own records."""
    source = heading(response)
    rows: dict[str, Mapping[str, object]] = {}
    for entry in response.models:
        model = entry.identity.model_id
        if entry.identity.provider_id == "on-device" and not still_sold((model,)):
            # A warm runtime can still have a pre-upgrade list with draft weights.
            continue
        reason, terms = unavailable(entry), privacy(model)
        levels = entry.efforts.supported or ()
        tiers = {"standard": "default"} if provider_routes(entry.identity.provider_id) else {}
        rows[model] = {
            "label": entry.display_name if terms is None else terms.label,
            "source": source,
            "cost": cost_label(entry.commercial.funding_source, entry.commercial.price_units),
            "selectable": reason is None,
            "reason": None if reason is None else reason.label,
            "remedy": None if reason is None or reason.remedy is None else reason.remedy.value,
            "efforts": [level.value for level in levels],
            "default": entry.efforts.default.value if entry.efforts.default else None,
            "context_tokens": entry.limits.context_tokens,
            "tier": "standard",
            "service_tiers": tiers,
            **({} if terms is None else {"privacy": terms.lines}),
        }
    return rows


def still_sold(models: Iterable[str]) -> list[str]:
    """MODELS without those that their maker has shut down."""
    from .model_capabilities import documented_capability
    from .model_catalog import ModelLifecycle

    known = ((model, documented_capability(model)) for model in models)
    return [model for model, doc in known if doc is None or doc.catalog_lifecycle is not ModelLifecycle.SHUT_DOWN]


def built_in_details(routes: ProviderRoutes) -> Mapping[str, Mapping[str, object]]:
    """The rows of `picker_details` for a provider that no runtime has asked yet: the default first."""
    from .model_capabilities import documented_capability

    levels = [level.value for level in routes.efforts.levels]
    rows: dict[str, Mapping[str, object]] = {}
    for model in sorted(still_sold(routes.models), key=lambda model: (model != routes.default_model, model)):
        terms, known = privacy(model), documented_capability(model)
        label = terms.label if terms is not None else known.display_name if known is not None else model
        rows[model] = {
            "label": label, "source": "Built-in list", "selectable": True, "reason": None, "remedy": None, "efforts": levels,
            "default": None if routes.efforts.default is None else routes.efforts.default.value,
            "tier": "standard", "service_tiers": {"standard": "default"},
            **({} if terms is None else {"privacy": terms.lines}),
        }
    return rows


def unknown_model(asked: str, offered: Iterable[str]) -> str:
    """The refusal of a name that no list has, with the offered names that are close to it."""
    from difflib import get_close_matches

    # A person may leave out the account of `account/model` or type another one, or miss the capitals.
    def plain(name: str) -> str:
        return name.rsplit("/", 1)[-1].lower()

    names = list(dict.fromkeys(offered))
    close = get_close_matches(plain(asked), dict.fromkeys(map(plain, names)), n=3)
    near = [name for match in close for name in names if plain(name) == match]
    return f"Unknown model {asked}" + (f" · did you mean {' or '.join(near)}?" if near else "")
