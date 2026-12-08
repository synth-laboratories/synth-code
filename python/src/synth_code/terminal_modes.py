"""Exclusive composer and picker modes of the owner terminal."""

from __future__ import annotations

import curses
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import TypeAlias

from . import commands, permission_mode, slash, subscriptions, terminal_layout, ui_trace
from .client import bound_workspace
from .edition import EditionUnavailable, Feature, require_feature
from .mention_completion import PathChoice, accept_mention
from .model_picker import ModelPicker, ServiceTierPicker, refresh_picker
from .permission_mode import PermissionMode
from .render_types import Row
from .terminal_journal import JOURNAL_ERRORS
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker, WorkerBusy


class Quiet(Enum):
    """No picker decision is in flight or failed."""

    QUIET = "quiet"


QUIET = Quiet.QUIET


@dataclass(frozen=True, slots=True)
class Applying:
    """A picker choice whose `configure` send runs on the UI worker."""

    job: UiJob
    label: str


@dataclass(frozen=True, slots=True)
class PickerRefused:
    """The choice was refused before or by the daemon; the picker stays open on this row."""

    cause: str


@dataclass(frozen=True, slots=True)
class Applied:
    status: str  # the status line to show once the picker closes


Decision: TypeAlias = Applying | PickerRefused | Quiet


def _apply(change: Callable[[], str]) -> Applied | PickerRefused:
    """Worker callable: a validation `ValueError` is a typed refusal, never a loop raise.

    Transport errors and `Rejected` stay on the future for `UiWorker` to classify."""
    try:
        return Applied(change())
    except ValueError as error:
        return PickerRefused(str(error))


def _begin(worker: UiWorker, label: str, change: Callable[[], str]) -> Decision:
    try:
        return Applying(worker.submit(CallKind.DAEMON, _apply, change), label)
    except WorkerBusy as busy:
        return PickerRefused(str(busy))


def _settle(decision: Decision) -> Decision | Applied:
    """Poll an in-flight decision on the loop."""
    if not isinstance(decision, Applying):
        return decision
    outcome = decision.job.outcome()
    if outcome is PENDING:
        return decision
    if isinstance(outcome, Done):
        return outcome.value
    return PickerRefused(str(outcome))


def decision_rows(decision: Decision) -> list[Row]:
    if isinstance(decision, Applying):
        return [Row("detail", f"Applying {decision.label}…")]
    if isinstance(decision, PickerRefused):
        return [Row("error", f"Not applied · {decision.cause}")]
    return []


@dataclass(slots=True)
class Permissions:
    index: int
    decision: Decision = QUIET


@dataclass(slots=True)
class Accounts:
    requests: list[Future]
    index: int = 0
    action: int = 0
    decision: Decision = QUIET


AccountOutcome: TypeAlias = (
    subscriptions.AccountStatus | subscriptions.SlotStatus | subscriptions.AccountUnavailable
)
AccountCheck: TypeAlias = Callable[[], AccountOutcome]


def account_check(check: AccountCheck) -> AccountOutcome:
    """Run one provider check; credential-store failures become a displayed typed outcome.

    ``subscriptions.synth`` absorbs SDK absence and adapter failures itself; what escapes it is
    the credential store (``AuthorityRefused``, ``OSError``). Anything else stays on the Future
    and ``_settled`` renders it as ``AccountCheckFault.RAISED``.
    """
    from .synth_authority import (
        AuthorityRefused,  # Lazy: keeps httpx/pydantic off startup.
    )

    try:
        return check()
    except AuthorityRefused as error:
        return _unavailable(subscriptions.AccountCheckFault.AUTHORITY_REFUSED, error)
    except OSError as error:
        return _unavailable(subscriptions.AccountCheckFault.CREDENTIAL_IO, error)


def _unavailable(
    fault: subscriptions.AccountCheckFault, error: BaseException
) -> subscriptions.AccountUnavailable:
    return subscriptions.AccountUnavailable(fault, f"{type(error).__name__}: {error}")


def _settled(request: Future) -> Future:
    """A cancelled or failed request is replaced by a resolved typed outcome."""
    if not request.done() or (not request.cancelled() and request.exception() is None):
        return request
    settled = Future()
    settled.set_result(
        subscriptions.AccountUnavailable(
            subscriptions.AccountCheckFault.CANCELED, "Account check canceled"
        )
        if request.cancelled()
        else _unavailable(subscriptions.AccountCheckFault.RAISED, request.exception())
    )
    return settled


def _mcp_module():
    """`terminal_mcp` behind the edition gate (the host module): a release without `mcp`
    refuses typed before the picker imports anything of it."""
    try:
        require_feature(Feature.MCP)
    except EditionUnavailable as error:
        raise ValueError(str(error)) from error
    from . import terminal_mcp

    return terminal_mcp


@dataclass(slots=True)
class Mcp:
    """The `/mcp` server picker (`terminal_mcp.McpPicker`), reached only through the gate."""

    picker: object


UiMode: TypeAlias = Permissions | Accounts | ModelPicker | ServiceTierPicker | Mcp | None



def _mode_name(mode):
    if isinstance(mode, ModelPicker):
        return f"model_{mode.step.value}"
    return {
        type(None): "composer", Permissions: "permissions",
        Accounts: "accounts", ServiceTierPicker: "service_tier", Mcp: "mcp",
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
    elif isinstance(mode, Mcp):
        finish({"outcome": "Viewed MCP servers"})
    return _trace(source, action, None)

def rows(mode: UiMode, client, profile, width, finish, status):
    if isinstance(mode, (ModelPicker, ServiceTierPicker)):
        source = _observe(mode)
        result = refresh_picker(mode, finish, status)
        _trace(source, "refresh", result[1])
        return result
    if isinstance(mode, (Accounts, Permissions)):
        settled = _settle(mode.decision)
        if isinstance(settled, Applied):
            source = _observe(mode)
            if isinstance(mode, Accounts):
                finish({"outcome": settled.status})
            return [], _trace(source, "refresh", None), settled.status
        mode.decision = settled
    if isinstance(mode, Accounts):
        mode.requests = [_settled(request) for request in mode.requests]
        choices = subscriptions.picker_lines(
            mode.requests, mode.index, profile, subscriptions.ACTIONS[mode.action]
        )
        return (
            terminal_layout.account_rows(choices, width) + decision_rows(mode.decision), mode, status
        )
    if isinstance(mode, Mcp):
        lines = _mcp_module().picker_lines(mode.picker)
        return terminal_layout.account_rows(lines, width), mode, status
    if isinstance(mode, Permissions):
        choices = slash.permission_modes(client.edition)
        return (
            terminal_layout.permission_rows(profile, mode.index, choices)
            + decision_rows(mode.decision),
            mode, status,
        )
    return [], mode, status


def permission_key(mode: Permissions, key, client, profile, revision, status, worker: UiWorker):
    """Enter sends `configure` on the worker; the picker shows "Applying…" until it settles."""
    source = _observe(mode)
    choices = slash.permission_modes(client.edition)
    if isinstance(mode.decision, Applying):
        return _trace(source, "ignored", mode), status  # one decision in flight at a time
    if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
        mode.index = (mode.index + (-1 if key == curses.KEY_UP else 1)) % len(choices)
        mode.decision = QUIET
    elif key in (10, 13):
        choice = choices[mode.index]
        mode.decision = _begin(
            worker, choice.title, lambda: slash.permissions(client, profile, revision, choice)
        )
        return _trace(source, "confirm", mode), status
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


def account_key(mode: Accounts, key, client, profile, revision, finish, status, worker: UiWorker):
    """Enter on a role assignment sends `configure` on the worker; sign-in fills the draft."""
    source = _observe(mode)
    if isinstance(mode.decision, Applying):
        return _trace(source, "ignored", mode), status, None  # one decision in flight at a time
    if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
        mode.index = (mode.index + (-1 if key == curses.KEY_UP else 1)) % len(mode.requests)
        mode.decision = QUIET
    elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
        delta = -1 if key == curses.KEY_LEFT else 1
        mode.action = (mode.action + delta) % len(subscriptions.ACTIONS)
    elif key in (10, 13):
        label, provider, _ = subscriptions.OPTIONS[mode.index]
        action = subscriptions.ACTIONS[mode.action]
        if action == "login":
            finish({"outcome": f"Selected {label}"})
            return _trace(source, "confirm", None), status, "/login " + provider
        arguments = f"set {provider} {action}"
        mode.decision = _begin(
            worker, subscriptions.ROLE_LABELS[action],
            lambda: subscriptions.assign(client, arguments, profile, revision),
        )
        return _trace(source, "confirm", mode), status, None
    return _trace(source, _key_action(key), mode), status, None


def mcp_key(mode: Mcp, key, finish, status):
    """↑↓ server, ←→ action; Enter fills the draft with `/mcp ACTION ID`, as `/providers` does."""
    source = _observe(mode)
    if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
        mode.picker.move(-1 if key == curses.KEY_UP else 1)
    elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
        mode.picker.turn(-1 if key == curses.KEY_LEFT else 1)
    elif key in (10, 13):
        choice = mode.picker.choice()
        if choice is None:
            return _trace(source, "ignored", mode), status, None
        finish({"outcome": f"Selected {choice}"})
        return _trace(source, "confirm", None), status, choice
    return _trace(source, _key_action(key), mode), status, None


PICKER_COMMANDS = frozenset({"model", "service-tier", "permissions", "yolo", "providers", "mcp"})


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
        mode = PermissionMode.YOLO.value if command.name == "yolo" else command.rest
        if mode:
            return None, slash.permissions(client, profile, revision, mode), None
        choices = slash.permission_modes(client.edition)
        current = permission_mode.current(profile)
        return Permissions(choices.index(current) if current in choices else 0), "", None
    if command.name == "mcp":
        if client.viewer is not None:
            raise ValueError("MCP requires the owner terminal")
        terminal_mcp = _mcp_module()
        grants = terminal_mcp.WorkspaceGrants(bound_workspace(client))
        return Mcp(terminal_mcp.McpPicker(terminal_mcp.rows(terminal_mcp.ModuleHost(), grants))), "", None
    if command.name != "providers":
        raise ValueError(f"Unknown picker: {command.name}")
    if client.viewer is not None:
        raise ValueError("Providers requires the owner terminal")
    if command.rest:
        return None, status, subscriptions.assign(client, command.rest, profile, revision)
    return Accounts(
        [
            submit(account_check, partial(check, subscriptions.selected(profile, key)))
            for _, key, check in subscriptions.OPTIONS
        ]
    ), "", None


def complete(draft, key, choice):
    """Apply a completion: (draft, consumed, hint). A destructive prefix only fills the draft."""
    spelling, spec = choice
    if isinstance(spec, PathChoice):
        return accept_mention(draft, spelling), True, None
    if key == 9:
        return spelling + (" " if spec.arguments else ""), True, None
    if commands.enter_completion(draft, spelling, spec) is commands.EnterCompletion.FILL:
        if spec.destructive:
            return spelling, True, commands.destructive_hint(spelling)
        return spelling + (" " if spec.arguments else ""), True, None
    return spelling, False, None
