"""How far each way to a model is trusted: which companies get the text, and what they may do with it (SUB-1519).

A route is a provider and a model, not a model name: the same model reached another way is another route.
It has two ratings, security and training. A route through several companies takes the lowest of each. A
company, a route or a model that is not on the list gets the worst of both. What a company says about
itself is shown and changes no rating. The list is `schema/route_trust.json`, and `model_access` enforces it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import IntEnum
from importlib.resources import files
from types import MappingProxyType
from typing import Final
from urllib.parse import urlsplit

__all__ = ["COMPANIES", "UNKNOWN", "Company", "RouteTrust", "Security", "Training", "is_loopback_origin", "route_trust"]

_SCHEMA: Final = "synth.route-trust.v1"
_LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})


class Security(IntEnum):
    """How well the text is guarded where it goes; more is better."""

    UNKNOWN = 0
    LOWER = 1
    HIGH = 2
    THIS_MAC = 3


class Training(IntEnum):
    """Whether the company trains on the text; more is better."""

    UNKNOWN = 0
    KNOWN = 1
    ASSUMED = 2
    PROBABLY_NOT = 3
    NEVER = 4


_SECURITY_WORDS: Final = {Security.UNKNOWN: "security not known", Security.LOWER: "lower security",
                          Security.HIGH: "high security", Security.THIS_MAC: "stays on this Mac"}
_TRAINING_WORDS: Final = {Training.UNKNOWN: "may train on it", Training.KNOWN: "trains on it",
                          Training.ASSUMED: "assume it trains on it", Training.PROBABLY_NOT: "probably does not train on it",
                          Training.NEVER: "does not train on it"}


@dataclass(frozen=True, slots=True)
class Company:
    id: str
    name: str
    security: Security
    training: Training
    claims: str  # its own words, shown as such
    source: str
    review_by: date | None  # None for a company nobody has rated yet


UNKNOWN: Final = Company("unknown", "a company we do not know", Security.UNKNOWN, Training.UNKNOWN, "", "No record", None)


@dataclass(frozen=True, slots=True)
class RouteTrust:
    """Every company that gets the text of a request, in the order it passes them."""

    companies: tuple[Company, ...]

    @property
    def security(self) -> Security:
        return min(company.security for company in self.companies)

    @property
    def training(self) -> Training:
        return min(company.training for company in self.companies)

    @property
    def line(self) -> str:
        """`Synth, OpenRouter, Prime Intellect · lower security · probably does not train on it`."""
        names = ", ".join(company.name for company in self.companies)
        return f"{names} · {_SECURITY_WORDS[self.security]} · {_TRAINING_WORDS[self.training]}"

    def due(self, today: date) -> tuple[Company, ...]:
        """The companies whose facts are to be checked again."""
        return tuple(company for company in self.companies if company.review_by is None or company.review_by <= today)


def _company(raw: Mapping[str, str | None]) -> Company:
    return Company(raw["id"], raw["name"], Security[raw["security"].upper()], Training[raw["training"].upper()], raw["claims"],
                   raw["source"], None if raw["review_by"] is None else date.fromisoformat(raw["review_by"]))


def _load() -> tuple[tuple[Company, ...], Mapping[tuple[str, str | None], RouteTrust]]:
    document = json.loads(files("synth_code").joinpath("schema/route_trust.json").read_text("utf-8"))
    if document["schema"] != _SCHEMA:
        raise ValueError(f"route_trust_schema: {document['schema']}")
    rated = tuple(_company(raw) for raw in document["companies"])
    companies = {company.id: company for company in (*rated, UNKNOWN)}
    return rated, MappingProxyType({(raw["provider"], raw["model"]): RouteTrust(tuple(companies[name] for name in raw["companies"]))
                             for raw in document["routes"]})


COMPANIES, _ROUTES = _load()
_UNLISTED: Final = RouteTrust((UNKNOWN,))


def is_loopback_origin(origin: str) -> bool:
    """Whether ORIGIN is a plain loopback HTTP address on this Mac (127.0.0.1, localhost, or [::1])."""
    if (
        not isinstance(origin, str)
        or not origin
        or "\\" in origin
        or any(ch in origin for ch in ("\x00", "\r", "\n", " ", "\t"))
    ):
        return False
    parsed = urlsplit(origin)
    if parsed.scheme.lower() != "http" or parsed.username is not None or parsed.password is not None or not parsed.netloc:
        return False
    netloc = parsed.netloc
    if "@" in netloc:
        return False
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            return False
        authority_host = netloc[1:end].lower()
    else:
        authority_host = netloc.partition(":")[0].lower()
    parsed_host = (parsed.hostname or "").lower()
    if authority_host not in _LOOPBACK_HOSTS or parsed_host not in _LOOPBACK_HOSTS or authority_host != parsed_host:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    return not parsed.query and not parsed.fragment


def route_trust(provider: str, model: str, origin: str | None = None) -> RouteTrust:
    """The ratings of MODEL through PROVIDER. One that is not on the list is trusted least.

    A route rated ``Security.THIS_MAC`` keeps that rating only for a loopback origin (127.0.0.1,
    localhost, or [::1]); any non-loopback origin is treated as unlisted.
    """
    from .route_trust_overrides import apply_to_trust, trust_for_endpoint

    base = _ROUTES.get((provider, model)) or _ROUTES.get((provider, None))
    if base is None:
        base = trust_for_endpoint(provider) or _UNLISTED
    trust = apply_to_trust(base)
    if trust.security is Security.THIS_MAC and origin is not None and not is_loopback_origin(origin):
        return _UNLISTED
    return trust
