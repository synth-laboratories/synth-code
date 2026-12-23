"""Teach a workflow by doing it once: the Rex actions of one session, saved as a revision a person can replay.

Nothing is recorded until a person starts a lesson. A lesson holds catalogue actions and their arguments, never
text from a pane. A value that looks like a credential or a command is not written anywhere: its step is left
out, and a lesson with such a gap cannot be saved. A saved workflow comes from a project folder, so each read
decodes it again as strictly as a person's own action file.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from . import rex_action_file as action_file
from .companion.storage import canonical, decode, exclusive, key, read
from .companion.storage import replace as replace_file
from .edition import Feature, require_feature
from .limits import LIMITS
from .rex_actions import Action, Param, RexActionRefused, Source, checked_args, find
from .rex_layouts import layout_name
from .rex_scope import Owner, Scope

__all__ = ["OPEN", "Gap", "Lesson", "Taught", "Workflow", "current", "load", "note", "revert", "save", "save_from_terminal", "saved",
           "start", "stop"]

Value = str | float | bool
_SCHEMA = "synth-code.rex-lesson.v1"
_ORIGIN = "rex_demonstration"
OPEN, _PIN = "synth_code_panel_open", "synth_code_panel_pin"
# These arrange panels, and restoring the arrangement undoes them. Nothing else can be taught.
_TEACHABLE = frozenset({
    OPEN, _PIN, "synth_code_panel_minimize", "synth_code_panel_restore", "synth_code_panel_resize",
    "synth_code_panel_order", "synth_code_panel_detach", "synth_code_panel_attach", "synth_code_layout_apply"})
_NOT_TAUGHT = "action_not_taught"
_TOO_LONG = "lesson_too_long"
_MADE_FROM_A_QUESTION = re.compile(r"question-[0-9a-f]{8}")


class Subject(StrEnum):
    """What a value names in the session it was recorded in. Another session has its own."""

    PANEL = "panel"
    LAYOUT = "layout"
    QUESTION = "question"


@dataclass(frozen=True, slots=True)
class Taught:
    action: str
    args: tuple[tuple[str, Value], ...]


@dataclass(frozen=True, slots=True)
class Gap:
    """A step that was not recorded, and why. It never holds the value."""

    action: str
    code: str
    arg: str | None = None


@dataclass(frozen=True, slots=True)
class Lesson:
    run: str
    since: int
    steps: tuple[Taught, ...] = ()
    gaps: tuple[Gap, ...] = ()

    def to_json(self) -> dict[str, object]:
        return {"schema": _SCHEMA, "run": self.run, "since": self.since,
                "steps": [{"action": step.action, "args": dict(step.args)} for step in self.steps],
                "left_out": [{"action": gap.action, "code": gap.code, "arg": gap.arg} for gap in self.gaps]}


@dataclass(frozen=True, slots=True)
class Workflow:
    """One saved revision, decoded. ``example`` is what the parameters were when it was taught."""

    action: action_file.UserAction
    revision: str
    parent: str | None
    taught_in: str
    example: tuple[tuple[str, Value], ...]

    def to_json(self) -> dict[str, object]:
        return {"workflow": self.action.name, "title": self.action.title, "revision": self.revision, "parent": self.parent,
                "taught_in": self.taught_in, "example": dict(self.example),
                "steps": [step.action for step in self.action.steps]}


def _refuse(code: str, detail: str, cause: Exception | None = None) -> RexActionRefused:
    return RexActionRefused(code, "teach", detail, cause=None if cause is None else str(cause))


def _folder() -> Path:
    return action_file.home() / "lessons"


def _name(owner: Owner) -> str:
    return key([str(owner.state.resolve()), owner.run])[:32]


def _bytes(path: Path) -> bytes | None:
    try:
        return read(path, limit=LIMITS.rex_action_file_bytes)
    except (OSError, ValueError) as error:
        raise _refuse("unreadable_lesson", "The lesson cannot be read", error) from error


def _lesson(raw: bytes) -> Lesson:
    try:
        data = decode(raw)
        row = action_file._table(data, "lesson", frozenset({"schema", "run", "since", "steps", "left_out"}))
        if row["schema"] != _SCHEMA or type(row["run"]) is not str or type(row["since"]) is not int:
            raise ValueError("lesson_header")
        steps = []
        for index, value in enumerate(action_file._rows(row["steps"], "steps", LIMITS.rex_action_steps)):
            step = action_file._step(value, f"steps[{index}]", ())
            steps.append(Taught(step.action, tuple((name, given) for name, given in step.args
                                                   if not isinstance(given, action_file.FromParam))))
        gaps = []
        for index, value in enumerate(action_file._rows(row["left_out"], "left_out", LIMITS.rex_action_rows)):
            gap = action_file._table(value, f"left_out[{index}]", frozenset({"action", "code", "arg"}))
            gaps.append(Gap(find(str(gap["action"])).name, str(gap["code"]), None if gap["arg"] is None else str(gap["arg"])))
    except ValueError as error:
        raise _refuse("damaged_lesson", "The lesson is damaged; stop it and start again", error) from error
    return Lesson(row["run"], row["since"], tuple(steps), tuple(gaps))


def current(owner: Owner) -> Lesson | None:
    raw = _bytes(_folder() / (_name(owner) + ".json"))
    return None if raw is None else _lesson(raw)


def start(owner: Owner) -> Lesson:
    lesson, path = Lesson(owner.run, time.time_ns()), _folder() / (_name(owner) + ".json")
    with exclusive(_folder(), _name(owner)):
        if _bytes(path) is not None:
            raise _refuse("teaching_on", "This session is being taught already")
        replace_file(path, None, canonical(lesson.to_json()))
    return lesson


def stop(owner: Owner) -> bool:
    """Throw the lesson away. This works on a damaged one too."""
    path = _folder() / (_name(owner) + ".json")
    with exclusive(_folder(), _name(owner)):
        raw = _bytes(path)
        replace_file(path, raw, None)
    return raw is not None


def _record(lesson: Lesson, action: Action, values: Mapping[str, Value], result: Mapping[str, object]) -> Lesson:
    if action.reads_only:
        return lesson
    if action.name not in _TEACHABLE:
        gap = Gap(action.name, _NOT_TAUGHT)
    elif len(lesson.steps) >= LIMITS.rex_action_steps:
        gap = Gap(action.name, _TOO_LONG)
    else:
        kept = dict(values)
        # What happened, not only what was asked: the name a panel got, and the side a switch ended on.
        if action.name == OPEN:
            kept["name"] = result["panel"]["name"]
        elif action.name == _PIN:
            kept["pinned"] = result["pinned"]
        gap = None
        for name, value in kept.items():
            try:
                action_file._data(value, f"{action.name}.{name}")
            except RexActionRefused as refusal:
                gap = Gap(action.name, refusal.code, name)
                break
        if gap is None:
            return Lesson(lesson.run, lesson.since, (*lesson.steps, Taught(action.name, tuple(kept.items()))), lesson.gaps)
    return Lesson(lesson.run, lesson.since, lesson.steps, (*lesson.gaps, gap)[-LIMITS.rex_action_rows:])


def note(scope: Scope, action: Action, values: Mapping[str, Value], result: Mapping[str, object]) -> dict[str, object] | None:
    """Add one finished action to this session's lesson. The answer names a step that could not be recorded."""
    if not any(_folder().glob("*.json")):
        return None
    try:
        owner = scope.owner()
        path = _folder() / (_name(owner) + ".json")
        with exclusive(_folder(), _name(owner)):
            if (raw := _bytes(path)) is None:
                return None
            before = _lesson(raw)
            after = _record(before, action, values, result)
            replace_file(path, raw, canonical(after.to_json()))
    except (RexActionRefused, OSError, ValueError) as error:
        # The action is done. Its answer must say so, and that the lesson has a gap.
        code = error.code if isinstance(error, RexActionRefused) else "lesson_not_written"
        return {"recorded": False, "code": code}
    if len(after.gaps) > len(before.gaps):
        return {"recorded": False, "code": after.gaps[-1].code}
    return {"recorded": len(after.steps) > len(before.steps), "code": None}


def _subject(action: Action, param: Param) -> Subject | None:
    if param.source is Source.PANEL or (action.name == OPEN and param.name == "name"):
        return Subject.PANEL
    if param.source is Source.LAYOUT:
        return Subject.LAYOUT
    return Subject.QUESTION if param.name == "question" else None


def _generalize(steps: Sequence[Taught]) -> tuple[list[dict[str, object]], dict[str, Subject], dict[str, Value]]:
    """Each value that names something of the taught session becomes one parameter, wherever it is used."""
    names: dict[tuple[Subject, Value], str] = {}
    subjects: dict[str, Subject] = {}
    example: dict[str, Value] = {}
    rows = []
    for step in steps:
        action, args = find(step.action), {}
        params = {param.name: param for param in action.params}
        for arg, value in step.args:
            if (subject := _subject(action, params[arg])) is None:
                args[arg] = value
                continue
            if (subject, value) not in names:
                count = sum(other is subject for other in subjects.values())
                name = names[subject, value] = subject.value if count == 0 else f"{subject.value}_{count + 1}"
                subjects[name] = subject
                if subject is not Subject.QUESTION:  # another session has other questions
                    made = _MADE_FROM_A_QUESTION.fullmatch(str(value))
                    example[name] = f"question{name.removeprefix('panel')}" if made else value
            args[arg] = {"param": names[subject, value]}
        rows.append({"action": step.action, "args": args})
    return rows, subjects, example


def _workflows():
    return require_feature(Feature.REVIEW_WORKFLOW)


def save(owner: Owner, name: str, title: str | None = None) -> Workflow:
    """Save the lesson as the next revision of NAME, with its triggers off, and end it."""
    from . import workflow_runtime as ledger

    name = layout_name(name)
    title = action_file._safe(action_file._text(title or name, "title"), "title")
    action_file._safe(name, "name")
    if (lesson := current(owner)) is None:
        raise _refuse("teaching_off", "Nothing is being taught in this session")
    if held := next((gap for gap in lesson.gaps if gap.code != _NOT_TAUGHT), None):
        raise _refuse("lesson_has_a_gap", f"{held.action} was not recorded: {held.code}. Stop, and teach it again")
    if not lesson.steps:
        raise _refuse("lesson_empty", "No action was recorded")
    rows, subjects, example = _generalize(lesson.steps)
    ids = [f"step-{index}" for index in range(1, len(rows) + 1)]
    try:
        definition = ledger.WorkflowDefinition(
            workflow_id=name, name=title, goal=title, parent=_active(owner.workspace, name),
            inputs=tuple(ledger.WorkflowInputSpec(param, f"rex.{subject.value}", param not in example)
                         for param, subject in subjects.items()),
            # A ledger entry needs a trigger. This one is saved paused: a person starts a replay.
            trigger=ledger.TriggerSpec(on="input.received"),
            steps=tuple(ledger.WorkflowStep(step, find(str(row["action"])).title, "rex", tuple(ids[max(0, index - 1):index]))
                        for index, (step, row) in enumerate(zip(ids, rows, strict=True))),
            stopping_conditions=ledger.StoppingConditions(1, len(rows)),
            role_grants=(ledger.RoleGrant("rex", ("arrange_panels",)),),
            effects=tuple(ledger.WorkflowEffect(step, ledger.REX_ACTION, "rex", row) for step, row in zip(ids, rows, strict=True)),
            origin={"kind": _ORIGIN, "run": lesson.run, "example": example})
        _decode(definition, "new")
        _workflows().save_workspace_workflow(owner.workspace, definition, enabled=False)
    except (ledger.WorkflowError, _workflows().ReviewWorkflowRefused) as error:
        raise _refuse(str(error.code), error.detail) from error
    stop(owner)
    return load(owner.workspace, name)


def save_from_terminal(client, arguments: Sequence[str], workspace: Path) -> str:
    """``/save-workflow --demonstrated``: the same save, in the words of the terminal."""
    parser = _workflows().TerminalWorkflowParser(prog="/save-workflow", add_help=False, allow_abbrev=False)
    parser.add_argument("--demonstrated", action="store_true", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--title")
    args = parser.parse_args(arguments)
    workflow = save(Owner(client.state, client.run, workspace), args.name, args.title)
    example = dict(workflow.example)
    return "\n".join([f"Saved workflow {workflow.action.name}", f"Revision {workflow.revision}",
                      *(f"Parameter {p.name} = {example.get(p.name, 'required')}" for p in workflow.action.params),
                      *(f"Step {step.action}" for step in workflow.action.steps)])


def revert(workspace: Path, name: str, revision: str) -> Workflow:
    """Make an earlier revision the active one again. No revision and no session is changed."""
    from . import workflow_explain
    from . import workflow_runtime as ledger

    active = load(workspace, name).revision
    try:
        store = _workflows().workspace_ledger(workspace, name, stage="revert")
        _decode(store.get_revision(revision), revision)
        workflow_explain.revert_to_revision(store, revision, expected_active_revision=active)
    except (ledger.WorkflowError, _workflows().ReviewWorkflowRefused) as error:
        raise _refuse(str(error.code), str(error)) from error
    return load(workspace, name)


def _decode(definition, revision: str) -> Workflow:
    """A revision as an action with typed steps. Anything a person could not have taught is refused."""
    origin = definition.origin
    if origin.get("kind") != _ORIGIN:
        raise _refuse("workflow_not_taught", f"{definition.workflow_id} was not taught in Rex")
    params = []
    for item in definition.inputs:
        try:
            subject = Subject(item.kind.removeprefix("rex."))
        except ValueError as error:
            raise _refuse("workflow_invalid", f"Input {item.name} has an unknown kind", error) from error
        params.append(Param(item.name, subject.value.title(), required=item.required))
    steps = []
    for index, effect in enumerate(definition.effects):
        where = f"effects[{index}].spec"
        step = action_file._step(dict(effect.spec), where, tuple(params))
        if step.action not in _TEACHABLE:
            raise _refuse("workflow_invalid", f"{where} names {step.action}, which cannot be taught")
        steps.append(step)
    example = origin.get("example")
    if not isinstance(example, dict) or type(origin.get("run")) is not str:
        raise _refuse("workflow_invalid", f"{definition.workflow_id} has no example")
    # An example is only a default, so it need not hold what every replay must be given.
    example = checked_args(tuple(replace(param, required=False) for param in params), {name: action_file._data(value, f"example.{name}") for name, value in example.items()})
    title = action_file._safe(action_file._text(definition.name, "title"), "title")
    return Workflow(action_file.UserAction(definition.workflow_id, title, tuple(params), tuple(steps)), revision,
                    definition.parent, origin["run"], tuple(example.items()))


def load(workspace: Path, name: str) -> Workflow:
    """The active revision of NAME. The folder belongs to the project, so its size and shape are checked."""
    from . import workflow_runtime as ledger

    try:
        store = _workflows().workspace_ledger(workspace, layout_name(name), stage="load")
        for path in (store.root / "ledger_state.json", store.revision_path(store.active_revision())):
            if _bytes(path) is None:
                raise _refuse("workflow_invalid", f"{name} has a missing file")
        definition = store.active_definition()
    except (ledger.WorkflowError, _workflows().ReviewWorkflowRefused) as error:
        raise _refuse(str(error.code), error.detail) from error
    return _decode(definition, definition.revision())


def _active(workspace: Path, name: str) -> str | None:
    try:
        return load(workspace, name).revision
    except RexActionRefused as refusal:
        if refusal.code != "workflow_not_found":
            raise
        return None


def saved(workspace: Path) -> list[dict[str, object]]:
    """The workflows of this folder that were taught in Rex. A damaged one is listed with its own refusal."""
    root = _workflows().workspace_workflows_dir(workspace)
    rows: list[dict[str, object]] = []
    for folder in sorted(root.iterdir()) if root.is_dir() else ():
        try:
            rows.append(load(workspace, folder.name).to_json())
        except RexActionRefused as refusal:
            if refusal.code != "workflow_not_taught":  # a review saved by hand
                rows.append({"workflow": folder.name, "refused": refusal.payload()})
    return rows
