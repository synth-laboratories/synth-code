"""Which models may get a project's text (SUB-1521). Every project is private until its person says otherwise.

Actor: any agent, by its model requests. Operation: send the project's text to a model. Resource: one route,
that is a provider and a model, with every company behind it (`route_trust`). Authority: the person, per project.

A company that the person blocked in every project (`company_blocks`) closes a route before all else. The project's rule comes next (`project_rules`): it opens a public project to every route, and closes a route that its
label or a stopped company rules out. No yes to one model opens such a route. In a private project, a route with high security whose companies are not known to train is open. Every other route waits for the
person's yes, and the yes holds for the companies that were named: another company behind the same model asks
again. `provider.adapter` enforces it for each request, whoever started the turn. The clients ask before that,
so that a message is not lost. The list lies in Synth Code's own folder, where no confined program writes, and is
read again for each request. A list that cannot be read opens nothing.

Swarms have their own card, which is the yes; a closed route refuses them too (`swarm_card`). The notebook's own model
providers pass the same check (`notebook_model_access`).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto
from pathlib import Path
from types import MappingProxyType
from typing import Final, TextIO

from . import company_blocks
from .model_capabilities import documented_capability
from .off_limits import own_folders
from .owner_file import exclusive
from .owner_file import replace as replace_file
from .plain_file import canonical, decode, read
from .project_rules import CLOSED, Label, ProjectRules, RulesUnreadable, rules_of
from .route_trust import RouteTrust, Security, Training, route_trust

__all__ = ("LIST", "MODEL_ACCESS_REQUIRED", "MODEL_CLOSED", "SIGNED_IN", "Access", "AccessDecision", "ModelAccessRefused", "ModelAccessRequired",
           "ModelClosed", "Route", "access", "allow", "allowed_rule", "ask_first", "closed_reason", "command", "decide", "decide_route",
           "decide_routes", "for_app", "is_open", "question", "remove", "require", "routes_of", "run_cli", "standing", "waiting")

# The provider of a route behind each company's model that the person's own sign-in pays for.
SIGNED_IN: Final[Mapping[str, str]] = MappingProxyType({"codex": "chatgpt-subscription", "inkling": "inkling-2-mini"})
MODEL_ACCESS_REQUIRED: Final = "model_access_required"
MODEL_CLOSED: Final = "model_closed"
LIST: Final = "model-access.json"
_SCHEMA: Final = "synth-model-access/v1"
_FIELDS: Final = frozenset({"project", "provider", "model", "companies", "since"})
_YES: Final = "yes"


class ModelAccessRefused(ValueError):
    """The list cannot be read, or does not change this way."""


@dataclass(frozen=True, slots=True)
class Route:
    provider: str
    model: str
    origin: str | None = None

    @property
    def trust(self) -> RouteTrust:
        if self.origin is None:
            return route_trust(self.provider, self.model)
        return route_trust(self.provider, self.model, origin=self.origin)

    @property
    def label(self) -> str:
        known = documented_capability(self.model)
        return self.model if known is None else known.display_name

    @property
    def open_to_all(self) -> bool:
        """Whether private text may go there without a question."""
        return self.trust.security >= Security.HIGH and self.trust.training >= Training.ASSUMED

    @property
    def line(self) -> str:
        return f"{self.label} · {self.trust.line}"


class ModelAccessRequired(ValueError):
    """The person has not let these models get this project's text. Nothing was sent."""

    code = MODEL_ACCESS_REQUIRED

    def __init__(self, routes: tuple[Route, ...]) -> None:
        self.routes = routes
        super().__init__(self.code)


class ModelClosed(ValueError):
    """The project's rule keeps its text from this model. Nothing was sent."""

    code = MODEL_CLOSED

    def __init__(self, route: Route, reason: str) -> None:
        self.route, self.reason = route, reason
        super().__init__(self.code)


class Access(Enum):
    """What the person's decisions say about one route."""

    OPEN = auto()
    ASK = auto()  # a yes to this model opens it
    CLOSED = auto()  # only another rule for the project opens it


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """The access outcome for one route, with the exact rule that opened or closed it."""

    access: Access
    allowed_rule: str | None = None
    closed_reason: str | None = None


def _override_rule(trust: RouteTrust) -> str | None:
    """Return `override:<ids>` when an owner rating override or own endpoint backs TRUST."""
    ids = [
        company.id
        for company in trust.companies
        if company.source.startswith("Owner rating, ") or company.id.startswith("endpoint:")
    ]
    return f"override:{','.join(ids)}" if ids else None


def closed_reason(route: Route, rules: ProjectRules, home: Path | None = None, environ: Mapping[str, str] | None = None) -> str | None:
    """Why RULES or a block in every project keep the project's text from ROUTE, or None when they do not. Raises
    RulesUnreadable."""
    trust = route.trust
    if trust.security is Security.THIS_MAC:
        return None
    if (blocked := company_blocks.reason(((company.id, company.name) for company in trust.companies), home, environ)) is not None:
        return blocked
    for company in trust.companies:
        if company.id in rules.stopped:
            return f"You stopped {company.name} here"
    if rules.stopped and any(company.id == "unknown" for company in trust.companies):
        return "A company behind it is not known, so it can be one that you stopped"
    if rules.read is rules.label and rules.read >= CLOSED:
        return "This session read a file that only a model on this Mac may get. Start a new session"
    if rules.label is Label.SECRET:
        return "This project is Local only"
    if rules.label is Label.NO_TRAINING:
        return "This project is No training"
    return None


def decide_route(project: Path, route: Route, rules: ProjectRules, home: Path | None = None,
                 environ: Mapping[str, str] | None = None) -> AccessDecision:
    """Decide whether ROUTE may get PROJECT's text under RULES and name the rule that allowed or closed it."""
    if (reason := closed_reason(route, rules, home, environ)) is not None:
        return AccessDecision(Access.CLOSED, closed_reason=reason)
    trust = route.trust
    if trust.security is Security.THIS_MAC:
        return AccessDecision(Access.OPEN, allowed_rule=_override_rule(trust) or "this_mac_loopback")
    if rules.label is Label.PUBLIC:
        return AccessDecision(Access.OPEN, allowed_rule="project_rule:public")
    if route.open_to_all:
        return AccessDecision(Access.OPEN, allowed_rule=_override_rule(trust) or f"project_rule:{rules.label.name.lower()}")
    if _allowed(project, route, home, environ):
        model = " ".join(route.model.split()) or route.provider
        return AccessDecision(Access.OPEN, allowed_rule=f"standing_allow:{model}")
    return AccessDecision(Access.ASK)


def allowed_rule(project: Path, route: Route, rules: ProjectRules, home: Path | None = None,
                 environ: Mapping[str, str] | None = None) -> str | None:
    """The rule identifier that opens ROUTE for PROJECT under RULES, or None when it is not open."""
    return decide_route(project, route, rules, home, environ).allowed_rule


def access(project: Path, route: Route, rules: ProjectRules, home: Path | None = None,
           environ: Mapping[str, str] | None = None) -> Access:
    """What ROUTE may do with PROJECT's text under RULES. Raises ModelAccessRefused when the list says nothing."""
    return decide_route(project, route, rules, home, environ).access


def _rows(path: Path) -> list[dict]:
    try:
        raw = read(path)
        if raw is None:
            return []
        document = decode(raw)
        rows = document["allowed"]
        if document["schema"] != _SCHEMA or set(document) != {"schema", "allowed"} or not all(
                set(row) == _FIELDS and isinstance(row["companies"], list)
                and all(isinstance(text, str) for text in (*row["companies"], *(row[key] for key in _FIELDS - {"companies"})))
                for row in rows):
            raise ValueError("fields")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ModelAccessRefused(f"The list of allowed models cannot be read, so none is allowed · {path}") from error
    return rows


def _holds(row: Mapping[str, object], project: Path, route: Route) -> bool:
    return (row["project"], row["provider"], row["model"]) == (str(project), route.provider, route.model)


def is_open(project: Path, route: Route, home: Path | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Whether ROUTE may get PROJECT's text. Raises ModelAccessRefused when a list says nothing."""
    return access(project, route, _rules(project, home, environ), home, environ) is Access.OPEN


def _rules(project: Path, home: Path | None, environ: Mapping[str, str] | None) -> ProjectRules:
    try:
        company_blocks.blocked(home, environ)  # A damaged list is a refusal of this module, before any route is looked at.
        return rules_of(project, home, environ)
    except RulesUnreadable as error:
        raise ModelAccessRefused(str(error)) from error


def _allowed(project: Path, route: Route, home: Path | None, environ: Mapping[str, str] | None) -> bool:
    """Whether the person said yes to ROUTE in PROJECT."""
    real, named = project.resolve(), {company.id for company in route.trust.companies}
    return any(_holds(row, real, route) and named <= set(row["companies"])
               for folder in own_folders(home or Path.home(), os.environ if environ is None else environ)
               for row in _rows(folder / LIST))


def waiting(project: Path, routes: Iterable[Route], home: Path | None = None,
            environ: Mapping[str, str] | None = None) -> tuple[Route, ...]:
    """Those of ROUTES that the person's yes would open for PROJECT."""
    rules = _rules(project, home, environ)
    return tuple(route for route in dict.fromkeys(routes) if access(project, route, rules, home, environ) is Access.ASK)


def require(project: Path, routes: Iterable[Route], read: Label = Label.PUBLIC) -> None:
    """Refuse ROUTES that may not get PROJECT's text, or that of a session that read a file labelled READ."""
    from .core_accounts import stand_in

    if not stand_in():
        decide(project, routes, read=read)


def decide_routes(project: Path, routes: Iterable[Route], home: Path | None = None,
                  environ: Mapping[str, str] | None = None, *,
                  read: Label | None = None) -> tuple[ProjectRules, tuple[tuple[Route, AccessDecision], ...]]:
    """Refuse unless each of ROUTES may get PROJECT's text, and return the active rules with each route's decision.

    READ is the strictest file that the text may come from. None: not known, so any file that a program can open there.
    """
    routes, rules = tuple(routes), _rules(project, home, environ).with_text_of(read)
    decisions: dict[Route, AccessDecision] = {}
    for route in routes:
        decision = decisions.get(route)
        if decision is None:
            decision = decide_route(project, route, rules, home, environ)
            decisions[route] = decision
        if decision.access is Access.CLOSED:
            assert decision.closed_reason is not None
            raise ModelClosed(route, decision.closed_reason)
    if asks := tuple(route for route, decision in decisions.items() if decision.access is Access.ASK):
        raise ModelAccessRequired(asks)
    return rules, tuple((route, decisions[route]) for route in routes)


def decide(project: Path, routes: Iterable[Route], home: Path | None = None, environ: Mapping[str, str] | None = None, *,
           read: Label | None = None) -> None:
    """Refuse unless each of ROUTES may get PROJECT's text: ModelClosed, ModelAccessRequired or ModelAccessRefused.

    READ is the strictest file that the text may come from. None: not known, so any file that a program can open there.
    """
    decide_routes(project, routes, home, environ, read=read)


def routes_of(targets: Iterable[Mapping[str, object]]) -> tuple[Route, ...]:
    """The routes of a session's agents, from its `model_targets`."""
    return tuple(dict.fromkeys(
        Route(str(row["provider"]), str(row["model"]),
              str(row["origin"]) if isinstance(row.get("origin"), str) and row.get("origin") else None)
        for row in targets if row.get("provider") and row.get("model")))


def _change(project: Path, routes: tuple[Route, ...], home: Path | None, environ: Mapping[str, str] | None, *, keep: bool) -> None:
    real = project.resolve()
    folders = own_folders(home or Path.home(), os.environ if environ is None else environ)
    for folder in folders[-1:] if keep else folders:
        with exclusive(folder, LIST):
            path = folder / LIST
            before = read(path)
            rows = [row for row in _rows(path) if not any(_holds(row, real, route) for route in routes)]
            if keep:
                since = datetime.now(UTC).isoformat(timespec="seconds")
                rows += [{"project": str(real), "provider": route.provider, "model": route.model, "since": since,
                          "companies": sorted(company.id for company in route.trust.companies)} for route in routes]
            elif before is None:
                continue
            replace_file(path, before, canonical({"schema": _SCHEMA, "allowed": rows}))


def allow(project: Path, routes: tuple[Route, ...], home: Path | None = None, environ: Mapping[str, str] | None = None) -> None:
    """Let ROUTES get PROJECT's text from now on: the person's own answer, after they saw :func:`question`."""
    _change(project, routes, home, environ, keep=True)


def remove(project: Path, routes: tuple[Route, ...], home: Path | None = None, environ: Mapping[str, str] | None = None) -> None:
    _change(project, routes, home, environ, keep=False)


def question(project: Path, routes: tuple[Route, ...]) -> dict[str, str]:
    """What the person reads before a yes. `shown` names exactly this question, so that a yes answers no other."""
    lines = "\n".join(route.line for route in routes)
    shown = hashlib.sha256(canonical({"project": str(project.resolve()), "lines": lines})).hexdigest()
    return {"title": f"Send code from {project.resolve().name} to these companies?", "text": lines, "shown": shown}


def _given(project: Path, routes: tuple[Route, ...]) -> tuple[Route, ...]:
    """Those of ROUTES that the person said yes to here."""
    return tuple(route for route in routes if not route.open_to_all and _allowed(project, route, None, None))


def _listing(project: Path, routes: tuple[Route, ...]) -> str:
    if not routes:
        return "No model is set"
    ruled = any(closed_reason(route, _rules(project, None, None)) for route in routes)
    return "\n".join((f"Models that may get code from {project.resolve().name}",
                      *(f"  {line}" for line in standing(project, routes)), *(["Change it with /security"] if ruled else [])))


def standing(project: Path, routes: Iterable[Route]) -> list[str]:
    """One line for each of ROUTES: whether it may get PROJECT's text, and why not."""
    rules, given = _rules(project, None, None), _given(project, tuple(routes := tuple(routes)))
    lines = []
    for route in dict.fromkeys(routes):
        reason = closed_reason(route, rules)
        if reason is None and access(project, route, rules) is Access.OPEN:
            lines.append(f"{'Allowed by you' if route in given else 'Allowed'} · {route.line}")
        else:
            lines.append(" · ".join(filter(None, ("Not allowed", route.line, reason))))
    return lines


def command(rest: str, project: Path, routes: tuple[Route, ...]) -> str:
    """``/model-access``, ``/model-access allow`` and ``/model-access remove``, typed by the person."""
    verb = rest.strip()
    if verb == "allow":
        if not (closed := waiting(project, routes)):
            return "\n".join(("Nothing to allow here", *(f"  {line}" for line in standing(project, routes))))
        allow(project, closed)
        return "\n".join(("Allowed for this project", *(f"  {route.line}" for route in closed)))
    if verb == "remove":
        given = _given(project, routes)
        remove(project, given)
        return "\n".join(("No longer allowed. What was sent stays sent", *(f"  {route.line}" for route in given))) if given else (
            "Nothing to remove")
    if verb:
        raise ValueError("Usage: /model-access [allow|remove]")
    return _listing(project, routes)


def for_app(project: Path, routes: tuple[Route, ...], allow_shown: object = None, *, take_back: bool = False) -> dict[str, object]:
    """The app's `/model-access`: the state with the question that waits, the answer to exactly that one, or a yes taken back."""
    if take_back:
        return {"status": command("remove", project, routes)}
    closed = waiting(project, routes)
    asked = question(project, closed) if closed else {}
    if allow_shown is not None:
        if not closed or allow_shown != asked["shown"]:
            raise ValueError("model_access_changed")
        allow(project, closed)
        return {"status": "Allowed for this project"}
    return {"question": asked, "text": _listing(project, routes), "given": bool(_given(project, routes))}


def ask_first(project: Path, routes: tuple[Route, ...], read_answer: Callable[[str], str] = input) -> bool:
    """On a terminal, before a session opens. False when the person did not say yes; the session still opens."""
    from .core_accounts import stand_in
    from .terminal_output import print_text

    try:
        closed = () if stand_in() else waiting(project, routes)
    except ModelAccessRefused as refused:
        print_text(str(refused))
        return False
    if not closed:
        return True
    asked = question(project, closed)
    print_text("\n".join((asked["title"], *(f"  {route.line}" for route in closed), f"Type {_YES} to allow it for this project")))
    try:
        answer = read_answer("> ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer == _YES:
        allow(project, closed)
        return True
    print_text("Not allowed. Choose another model with /model, or allow it later with /model-access allow")
    return False


def run_cli(action: str | None, project: Path, routes: tuple[Route, ...], answers: TextIO, shown: TextIO) -> None:
    """`synth-code model-access`. Only a person at a terminal says yes."""
    if action == "allow":
        if not (answers.isatty() and shown.isatty()):
            raise ModelAccessRefused("Allow a model in a terminal")

        def read_answer(prompt: str) -> str:
            shown.write(prompt)
            shown.flush()
            return answers.readline()

        if ask_first(project, routes, read_answer):
            shown.write(f"{_listing(project, routes)}\n")
        return
    shown.write(f"{command(action or '', project, routes)}\n")
