"""The one place a Rex action runs or is previewed, whoever asked for it.

Lua, `synth-code rex run`, MCP and hooks all come through here. An action whose work belongs to a
person's own Rex client cannot run here: Lua runs those, and every other caller is refused.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from . import rex_action_file as action_file
from . import rex_layout_apply, rex_notebook, rex_panels, rex_teach
from .companion.storage import decode
from .limits import LIMITS
from .omission import clip_chars
from .rex_actions import (
    CATALOGUE,
    Action,
    Choice,
    Gesture,
    Item,
    Param,
    RexActionRefused,
    Runs,
    Source,
    checked_args,
    find,
)
from .rex_environment import Reach, rex_environment
from .rex_layers import RexLayerError
from .rex_scope import Place, Scope

__all__ = ["listing", "preview", "preview_steps", "run", "run_steps", "serve"]

Values = dict[str, str | float | bool]
Handler = Callable[[Scope, Values], dict[str, object]]


class StepStatus(StrEnum):
    DONE = "done"
    FAILED = "failed"
    NOT_RUN = "not_run"


@dataclass(frozen=True, slots=True)
class Resolved:
    """An action and what it will do: one catalogue action, or a person's steps."""

    name: str
    title: str
    params: tuple[Param, ...]
    gesture: Gesture
    builtin: Action | None = None
    user: action_file.UserAction | None = None

    def steps(self, args: Values) -> list[tuple[Action, Values]]:
        if self.builtin is not None:
            return [(self.builtin, args)]
        return [(find(step.action), step.bound(args)) for step in self.user.steps]


def _handlers() -> Mapping[str, Handler]:
    return {**rex_panels.HANDLERS, **rex_layout_apply.HANDLERS, **rex_notebook.HANDLERS}


def _project_file(scope: Scope) -> action_file.ActionFile:
    state = action_file.load_project(scope.owner().workspace)
    if state.status is not action_file.ProjectStatus.ON:
        raise RexActionRefused("project_actions_off", "project", f"This project's actions are {state.status.value}")
    return state.file


def _choices(scope: Scope, source: Source, values: Values) -> tuple[Item, ...]:
    if source is Source.PROJECT_ACTION:
        return tuple(Item(a.name, a.title) for a in _project_file(scope).actions)
    if source is Source.PANEL:
        return rex_panels.panel_items(scope)
    if source is Source.LAYOUT:
        return rex_layout_apply.layout_items()
    if source is Source.BLOCK:
        return rex_panels.block_items(scope)
    if source is Source.PAGE:
        return rex_notebook.page_items(scope, values)
    if source is Source.NOTE:
        return rex_notebook.note_items(scope, values)
    raise RexActionRefused("unknown_source", "arguments", f"There is no list of {source.value}")


def _own(action: action_file.UserAction) -> Resolved:
    return Resolved(action.name, action.title, action.params, action.gesture, user=action)


def _resolve(name: str, args: Mapping[str, object], scope: Scope) -> tuple[Resolved, Mapping[str, object]]:
    """A project action is found by its folder and its approved bytes, never by a name alone."""
    if (own := action_file.load_user().find(name)) is not None:
        return _own(own), args
    action = find(name)
    resolved = Resolved(action.name, action.title, action.params, action.gesture, builtin=action)
    if action.name != "synth_code_project_action":
        return resolved, args
    wanted = _complete(resolved, {k: v for k, v in args.items() if k == "name"}, scope)["name"]
    if (found := _project_file(scope).find(str(wanted))) is None:
        raise RexActionRefused("unknown_action", "project", f"This project has no action named {wanted}")
    return _own(found), {k: v for k, v in args.items() if k != "name"}


def _complete(resolved: Resolved, args: Mapping[str, object], scope: Scope) -> Values:
    """Fill a missing argument only when exactly one choice exists. Otherwise ask."""
    values = checked_args(resolved.params, args)
    for param in resolved.params:
        if param.name in values or not param.required or param.source is None:
            continue
        if param.source is Source.TYPED:
            raise RexActionRefused("choice_required", "arguments", param.title, choice=Choice(param.name, param.title))
        items = _choices(scope, param.source, values)
        if not items:
            raise RexActionRefused("nothing_to_choose", "arguments", f"There is no {param.title.lower()} here")
        if len(items) > 1:
            raise RexActionRefused("choice_required", "arguments", param.title,
                                   choice=Choice(param.name, param.title, items))
        values[param.name] = items[0].id
    return values


def _missing(scope: Scope, action: Action, args: Mapping[str, object]) -> list[str]:
    offered, needs = scope.rex.schema().methods, action.needs
    if action.name in rex_panels.OPENS:
        needs = (*needs, rex_panels.needs_to_open(scope.rex, args.get("place")))
    return [method for method in needs if method not in offered]


def preview(name: str, args: Mapping[str, object], place: Place) -> dict[str, object]:
    """What would run, in order, and what this Rex server lacks for it. Nothing is changed."""
    scope = Scope.at(place)
    resolved, args = _resolve(name, args, scope)
    return _ahead(scope, resolved, args)


def preview_steps(scope: Scope, action: action_file.UserAction, args: Mapping[str, object]) -> dict[str, object]:
    """The same for steps that come from a saved workflow."""
    return _ahead(scope, _own(action), args)


def _ahead(scope: Scope, resolved: Resolved, args: Mapping[str, object]) -> dict[str, object]:
    steps = []
    for action, given in resolved.steps(checked_args(resolved.params, args)):
        steps.append({"action": action.name, "args": given, "effect": action.summary, "reads_only": action.reads_only,
                      "runs": action.runs.value, "gesture": action.gesture.value, "missing": _missing(scope, action, given)})
    return {"action": resolved.name, "title": resolved.title, "gesture": resolved.gesture.value, "steps": steps,
            "ready": not any(step["missing"] for step in steps)}


def _in_rex(scope: Scope, action: Action, args: Values) -> dict[str, object]:
    """Ask the Rex server to run its own Lua action, which it does in the config's own state."""
    place = scope.place
    argv = ["rex", "--autostart=false", *(("-S", place.server) if place.server else ()),
            "do", action.name, "-s", place.session, "-b", place.block, "--json", "--args", json.dumps(args)]
    try:
        reply = subprocess.run(argv, env=rex_environment(reach=Reach.of(place.server)), capture_output=True, text=True, check=False,
                               timeout=LIMITS.rex_lua_api_call_timeout_seconds)
    except subprocess.TimeoutExpired as error:
        raise RexActionRefused("rex_timeout_in_doubt", "run", f"{action.title} did not answer in time") from error
    except OSError as error:
        raise RexActionRefused("rex_unavailable", "run", "The rex command is not available", cause=str(error)) from error
    if reply.returncode:
        raise RexActionRefused("rex_action_failed", "run", f"{action.title} failed in Rex",
                               cause=clip_chars(reply.stderr.strip(), LIMITS.rex_lua_refusal_reason_chars))
    return decode(reply.stdout)


def _run_step(scope: Scope, action: Action, args: Mapping[str, object], *, person: bool) -> dict[str, object]:
    if action.gesture is Gesture.PERSON and (not person or action.runs is Runs.REX_LUA):
        raise RexActionRefused("person_required", "run", f"{action.title} runs only from the Rex palette or a key")
    if missing := _missing(scope, action, args):
        raise RexActionRefused("rex_method_missing", "run", f"This Rex server does not offer {', '.join(missing)}")
    if action.runs is Runs.REX_LUA:
        return _in_rex(scope, action, checked_args(action.params, args))
    if (handler := _handlers().get(action.name)) is None:
        raise RexActionRefused("unknown_action", "run", f"{action.name} has no implementation")
    resolved = Resolved(action.name, action.title, action.params, action.gesture, builtin=action)
    values = _complete(resolved, args, scope)
    try:
        result = handler(scope, values)
    except RexLayerError as error:
        raise RexActionRefused(error.code, error.stage, str(error)) from error
    taught = rex_teach.note(scope, action, values, result)
    return result if taught is None else result | {"lesson": taught}


def run(name: str, args: Mapping[str, object], place: Place, *, person: bool = False) -> dict[str, object]:
    """Run one action. Steps run in order and stop at the first that fails; the reply says how far it got."""
    scope = Scope.at(place)
    resolved, args = _resolve(name, args, scope)
    values = checked_args(resolved.params, args)
    steps = resolved.steps(values)
    if resolved.builtin is not None:
        return {"action": name, "result": _run_step(scope, *steps[0], person=person)}
    if resolved.gesture is Gesture.PERSON and not person:
        raise RexActionRefused("person_required", "run", f"{resolved.title} runs only from the Rex palette or a key")
    return _in_order(scope, resolved, steps, person=person)


def run_steps(scope: Scope, action: action_file.UserAction, args: Mapping[str, object],
              after: Callable[[Action, Mapping[str, object]], None]) -> dict[str, object]:
    """Run the steps of a saved workflow. AFTER gets each step that is done, and its result."""
    resolved = _own(action)
    return _in_order(scope, resolved, resolved.steps(checked_args(resolved.params, args)), person=False, after=after)


def _in_order(scope: Scope, resolved: Resolved, steps: list[tuple[Action, Values]], *, person: bool,
              after: Callable[[Action, Mapping[str, object]], None] = lambda _action, _result: None) -> dict[str, object]:
    report: list[dict[str, object]] = []
    failed: RexActionRefused | None = None
    for action, given in steps:
        if failed is not None:
            report.append({"action": action.name, "status": StepStatus.NOT_RUN.value})
            continue
        try:
            result = _run_step(scope, action, given, person=person)
        except RexActionRefused as error:
            if error.choice is not None and not report:
                raise
            failed = error
            report.append({"action": action.name, "status": StepStatus.FAILED.value, "error": error.payload()})
        else:
            report.append({"action": action.name, "status": StepStatus.DONE.value, "result": result})
            after(action, result)
    return {"action": resolved.name, "steps": report, "complete": failed is None}


def listing(scope: Scope | None = None) -> dict[str, object]:
    """The catalogue, this person's own actions and keys, and what the project offers."""
    own = action_file.load_user()
    body: dict[str, object] = {
        "schema": "synth-code.rex-actions.v1",
        "actions": [action.to_json() for action in CATALOGUE],
        "own": [{"name": a.name, "title": a.title, "gesture": a.gesture.value,
                 "args": Action(a.name, a.title, "", a.params).schema(), "steps": [s.action for s in a.steps]}
                for a in own.actions],
        "keys": [{"key": k.key, "action": k.action, "args": dict(k.args), "replace": k.replace} for k in own.keys],
    }
    if scope is not None:
        body["project"] = action_file.load_project(scope.owner().workspace).to_json()
    return body


def serve(session: str, block: str, request: Mapping[str, object]) -> dict[str, object]:
    """One request from the Lua module. A choice is an answer here, so that Lua can show the list."""
    known = {"schema", "action", "name", "args", "server", "person"}
    name, args, person = request.get("name"), request.get("args", {}), request.get("person")
    if set(request) - known or type(name) is not str or not isinstance(args, dict) or type(person) is not bool:
        raise RexActionRefused("invalid_request", "decode", "The action request is damaged")
    place = Place.of(session, block, request.get("server"))
    try:
        match request.get("action"):
            case "run":
                return run(name, args, place, person=person)
            case "plan":
                return preview(name, args, place)
            case _:
                raise RexActionRefused("invalid_request", "decode", "The action request is damaged")
    except RexActionRefused as refusal:
        if refusal.choice is None:
            raise
        return {"choice": refusal.choice.to_json()}
