"""Exclusive composer and picker modes of the owner terminal."""

from __future__ import annotations

import curses
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, TypeAlias

from . import commands, model_refresh, permission_mode, slash, subscriptions, terminal_layout, ui_trace
from .client import bound_workspace
from .edition import EditionUnavailable, Feature, require_feature
from .fault_words import failed_line, notice, why
from .limits import LIMITS
from .mention_completion import PathChoice, accept_mention
from .model_picker import ModelPicker, ServiceTierPicker, refresh_picker
from .permission_mode import PermissionMode
from .render_types import Row
from .terminal_blocks import Blocks, OpenBlocks
from .terminal_journal import JOURNAL_ERRORS
from .terminal_panel_script import PanelScript, entry
from .terminal_plugins import OpenPlugins, Plugins
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker, WorkerBusy

if TYPE_CHECKING:
    from .account_usage import UsagePorts, UsageReading
    from .terminal_mcp import McpPicker, ServerRow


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
        return PickerRefused(why(error))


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
        return [Row("error", failed_line("Not applied", decision.cause))]
    return []


@dataclass(slots=True)
class Permissions:
    """The workspace permission modes, then the project's panel script when there is one."""

    index: int
    decision: Decision = QUIET
    script: PanelScript | None = None


@dataclass(slots=True)
class Accounts:
    requests: list[Future]
    index: int = 0
    action: int = 0
    decision: Decision = QUIET


@dataclass(slots=True)
class Usage:
    """`/usage`: one reading of every connected subscription. Enter reads again."""

    request: Future[UsageReading]
    submit: Callable[..., Future]
    ports: UsagePorts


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
    return subscriptions.AccountUnavailable(fault, why(error))


def _settled(request: Future) -> Future:
    """A cancelled or failed request is replaced by a resolved typed outcome."""
    if not request.done() or (not request.cancelled() and request.exception() is None):
        return request
    settled = Future()
    settled.set_result(
        subscriptions.AccountUnavailable(
            subscriptions.AccountCheckFault.CANCELED, "Not checked"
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

    picker: McpPicker
    read: Callable[[], list[ServerRow]]
    approvals: Callable[[], str] = str
    looked: float = field(default_factory=monotonic)
    stale: str = ""

    def look_again(self) -> None:
        """Read the server files once a second. The rows stay when they cannot be read."""
        if (now := monotonic()) - self.looked < LIMITS.journal_poll_seconds:
            return
        self.looked = now
        try:
            self.picker.show(self.read())
            self.picker.approvals = self.approvals()
            self.stale = ""
        except (ValueError, OSError) as error:
            self.stale = failed_line("Stale", error)


UiMode: TypeAlias = Permissions | Accounts | Usage | ModelPicker | ServiceTierPicker | Mcp | Plugins | Blocks | PanelScript | None
Opened: TypeAlias = OpenPlugins | OpenBlocks


def wait_ms(mode: UiMode) -> int | None:
    """The longest the loop may sleep: these lists show what another process changed."""
    return round(LIMITS.journal_poll_seconds * 1000) if isinstance(mode, (Blocks, Plugins, Mcp)) else None


def _mode_name(mode):
    if isinstance(mode, ModelPicker):
        return f"model_{mode.step.value}"
    if isinstance(mode, Plugins):
        return "plugins_list" if mode.at_list else "plugins_page"
    return {
        type(None): "composer", Permissions: "permissions",
        Accounts: "accounts", Usage: "usage", ServiceTierPicker: "service_tier", Mcp: "mcp",
        Blocks: "blocks", PanelScript: "panel_script",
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
    elif isinstance(mode, Usage):
        finish({"outcome": "Viewed usage"})
    elif isinstance(mode, Mcp):
        finish({"outcome": "Viewed MCP servers"})
    elif isinstance(mode, Blocks):
        if mode.by_command:
            finish({"outcome": mode.outcome})
    elif isinstance(mode, Plugins):
        if not cancel and mode.back():
            return _trace(source, action, mode)
        mode.close()
        finish({"outcome": mode.outcome})
    return _trace(source, action, None)

def rows(mode: UiMode, client, profile, width, finish, status, *, height: int = 24):
    if isinstance(mode, (Plugins, PanelScript)):
        return mode.rows(width, height), mode, status
    if isinstance(mode, Blocks):
        shown = mode.rows(width, height)
        return ([], back(mode, finish), status) if mode.finished else (shown, mode, status)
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
    if isinstance(mode, Usage):
        return terminal_layout.account_rows(_usage_lines(mode, client, profile), width), mode, status
    if isinstance(mode, Mcp):
        mode.look_again()
        lines = _mcp_module().picker_lines(mode.picker) + ([mode.stale] if mode.stale else [])
        return terminal_layout.account_rows(lines, width), mode, status
    if isinstance(mode, Permissions):
        choices = slash.permission_modes(client.edition)
        return (
            terminal_layout.permission_rows(profile, mode.index, choices)
            + ([] if mode.script is None else
               [Row("selection" if mode.index == len(choices) else "detail", mode.script.label)])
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
        mode.index = (mode.index + (-1 if key == curses.KEY_UP else 1)) % (len(choices) + (mode.script is not None))
        mode.decision = QUIET
    elif key in (10, 13) and mode.index == len(choices):
        return _trace(source, "confirm", mode.script), status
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
        except ValueError as error:  # refused: the choices stay open and nothing else changes
            return _trace(source, "confirm", mode), notice(error)
        except OSError as error:
            finish({"outcome": notice(error)})
            return _trace(source, "confirm", None), notice(error)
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


def _usage_lines(mode: Usage, client, profile) -> list[str]:
    """The reading for the provider Core uses now; the footer ring shows the same one."""
    hint = "Enter read again · Esc close"
    if not mode.request.done():
        return ["Usage · Reading limits…", "Esc close"]
    if (error := mode.request.exception()) is not None:
        return [failed_line("Usage · Limits not read", error), hint]
    reading, core = mode.request.result(), (profile or {}).get("core")
    client.rate_limit_tracker = reading.tracker(core)
    return [*reading.lines(core), hint]


def _read_usage(submit: Callable[..., Future], ports: UsagePorts) -> Future[UsageReading]:
    from .account_usage import UsageReading  # Lazy: the limit types are not needed at startup.

    return submit(UsageReading.take, ports)


def usage_key(mode: Usage, key, status):
    source = _observe(mode)
    if key in (10, 13) and mode.request.done():
        mode.request = _read_usage(mode.submit, mode.ports)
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


def open_mode(result: Opened, worker: UiWorker) -> Plugins | Blocks:
    if isinstance(result, OpenBlocks):
        result.pane.worker = worker
        return _trace(_observe(None), "open_blocks", result.pane)
    return _trace(_observe(None), "open_plugins", Plugins(result.panel))


def mode_key(mode, key, client, profile, revision, finish, status, worker: UiWorker):
    """Give KEY to the open mode: the mode after it, the status, and a replacement draft or None."""
    if isinstance(mode, (ModelPicker, ServiceTierPicker)):
        return *model_key(mode, key, finish, status), None
    if isinstance(mode, Mcp):
        return mcp_key(mode, key, finish, status)
    if isinstance(mode, Usage):
        return usage_key(mode, key, status)
    if isinstance(mode, Accounts):
        return account_key(mode, key, client, profile, revision, finish, status, worker)
    source = _observe(mode)
    if isinstance(mode, PanelScript):
        try:
            answered = mode.press(key)
        except (OSError, ValueError) as error:
            return _trace(source, "confirm", mode), notice(error), None
        after, status = (None, mode.outcome) if answered else (mode, status)
        return _trace(source, _key_action(key), after), status, None
    if isinstance(mode, Blocks):
        message = mode.press(key)
        return _trace(source, _key_action(key), mode), status, message
    mode.press(key)
    return _trace(source, _key_action(key), mode), status, None


PICKER_COMMANDS = frozenset({"model", "service-tier", "permissions", "yolo", "providers", "mcp", "usage"})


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
    if command.name == "model":
        read_models = partial(model_refresh.selectable_models, client)
        return ModelPicker(client, submit, command.rest, workspace, read_models=read_models), "", None
    if command.name == "service-tier":
        return ServiceTierPicker(client, submit, command.rest, workspace), "", None
    if command.name in ("permissions", "yolo"):
        mode = PermissionMode.YOLO.value if command.name == "yolo" else command.rest
        if mode:
            return None, slash.permissions(client, profile, revision, mode), None
        choices = slash.permission_modes(client.edition)
        current = permission_mode.current(profile)
        script = None if client.viewer is not None else entry(bound_workspace(client))
        return Permissions(choices.index(current) if current in choices else 0,
                           script=None if script is None else PanelScript(script)), "", None
    if command.name == "mcp":
        if client.viewer is not None:
            raise ValueError("MCP requires the owner terminal")
        terminal_mcp = _mcp_module()
        grants = terminal_mcp.WorkspaceGrants(bound_workspace(client))
        read = partial(terminal_mcp.rows, terminal_mcp.ModuleHost(), grants)
        from .mcp_answers import AnswerChoice

        choice = AnswerChoice.of_person(client.state, client.run)
        picker = terminal_mcp.McpPicker(read(), approvals=choice.words)
        return Mcp(picker, read, lambda: choice.words), "", None
    if command.name == "usage":
        if client.viewer is not None:
            raise ValueError("Usage requires the owner terminal")
        from .account_usage import UsagePorts

        ports = UsagePorts.live()
        return Usage(_read_usage(submit, ports), submit, ports), "", None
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
