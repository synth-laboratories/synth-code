"""Which route a notebook's model request takes, and the check that every such request passes.

Actor: the owner's Ask, and a turn with tools that it started. Operation: one model request. Resource: the text of the
notebook's folder. Authority: the person's rule for that folder and their yes to the route, the same as for agents
(`model_request.admit`). The review of the exact words (`notebook_outbound_gate`) comes in addition and is no yes here.

A provider that the owner added is known by its address, never by the name it was given: one called "openai" at another
address is a company we do not know. A model that runs on this Mac needs no yes and has no line in the record, because
no company gets the text. A program on this Mac that passes text on without saying so is out of reach.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Final
from urllib.parse import urlsplit

from . import model_access, sent_log
from . import notebook_local_answer as local_answer
from . import notebook_model_providers as providers
from . import notebook_provider_registry as registry
from .loopback_url import runs_at_ollama
from .model_access import Route
from .model_request import MODEL_RULE_UNREADABLE, RequestRefused, admit
from .notebook_local_runtime import LocalRuntimeKind
from .project_rules import RulesUnreadable, rules_of

__all__ = ("admit_request", "allow", "note_removed", "route_of", "standing")

# The rated provider behind an address (`route_trust`).
_RATED: Final[Mapping[str, str]] = MappingProxyType({
    "api.openai.com": "openai", "api.anthropic.com": "anthropic", "openrouter.ai": "openrouter",
    "api.morphllm.com": "morph-subscription"})
_HERE: Final = frozenset({"", "bundled", providers.ProviderKind.LOCAL_LOOPBACK, *LocalRuntimeKind})


def _person() -> Path:
    """The home that holds the person's rules. The app gives its Python another one, and always names the person's
    (`NotebookRuntimeConfig.rulesHomeKey`), also when that copy of the app may not use the person's accounts."""
    home = Path.home().resolve()
    named = next((value for key in ("SYNTH_NOTEBOOK_RULES_HOME", "SYNTH_NOTEBOOK_HOST_HOME")
                  if (value := os.environ.get(key, "").strip())), "")
    if named:
        if (person := Path(named)).is_absolute() and person.is_dir():
            return person.resolve()
    elif home != Path(os.environ.get("SYNTH_NOTEBOOK_STATE") or "/").resolve():
        return home
    raise RequestRefused(MODEL_RULE_UNREADABLE, "The rules of your projects cannot be found, so nothing is sent")


def route_of(owner: Path | None, provider: str, model: str | None) -> Route | None:
    """The route of a request to PROVIDER, or None when the text stays on this Mac."""
    name, chosen = provider.strip().lower(), model or ""
    if name in model_access.SIGNED_IN:
        default = providers.CODEX_DEFAULT_MODEL if name == providers.ProviderKind.CODEX else providers.INKLING_DEFAULT_MODEL
        return Route(model_access.SIGNED_IN[name], chosen or default)
    if name in _HERE:
        return Route("ollama.com", chosen) if runs_at_ollama(chosen) else None
    if owner is None:
        return Route(f"notebook:{name}", chosen)
    profile = registry.get_provider(owner, name)
    chosen = chosen or profile.default_model or (profile.models[0] if profile.models else "")
    if not local_answer.needs_account(owner, name, chosen):
        return None
    address = urlsplit(profile.base_url)
    if address.scheme == "https" and address.port in (None, 443) and address.hostname in _RATED:
        return Route(_RATED[address.hostname], chosen)
    place = address.hostname if address.port is None else f"{address.hostname}:{address.port}"
    return Route(f"notebook:{place}", chosen)


def admit_request(project: Path, owner: Path | None, provider: str, model: str | None) -> Route | None:
    """Let one request leave and note it, or raise RequestRefused. Returns its route, None when it stays on this Mac."""
    route = route_of(owner, provider, model)
    if route is not None:
        admit(project, route, _person())
    return route


def note_removed(project: Path, route: Route, count: int) -> None:
    """Note that COUNT secrets stayed out of a request that :func:`admit_request` let go."""
    # The request is on its way. A record that cannot take the count refuses the next one.
    with contextlib.suppress(sent_log.SentLogUnusable):
        sent_log.note_removed(project, route.provider, route.model, count, _person())


def standing(project: Path, owner: Path, provider: str, model: str | None) -> dict[str, str]:
    """What the owner reads before a turn: whether the route may get this folder's text, and the question when it asks."""
    route = route_of(owner, provider, model)
    if route is None:
        return {"access": "open"}
    try:
        home = _person()
        rules = rules_of(project, home).with_text_of(None)
        if (reason := model_access.closed_reason(route, rules, home)) is not None:
            return {"access": "closed", "text": f"{reason} · {route.line}"}
        if model_access.access(project, route, rules, home) is model_access.Access.OPEN:
            return {"access": "open"}
    except (RequestRefused, RulesUnreadable, model_access.ModelAccessRefused) as refused:
        return {"access": "closed", "text": getattr(refused, "detail", str(refused))}
    return {"access": "ask", **model_access.question(project, (route,))}


def allow(project: Path, owner: Path, provider: str, model: str | None, shown: object) -> dict[str, str]:
    """The owner's yes to the question that :func:`standing` showed, and to no other."""
    asked = standing(project, owner, provider, model)
    if asked["access"] == "ask":
        if asked["shown"] != shown:
            raise RequestRefused("model_access_changed", asked["text"])
        route = route_of(owner, provider, model)
        assert route is not None
        model_access.allow(project, (route,), _person())
    return standing(project, owner, provider, model)
