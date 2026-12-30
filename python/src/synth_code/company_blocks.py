"""The companies that a person blocked in every project after something got out (SUB-1548).

Actor: any agent, by its model requests, the notebook, and whoever shares. Operation: send text to a company.
Resource: the company, wherever a route passes it. Authority: the person. A block is above every project's rule and
every yes, also in an Open source project. It is read again for each request, so it holds for work that runs: the
next request is refused. A list that cannot be read lets nothing out.

Commands with network and connected tools choose their own addresses, so no block reaches them. This module needs
only the standard library, because the notebook in the app reads it too.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Final
from urllib.parse import urlsplit

from .off_limits import own_folders
from .owner_file import exclusive
from .owner_file import replace as replace_file
from .plain_file import canonical, decode, read
from .project_rules import RulesUnreadable

__all__ = ("LIST", "BlocksUnreadable", "block", "blocked", "companies_at", "reason", "unblock")

LIST: Final = "blocked-companies.json"
_SCHEMA: Final = "synth-blocked-companies/v1"
_FIELDS: Final = frozenset({"company", "since"})
_UNKNOWN: Final = ("unknown", "a company we do not know")
_SYNTH_ROUTE: Final = (("synth", "Synth"), ("openrouter", "OpenRouter"), ("prime-intellect", "Prime Intellect"))
_INKLING: Final = "inkling-2-mini"
# Who gets what the notebook sends to a host. `route_trust` says the same for the agents' routes.
_HOSTS: Final[Mapping[str, tuple[tuple[str, str], ...]]] = MappingProxyType({
    "shoal.usesynth.ai": _SYNTH_ROUTE,
    "chatgpt.com": (("openai", "OpenAI"),),
    "api.openai.com": (("openai", "OpenAI"),),
    "api.anthropic.com": (("anthropic", "Anthropic"),),
    "openrouter.ai": (("openrouter", "OpenRouter"), _UNKNOWN),
    "api.morphllm.com": (("morph", "Morph"),),
    "api.reflection.ai": (("reflection", "Reflection AI"),),
})


class BlocksUnreadable(RulesUnreadable):
    """The list says nothing, so nothing may leave."""


def _rows(path: Path) -> list[dict[str, str]]:
    try:
        raw = read(path)
        if raw is None:
            return []
        document = decode(raw)
        rows = document["blocked"]
        if document["schema"] != _SCHEMA or set(document) != {"schema", "blocked"} or not all(
                set(row) == _FIELDS and all(isinstance(text, str) for text in row.values()) for row in rows):
            raise ValueError("fields")
    except NotADirectoryError:
        return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise BlocksUnreadable(f"The list of blocked companies cannot be read, so nothing is sent · {path}") from error
    return rows


def _folders(home: Path | None, environ: Mapping[str, str] | None) -> tuple[Path, ...]:
    return own_folders(home or Path.home(), os.environ if environ is None else environ)


def blocked(home: Path | None = None, environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """The ids of the blocked companies. Raises BlocksUnreadable."""
    return frozenset(row["company"] for folder in _folders(home, environ) for row in _rows(folder / LIST))


def reason(companies: Iterable[tuple[str, str]], home: Path | None = None, environ: Mapping[str, str] | None = None) -> str | None:
    """Why text may not go to COMPANIES, which are ids and names, or None. Raises BlocksUnreadable."""
    closed = blocked(home, environ)
    if not closed:
        return None
    for company, name in companies:
        if company in closed:
            return f"You blocked {name} in every project with /leak"
        if company == _UNKNOWN[0]:
            return "A company behind it is not known, so it can be one that you blocked with /leak"
    return None


def companies_at(address: str, model: str | None = None) -> tuple[tuple[str, str], ...]:
    """Every company that gets what is sent to ADDRESS for MODEL. One that is not on the list is not known."""
    host = urlsplit(address).hostname or ""
    found = _HOSTS.get(host, (_UNKNOWN,))
    return (*found, _UNKNOWN) if found is _SYNTH_ROUTE and model != _INKLING else found


def block(company: str, home: Path | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Send nothing to COMPANY from now on, in any project. False when it was blocked already."""
    folder = _folders(home, environ)[-1]
    if company in blocked(home, environ):
        return False
    with exclusive(folder, LIST):
        path = folder / LIST
        before = read(path)
        row = {"company": company, "since": datetime.now(UTC).isoformat(timespec="seconds")}
        replace_file(path, before, canonical({"schema": _SCHEMA, "blocked": [*_rows(path), row]}))
    return True


def unblock(company: str, home: Path | None = None, environ: Mapping[str, str] | None = None) -> None:
    """The person's own yes: each project's rule decides about COMPANY again."""
    for folder in _folders(home, environ):
        path = folder / LIST
        if not any(row["company"] == company for row in _rows(path)):
            continue
        with exclusive(folder, LIST):
            before = read(path)
            rows = [row for row in _rows(path) if row["company"] != company]
            replace_file(path, before, canonical({"schema": _SCHEMA, "blocked": rows}))
