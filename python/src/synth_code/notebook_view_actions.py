"""View buttons. Each one calls the existing preview and approval functions, in order.

There is no runner here. A person's approval digest starts a plan; an agent can only leave
a request that a person opens.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import notebook_experiment as experiment
from . import notebook_theory as theory
from .notebook_policy import PolicyError, pin_input
from .notebook_project import NotebookProject
from .notebook_views_codec import view_revision
from .notebook_views_document import strict_json
from .notebook_views_evaluate import Values, decode_values
from .notebook_views_schema import (
    AskAction,
    CheckLeanAction,
    RunCellAction,
    View,
    ViewAction,
    ViewError,
    ViewErrorCode,
    ViewStage,
)
from .notebook_views_store import ActionRequest, RequestState, ViewStore, dump

__all__ = ("Plan", "Started", "find_action", "pending_request", "plan_action", "request_values", "start_plan")

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _failure(code: ViewErrorCode, detail: str, cause: BaseException | None = None) -> ViewError:
    return ViewError(code, ViewStage.ACTION, detail, cause=None if cause is None else type(cause).__name__)


@dataclass(frozen=True, slots=True)
class Plan:
    """What a person approves: exact inputs, in the shape the existing functions take."""

    action: RunCellAction | CheckLeanAction
    run: str
    shown: Mapping[str, object]
    parameters: Mapping[str, object] | None
    request: Mapping[str, object]
    approval_digest: str


@dataclass(frozen=True, slots=True)
class Started:
    run: str
    status: str
    source: str


def find_action(view: View, action_id: object) -> ViewAction:
    for action in view.actions:
        if action.id == action_id:
            return action
    raise _failure(ViewErrorCode.ACTION_MISSING, "no action has this ID")


def request_values(view: View, request: ActionRequest) -> dict:
    if request.view_revision != view_revision(view):
        raise _failure(ViewErrorCode.CHANGED, "view changed since the request")
    return decode_values(view, strict_json(request.values))


def plan_action(
    project: NotebookProject, owner: Path, view_id: str, view: View, action: ViewAction, values: Values,
    cell_run: Mapping[str, str], run: object,
) -> Plan:
    """Read-only. ``cell_run`` names the run each cell source currently shows."""
    if not isinstance(run, str) or _RUN_ID.fullmatch(run) is None:
        raise _failure(ViewErrorCode.STATE_INVALID, "run ID is not an identifier")
    match action:
        case RunCellAction():
            shown, parameters, request = _plan_cell(project, owner, view, action, values, cell_run, run)
        case CheckLeanAction():
            shown, parameters, request = _plan_lean(project, owner, view, action, run)
        case AskAction():
            raise _failure(ViewErrorCode.ACTION_REFUSED, "ask opens a message and starts nothing")
    basis = {
        "view_id": view_id, "view_revision": view_revision(view), "project_revision": project.read().revision,
        "action_id": action.id, "run": run, "shown": shown,
    }
    digest = hashlib.sha256(dump(basis).encode()).hexdigest()
    return Plan(action, run, shown, parameters, request, digest)


def _plan_cell(
    project: NotebookProject, owner: Path, view: View, action: RunCellAction, values: Values,
    cell_run: Mapping[str, str], run: str,
) -> tuple[dict, dict | None, dict]:
    base = cell_run.get(action.source, view.source(action.source).locator)
    try:
        earlier = experiment.handle(project, owner, "cell_status", {"action_id": base})["request"]
        path = earlier["parameters_path"]
        parameters = preview = None
        if action.inputs:
            if path is None:
                raise _failure(ViewErrorCode.ACTION_REFUSED, "the cell has no parameters file")
            parameters = {"parameters_path": path, "overrides": {name: values[c] for name, c in action.inputs}}
            preview = experiment.handle(project, owner, "parameters_preview", parameters)
            parameters |= {"expected_sha256": preview["sha256"], "approval_digest": preview["approval_digest"]}
        pins = {pin["relative_path"]: pin_input(project.root, pin["relative_path"]).sha256 for pin in earlier["inputs"]}
    except ViewError:
        raise
    except PolicyError as exc:
        raise _failure(ViewErrorCode.SOURCE_MISSING, "a cell input is unavailable", exc) from exc
    except (ValueError, OSError) as exc:
        raise _failure(ViewErrorCode.ACTION_REFUSED, "the cell cannot be prepared", exc) from exc
    if preview is not None:
        pins[path] = preview["proposed_sha256"]
    code = earlier["code_path"]
    request = {
        "action_id": run, "code_path": code, "parameters_path": path,
        "inputs": [name for name in pins if name not in {code, path}],
        "timeout_seconds": earlier["timeout_seconds"], "output_bytes_max": earlier["output_bytes_max"],
    }
    shown = {
        "kind": "run_cell", "code_path": code, "inputs": pins,
        "parameters_path": path, "diff": [] if preview is None else preview["diff"],
        "changes": [] if preview is None else preview["changes"],
        "timeout_seconds": earlier["timeout_seconds"],
    }
    return shown, parameters if preview is not None and preview["changed"] else None, request


def _plan_lean(
    project: NotebookProject, owner: Path, view: View, action: CheckLeanAction, run: str
) -> tuple[dict, None, dict]:
    request = {
        "block_id": action.claim, "file": view.source(action.source).locator, "name": action.declaration,
        "action_id": run,
    }
    try:
        receipts = theory.handle(project, owner, "list", {})["receipts"]
        own = [
            r["preview"] for r in receipts
            if (r["preview"]["target"]["file"], r["preview"]["target"]["name"]) == (request["file"], action.declaration)
        ]
        # The same local imports the declaration was last checked with.
        request["dependencies"] = own[-1]["dependencies"] if own else []
        preview = theory.handle(project, owner, "preview", request)
    except (ValueError, OSError) as exc:
        raise _failure(ViewErrorCode.ACTION_REFUSED, "the declaration cannot be checked", exc) from exc
    shown = {
        "kind": "check_lean", "file": request["file"], "declaration": action.declaration,
        "statement": preview["target"]["statement"], "claim": preview["claim"],
        "inputs": preview["source_digests"], "readiness": preview["readiness"],
        "check": preview["approval_digest"], "timeout_seconds": preview["timeout_seconds"],
    }
    return shown, None, {**request, "approval_digest": preview["approval_digest"]}


def start_plan(
    project: NotebookProject, owner: Path, store: ViewStore, view_id: str, plan: Plan, approval_digest: object
) -> Started:
    if approval_digest != plan.approval_digest:
        raise _failure(ViewErrorCode.APPROVAL_CHANGED, "the approved inputs changed")
    match plan.action:
        case RunCellAction():
            return _start_cell(project, owner, store, view_id, plan)
        case CheckLeanAction():
            return _start_lean(project, owner, store, view_id, plan)


def _start_cell(project: NotebookProject, owner: Path, store: ViewStore, view_id: str, plan: Plan) -> Started:
    if plan.parameters is not None:
        try:
            experiment.handle(project, owner, "parameters_apply", dict(plan.parameters))
        except (ValueError, OSError) as exc:
            raise _failure(ViewErrorCode.APPROVAL_CHANGED, "the parameters file changed", exc) from exc
    try:
        cell = experiment.handle(project, owner, "cell_preview", dict(plan.request))
    except (ValueError, OSError) as exc:
        raise _failure(ViewErrorCode.ACTION_NOT_STARTED, "the cell could not be prepared", exc) from exc
    pins = {pin["relative_path"]: pin["sha256"] for pin in cell["request"]["inputs"]}
    if pins != plan.shown["inputs"]:
        raise _failure(ViewErrorCode.APPROVAL_CHANGED, "a cell input changed after approval")
    # Recorded first, so an interrupted run is still listed under this view.
    store.record_run(view_id, plan.action.id, plan.run)
    try:
        report = experiment.handle(
            project, owner, "cell_run", {**plan.request, "approval_digest": cell["approval_digest"]}
        )
    except (ValueError, OSError) as exc:
        raise _failure(ViewErrorCode.ACTION_NOT_STARTED, "the cell run was refused", exc) from exc
    return Started(plan.run, report["status"], plan.action.source)


def _start_lean(project: NotebookProject, owner: Path, store: ViewStore, view_id: str, plan: Plan) -> Started:
    try:
        receipt = theory.handle(project, owner, "check", dict(plan.request))
    except (ValueError, OSError) as exc:
        raise _failure(ViewErrorCode.ACTION_NOT_STARTED, "the Lean check was refused", exc) from exc
    store.record_run(view_id, plan.action.id, receipt["receipt_id"])
    return Started(receipt["receipt_id"], receipt["status"], plan.action.source)


def pending_request(store: ViewStore, view_id: str, action_id: str, request_id: str) -> ActionRequest:
    request = store.request(request_id)
    if request.view != view_id or request.action != action_id:
        raise _failure(ViewErrorCode.REQUEST_MISSING, "the request is for another action")
    if request.state is not RequestState.PENDING:
        raise _failure(ViewErrorCode.REQUEST_CLOSED, "request is not pending")
    return request
