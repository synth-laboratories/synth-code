"""One typed list of the actions Synth Code offers in Rex.

The Lua module, the palette, keys, `synth-code rex actions` and the MCP server all read this list. The
Lua module carries a rendered copy, and a test fails when the two differ.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .block_methods import METHODS, MethodName
from .limits import LIMITS

__all__ = [
    "CATALOGUE",
    "REQUEST_SCHEMA",
    "SCHEMA",
    "Action",
    "Gesture",
    "Kind",
    "Param",
    "RexActionRefused",
    "Runs",
    "Source",
    "checked_args",
    "editor_types",
    "find",
    "rendered_module",
    "to_json",
]

SCHEMA = "synth-code.rex-actions.v1"
REQUEST_SCHEMA = "synth-code.rex-action-request.v1"
NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_BEGIN = "-- catalogue:begin (rendered from rex_actions.py)\n"
_END = "-- catalogue:end\n"


class RexActionRefused(ValueError):
    """One refusal: what refused, at which stage, and the lower error that caused it."""

    def __init__(self, code: str, stage: str, detail: str, *, cause: str | None = None, choice: Choice | None = None):
        super().__init__(detail)
        self.code, self.stage, self.cause, self.choice = code, stage, cause, choice

    def payload(self) -> dict[str, object]:
        body: dict[str, object] = {"service": "rex", "stage": self.stage, "code": self.code, "detail": str(self)}
        if self.cause is not None:
            body["cause"] = self.cause
        if self.choice is not None:
            body["choice"] = self.choice.to_json()
        return body


class Kind(StrEnum):
    TEXT = "string"
    NUMBER = "number"
    FLAG = "boolean"


class Runs(StrEnum):
    """Where the work happens. The caller sees one name either way."""

    SYNTH_CODE = "synth_code"
    REX_LUA = "rex_lua"


class Gesture(StrEnum):
    """`person` actions run only from the palette or a key. Nothing else can start them."""

    PERSON = "person"
    ANY = "any"


class Source(StrEnum):
    """Where the choices for a missing argument come from."""

    PANEL = "panel"
    LAYOUT = "layout"
    HOOK = "hook"
    PROJECT_ACTION = "project_action"
    BLOCK = "block"
    PAGE = "page"
    NOTE = "note"
    TYPED = "typed"  # no list: the person writes it


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    title: str
    subtitle: str = ""


@dataclass(frozen=True, slots=True)
class Choice:
    """What the person has to give. Without items, it is text to write."""

    param: str
    title: str
    items: tuple[Item, ...] = ()

    def to_json(self) -> dict[str, object]:
        return {"param": self.param, "title": self.title,
                "items": [{"id": i.id, "title": i.title, "subtitle": i.subtitle} for i in self.items]}


@dataclass(frozen=True, slots=True)
class Param:
    name: str
    title: str
    kind: Kind = Kind.TEXT
    required: bool = False
    choices: tuple[str, ...] = ()
    source: Source | None = None
    minimum: float | None = None
    maximum: float | None = None
    longest: int = LIMITS.rex_action_value_chars

    def schema(self) -> dict[str, object]:
        body: dict[str, object] = {"type": self.kind.value, "description": self.title}
        if self.choices:
            body["enum"] = list(self.choices)
        if self.kind is Kind.TEXT and not self.choices:
            body["maxLength"] = self.longest
        if self.minimum is not None:
            body["minimum"] = self.minimum
        if self.maximum is not None:
            body["maximum"] = self.maximum
        return body

    def check(self, value: object) -> str | float | bool:
        if self.kind is Kind.FLAG:
            valid = type(value) is bool
        elif self.kind is Kind.NUMBER:
            valid = (type(value) in (int, float) and math.isfinite(value)
                     and (self.minimum is None or value >= self.minimum)
                     and (self.maximum is None or value <= self.maximum))
        else:
            valid = (type(value) is str and 0 < len(value) <= self.longest and value.isprintable()
                     and (not self.choices or value in self.choices))
        if not valid:
            expected = ", ".join(self.choices) if self.choices else self.kind.value
            raise RexActionRefused("invalid_argument", "arguments", f"{self.name} takes {expected}")
        return value


@dataclass(frozen=True, slots=True)
class Action:
    name: str
    title: str
    summary: str
    params: tuple[Param, ...] = ()
    runs: Runs = Runs.SYNTH_CODE
    gesture: Gesture = Gesture.ANY
    reads_only: bool = False
    category: str = "Synth Code"
    # The Rex methods it needs. A server without one is named in the refusal and in the preview.
    needs: tuple[str, ...] = ()

    def schema(self) -> dict[str, object]:
        return {"type": "object", "additionalProperties": False,
                "properties": {p.name: p.schema() for p in self.params},
                "required": [p.name for p in self.params if p.required and p.source is None]}

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "title": self.title, "summary": self.summary, "category": self.category,
                "runs": self.runs.value, "gesture": self.gesture.value, "reads_only": self.reads_only,
                "needs": list(self.needs), "args": self.schema()}


def _person(name: str, title: str, summary: str, *params: Param, category: str = "Synth Code",
            needs: tuple[str, ...] = (), reads_only: bool = False) -> Action:
    return Action(name, title, summary, params, Runs.REX_LUA, Gesture.PERSON, reads_only, category, needs)


_PANEL = Param("name", "Panel", required=True, source=Source.PANEL)
_LAYOUT = Param("name", "Layout", required=True, source=Source.LAYOUT)
_PLACE = Param("place", "Place", choices=("float", "right", "left", "above", "below"))

CATALOGUE: tuple[Action, ...] = (
    _person("synth_code_float_job", "Open job in its own pane", "Opens a running job in its own pane"),
    _person("synth_code_jump_approval", "Go to what needs you", "Focuses the session that waits for an approval"),
    _person("synth_code_return_focus", "Back to the previous pane", "Moves focus to the pane before this one",
            needs=("focus_history.reverse",)),
    _person("synth_code_mcp_events_hooks", "List event hooks", "Lists the hooks that follow MCP events",
            reads_only=True),
    _person("synth_code_mcp_events_dispatch", "Run hooks for this session", "Runs one pass of MCP events"),
    _person("synth_code_lab_open", "Open run layout", "Opens panes for the active run", category="Synth Code Lab"),
    _person("synth_code_lab_follow", "Follow active trial", "Follows or stops following the active trial",
            category="Synth Code Lab"),
    _person("synth_code_lab_compare", "Compare with pinned", "Opens the active trial beside the pinned one",
            category="Synth Code Lab"),
    _person("synth_code_lab_pin", "Pin active trial", "Pins or releases the active trial", category="Synth Code Lab"),
    _person("synth_code_lab_attention", "Go to waiting pane", "Focuses the pane that waits for a person",
            category="Synth Code Lab"),
    Action("synth_code_keys", "List your keys", "Lists the keys from the action file and the ones Rex already used",
           runs=Runs.REX_LUA, reads_only=True),
    Action("synth_code_project_action", "Run project action", "Runs an approved action of this project",
           (Param("name", "Action", required=True, source=Source.PROJECT_ACTION),)),
    Action("synth_code_panel_open", "Open panel", "Opens a comparison or a question beside this session",
           (Param("panel", "Panel", required=True, choices=("comparison", "question")), Param("name", "Name"),
            _PLACE, Param("question", "Question"))),
    Action("synth_code_result_open", "Open search result", "Opens the selected Local Index result beside this session",
           (_PLACE,)),
    Action("synth_code_block_open", "Open script panel", "Opens a table or chart that your panel script drives, beside this session",
           (Param("block", "Table or chart", required=True, source=Source.BLOCK), _PLACE)),
    Action("synth_code_panel_list", "List panels", "Lists the panels of this session and their state", reads_only=True),
    Action("synth_code_panel_minimize", "Minimize panel", "Hides a floating panel; its program keeps running",
           (_PANEL,), needs=("session.set_layer_state",)),
    Action("synth_code_panel_restore", "Restore panel", "Shows a minimized panel again", (_PANEL,),
           needs=("session.set_layer_state",)),
    Action("synth_code_panel_resize", "Resize panel", "Moves and sizes a floating panel",
           (_PANEL, *(Param(name, title, Kind.NUMBER, required=True, minimum=0, maximum=1) for name, title in (
               ("x", "Left"), ("y", "Top"), ("width", "Width"), ("height", "Height")))), needs=("session.resize_layer",)),
    Action("synth_code_panel_order", "Move panel to front or back", "Moves a floating panel to the front or the back",
           (_PANEL, Param("to", "Position", required=True, choices=("front", "back"))),
           needs=("session.raise_layer", "session.lower_layer")),
    Action("synth_code_panel_detach", "Detach panel", "Takes a panel out of its window; its program keeps running",
           (_PANEL,), needs=("session.detach_block",)),
    Action("synth_code_panel_attach", "Attach panel", "Puts a panel back in the window, in a floating layer or beside this session", (_PANEL, _PLACE),
           needs=("session.move_block",)),
    Action("synth_code_panel_pin", "Pin panel", "Keeps a panel on its evidence, or lets it follow again",
           (_PANEL, Param("pinned", "Pinned", Kind.FLAG))),
    Action("synth_code_panel_close", "Close panel", "Closes a panel; Reopen panel undoes it for a short time",
           (_PANEL,), gesture=Gesture.PERSON),
    Action("synth_code_panel_reopen", "Reopen panel", "Undoes this person's last close in Rex",
           gesture=Gesture.PERSON, needs=("client.undo_close",)),
    Action("synth_code_notebook_capture", "Capture in notebook", "Adds a note to today's page of this folder's notebook",
           (Param("text", "Note", required=True, source=Source.TYPED, longest=LIMITS.rex_note_chars),),
           gesture=Gesture.PERSON),
    Action("synth_code_notebook_search", "Search notebook", "Finds a note of this folder's notebook and opens it in the app",
           (Param("query", "Search", required=True, source=Source.TYPED),
            Param("target", "Note", required=True, source=Source.NOTE)), gesture=Gesture.PERSON),
    Action("synth_code_notebook_open", "Open notebook page", "Opens a page of this folder's notebook in the app",
           (Param("target", "Page", required=True, source=Source.PAGE),), gesture=Gesture.PERSON),
    Action("synth_code_layout_list", "List layouts", "Lists the saved layouts and the one applied here", reads_only=True),
    Action("synth_code_layout_save", "Save layout", "Saves where the panels of this session are now, their pins and their evidence",
           (Param("name", "Name", required=True), Param("replace", "Replace", Kind.FLAG))),
    Action("synth_code_layout_preview", "Preview layout", "Shows what a layout would open and move", (_LAYOUT,),
           reads_only=True),
    Action("synth_code_layout_apply", "Apply layout", "Moves the open panels into a layout and opens the missing ones",
           (_LAYOUT,)),
    Action("synth_code_layout_restore", "Restore arrangement", "Puts the panels back where they were before the layout"),
    Action("synth_code_layout_disable", "Disable layout", "Turns a layout off, and restores the arrangement if it is applied",
           (_LAYOUT,)),
    Action("synth_code_layout_enable", "Enable layout", "Turns a layout on again", (_LAYOUT,)),
    Action("synth_code_layout_delete", "Delete layout", "Deletes a layout, and restores the arrangement if it is applied",
           (_LAYOUT,)),
)
_BY_NAME = {action.name: action for action in CATALOGUE}


def find(name: str) -> Action:
    if (action := _BY_NAME.get(name)) is None:
        raise RexActionRefused("unknown_action", "catalogue", f"There is no action named {name}")
    return action


def checked_args(params: tuple[Param, ...], args: Mapping[str, object]) -> dict[str, str | float | bool]:
    """Every argument against its declared type. A missing one that has choices is left to the caller."""
    known = {p.name: p for p in params}
    if unknown := sorted(set(args) - set(known)):
        raise RexActionRefused("unknown_argument", "arguments", f"Unknown argument: {', '.join(unknown)}")
    for param in params:
        if param.required and param.source is None and param.name not in args:
            raise RexActionRefused("missing_argument", "arguments", f"{param.name} is required")
    return {name: known[name].check(value) for name, value in args.items()}


def to_json() -> dict[str, object]:
    return {"schema": SCHEMA, "actions": [action.to_json() for action in CATALOGUE]}


def _lua(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{key} = {_lua(item)}" for key, item in value.items()) + "}"
    return "{" + ", ".join(_lua(item) for item in value) + "}"


def rendered_module(source: str) -> str:
    """``synth_code.lua`` with the current catalogue between its markers."""
    head, begin, rest = source.partition(_BEGIN)
    _, end, tail = rest.partition(_END)
    if not begin or not end:
        raise RexActionRefused("module_markers_missing", "catalogue", "synth_code.lua has no catalogue markers")
    return head + begin + _lua_catalogue() + end + tail


def editor_types() -> str:
    """Definitions for lua-language-server. An editor reads them; Rex never loads them."""
    names = "\n".join(f"---| {json.dumps(action.name)} # {action.summary}" for action in CATALOGUE)
    fields: dict[str, set[str]] = {}
    for param in (param for action in CATALOGUE for param in action.params):
        shape = "|".join(json.dumps(choice) for choice in param.choices) or param.kind.value
        fields.setdefault(param.name, set()).add(shape)
    args = "\n".join(f"---@field {name}? {'|'.join(sorted(shapes))}" for name, shapes in sorted(fields.items()))
    return ("---@meta synth_code\n-- Written by scripts/render_rex_catalogue.py.\n\n"
            f"---@alias synth_code.Action\n{names}\n\n---@class synth_code.Args\n{args}\n\n"
            f"{_pill_types()}\n"
            "---@class synth_code.Binding\n---@field action synth_code.Action|string\n---@field args? synth_code.Args\n\n"
            "---@class synth_code\nlocal synth_code = {}\n\nreturn synth_code\n")


def _pill_types() -> str:
    """What a handler in `panels.lua` may return, from the arguments of the block method `pill`."""
    method = next(method for method in METHODS if method.name is MethodName.PILL)
    fields = "\n".join(
        f"---@field {param.name}{'' if param.required else '?'} "
        f"{'|'.join(json.dumps(choice) for choice in param.choices) or param.kind.value} # {param.title}"
        for param in method.params)
    return (f"---@class synth_code.Pill # {method.title}\n{fields}\n\n"
            "---@class synth_code.Returned # What a panel script's event handler may return\n---@field pill synth_code.Pill\n")


def _lua_catalogue() -> str:
    rows = []
    for action in CATALOGUE:
        schema = action.schema()
        entry = {
            "name": action.name, "title": "Synth Code: " + action.title, "description": action.summary,
            "category": action.category, "person": action.gesture is Gesture.PERSON,
        }
        if action.params:
            entry["args"] = {"type": "object", "properties": schema["properties"]}
            if schema["required"]:
                entry["args"]["required"] = schema["required"]
        rows.append(entry)
    return "local catalogue = {\n" + "".join(f"  {_lua(row)},\n" for row in rows) + "}\n"
