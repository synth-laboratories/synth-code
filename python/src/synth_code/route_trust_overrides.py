"""Owner-controlled company rating overrides and own-endpoint trust records (SUB-1519).

Actor: the owner, through `/security rate` and `/security endpoint`. Operation: rate a company
(such as GitHub, which ships unrated) or record an owner-operated model endpoint with its host
security and no-training rating. Resource: `route-trust-overrides.json` (`0o600`) in Synth Code's
own folder. Authority: the owner alone; agents cannot edit this file. A file that cannot be read
fails closed so nothing trusts an unreadable override.

This module uses the standard library alone, matching `route_trust`, `company_blocks`, and `sent_log`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from .off_limits import own_folders
from .owner_file import exclusive
from .owner_file import replace as replace_file
from .plain_file import canonical, decode, read
from .project_rules import RulesUnreadable
from .route_trust import COMPANIES, UNKNOWN, Company, RouteTrust, Security, Training

__all__ = (
    "LIST",
    "CompanyOverride",
    "Overrides",
    "OverridesUnreadable",
    "OwnEndpoint",
    "apply_to_trust",
    "load",
    "normalize_company",
    "parse_security",
    "parse_training",
    "remove_company_rating",
    "remove_endpoint",
    "security_words",
    "set_company_rating",
    "set_endpoint",
    "training_words",
    "trust_for_endpoint",
    "validate_endpoint",
)

LIST: Final = "route-trust-overrides.json"
_SCHEMA: Final = "synth-route-trust-overrides/v1"
_TOP_KEYS: Final = frozenset({"schema", "companies", "endpoints"})
_COMPANY_KEYS: Final = frozenset({"id", "name", "security", "training", "updated"})
_ENDPOINT_KEYS: Final = frozenset({"name", "url", "security", "training", "updated"})
_SLUG: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_SECURITY_WORDS: Final = {
    Security.UNKNOWN: "security not known",
    Security.LOWER: "lower security",
    Security.HIGH: "high security",
    Security.THIS_MAC: "stays on this Mac",
}
_TRAINING_WORDS: Final = {
    Training.UNKNOWN: "may train on it",
    Training.KNOWN: "trains on it",
    Training.ASSUMED: "assume it trains on it",
    Training.PROBABLY_NOT: "probably does not train on it",
    Training.NEVER: "does not train on it",
}


class OverridesUnreadable(RulesUnreadable):
    """The owner's route trust overrides cannot be read, so fail closed."""


def security_words(rating: Security) -> str:
    return _SECURITY_WORDS[rating]


def training_words(rating: Training) -> str:
    return _TRAINING_WORDS[rating]


def parse_security(word: str) -> Security:
    """Parse a security rating word (`unknown`, `lower`, `high`, `this-mac`). Raises ValueError."""
    key = word.strip().upper().replace("-", "_")
    try:
        return Security[key]
    except KeyError as error:
        choices = ", ".join(member.name.lower().replace("_", "-") for member in Security)
        raise ValueError(f"Unknown security rating · {word.strip()} · one of {choices}") from error


def parse_training(word: str) -> Training:
    """Parse a training rating word (`unknown`, `known`, `assumed`, `probably-not`, `never`). Raises ValueError."""
    key = word.strip().upper().replace("-", "_")
    try:
        return Training[key]
    except KeyError as error:
        choices = ", ".join(member.name.lower().replace("_", "-") for member in Training)
        raise ValueError(f"Unknown training rating · {word.strip()} · one of {choices}") from error


def normalize_company(named: str) -> tuple[str, str]:
    """Return `(id, display_name)` for a known or custom company. Raises ValueError."""
    raw = named.strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"Invalid company name · {named!r}")
    slug = raw.casefold().replace(" ", "-")
    known = next((company for company in COMPANIES if slug in (company.id, company.name.casefold().replace(" ", "-"))), None)
    if known is not None:
        return known.id, known.name
    if slug == UNKNOWN.id or not _SLUG.match(slug):
        raise ValueError(f"Invalid company id · {raw} · use letters, digits, '-' or '_'")
    return slug, raw


def _validate_url(raw: str) -> str:
    url = raw.strip()
    if not url or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
        raise ValueError(f"Invalid endpoint URL · {raw!r}")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Endpoint URL must be http:// or https:// with a host · {url}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"Endpoint URL must not include embedded credentials · {url}")
    if parsed.fragment:
        raise ValueError(f"Endpoint URL must not include a fragment · {url}")
    return url


def validate_endpoint(
    name: str,
    url: str,
    security: Security | str,
    training: Training | str = Training.NEVER,
) -> tuple[str, str, Security, Training]:
    """Validate and normalize an own-endpoint record. Raises ValueError."""
    slug = name.strip().casefold().replace(" ", "-")
    if not _SLUG.match(slug):
        raise ValueError(f"Invalid endpoint name · {name.strip()} · use letters, digits, '-' or '_'")
    clean_url = _validate_url(url)
    sec = security if isinstance(security, Security) else parse_security(security)
    train = training if isinstance(training, Training) else parse_training(training)
    return slug, clean_url, sec, train


@dataclass(frozen=True, slots=True)
class CompanyOverride:
    """Owner-recorded security and training rating for one company."""

    id: str
    name: str
    security: Security
    training: Training
    updated: str

    def to_company(self, base: Company | None = None) -> Company:
        claims = "" if base is None else base.claims
        review_by = None if base is None else base.review_by
        return Company(
            id=self.id,
            name=self.name,
            security=self.security,
            training=self.training,
            claims=claims,
            source=f"Owner rating, {self.updated[:10]}",
            review_by=review_by,
        )


@dataclass(frozen=True, slots=True)
class OwnEndpoint:
    """Owner-recorded self-hosted or private model endpoint with its trust rating."""

    name: str
    url: str
    security: Security
    training: Training = Training.NEVER
    updated: str = ""

    def to_company(self) -> Company:
        host = urlsplit(self.url).hostname or self.name
        return Company(
            id=f"endpoint:{self.name}",
            name=f"{self.name} ({host})",
            security=self.security,
            training=self.training,
            claims="",
            source=f"Owner endpoint, {self.updated[:10]}" if self.updated else "Owner endpoint",
            review_by=None,
        )

    def route_trust(self) -> RouteTrust:
        return RouteTrust((self.to_company(),))


@dataclass(frozen=True, slots=True)
class Overrides:
    """All owner-controlled route trust overrides and own endpoints."""

    companies: tuple[CompanyOverride, ...] = ()
    endpoints: tuple[OwnEndpoint, ...] = ()

    def company(self, company_id: str) -> CompanyOverride | None:
        wanted = company_id.strip().casefold().replace(" ", "-")
        return next((item for item in self.companies if item.id == wanted), None)

    def endpoint(self, name: str) -> OwnEndpoint | None:
        wanted = name.strip().casefold().replace(" ", "-")
        return next((item for item in self.endpoints if item.name == wanted), None)

    def endpoint_for_url(self, url: str) -> OwnEndpoint | None:
        target = _url_key(url)
        if target is None:
            return None
        for item in self.endpoints:
            key = _url_key(item.url)
            if key is None:
                continue
            if (target[0], target[1], target[2]) == (key[0], key[1], key[2]) and (
                target[3] == key[3] or target[3].startswith(f"{key[3].rstrip('/')}/")
            ):
                return item
        return None


def _url_key(url: str) -> tuple[str, str, int | None, str] | None:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    port = parsed.port
    if (parsed.scheme == "http" and port == 80) or (parsed.scheme == "https" and port == 443):
        port = None
    return parsed.scheme.lower(), parsed.hostname.lower(), port, parsed.path or "/"


def _folders(home: Path | None, environ: Mapping[str, str] | None) -> tuple[Path, ...]:
    return own_folders(home or Path.home(), os.environ if environ is None else environ)


def _decode_file(path: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    try:
        raw = read(path)
        if raw is None:
            return [], []
        document = decode(raw)
        if set(document) != _TOP_KEYS or document["schema"] != _SCHEMA:
            raise ValueError("schema")
        raw_companies = document["companies"]
        raw_endpoints = document["endpoints"]
        if not isinstance(raw_companies, list) or not isinstance(raw_endpoints, list):
            raise TypeError("lists")
        companies: list[dict[str, str]] = []
        for row in raw_companies:
            if not isinstance(row, dict) or set(row) != _COMPANY_KEYS or not all(isinstance(v, str) for v in row.values()):
                raise ValueError("company_row")
            cid, _ = normalize_company(row["id"])
            if cid != row["id"] or not row["name"].strip():
                raise ValueError("company_id")
            Security[row["security"].upper()]
            Training[row["training"].upper()]
            companies.append(row)
        endpoints: list[dict[str, str]] = []
        for row in raw_endpoints:
            if not isinstance(row, dict) or set(row) != _ENDPOINT_KEYS or not all(isinstance(v, str) for v in row.values()):
                raise ValueError("endpoint_row")
            slug, clean_url, _, _ = validate_endpoint(row["name"], row["url"], row["security"], row["training"])
            if slug != row["name"] or clean_url != row["url"]:
                raise ValueError("endpoint_fields")
            endpoints.append(row)
    except NotADirectoryError:
        return [], []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise OverridesUnreadable(f"The list of route trust overrides cannot be read · {path}") from error
    return companies, endpoints


def _to_company_override(row: Mapping[str, str]) -> CompanyOverride:
    return CompanyOverride(
        id=row["id"],
        name=row["name"],
        security=Security[row["security"].upper()],
        training=Training[row["training"].upper()],
        updated=row["updated"],
    )


def _to_own_endpoint(row: Mapping[str, str]) -> OwnEndpoint:
    return OwnEndpoint(
        name=row["name"],
        url=row["url"],
        security=Security[row["security"].upper()],
        training=Training[row["training"].upper()],
        updated=row["updated"],
    )


def load(home: Path | None = None, environ: Mapping[str, str] | None = None) -> Overrides:
    """Load owner company rating overrides and own endpoints. Raises OverridesUnreadable on corruption."""
    companies: dict[str, CompanyOverride] = {}
    endpoints: dict[str, OwnEndpoint] = {}
    for folder in _folders(home, environ):
        raw_companies, raw_endpoints = _decode_file(folder / LIST)
        for row in raw_companies:
            item = _to_company_override(row)
            companies[item.id] = item
        for row in raw_endpoints:
            ep = _to_own_endpoint(row)
            endpoints[ep.name] = ep
    return Overrides(
        companies=tuple(companies[key] for key in sorted(companies)),
        endpoints=tuple(endpoints[key] for key in sorted(endpoints)),
    )


def _save_to_folder(folder: Path, mutate) -> None:
    with exclusive(folder, LIST):
        path = folder / LIST
        before = read(path)
        companies, endpoints = _decode_file(path)
        companies, endpoints = mutate(companies, endpoints)
        payload = canonical({"schema": _SCHEMA, "companies": companies, "endpoints": endpoints})
        replace_file(path, before, payload)


def set_company_rating(
    company: str,
    security: Security | str,
    training: Training | str,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> CompanyOverride:
    """Persist an owner security/training rating override for COMPANY (`0o600`). Raises ValueError, OverridesUnreadable."""
    company_id, display_name = normalize_company(company)
    sec = security if isinstance(security, Security) else parse_security(security)
    train = training if isinstance(training, Training) else parse_training(training)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    row = {
        "id": company_id,
        "name": display_name,
        "security": sec.name.lower(),
        "training": train.name.lower(),
        "updated": now,
    }
    folder = _folders(home, environ)[-1]

    def mutate(companies: list[dict[str, str]], endpoints: list[dict[str, str]]):
        kept = [item for item in companies if item["id"] != company_id]
        kept.append(row)
        kept.sort(key=lambda item: item["id"])
        return kept, endpoints

    _save_to_folder(folder, mutate)
    return _to_company_override(row)


def remove_company_rating(company: str, home: Path | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Remove an owner company rating override if present. Returns True when removed."""
    company_id, _ = normalize_company(company)
    removed = False
    for folder in _folders(home, environ):
        path = folder / LIST
        companies, _ = _decode_file(path)
        if not any(item["id"] == company_id for item in companies):
            continue

        def mutate(rows: list[dict[str, str]], endpoints: list[dict[str, str]]):
            return [item for item in rows if item["id"] != company_id], endpoints

        _save_to_folder(folder, mutate)
        removed = True
    return removed


def set_endpoint(
    name: str,
    url: str,
    security: Security | str,
    training: Training | str = Training.NEVER,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> OwnEndpoint:
    """Persist an owner-operated endpoint record (`0o600`), defaulting to `Training.NEVER`. Raises ValueError, OverridesUnreadable."""
    slug, clean_url, sec, train = validate_endpoint(name, url, security, training)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    row = {
        "name": slug,
        "url": clean_url,
        "security": sec.name.lower(),
        "training": train.name.lower(),
        "updated": now,
    }
    folder = _folders(home, environ)[-1]

    def mutate(companies: list[dict[str, str]], endpoints: list[dict[str, str]]):
        kept = [item for item in endpoints if item["name"] != slug]
        kept.append(row)
        kept.sort(key=lambda item: item["name"])
        return companies, kept

    _save_to_folder(folder, mutate)
    return _to_own_endpoint(row)


def remove_endpoint(name: str, home: Path | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Remove a recorded own endpoint if present. Returns True when removed."""
    slug = name.strip().casefold().replace(" ", "-")
    if not _SLUG.match(slug):
        raise ValueError(f"Invalid endpoint name · {name.strip()}")
    removed = False
    for folder in _folders(home, environ):
        path = folder / LIST
        _, endpoints = _decode_file(path)
        if not any(item["name"] == slug for item in endpoints):
            continue

        def mutate(companies: list[dict[str, str]], rows: list[dict[str, str]]):
            return companies, [item for item in rows if item["name"] != slug]

        _save_to_folder(folder, mutate)
        removed = True
    return removed


def apply_to_trust(
    trust: RouteTrust,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> RouteTrust:
    """Return TRUST with any owner company rating overrides applied. Raises OverridesUnreadable."""
    overrides = load(home, environ)
    if not overrides.companies:
        return trust
    by_id = {item.id: item for item in overrides.companies}
    updated = tuple(by_id[company.id].to_company(company) if company.id in by_id else company for company in trust.companies)
    return RouteTrust(updated)


def trust_for_endpoint(
    url_or_name: str,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> RouteTrust | None:
    """Return RouteTrust for a recorded own endpoint matched by name or URL, or None. Raises OverridesUnreadable."""
    overrides = load(home, environ)
    if not overrides.endpoints:
        return None
    found = overrides.endpoint(url_or_name) or overrides.endpoint_for_url(url_or_name)
    return None if found is None else found.route_trust()
