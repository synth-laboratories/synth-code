"""What a person reads about the runtime's model list (SUB-611, SUB-613).

Where the list comes from, what a model costs, and why it cannot be used now with the way to
change that. The terminal, the Mac app and `synth-code model matrix` all read these words here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from .model_catalog import (
    AvailabilityReason,
    CatalogOrigin,
    FundingSource,
    ListFault,
    ModelCatalogEntry,
    ModelListResponse,
    PriceUnits,
)
from .model_privacy import privacy
from .model_routes import provider_routes

__all__ = ["Remedy", "Unavailable", "choosable", "cost_label", "heading", "picker_details", "unavailable"]

_NOT_REPORTED = "not reported"
_FUNDING = {
    FundingSource.SYNTH_FREE: "Free",
    FundingSource.SYNTH_ALLOWANCE: "Synth allowance",
    FundingSource.SYNTH_PAID: "Synth paid",
    FundingSource.CHATGPT_SUBSCRIPTION: "ChatGPT subscription",
    FundingSource.BYOK: "BYOK",
    FundingSource.LOCAL: "Local",
    FundingSource.UNKNOWN: f"Price {_NOT_REPORTED}",
}
_FAULTS = {
    ListFault.SIGNED_OUT: "sign in needed",
    ListFault.NOT_ELIGIBLE: "account not eligible",
    ListFault.ALLOWANCE_EXHAUSTED: "allowance used up",
    ListFault.RENEWAL_DUE: "sign-in renews with the next message",
    ListFault.UNVERIFIED_ROUTE: "not checked for this key",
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
        return "/login codex" if provider == "chatgpt-subscription" else "/login synth"


@dataclass(frozen=True, slots=True)
class Unavailable:
    label: str
    remedy: Remedy | None = None


_UNAVAILABLE = {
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
    grant = entry.authorization
    return grant.authorized or grant.availability is AvailabilityReason.NOT_CHECKED


def unavailable(entry: ModelCatalogEntry) -> Unavailable | None:
    """Why the model cannot be used now. None when it can be chosen."""
    if choosable(entry):
        return None
    return _UNAVAILABLE.get(entry.authorization.availability, _UNAVAILABLE[AvailabilityReason.UNAVAILABLE])


def _amount(micros: int, currency: str) -> str:
    text = f"{Decimal(micros) / 1_000_000:.6f}".rstrip("0")
    whole, cents = text.split(".")
    return f"{'$' if currency == 'USD' else currency + ' '}{whole}.{cents:0<2}"


def cost_label(funding: FundingSource, price: PriceUnits | None) -> str:
    """Who pays, and the rate when the provider gave one. A missing rate is never shown as zero."""
    if funding is FundingSource.SYNTH_FREE:
        return _FUNDING[funding]
    rates = [] if price is None else [
        f"{name} {_amount(micros, price.currency)}"
        for name, micros in (("in", price.input_micros_per_unit), ("out", price.output_micros_per_unit))
        if micros is not None
    ]
    if not rates:
        return _FUNDING[funding]
    unit = "1M tokens" if price.unit == "per_1m_tokens" else price.unit.replace("_", " ").removeprefix("per ")
    rate = f"{' · '.join(rates)} per {unit}"
    return rate if funding is FundingSource.UNKNOWN else f"{_FUNDING[funding]} · {rate}"


def _when(observed_at: str, now: datetime) -> str:
    at = datetime.fromisoformat(observed_at).astimezone(now.tzinfo)
    return f"{at:%H:%M}" if at.date() == now.date() else f"{at.day} {at:%b %Y, %H:%M}"


def heading(response: ModelListResponse, now: datetime | None = None) -> str:
    """Where the list comes from: fetched now, kept from when, or built in; and why it is not fresh."""
    now = now or datetime.now().astimezone()
    if response.origin is CatalogOrigin.BUNDLED or response.observed_at is None:
        source = "Built-in list"
    elif response.origin is CatalogOrigin.LIVE:
        source = f"Fetched {_when(response.observed_at, now)}"
    else:
        source = f"Kept from {_when(response.observed_at, now)}"
    return source if response.fault is None else f"{source} · {_FAULTS[response.fault]}"


def picker_details(response: ModelListResponse) -> Mapping[str, Mapping[str, object]]:
    """The rows `/model` and the Mac app's model list show, from the runtime's own records."""
    source = heading(response)
    rows: dict[str, Mapping[str, object]] = {}
    for entry in response.models:
        model = entry.identity.model_id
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
