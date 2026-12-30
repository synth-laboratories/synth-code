"""Text of another project keeps that project's rule in the conversation of a run (SUB-1520, SUB-1522).

Actor: a coding run that works in one folder. Operation: read a notebook of another folder, then send its conversation to a
model. Resource: the notebook's text. Authority: the person's rules for both folders; the stricter one wins.

`mcp_host.bundled` asks before a read: when the model of the asking agent may not get the notebook's text, nothing is read.
What was read stays in the conversation, so from then on each request of the run, by any agent and to any model, also passes
the rule of the notebook's project and is in that project's record (`provider`). A fork takes the notebooks along. The
shared notes that the runtime showed the run (`src/read_projects.rs`) are held the same way: each request names their
projects. A swarm that the run starts gets its words from that conversation, so it passes the same rules (`swarm_card`).

One file for each such run lies beside the run's locator, where no confined program writes. It holds folders and the
names of models, no text.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final

from . import model_access, owner_file, sent_log
from .model_access import Route
from .model_request import MODEL_RULE_UNREADABLE, SENT_LOG_UNUSABLE, RequestRefused, admit
from .off_limits import OffLimits, OffLimitsUnreadable
from .plain_file import canonical, decode, read
from .project_rules import RulesUnreadable, rules_of
from .route_trust import Security

__all__ = ("admit_read", "admit_request", "admit_swarm", "admit_unknown_agent", "inherit",
           "projects_read", "receive", "state_folder")

_SCHEMA: Final = "synth-notebook-reach/v1"
_ANYWHERE: Final = Path("/")  # `src/read_projects.rs` names it for a note of no known project.
_UNREADABLE: Final = Path("?")  # And this for a note whose record cannot be read: it counts as Local only.
_HELD: Final = "Text of {} is in this conversation"
_NOTEBOOK: Final = "The notebook of {}"
_UNKNOWN: Final = Route("unknown", "An agent whose model we do not know")


@dataclass(frozen=True, slots=True)
class _Reach:
    """The projects whose notebooks a run read, and the model that each of its agents asked last."""

    projects: frozenset[str] = frozenset()
    routes: dict[str, tuple[str, str]] = field(default_factory=dict)


def _agent_id(workspace: Path, run: str) -> str:
    from .notebook_agent_names import run_agent_id

    return run_agent_id(str(workspace.resolve()), run)


def _decoded(raw: bytes | None) -> _Reach:
    if raw is None:
        return _Reach()
    document = decode(raw)
    projects, routes = document["projects"], document["routes"]
    if set(document) != {"schema", "projects", "routes"} or document["schema"] != _SCHEMA or not all(
            isinstance(item, str) for item in (*projects, *(part for route in routes.values() for part in route))):
        raise ValueError("fields")
    return _Reach(frozenset(projects), {role: (provider, model) for role, (provider, model) in routes.items()})


def _unreadable(path: Path, error: Exception) -> RequestRefused:
    refused = RequestRefused(
        MODEL_RULE_UNREADABLE, f"Which notebooks this conversation read is not known, so nothing is sent · {path}")
    refused.__cause__ = error
    return refused


def _change(state: Path, agent: str, change: Callable[[_Reach], _Reach]) -> _Reach:
    """The run's record after CHANGE. Raises RequestRefused."""
    path = state / f"reach-{agent}.json"
    try:
        with owner_file.exclusive(state, f"reach-{agent}"):
            raw = read(path)
            before = _decoded(raw)
            after = change(before)
            if after != before:
                owner_file.replace(path, raw, canonical({
                    "schema": _SCHEMA, "projects": sorted(after.projects),
                    "routes": {role: list(route) for role, route in after.routes.items()}}))
            return after
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise _unreadable(path, error) from error


def state_folder() -> Path:
    """Where the files of the runs lie."""
    from .mcp_host.bundled import NOTEBOOK_STATE
    from .mcp_host.registry import default_mcp_home

    return default_mcp_home() / NOTEBOOK_STATE


def _admit(project: Path, route: Route) -> None:
    if project in (_ANYWHERE, _UNREADABLE):  # There is no project whose record could name it.
        _open(project, route)
        return
    try:
        admit(project, route)
    except RequestRefused as refused:
        raise _named(project, refused, _HELD) from refused


def _named(project: Path, refused: RequestRefused, whose: str) -> RequestRefused:
    if project == _UNREADABLE:
        return RequestRefused(refused.code, f"A shared note counts as Local only, because the record of its project cannot be read: "
                                            f"{refused.detail} · Start a new session")
    if project == _ANYWHERE:
        return RequestRefused(refused.code, f"A shared note whose project is not known: {refused.detail} · Start a new session")
    return RequestRefused(refused.code, f"{whose.format(project.name)}: {refused.detail} · /security in {project.name}")


def admit_request(state: Path, workspace: Path, run: str, role: str, route: Route, shown: Iterable[str] = ()) -> None:
    """Let one request of RUN leave for ROUTE as far as the text of other projects in it goes, and note it. SHOWN are the
    projects whose shared notes the runtime showed the run. Raises RequestRefused."""
    shown = frozenset(shown)
    if shown:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not state.is_dir():
        return
    agent = _agent_id(workspace, run)
    if not shown and not any((state / name).exists() for name in (f"{agent}.json", f"reach-{agent}.json")):
        return
    reach = _change(state, agent, lambda held: replace(
        held, projects=held.projects | shown, routes=held.routes | {role: (route.provider, route.model)}))
    for project in sorted(set(reach.projects) - {str(workspace.resolve())}):
        _admit(Path(project), route)


def admit_read(state: Path, workspace: Path, run: str, role: str | None) -> None:
    """Let RUN's agent read the notebook it is connected to, and note whose text it is. Raises RequestRefused.

    A run that is not connected is let through: the notebook server answers it with the reason.
    """
    from .companion.notebook_connect import open_project
    from .notebook_connection import ConnectionRefused, RunIdentity
    from .notebook_run_locator import find

    here = workspace.resolve()
    try:
        located = find(state, RunIdentity(str(here), run))
        roots = {Path(located.notes_root).resolve(), open_project(Path(located.owner), Path(located.notes_root)).root.resolve()}
    except (ConnectionRefused, OSError, ValueError):
        return
    agent, others = _agent_id(here, run), sorted(roots - {here})
    _not_stricter(here, others)
    asked = _change(state, agent, lambda held: held).routes.get(role or "")
    # An agent whose model is not noted yet reads, and its next request passes the check above.
    for project in others if asked is not None else ():
        _open(project, Route(*asked), _NOTEBOOK)
    _change(state, agent, lambda held: replace(held, projects=held.projects | {str(project) for project in others}))


def _not_stricter(here: Path, others: Iterable[Path]) -> None:
    """Refuse when one of OTHERS is closed to a session of HERE, whatever its model is."""
    try:
        closed = OffLimits.here(here)
    except OffLimitsUnreadable as error:
        raise RequestRefused(MODEL_RULE_UNREADABLE, str(error)) from error
    for project in others:
        if (why := closed.why(project)) is not None:
            raise RequestRefused("model_closed", f"{_NOTEBOOK.format(project.name)} is {why}")


def admit_swarm(state: Path, workspace: Path, run: str, route: Route, *, starts: bool = False) -> None:
    """Let a swarm of RUN use ROUTE as far as the text of other projects in its conversation goes. One that STARTS now is
    in the record of each. Raises RequestRefused."""
    agent = _agent_id(workspace, run)
    if not (state / f"reach-{agent}.json").exists():
        return
    others = sorted(set(_change(state, agent, lambda held: held).projects) - {str(workspace.resolve())})
    for project in map(Path, others):
        _open(project, route)
    for project in map(Path, others) if starts else ():
        if project in (_ANYWHERE, _UNREADABLE):
            continue
        try:
            project_rules = rules_of(project)
            sent_log.record(project, "swarm", route.provider, route.model, project_rules.label,
                            tuple(company.id for company in route.trust.companies),
                            rule=model_access.allowed_rule(project, route, project_rules))
        except (sent_log.SentLogUnusable, RulesUnreadable) as error:
            raise RequestRefused(SENT_LOG_UNUSABLE, str(error)) from error


def _open(project: Path, route: Route, whose: str = _HELD) -> None:
    """Refuse unless ROUTE may get PROJECT's text. Nothing leaves here, so there is nothing to record."""
    if project == _UNREADABLE:
        if route.trust.security is not Security.THIS_MAC:
            raise _named(project, RequestRefused(model_access.MODEL_CLOSED, route.line), whose)
        return
    try:
        model_access.decide(project, (route,))
    except model_access.ModelClosed as error:
        raise _named(project, RequestRefused(error.code, f"{error.reason} · {route.line}"), whose) from error
    except model_access.ModelAccessRequired as error:
        raise _named(project, RequestRefused(error.code, f"Not allowed yet · {route.line}"), whose) from error
    except model_access.ModelAccessRefused as error:
        raise RequestRefused(MODEL_RULE_UNREADABLE, str(error)) from error


def admit_unknown_agent(project: Path) -> None:
    """For an agent of another program: its model is not known, so any limit on PROJECT keeps the notebook from it.

    The person's grant names that agent, and is the yes that a private project asks for.
    """
    try:
        reason = model_access.closed_reason(_UNKNOWN, rules_of(project))
    except RulesUnreadable as error:
        raise RequestRefused(MODEL_RULE_UNREADABLE, str(error)) from error
    if reason is not None:
        raise _named(project, RequestRefused(model_access.MODEL_CLOSED, f"{reason} · {_UNKNOWN.model}"), _NOTEBOOK)


def inherit(state: Path, workspace: Path, source: str, into: str) -> None:
    """The run INTO goes on from SOURCE's conversation, so it has read what SOURCE read. Raises RequestRefused."""
    if not state.is_dir():
        return
    here = _agent_id(workspace, source)
    if not (state / f"reach-{here}.json").exists():
        return
    held = _change(state, here, lambda reach: reach)
    _change(state, _agent_id(workspace, into), lambda reach: replace(reach, projects=reach.projects | held.projects))

def projects_read(state: Path, workspace: Path, run: str) -> frozenset[str]:
    """Rules that must follow a conversation into a different journal. No model choices or grants."""
    agent = _agent_id(workspace, run)
    if not state.is_dir() or not (state / f"reach-{agent}.json").exists():
        return frozenset()
    return _change(state, agent, lambda reach: reach).projects


def receive(state: Path, workspace: Path, run: str, projects: frozenset[str]) -> None:
    """Keep the same projects as the import receipt, including the source, for the next fork or swarm."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    _change(state, _agent_id(workspace, run), lambda reach: replace(reach, projects=reach.projects | projects))
