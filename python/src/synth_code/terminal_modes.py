"""Exclusive composer and picker modes of the owner terminal."""

from __future__ import annotations

import curses

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TypeAlias

from . import slash, subscriptions, terminal_layout, ui_trace
from .model_picker import ModelPicker, ServiceTierPicker, refresh_picker
from .terminal_journal import JOURNAL_ERRORS


@dataclass(slots=True)
class Permissions:
    index: int


@dataclass(slots=True)
class Accounts:
    requests: list[Future]
    index: int = 0
    action: int = 0


UiMode: TypeAlias = Permissions | Accounts | ModelPicker | ServiceTierPicker | None



def _mode_name(mode):
    if isinstance(mode, ModelPicker):
        return f"model_{mode.step.value}"
    return {
        type(None): "composer", Permissions: "permissions",
        Accounts: "accounts", ServiceTierPicker: "service_tier",
    }[type(mode)]


def _trace(source, action, result):
    if source is not None:
        ui_trace.emit("mode", action, source=source, target=_mode_name(result))
    return result


def _observe(mode):
    return _mode_name(mode) if ui_trace.enabled() else None


def _key_action(key):
    if key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_LEFT, curses.KEY_RIGHT, 9):
        return "navigate"
    return "confirm" if key in (10, 13) else "ignored"

def back(mode: UiMode, finish: Callable, *, cancel: bool = False) -> UiMode:
    """Escape steps back within model selection. Interrupt closes the whole picker."""
    source = _observe(mode)
    action = "back_interrupt" if cancel else "back_escape"
    if isinstance(mode, (ModelPicker, ServiceTierPicker)):
        if not cancel and mode.back():
            return _trace(source, action, mode)
        finish({"outcome": "Unchanged"})
    elif isinstance(mode, Accounts):
        finish({"outcome": "Viewed accounts"})
    return _trace(source, action, None)

def rows(mode: UiMode, client, profile, width, finish, status):
    if isinstance(mode, (ModelPicker, ServiceTierPicker)):
        source = _observe(mode)
        result = refresh_picker(mode, finish, status)
        _trace(source, "refresh", result[1])
        return result
    if isinstance(mode, Accounts):
        choices = subscriptions.picker_lines(
            mode.requests, mode.index, profile, subscriptions.ACTIONS[mode.action]
        )
        return terminal_layout.account_rows(choices, width), mode, status
    if isinstance(mode, Permissions):
        choices = slash.permission_modes(client.edition)
        return terminal_layout.permission_rows(profile, mode.index, choices), mode, status
    return [], mode, status


def permission_key(mode: Permissions, key, client, profile, revision, status):
    source = _observe(mode)
    choices = slash.permission_modes(client.edition)
    if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
        mode.index = (mode.index + (-1 if key == curses.KEY_UP else 1)) % len(choices)
    elif key in (10, 13):
        try:
            status = slash.permissions(client, profile, revision, choices[mode.index][0])
        except (ValueError, OSError) as error:
            status = str(error)
        return _trace(source, "confirm", None), status
    return _trace(source, _key_action(key), mode), status


def model_key(mode, key, finish, status):
    source = _observe(mode)
    if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
        mode.move(-1 if key == curses.KEY_UP else 1)
    elif key in (10, 13):
        try:
            result = mode.select()
        except (ValueError, OSError) as error:
            finish({"outcome": str(error)})
            return _trace(source, "confirm", None), str(error)
        if result:
            finish(result)
            return _trace(source, "confirm", None), ""
    return _trace(source, _key_action(key), mode), status


def account_key(mode: Accounts, key, client, profile, revision, finish, status):
    source = _observe(mode)
    if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
        mode.index = (mode.index + (-1 if key == curses.KEY_UP else 1)) % len(mode.requests)
    elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
        delta = -1 if key == curses.KEY_LEFT else 1
        mode.action = (mode.action + delta) % len(subscriptions.ACTIONS)
    elif key in (10, 13):
        label, provider, _ = subscriptions.OPTIONS[mode.index]
        action = subscriptions.ACTIONS[mode.action]
        if action == "login":
            finish({"outcome": f"Selected {label}"})
            return _trace(source, "confirm", None), status, "/login " + provider
        command = f"/providers set {provider} {action}"
        try:
            outcome = subscriptions.assign(client, command.partition(" ")[2], profile, revision)
        except JOURNAL_ERRORS as error:
            finish({"outcome": str(error)})
            return _trace(source, "confirm", None), str(error), command
        finish({"outcome": outcome})
        return _trace(source, "confirm", None), "", ""
    return _trace(source, _key_action(key), mode), status, None


PICKER_COMMANDS = frozenset({"model", "service-tier", "permissions", "yolo", "providers"})


def open_picker(command, client, submit, workspace, profile, revision, status):
    """Open a command's picker or apply its explicit argument."""
    action = "open_" + command.name.replace("-", "_")
    source = _observe(None)
    try:
        result = _open_picker(command, client, submit, workspace, profile, revision, status)
    except JOURNAL_ERRORS:
        _trace(source, action, None)
        raise
    _trace(source, action, result[0])
    return result


def _open_picker(command, client, submit, workspace, profile, revision, status):
    if command.name in ("model", "service-tier"):
        picker = ModelPicker if command.name == "model" else ServiceTierPicker
        return picker(client, submit, command.rest, workspace), "", None
    if command.name in ("permissions", "yolo"):
        mode = "yolo" if command.name == "yolo" else command.rest
        if mode:
            return None, slash.permissions(client, profile, revision, mode), None
        choices = [name for name, _ in slash.permission_modes(client.edition)]
        current = profile.get("permissions", "manual")
        return Permissions(choices.index(current) if current in choices else 0), "", None
    if command.name != "providers":
        raise ValueError(f"Unknown picker: {command.name}")
    if client.viewer is not None:
        raise ValueError("Providers requires the owner terminal")
    if command.rest:
        return None, status, subscriptions.assign(client, command.rest, profile, revision)
    return Accounts([submit(check) for _, _, check in subscriptions.OPTIONS]), "", None


def complete(draft, key, choice):
    spelling, spec = choice
    needs_argument = spec.arguments and not spec.arguments.startswith("[")
    if key == 9 or (spelling != draft and needs_argument):
        return spelling + (" " if spec.arguments else ""), True
    return spelling, False
