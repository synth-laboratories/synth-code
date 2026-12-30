"""A person's own Rex actions and keys, and the actions a project offers. Both files are data.

Neither file can hold Lua, a shell command, an environment reference, a credential or a permission: a
step names a catalogue action and gives it typed arguments, and every value is checked for those shapes. A project file offers actions only, never
keys, and does nothing until a person approves its exact bytes for that folder.
"""
from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from .companion.storage import canonical, decode, digest, exclusive, read, replace
from .limits import LIMITS
from .rex_actions import (
    CATALOGUE,
    NAME,
    Gesture,
    Kind,
    Param,
    RexActionRefused,
    checked_args,
    find,
)

__all__ = [
    "PROJECT_FILE",
    "ActionFile",
    "KeyBinding",
    "ProjectState",
    "ProjectStatus",
    "Step",
    "UserAction",
    "approve_project",
    "home",
    "load_project",
    "load_user",
    "parse",
    "withdraw_project",
]

FILE_SCHEMA = "synth-code.rex-actions.v1"
PROJECT_FILE = Path(".synth-code/rex-actions.toml")
_KEY = re.compile(r"[a-z0-9_+\-/>]{1,64}")


class Unsafe(StrEnum):
    """What a value may never hold. A value is an argument to a typed action, not something to run or expand."""

    CODE = "code_refused"
    PERMISSION = "permission_change_refused"
    CREDENTIAL = "credential_refused"
    ENVIRONMENT = "environment_refused"
    SHELL = "shell_text_refused"


_UNSAFE_WORDS = {
    Unsafe.CODE: "code", Unsafe.PERMISSION: "a permission change", Unsafe.CREDENTIAL: "a credential",
    Unsafe.ENVIRONMENT: "an environment reference", Unsafe.SHELL: "shell syntax",
}
# The first match names the refusal, so the narrower shapes come first.
_UNSAFE: tuple[tuple[Unsafe, re.Pattern[str]], ...] = (
    (Unsafe.CREDENTIAL, re.compile(
        r"(?i)-----BEGIN [a-z0-9 ]*KEY|\b(?:bearer|basic)\s++[a-z0-9._~+/=-]{8,}"
        r"|(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*+://[^/\s@:]*+:[^/\s@]*+@"
        r"|api[_-]?key|secret|passw(?:or)?d|(?:private|access|signing|ssh)[_-]?key|token\s*+[=:]|authorization\s*+[=:]"
        r"|(?<![a-z0-9_])(?:sk-[a-z0-9_-]{8,}|(?:gh[opusr]_|github_pat_|xox[abprs]-|akia|asia|aiza)[a-z0-9_-]{12,})"
        r"|\beyj[a-z0-9_-]{10,}\.eyj[a-z0-9_-]{10,}")),
    (Unsafe.ENVIRONMENT, re.compile(
        r"(?i)\$[a-z_{]|%[a-z_][a-z0-9_()]*%|![a-z_][a-z0-9_]*!|\b(?:os\.)?(?:getenv|environ)\b|\bprocess\.env\b|\benv:[a-z_]")),
    (Unsafe.PERMISSION, re.compile(
        r"(?i)\bresume\.trust\b|\b(?:auto_approve|approve_request|grant_permission|set_permission|set_budget|disable_sandbox"
        r"|elevate_privilege|allow_(?:shell|network|exec)|bypass_approvals|trust_rules?|sandbox_mode|raw_rex_do)\b")),
    (Unsafe.SHELL, re.compile(
        r"(?i)[`|;<>\r\n\x00]|\$\(|&&|\b(?:ba|z|da|a|k|c|tc|fi)?sh\s+-[a-z]*c\b|\bcmd(?:\.exe)?\s+/[ck]\b"
        r"|\b(?:powershell|pwsh)(?:\.exe)?\b")),
    (Unsafe.CODE, re.compile(
        r"(?i)\b(?:loadstring|loadfile|dofile|load|function|eval|exec|require|__import__|os\.execute|os\.system|io\.popen"
        r"|rex\.exec|rex\.call)\s*\(|\bsubprocess\.")),
)


@dataclass(frozen=True, slots=True)
class FromParam:
    """A step argument that takes its value from the action's own argument."""

    name: str


@dataclass(frozen=True, slots=True)
class Step:
    action: str
    args: tuple[tuple[str, str | float | bool | FromParam], ...]

    def bound(self, given: Mapping[str, str | float | bool]) -> dict[str, str | float | bool]:
        return {name: given[value.name] if isinstance(value, FromParam) else value
                for name, value in self.args if not isinstance(value, FromParam) or value.name in given}


@dataclass(frozen=True, slots=True)
class UserAction:
    name: str
    title: str
    params: tuple[Param, ...]
    steps: tuple[Step, ...]

    @property
    def gesture(self) -> Gesture:
        person = any(find(step.action).gesture is Gesture.PERSON for step in self.steps)
        return Gesture.PERSON if person else Gesture.ANY


@dataclass(frozen=True, slots=True)
class KeyBinding:
    key: str
    action: str
    args: tuple[tuple[str, str | float | bool], ...]
    replace: bool


@dataclass(frozen=True, slots=True)
class ActionFile:
    actions: tuple[UserAction, ...] = ()
    keys: tuple[KeyBinding, ...] = ()

    def find(self, name: str) -> UserAction | None:
        return next((action for action in self.actions if action.name == name), None)


def home() -> Path:
    """The folder that holds this person's Rex actions, layouts and hooks."""
    explicit = os.environ.get("SYNTH_CODE_HOME")
    root = Path(explicit).expanduser() if explicit and explicit.strip() else Path.home() / ".synth-code"
    return root / "rex"


def _refuse(code: str, detail: str, cause: Exception | None = None) -> RexActionRefused:
    return RexActionRefused(code, "action_file", detail, cause=None if cause is None else str(cause))


def _table(value: object, where: str, required: frozenset[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise _refuse("invalid_file", f"{where} is not a table")
    if unknown := sorted(set(value) - required - optional):
        raise _refuse("unknown_field", f"{where} has an unknown field: {', '.join(unknown)}")
    if missing := sorted(required - set(value)):
        raise _refuse("missing_field", f"{where} needs {', '.join(missing)}")
    return value


def _rows(value: object, where: str, limit: int) -> list:
    if not isinstance(value, list):
        raise _refuse("invalid_file", f"{where} is not a list of tables")
    if len(value) > limit:
        raise _refuse("too_many_entries", f"{where} holds at most {limit}")
    return value


def _text(value: object, where: str) -> str:
    if type(value) is not str or not 0 < len(value) <= LIMITS.rex_action_title_chars or not value.isprintable():
        raise _refuse("invalid_file", f"{where} is not a short line of text")
    return value


def _safe(text: str, where: str) -> str:
    """The refusal names the place and the kind, and never repeats the text: it may be a credential."""
    for unsafe, shape in _UNSAFE:
        if shape.search(text):
            raise _refuse(unsafe, f"{where} holds {_UNSAFE_WORDS[unsafe]}")
    return text


def _data(value: object, where: str) -> str | float | bool:
    if type(value) in (bool, int, float):
        return value
    text = _text(value, where)
    return _safe(text, where)


def _params(value: object, where: str) -> tuple[Param, ...]:
    if not isinstance(value, dict):
        raise _refuse("invalid_file", f"{where}.params is not a table")
    result = []
    for name, raw in value.items():
        spot = f"{where}.params.{name}"
        row = _table(raw, spot, frozenset({"title"}), frozenset({"type", "required", "choices"}))
        if not NAME.fullmatch(name):
            raise _refuse("invalid_name", f"{spot} is not a valid name")
        try:
            kind = Kind(row.get("type", Kind.TEXT.value))
        except ValueError as error:
            raise _refuse("invalid_type", f"{spot} has an unknown type", error) from error
        choices = tuple(_safe(_text(item, spot), spot) for item in _rows(row.get("choices", []), spot + ".choices", 32))
        if type(row.get("required", False)) is not bool:
            raise _refuse("invalid_file", f"{spot}.required is not true or false")
        result.append(Param(_safe(name, spot), _safe(_text(row["title"], spot), spot), kind, row.get("required", False), choices))
    return tuple(result)


def _step(raw: object, where: str, params: tuple[Param, ...]) -> Step:
    row = _table(raw, where, frozenset({"action"}), frozenset({"args"}))
    action = find(_text(row["action"], where))
    if action.name == "synth_code_project_action":
        raise _refuse("nested_project_action", f"{where} cannot start a project action")
    given = row.get("args", {})
    if not isinstance(given, dict):
        raise _refuse("invalid_file", f"{where}.args is not a table")
    known = {param.name: param for param in params}
    args: list[tuple[str, str | float | bool | FromParam]] = []
    fixed = {}
    for name, value in given.items():
        if isinstance(value, dict):
            source = _table(value, f"{where}.args.{name}", frozenset({"param"}))["param"]
            if source not in known:
                raise _refuse("unknown_param", f"{where}.args.{name} names a missing param")
            args.append((name, FromParam(source)))
        else:
            fixed[name] = _data(value, f"{where}.args.{name}")
            args.append((name, fixed[name]))
    declared = {param.name for param in action.params}
    if unknown := sorted(set(given) - declared):
        raise _refuse("unknown_argument", f"{where}: {action.name} has no argument {', '.join(unknown)}")
    checked_args(tuple(p for p in action.params if p.name in fixed), fixed)
    return Step(action.name, tuple(args))


def parse(raw: bytes, *, project: bool = False) -> ActionFile:
    """Decode one file completely or refuse it. A project file cannot bind keys."""
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise _refuse("malformed_file", "The action file is not valid TOML", error) from error
    if document.get("schema") != FILE_SCHEMA:
        raise _refuse("stale_schema", f"The action file needs schema = \"{FILE_SCHEMA}\"")
    if project and "keys" in document:
        raise _refuse("project_keys_refused", "A project file cannot bind keys")
    _table(document, "file", frozenset({"schema"}), frozenset({"actions", "keys"}))
    taken = {action.name for action in CATALOGUE}
    actions: list[UserAction] = []
    for index, raw_action in enumerate(_rows(document.get("actions", []), "actions", LIMITS.rex_action_rows)):
        where = f"actions[{index}]"
        row = _table(raw_action, where, frozenset({"name", "title", "steps"}), frozenset({"params"}))
        name = _text(row["name"], where)
        if not NAME.fullmatch(name):
            raise _refuse("invalid_name", f"{where}.name takes lowercase letters, digits and underscores")
        if name in taken:
            raise _refuse("name_conflict", f"Another action is named {name}")
        taken.add(name)
        params = _params(row.get("params", {}), where)
        steps = tuple(_step(step, f"{where}.steps[{n}]", params)
                      for n, step in enumerate(_rows(row["steps"], where + ".steps", LIMITS.rex_action_steps)))
        if not steps:
            raise _refuse("missing_field", f"{where} has no steps")
        actions.append(UserAction(name, _safe(_text(row["title"], where), where), params, steps))
    keys: list[KeyBinding] = []
    for index, raw_key in enumerate(_rows(document.get("keys", []), "keys", LIMITS.rex_action_rows)):
        where = f"keys[{index}]"
        row = _table(raw_key, where, frozenset({"key", "action"}), frozenset({"args", "replace"}))
        key, name = _text(row["key"], where), _text(row["action"], where)
        if not _KEY.fullmatch(key):
            raise _refuse("invalid_key", f"{where}.key is not a key Rex can bind")
        if any(existing.key == key for existing in keys):
            raise _refuse("key_conflict", f"Two entries bind {key}")
        own = next((action for action in actions if action.name == name), None)
        params = own.params if own is not None else find(name).params
        given = row.get("args", {})
        if not isinstance(given, dict) or type(row.get("replace", False)) is not bool:
            raise _refuse("invalid_file", f"{where} has a value of the wrong type")
        args = checked_args(params, {k: _data(v, f"{where}.args.{k}") for k, v in given.items()})
        keys.append(KeyBinding(key, name, tuple(args.items()), row.get("replace", False)))
    return ActionFile(tuple(actions), tuple(keys))


def _bytes(path: Path) -> bytes | None:
    try:
        return read(path, limit=LIMITS.rex_action_file_bytes)
    except (OSError, ValueError) as error:
        raise _refuse("unreadable_file", f"{path.name} cannot be read", error) from error


def load_user() -> ActionFile:
    """No file means no actions of one's own."""
    raw = _bytes(home() / "actions.toml")
    return ActionFile() if raw is None else parse(raw)


class ProjectStatus(StrEnum):

    ABSENT = "absent"
    OFF = "off"
    CHANGED = "changed"
    ON = "on"


_STATUS_WORDS: Final = {
    ProjectStatus.ABSENT: "None", ProjectStatus.OFF: "Off", ProjectStatus.CHANGED: "Changed", ProjectStatus.ON: "On"}


@dataclass(frozen=True, slots=True)
class ProjectState:
    workspace: Path
    status: ProjectStatus
    sha256: str | None = None
    file: ActionFile = ActionFile()

    def to_json(self) -> dict[str, object]:
        return {"workspace": str(self.workspace), "status": self.status.value, "sha256": self.sha256,
                "actions": [{"name": a.name, "title": a.title, "steps": [s.action for s in a.steps]}
                            for a in self.file.actions]}

    def text(self) -> str:
        """What the folder offers a person: whether it is on, the bytes that `enable` names, and each action."""
        rows = [f"Project actions · {_STATUS_WORDS[self.status]}", f"Folder · {self.workspace}"]
        if self.sha256 is not None:
            rows.append(f"SHA-256 · {self.sha256}")
        rows += [f"  {a.title} · {len(a.steps)} step{'' if len(a.steps) == 1 else 's'}" for a in self.file.actions]
        return "\n".join(rows)


def _approvals() -> dict[str, str]:
    raw = _bytes(home() / "projects.json")
    if raw is None:
        return {}
    data = decode(raw)
    if data.get("schema") != 1 or not isinstance(data.get("approved"), dict):
        raise _refuse("incompatible_approvals", "The project approvals were written by another version")
    return data["approved"]


def load_project(workspace: Path) -> ProjectState:
    """What this folder offers. Its bytes are decoded for a preview, and run only when approved."""
    workspace = workspace.resolve()
    raw = _bytes(workspace / PROJECT_FILE)
    if raw is None:
        return ProjectState(workspace, ProjectStatus.ABSENT)
    approved = _approvals().get(str(workspace))
    sha256 = digest(raw)
    status = ProjectStatus.OFF if approved is None else ProjectStatus.ON if approved == sha256 else ProjectStatus.CHANGED
    return ProjectState(workspace, status, sha256, parse(raw, project=True))


def _store(change) -> None:
    root = home()
    with exclusive(root, "projects"):
        path = root / "projects.json"
        approved = _approvals()
        before = _bytes(path)
        change(approved)
        replace(path, before, canonical({"schema": 1, "approved": approved}) if approved else None)


def approve_project(workspace: Path, sha256: str) -> ProjectState:
    """Turn on exactly the bytes that were previewed."""
    state = load_project(workspace)
    if state.sha256 is None:
        raise _refuse("project_file_absent", f"{PROJECT_FILE} does not exist in this folder")
    if state.sha256 != sha256:
        raise _refuse("project_file_changed", "The file is not the one that was previewed")
    _store(lambda approved: approved.__setitem__(str(state.workspace), sha256))
    return load_project(workspace)


def withdraw_project(workspace: Path) -> ProjectState:
    _store(lambda approved: approved.pop(str(workspace.resolve()), None))
    return load_project(workspace)
