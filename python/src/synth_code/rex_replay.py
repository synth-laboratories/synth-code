"""Replay a taught workflow in another session: preview each step, run exactly that revision, and undo it.

A replay writes where the panels are before its first step, in the same receipt a layout uses. Undoing it is
therefore restoring the arrangement: panes the replay made are closed, moved ones go back.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from . import rex_action_run, rex_panels, rex_teach
from .rex_actions import Action, RexActionRefused
from .rex_layout_apply import Desk, restore_layout
from .rex_layouts import Moved, Opened, Operation, PanelName, Receipt, layout_name, read_receipt, write_receipt
from .rex_panels import Program, display_command
from .rex_scope import Place, Scope
from .rex_teach import Workflow

__all__ = ["USAGE", "command", "preview", "replay"]

USAGE = "rex teach [start | show | stop | save NAME | list | preview NAME | replay NAME REVISION | undo | revert NAME REVISION]"


def _values(workflow: Workflow, given: Mapping[str, object]) -> dict[str, object]:
    """What the parameters are now: what was given, else what they were in the lesson."""
    return dict(workflow.example) | dict(given)


def preview(scope: Scope, name: str, given: Mapping[str, object]) -> dict[str, object]:
    """Every step with its arguments in this session, and what this Rex server lacks. Nothing is changed."""
    workflow = rex_teach.load(scope.owner().workspace, name)
    values = _values(workflow, given)
    ahead = rex_action_run.preview_steps(scope, workflow.action, values)
    return workflow.to_json() | {"values": values, "steps": ahead["steps"], "ready": ahead["ready"]}


def _arrangement(desk: Desk, name: str) -> Receipt:
    look = desk.look()
    return Receipt(layout_name(name), look.focus, tuple(Moved(panel, spot) for panel, spot in look.spots.items()))


def _add_opened(desk: Desk, receipt: Receipt, panel: PanelName) -> None:
    """A panel that was open before the replay has a row already, and stays when the replay is undone."""
    made = rex_panels.operation_of(desk.session, panel)
    if made is not None and all(row.name != panel for row in receipt.rows):
        write_receipt(desk.owner, replace(receipt, rows=(*receipt.rows, Opened(panel, Operation(made)))))


def replay(scope: Scope, name: str, revision: str, given: Mapping[str, object], *,
           program: Program = display_command) -> dict[str, object]:
    """Run the previewed revision, step by step, and stop at the first step that fails."""
    owner = scope.owner()
    if rex_teach.current(owner) is not None:
        raise RexActionRefused("teaching_on", "replay", "Save or stop the lesson of this session first")
    workflow = rex_teach.load(owner.workspace, name)
    if workflow.revision != revision:
        raise RexActionRefused("workflow_changed", "replay", f"{name} is not the revision that was previewed")
    values = _values(workflow, given)
    if missing := sorted({method for step in rex_action_run.preview_steps(scope, workflow.action, values)["steps"]
                          for method in step["missing"]}):
        raise RexActionRefused("rex_method_missing", "replay", f"This Rex server does not offer {', '.join(missing)}")

    def remember(action: Action, result: Mapping[str, object]) -> None:
        if action.name != rex_teach.OPEN:
            return
        with Desk.of(scope, program) as desk:
            if (receipt := read_receipt(desk.owner)) is not None:
                _add_opened(desk, receipt, PanelName(result["panel"]["name"]))

    with Desk.of(scope, program) as desk:
        if read_receipt(desk.owner) is not None:
            raise RexActionRefused("arrangement_applied", "replay", "Restore the applied layout or replay first")
        write_receipt(desk.owner, _arrangement(desk, name))
    return rex_action_run.run_steps(scope, workflow.action, values, remember) | {"revision": revision}


def _undo(scope: Scope) -> dict[str, object]:
    with Desk.of(scope) as desk:
        return restore_layout(desk)


def command(words: Sequence[str], values: Mapping[str, object], place: Place) -> dict[str, object]:
    """One ``rex teach`` command."""
    scope = Scope.at(place)
    match list(words):
        case ["start"]:
            return rex_teach.start(scope.owner()).to_json()
        case [] | ["show"]:
            lesson = rex_teach.current(scope.owner())
            return {"teaching": lesson is not None} | ({} if lesson is None else lesson.to_json())
        case ["stop"]:
            return {"teaching": False, "discarded": rex_teach.stop(scope.owner())}
        case ["save", name]:
            return rex_teach.save(scope.owner(), name).to_json()
        case ["list"]:
            return {"workflows": rex_teach.saved(scope.owner().workspace)}
        case ["preview", name]:
            return preview(scope, name, values)
        case ["replay", name, revision]:
            return replay(scope, name, revision, values)
        case ["revert", name, revision]:
            return rex_teach.revert(scope.owner().workspace, name, revision).to_json()
        case ["undo"]:
            return _undo(scope)
        case _:
            raise RexActionRefused("invalid_usage", "arguments", USAGE)
