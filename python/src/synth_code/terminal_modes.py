"""Exclusive composer and picker modes of the owner terminal."""

from __future__ import annotations

import curses
import sys
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, TypeAlias

from . import commands, permission_mode, slash, terminal_layout, ui_trace
from .client import bound_workspace
from .edition import EditionUnavailable, Feature, auto_approve_available, require_feature
from .fault_words import failed_line, notice, why
from .limits import LIMITS
from .mention_completion import PathChoice, accept_mention
from .permission_mode import PermissionMode
from .render_types import Row
from .terminal_blocks import Blocks, OpenBlocks
from .terminal_journal import JOURNAL_ERRORS
from .terminal_panel_script import PanelScript, entry
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker, WorkerBusy

if TYPE_CHECKING:
    from .account_usage import UsagePorts, UsageReading
    from .terminal_mcp import McpPicker, ServerRow


def _subscriptions():
    mod = globals().get("subscriptions")
    if mod is None:
        from . import subscriptions as mod

        globals()["subscriptions"] = mod
    return mod


def _model_refresh():
    mod = globals().get("model_refresh")
    if mod is None:
        from . import model_refresh as mod

        globals()["model_refresh"] = mod
    return mod


def _model_picker_cls():
    cls = globals().get("ModelPicker")
    if cls is None:
        from .model_picker import ModelPicker as cls

        globals()["ModelPicker"] = cls
    return cls


def _service_tier_picker_cls():
    cls = globals().get("ServiceTierPicker")
    if cls is None:
        from .model_picker import ServiceTierPicker as cls

        globals()["ServiceTierPicker"] = cls
    return cls


def _refresh_picker():
    fn = globals().get("refresh_picker")
    if fn is None:
        from .model_picker import refresh_picker as fn

        globals()["refresh_picker"] = fn
    return fn


def _plugins_cls():
    cls = globals().get("Plugins")
    if cls is None:
        from .terminal_plugins import Plugins as cls

        globals()["Plugins"] = cls
    return cls


def _open_plugins_cls():
    cls = globals().get("OpenPlugins")
    if cls is None:
        from .terminal_plugins import OpenPlugins as cls

        globals()["OpenPlugins"] = cls
    return cls


def _is_model_picker(mode: object) -> bool:
    cls = globals().get("ModelPicker")
    if cls is None:
        mod = sys.modules.get("synth_code.model_picker")
        cls = getattr(mod, "ModelPicker", None)
    return cls is not None and isinstance(mode, cls)


def _is_service_tier_picker(mode: object) -> bool:
    cls = globals().get("ServiceTierPicker")
    if cls is None:
        mod = sys.modules.get("synth_code.model_picker")
        cls = getattr(mod, "ServiceTierPicker", None)
    return cls is not None and isinstance(mode, cls)


def _is_plugins(mode: object) -> bool:
    cls = globals().get("Plugins")
    if cls is None:
        mod = sys.modules.get("synth_code.terminal_plugins")
        cls = getattr(mod, "Plugins", None)
    return cls is not None and isinstance(mode, cls)


def _is_open_plugins(value: object) -> bool:
    cls = globals().get("OpenPlugins")
    if cls is None:
        mod = sys.modules.get("synth_code.terminal_plugins")
        cls = getattr(mod, "OpenPlugins", None)
    return cls is not None and isinstance(value, cls)


def __getattr__(name: str):
    if name == "subscriptions":
        return _subscriptions()
    if name == "model_refresh":
        return _model_refresh()
    if name == "ModelPicker":
        return _model_picker_cls()
    if name == "ServiceTierPicker":
        return _service_tier_picker_cls()
    if name == "refresh_picker":
        return _refresh_picker()
    if name == "Plugins":
        return _plugins_cls()
    if name == "OpenPlugins":
        return _open_plugins_cls()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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


AccountOutcome: TypeAlias = object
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

    subs = _subscriptions()
    try:
        return check()
    except AuthorityRefused as error:
        return _unavailable(subs.AccountCheckFault.AUTHORITY_REFUSED, error)
    except OSError as error:
        return _unavailable(subs.AccountCheckFault.CREDENTIAL_IO, error)


def _unavailable(fault, error: BaseException):
    return _subscriptions().AccountUnavailable(fault, why(error))


def _settled(request: Future) -> Future:
    """A cancelled or failed request is replaced by a resolved typed outcome."""
    if not request.done() or (not request.cancelled() and request.exception() is None):
        return request
    subs = _subscriptions()
    settled = Future()
    settled.set_result(
        subs.AccountUnavailable(
            subs.AccountCheckFault.CANCELED, "Not checked"
        )
        if request.cancelled()
        else _unavailable(subs.AccountCheckFault.RAISED, request.exception())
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


class _OpenedMeta(type):
    def __instancecheck__(cls, instance: object) -> bool:
        return isinstance(instance, OpenBlocks) or _is_open_plugins(instance)


class Opened(metaclass=_OpenedMeta):
    """Runtime-checkable union of `OpenPlugins | OpenBlocks` without eagerly loading plugins."""


UiMode: TypeAlias = object


def wait_ms(mode: UiMode) -> int | None:
    """The longest the loop may sleep: these lists show what another process changed."""
    if mode is None:
        return None
    return round(LIMITS.journal_poll_seconds * 1000) if (isinstance(mode, (Blocks, Mcp)) or _is_plugins(mode)) else None


def _mode_name(mode):
    if mode is None:
        return "composer"
    if _is_model_picker(mode):
        return f"model_{mode.step.value}"
    if _is_service_tier_picker(mode):
        return "service_tier"
    if _is_plugins(mode):
        return "plugins_list" if mode.at_list else "plugins_page"
    return {
        Permissions: "permissions",
        Accounts: "accounts", Usage: "usage", Mcp: "mcp",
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
    if _is_model_picker(mode) or _is_service_tier_picker(mode):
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
        if not cancel and mode.back():
            return mode  # the filter line closed; the mode is the same
        if mode.by_command:
            finish({"outcome": mode.outcome})
    elif _is_plugins(mode):
        if not cancel and mode.back():
            return _trace(source, action, mode)
        mode.close()
        finish({"outcome": mode.outcome})
    return _trace(source, action, None)

def rows(mode: UiMode, client, profile, width, finish, status, *, height: int = 24):
    if isinstance(mode, PanelScript) or _is_plugins(mode):
        return mode.rows(width, height), mode, status
    if isinstance(mode, Blocks):
        shown = mode.rows(width, height)
        return ([], back(mode, finish), status) if mode.finished else (shown, mode, status)
    if _is_model_picker(mode) or _is_service_tier_picker(mode):
        source = _observe(mode)
        result = _refresh_picker()(mode, finish, status)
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
        subs = _subscriptions()
        mode.requests = [_settled(request) for request in mode.requests]
        choices = subs.picker_lines(
            mode.requests, mode.index, profile, subs.ACTIONS[mode.action]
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
        auto_offered = auto_approve_available(client.edition)
        script_index = len(choices) + int(auto_offered)
        return (
            terminal_layout.permission_rows(
                profile,
                mode.index,
                choices,
                auto_allow=getattr(client, "auto_allow", False) is True,
                auto_allow_offered=auto_offered,
            )
            + ([] if mode.script is None else
               [Row("selection" if mode.index == script_index else "detail", mode.script.label)])
            + decision_rows(mode.decision),
            mode, status,
        )
    return [], mode, status


def permission_key(mode: Permissions, key, client, profile, revision, status, worker: UiWorker):
    """Enter sends `configure` on the worker; the picker shows "Applying…" until it settles."""
    source = _observe(mode)
    choices = slash.permission_modes(client.edition)
    auto_offered = auto_approve_available(client.edition)
    option_count = len(choices) + int(auto_offered)
    if isinstance(mode.decision, Applying):
        return _trace(source, "ignored", mode), status  # one decision in flight at a time
    if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
        mode.index = (mode.index + (-1 if key == curses.KEY_UP else 1)) % (option_count + (mode.script is not None))
        mode.decision = QUIET
    elif key in (10, 13) and mode.index == option_count and mode.script is not None:
        return _trace(source, "confirm", mode.script), status
    elif key in (10, 13) and auto_offered and mode.index == len(choices):
        mode.decision = _begin(
            worker, "Auto-allow", lambda: slash.permissions(client, profile, revision, "auto-allow")
        )
        return _trace(source, "confirm", mode), status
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
        subs = _subscriptions()
        delta = -1 if key == curses.KEY_LEFT else 1
        mode.action = (mode.action + delta) % len(subs.ACTIONS)
    elif key in (10, 13):
        subs = _subscriptions()
        label, provider, _ = subs.OPTIONS[mode.index]
        action = subs.ACTIONS[mode.action]
        if action == "login":
            finish({"outcome": f"Selected {label}"})
            return _trace(source, "confirm", None), status, "/login " + provider
        arguments = f"set {provider} {action}"
        mode.decision = _begin(
            worker, subs.ROLE_LABELS[action],
            lambda: subs.assign(client, arguments, profile, revision),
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


def open_mode(result: Opened, worker: UiWorker):
    if isinstance(result, OpenBlocks):
        result.pane.worker = worker
        return _trace(_observe(None), "open_blocks", result.pane)
    return _trace(_observe(None), "open_plugins", _plugins_cls()(result.panel))


def mode_key(mode, key, client, profile, revision, finish, status, worker: UiWorker):
    """Give KEY to the open mode: the mode after it, the status, and a replacement draft or None."""
    if _is_model_picker(mode) or _is_service_tier_picker(mode):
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


PICKER_COMMANDS = frozenset({"model", "service-tier", "permissions", "yolo", "auto-allow", "providers", "mcp", "usage"})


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
        read_models = partial(_model_refresh().selectable_models, client)
        return _model_picker_cls()(client, submit, command.rest, workspace, read_models=read_models, across=True), "", None
    if command.name == "service-tier":
        return _service_tier_picker_cls()(client, submit, command.rest, workspace), "", None
    if command.name in ("permissions", "yolo", "auto-allow"):
        if command.name == "auto-allow":
            mode = "auto-allow"
        elif command.name == "yolo":
            mode = PermissionMode.YOLO.value
        else:
            mode = command.rest
        if mode:
            return None, slash.permissions(client, profile, revision, mode), None
        choices = slash.permission_modes(client.edition)
        auto_offered = auto_approve_available(client.edition)
        if auto_offered and getattr(client, "auto_allow", False) is True:
            selected_index = len(choices)
        else:
            current = permission_mode.current(profile)
            selected_index = choices.index(current) if current in choices else 0
        script = None if client.viewer is not None else entry(bound_workspace(client))
        return Permissions(selected_index,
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
    subs = _subscriptions()
    if command.rest:
        return None, status, subs.assign(client, command.rest, profile, revision)
    return Accounts(
        [
            submit(account_check, partial(check, subs.selected(profile, key)))
            for _, key, check in subs.OPTIONS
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
