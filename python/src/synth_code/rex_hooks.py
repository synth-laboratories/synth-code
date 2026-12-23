"""A person's own hooks: when a session event happens, run one Rex action.

A hook is a row of data in ``hooks.toml``. It names one event and one action from the catalogue, or one of
the person's own actions, with fixed arguments. It holds no code, command or permission, and it is off
until the person turns on exactly this version of it. A project cannot offer hooks.
"""
from __future__ import annotations

import json
import re
import time
import tomllib
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from . import rex_action_file as action_file
from .companion.storage import canonical, decode, exclusive, key, read, replace
from .limits import LIMITS
from .rex_actions import (
    CATALOGUE,
    NAME,
    Gesture,
    Param,
    RexActionRefused,
    checked_args,
    find,
)

__all__ = ["EVENTS", "Hook", "HookEvent", "HookState", "HookStatus", "add", "allowed_actions", "events_of", "file",
           "load", "named", "parse", "remove", "turn_off", "turn_on"]

FILE_SCHEMA = "synth-code.rex-hooks.v1"


class HookEvent(StrEnum):
    """What a hook can react to. A text selection is not here: the session never records one."""

    SESSION_CHANGED = "session_changed"
    MANAGER_REPLY = "manager_reply"
    JOB_STATUS = "job_status"
    QUESTION_PENDING = "question_pending"
    RECONNECTED = "reconnected"
    PERMISSION_CHANGED = "permission_changed"


# The journal kinds behind each event. No action a hook may run writes any of these.
EVENTS: Mapping[str, HookEvent] = {
    "turn.finished": HookEvent.SESSION_CHANGED, "run.finished": HookEvent.SESSION_CHANGED,
    "manager.settled": HookEvent.MANAGER_REPLY,
    "job.launch.settled": HookEvent.JOB_STATUS, "job.failed": HookEvent.JOB_STATUS,
    "approval.requested": HookEvent.QUESTION_PENDING, "tool.approval_pending": HookEvent.QUESTION_PENDING,
    "provider.resumed": HookEvent.RECONNECTED,
    "approval.grant.set": HookEvent.PERMISSION_CHANGED, "approval.grant.cleared": HookEvent.PERMISSION_CHANGED,
}
# These change what a person saved, or run what a project wrote. A hook shows and arranges; it does neither.
_NOT_FOR_HOOKS = frozenset({"synth_code_project_action", "synth_code_layout_save", "synth_code_layout_enable",
                            "synth_code_layout_disable", "synth_code_layout_delete"})


class HookStatus(StrEnum):
    OFF = "off"
    ON = "on"
    CHANGED = "changed"  # it was on, and it or the action it names was edited since


@dataclass(frozen=True, slots=True)
class Hook:
    name: str
    on: HookEvent
    action: str
    args: tuple[tuple[str, str | float | bool], ...] = ()
    only: tuple[str, ...] = ()  # some of the event's journal kinds; empty means all of them
    workspace: str | None = None
    run: str | None = None
    max_runs: int = 3
    window_seconds: int = 60
    max_total: int = 100
    coalesce_seconds: int = 2
    timeout_seconds: int = 20

    def matches(self, kind: str, workspace: Path, run: str) -> bool:
        return (EVENTS.get(kind) is self.on and (not self.only or kind in self.only)
                and self.workspace in (None, str(workspace)) and self.run in (None, run))

    def to_json(self) -> dict[str, object]:
        return asdict(self) | {"on": self.on.value, "args": dict(self.args), "only": list(self.only)}


@dataclass(frozen=True, slots=True)
class HookState:
    hook: Hook
    sha256: str
    status: HookStatus
    since: int | None  # when it was turned on; a hook turned on again starts a new record


_NUMBERS = {"max_runs": (1, LIMITS.rex_hook_runs_max), "window_seconds": (1, LIMITS.rex_hook_window_seconds_max),
            "max_total": (1, LIMITS.rex_hook_total_max), "coalesce_seconds": (0, LIMITS.rex_hook_window_seconds_max),
            "timeout_seconds": (1, LIMITS.rex_hook_timeout_seconds_max)}


def _refuse(code: str, detail: str, cause: Exception | None = None) -> RexActionRefused:
    return RexActionRefused(code, "hooks", detail, cause=None if cause is None else str(cause))


def file() -> Path:
    return action_file.home() / "hooks.toml"


def events_of(event: HookEvent) -> tuple[str, ...]:
    return tuple(kind for kind, found in EVENTS.items() if found is event)


def allowed_actions() -> tuple[str, ...]:
    return tuple(a.name for a in CATALOGUE if a.gesture is Gesture.ANY and a.name not in _NOT_FOR_HOOKS)


def _allow(name: str) -> None:
    if find(name).gesture is Gesture.PERSON:
        raise _refuse("person_required", f"{name} runs only from the Rex palette or a key")
    if name in _NOT_FOR_HOOKS:
        raise _refuse("action_not_for_hooks", f"A hook cannot run {name}")


def _action(name: str, args: Mapping[str, str | float | bool], own: action_file.ActionFile) -> list[object]:
    """What the hook would run, step by step. One refused step refuses the hook."""
    if (user := own.find(name)) is None:
        _allow(name)
        params: tuple[Param, ...] = find(name).params
        steps: list[object] = [name]
    else:
        for step in user.steps:
            _allow(step.action)
        params, steps = user.params, [asdict(step) for step in user.steps]
    checked_args(params, args)
    return steps


def _hook(raw: object, where: str) -> Hook:
    row = action_file._table(raw, where, frozenset({"name", "on", "action"}),
                             frozenset({"args", "only", "workspace", "run", *_NUMBERS}))
    name = action_file._text(row["name"], where)
    if not NAME.fullmatch(name):
        raise _refuse("invalid_name", f"{where}.name takes lowercase letters, digits and underscores")
    try:
        event = HookEvent(row["on"])
    except ValueError as error:
        raise _refuse("unknown_event", f"{where}.on takes {', '.join(HookEvent)}", error) from error
    only = tuple(action_file._text(kind, where) for kind in
                 action_file._rows(row.get("only", []), where + ".only", len(EVENTS)))
    if unknown := sorted(set(only) - set(events_of(event))):
        raise _refuse("unknown_event", f"{where}.only: {event.value} has no {', '.join(unknown)}")
    given = row.get("args", {})
    if not isinstance(given, dict):
        raise _refuse("invalid_file", f"{where}.args is not a table")
    args = tuple((k, action_file._data(v, f"{where}.args.{k}")) for k, v in given.items())
    numbers = {}
    for field, (low, high) in _NUMBERS.items():
        if field in row:
            if type(row[field]) is not int or not low <= row[field] <= high:
                raise _refuse("limit_out_of_range", f"{where}.{field} takes {low} to {high}")
            numbers[field] = row[field]
    workspace = None if "workspace" not in row else action_file._text(row["workspace"], where)
    if workspace is not None and not Path(workspace).is_absolute():
        raise _refuse("invalid_file", f"{where}.workspace is not a full path")
    run = None if "run" not in row else action_file._text(row["run"], where)
    return Hook(name, event, action_file._text(row["action"], where), args, only, workspace, run, **numbers)


def parse(raw: bytes) -> tuple[Hook, ...]:
    """Decode the whole file or refuse it. One damaged row turns every hook off."""
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise _refuse("malformed_file", "The hook file is not valid TOML", error) from error
    if document.get("schema") != FILE_SCHEMA:
        raise _refuse("stale_schema", f"The hook file needs schema = \"{FILE_SCHEMA}\"")
    action_file._table(document, "file", frozenset({"schema"}), frozenset({"hooks"}))
    hooks = tuple(_hook(row, f"hooks[{n}]") for n, row in
                  enumerate(action_file._rows(document.get("hooks", []), "hooks", LIMITS.rex_hook_rows)))
    if len({hook.name for hook in hooks}) != len(hooks):
        raise _refuse("name_conflict", "Two hooks have one name")
    own = action_file.load_user()
    for hook in hooks:
        _action(hook.action, dict(hook.args), own)
    return hooks


def _bytes(path: Path) -> bytes | None:
    try:
        return read(path, limit=LIMITS.rex_action_file_bytes)
    except (OSError, ValueError) as error:
        raise _refuse("unreadable_file", f"{path.name} cannot be read", error) from error


def _switches(raw: bytes | None) -> dict[str, dict[str, object]]:
    if raw is None:
        return {}
    try:
        data = decode(raw)
    except ValueError as error:
        raise _refuse("damaged_switches", "The record of which hooks are on is damaged", error) from error
    rows = data.get("on")
    if data.get("schema") != 1 or not isinstance(rows, dict) or not all(
            isinstance(row, dict) and set(row) == {"sha256", "since"} and type(row["since"]) is int
            for row in rows.values()):
        raise _refuse("damaged_switches", "The record of which hooks are on is damaged")
    return rows


def load() -> tuple[HookState, ...]:
    raw = _bytes(file())
    if raw is None:
        return ()
    switches, own, states = _switches(_bytes(action_file.home() / "hooks-on.json")), action_file.load_user(), []
    for hook in parse(raw):
        # The person's own action is part of what they turned on, so an edit to it counts as a change.
        sha256 = key({"hook": hook.to_json(), "steps": _action(hook.action, dict(hook.args), own)})
        row = switches.get(hook.name)
        status = HookStatus.OFF if row is None else HookStatus.ON if row["sha256"] == sha256 else HookStatus.CHANGED
        states.append(HookState(hook, sha256, status, row["since"] if status is HookStatus.ON else None))
    return tuple(states)


def named(name: str) -> HookState:
    if (state := next((s for s in load() if s.hook.name == name), None)) is None:
        raise _refuse("unknown_hook", f"There is no hook named {name}")
    return state


def _switch(name: str | None, row: dict[str, object] | None) -> None:
    """Write one switch, or clear them all. Works on a damaged record too when it only clears."""
    path = action_file.home() / "hooks-on.json"
    with exclusive(action_file.home(), "hooks-on"):
        before = _bytes(path)
        rows = {} if name is None else _switches(before)
        if name is not None:
            rows.pop(name, None)
        if name is not None and row is not None:
            rows[name] = row
        replace(path, before, canonical({"schema": 1, "on": rows}))


def turn_on(name: str) -> HookState:
    _switch(name, {"sha256": named(name).sha256, "since": time.time_ns()})
    return named(name)


def turn_off(name: str | None = None) -> None:
    """Turn one hook off, or all of them. This works even when the hook file cannot be read."""
    _switch(name, None)


def add(name: str, event: str, action: str, args: Mapping[str, object]) -> HookState:
    """Append one hook to the file. The whole new file must decode before it replaces the old one."""
    def quoted(value: object) -> str:
        return json.dumps(value, ensure_ascii=False)

    table = ", ".join(f"{quoted(k)} = {quoted(v)}" for k, v in args.items())
    block = f"\n[[hooks]]\nname = {quoted(name)}\non = {quoted(event)}\naction = {quoted(action)}\n"
    block += f"args = {{ {table} }}\n" if args else ""
    with exclusive(action_file.home(), "hooks"):
        before = _bytes(file())
        after = (f'schema = "{FILE_SCHEMA}"\n' if before is None else before.decode().rstrip("\n") + "\n") + block
        parse(after.encode())
        replace(file(), before, after.encode())
    return named(name)


def remove(name: str) -> None:
    """Take one hook out of the file and turn it off. The other hooks and their text stay as they are."""
    turn_off(name)
    with exclusive(action_file.home(), "hooks"):
        before = _bytes(file())
        kept = [hook for hook in parse(before or b"") if hook.name != name] if before else []
        if before is None or len(kept) == len(parse(before)):
            raise _refuse("unknown_hook", f"There is no hook named {name}")
        head, *rows = re.split(r"(?m)^(?=\[\[hooks\]\])", before.decode())
        for index in range(len(rows)):
            after = (head + "".join(rows[:index] + rows[index + 1:])).encode()
            with suppress(RexActionRefused):
                if list(parse(after)) == kept:
                    return replace(file(), before, after)
    raise _refuse("edit_by_hand", f"{name} is not written as a [[hooks]] row of its own")
