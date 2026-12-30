"""`synth-code rex …` commands that need no runtime of their own."""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from .cli_refusal import print_error
from .edition import EditionUnavailable, Feature, feature_available
from .rex_actions import RexActionRefused, find
from .rex_client_ops import RexClientError
from .rex_layers import RexLayerError
from .rex_protocol import RexProtocolRefused, validate_unix_endpoint
from .rex_scope import Place, Scope, rex_client
from .terminal_output import print_text

if TYPE_CHECKING:
    from .rex_lua import RexLuaRefused

__all__ = ["LOCAL", "hooks_beside", "main", "refusal_text"]

Args = Mapping[str, object]
_SCOPED = frozenset({"run", "preview", "actions", "recipes", "hooks", "panels", "mcp", "teach"})
_FOLDER = frozenset({"doctor", "status", "enable", "disable", "safe", "reload", "uninstall", "hooks"})


def _server(args: Args) -> str | None:
    server = args.get("rex_server") or os.environ.get("REX_SERVER")
    if server is None:
        return None
    try:
        return validate_unix_endpoint(server)
    except RexProtocolRefused as error:
        raise RexActionRefused(error.code, "scope", str(error)) from error


def _place(args: Args) -> Place:
    """The named pane, or the only pane of this Rex session that shows a Synth Code session."""
    server, session, block = _server(args), args.get("session"), args.get("block")
    if block is not None and session is not None:
        return Place.of(session, block, server)
    rex = rex_client(server)
    if session is None:
        near = block or os.environ.get("REX_BLOCK")
        if near is None:
            raise RexActionRefused("scope_required", "scope", "This is not a Rex pane; --session names the Rex session")
        session = rex.resolve_one_target("block", near).session_id
        if block is not None:
            return Place.of(session, block, server)
    session = rex.resolve_one_target("session", session).session_id
    found = []
    for row in rex.list_blocks(session):
        place = Place.of(session, row.block_id, server)
        try:
            Scope(place, rex).owner()
        except RexActionRefused:
            continue
        found.append(place)
    if len(found) != 1:
        code = "session_absent" if not found else "session_ambiguous"
        raise RexActionRefused(code, "scope", f"{len(found)} panes here show a Synth Code session; --block names one")
    return found[0]


def _pane(args: Args, block: str) -> Place:
    """The pane this process runs in. Rex names a pane's server only when a rex command started that server."""
    server = _server(args)
    try:
        return _place({"rex_server": server, "block": block})
    except RexLayerError as error:
        if server is not None:
            raise
        raise RexActionRefused("pane_server_unknown", "scope", "Rex did not name this pane's server; --rex-server names it",
                               cause=error.code) from error


def _config(args: Args) -> Path:
    from .rex_lua import _config_dir

    given = args.get("config_dir")
    return _config_dir() if given is None else Path(given).expanduser().absolute()


def _values(args: Args) -> dict[str, object]:
    raw = args.get("action_args")
    if raw is None:
        return {}
    try:
        value = json.loads(str(raw))
    except ValueError as error:
        raise RexActionRefused("invalid_argument", "arguments", "--args takes a JSON object", cause=str(error)) from error
    if not isinstance(value, dict):
        raise RexActionRefused("invalid_argument", "arguments", "--args takes a JSON object")
    return value


def _words(args: Args, usage: str, *shapes: int) -> list[str]:
    words = list(args.get("words") or ())
    if len(words) not in shapes:
        raise RexActionRefused("invalid_usage", "arguments", usage)
    return words


def _print(args: Args, body: object, text: Callable[[], str] | None = None) -> None:
    print_text(json.dumps(body, indent=2, sort_keys=True) if args.get("as_json") or text is None else text())


def _actions(args: Args) -> None:
    from . import rex_action_run

    _words(args, "rex actions", 0)
    if args.get("mcp_tools"):
        from .rex_mcp import tools

        return _print(args, {"tools": tools()})
    if (name := args.get("describe")) is not None:
        action = find(str(name))
        return _print(args, action.to_json(), lambda: f"{action.title}\n{action.summary}")
    scope = None if args.get("session") is None and args.get("block") is None else Scope.at(_place(args))
    body = rex_action_run.listing(scope)

    def text() -> str:
        lines = [f"{row['name']}  {row['title']}" for row in (*body["actions"], *body["own"])]
        lines += [f"{row['key']}  {row['action']}" for row in body["keys"]]
        return "\n".join(lines)

    _print(args, body, text)


def _run(args: Args) -> None:
    from . import rex_action_run

    name, = _words(args, "rex run ACTION [--args JSON]", 1)
    _print(args, rex_action_run.run(name, _values(args), _place(args)))


def _preview(args: Args) -> None:
    from . import rex_action_run

    name, = _words(args, "rex preview ACTION [--args JSON]", 1)
    _print(args, rex_action_run.preview(name, _values(args), _place(args)))


def _recipe_lines(body: Mapping[str, object]) -> str:
    if not body["recipes"]:
        return f"No saved Rex workspace recipes found ({body['store_path']})."
    lines = [f"Rex workspace recipes ({body['count']}):"]
    for row in body["recipes"]:
        if "refused" in row:
            lines.append(f"  {row['name']} [refused] {row['refused']['detail']}")
        else:
            keys = f" keys={','.join(row['keys'])}" if row.get("keys") else ""
            lines.append(f"  {row['name']} [{'enabled' if row['enabled'] else 'disabled'}] panels={len(row['panels'])}{keys}")
    if "keys_refused" in body:
        lines.append(f"  keys [refused] {body['keys_refused']['detail']}")
    return "\n".join(lines)


def _recipes(args: Args) -> None:
    """The saved layouts, or one layout action by its short name. Listing needs no pane and no Rex server."""
    from . import rex_action_run, rex_layout_apply

    usage = "rex recipes [save|preview|apply|disable|enable|delete NAME | restore]"
    words, store = _words(args, usage, 0, 1, 2), args.get("store_path")
    if store is not None and words:
        raise RexActionRefused("invalid_request", "scope", "--store only lists")
    match words:
        case []:
            body = rex_layout_apply.saved(None if store is None else Path(store))
            return _print(args, body, lambda: _recipe_lines(body))
        case ["restore"]:
            verb, values = "restore", {}
        case ["save" | "preview" | "apply" | "disable" | "enable" | "delete" as verb, name]:
            values = {"name": name}
        case _:
            raise RexActionRefused("invalid_usage", "arguments", usage)
    _print(args, rex_action_run.run("synth_code_layout_" + verb, values, _place(args)))


def _module(args: Args) -> None:
    from . import rex_module

    verb, config, server = args["seq"], _config(args), _server(args)
    if verb == "safe":
        words = _words(args, "rex safe [on|off]", 0, 1)
        if words not in ([], ["on"], ["off"]):
            raise RexActionRefused("invalid_usage", "arguments", "rex safe [on|off]")
        mode = rex_module.Mode.FULL if words == ["off"] else rex_module.Mode.SAFE
        return _print(args, rex_module.reload(config, server=server, mode=mode))
    _words(args, f"rex {verb}", 0)
    force = args.get("force") is True
    if verb == "enable":
        return _print(args, rex_module.enable(config, server=server, force=force))
    if verb == "reload":
        return _print(args, rex_module.reload(config, server=server))
    if verb == "disable":
        return _print(args, rex_module.disable(config, server=server))
    _print(args, rex_module.uninstall(config, server=server, force=force))


def _project(args: Args) -> None:
    from . import rex_action_file

    words = _words(args, "rex project [enable SHA256 | disable]", 0, 1, 2)
    folder = Path(args.get("workspace") or ".").resolve()
    match words:
        case []:
            state = rex_action_file.load_project(folder)
        case ["enable", sha256]:
            state = rex_action_file.approve_project(folder, sha256)
        case ["disable"]:
            state = rex_action_file.withdraw_project(folder)
        case _:
            raise RexActionRefused("invalid_usage", "arguments", "rex project [enable SHA256 | disable]")
    _print(args, state.to_json(), state.text if sys.stdout.isatty() else None)


def _doctor(args: Args) -> None:
    from .rex_doctor import run_doctor

    report = run_doctor(config_dir=args.get("config_dir"), server=args.get("rex_server"))
    _print(args, report.to_dict(), report.format_text)
    if report.exit_code:
        raise SystemExit(report.exit_code)


def _privacy(args: Args) -> None:
    from .rex_client_ops import get_apple_privacy_status
    from .rex_lua import format_privacy_status

    status = get_apple_privacy_status(server=args.get("rex_server"))
    _print(args, status, lambda: format_privacy_status(status))


def _back(args: Args) -> None:
    from .rex_lua import format_focus_back
    from .rex_view import return_to_previous_block

    try:
        result = return_to_previous_block(session_id=args.get("session"), window_id=args.get("window"),
                                          server=args.get("rex_server"))
    except ValueError as error:
        raise RexActionRefused("invalid_request", "back", str(error)) from error
    _print(args, result, lambda: format_focus_back(result))


def _hooks(args: Args) -> None:
    if (store := args.get("store_path")) is not None:
        return _mcp_event_hooks(args, Path(store))
    from . import rex_hook_cli

    body, text = rex_hook_cli.command(list(args.get("words") or ()), _values(args), lambda: _place(args), _config(args))
    _print(args, body, text)


def _mcp_event_hooks(args: Args, store: Path) -> None:
    """The record kept for MCP events, which are not a person's hooks."""
    from .rex_event_hooks import RexEventHookError, redact_text
    from .rex_lua import format_hooks_listing, inspect_event_hooks

    _words(args, "rex hooks --store FILE", 0)
    try:
        body = inspect_event_hooks(store)
    except RexEventHookError as error:
        raise RexActionRefused("hook_storage_error", "hooks", redact_text(str(error))[0]) from error
    _print(args, body, lambda: format_hooks_listing(body))


@contextmanager
def hooks_beside(viewer: object, server: str | None) -> Iterator[None]:
    """Follow the person's hooks while their own session is open in a Rex pane."""
    block = os.environ.get("REX_BLOCK")
    if viewer is not None or not block or sys.platform != "darwin" or not feature_available(Feature.SIDE_AGENTS_MCP):
        yield
        return
    from . import rex_hook_follow

    stop = rex_hook_follow.start(block, lambda: _pane({"rex_server": server}, block), _config({}))
    try:
        yield
    finally:
        stop.set()


def _teach(args: Args) -> None:
    from . import rex_replay

    _print(args, rex_replay.command(list(args.get("words") or ()), _values(args), _place(args)))


def _mcp(args: Args) -> None:
    from .rex_mcp import serve

    _words(args, "rex mcp", 0)
    serve(_place(args))


def _block_host(args: Args) -> None:
    from .rex_block_host import serve

    _words(args, "rex block-host", 0)
    serve()


_COMMANDS: dict[str, Callable[[Args], None]] = {
    "actions": _actions, "run": _run, "preview": _preview, "project": _project, "mcp": _mcp, "hooks": _hooks,
    "recipes": _recipes, "teach": _teach,
    "enable": _module, "reload": _module, "safe": _module, "disable": _module, "uninstall": _module,
    "block-host": _block_host, "doctor": _doctor, "status": _doctor, "privacy": _privacy, "back": _back,
}
LOCAL = frozenset(_COMMANDS)
# These act through `companion`, which ships with side agents.
_ACTS = LOCAL - {"doctor", "status", "privacy", "back"}
_FLAGS = {
    "session": _SCOPED | {"back"}, "block": _SCOPED, "window": {"back"}, "config_dir": _FOLDER,
    "force": {"enable", "uninstall"}, "mcp_tools": {"actions"}, "describe": {"actions"},
    "action_args": {"run", "preview", "hooks", "teach"}, "store_path": {"hooks", "recipes"}, "capture_selection": frozenset(),
}


# What a person types next. A refusal without a line here says it in its own sentence.
_NEXT = {
    "scope_required": "synth-code rex {command} --session NAME · rex ls lists the names",
    "session_absent": "Open the session in a Rex pane first: synth-code",
    "session_ambiguous": "Add --block ID · rex block ls lists the IDs",
    "pane_server_unknown": "Add --rex-server ADDRESS",
    "invalid_request": "synth-code rex --help",
    "unknown_action": "synth-code rex actions lists the actions",
    "missing_argument": "Add --args JSON · synth-code rex actions --describe shows them",
    "unknown_argument": "synth-code rex actions --describe shows the arguments",
    "rex_unavailable": "Start Rex, then try again",
    "rex_timeout": "Try again",
    "project_actions_off": "synth-code rex project shows and turns them on",
}


def refusal_text(command: str, refusal: RexActionRefused | RexLayerError | RexLuaRefused | RexClientError) -> str:
    """A refusal as a person reads it: what is wrong, then the next step. The code stays in the JSON form."""
    said = str(refusal)
    if refusal.code == "invalid_usage":
        return f"Not a rex {command} command\n  synth-code {said}"
    sentence = said[:1].upper() + said[1:]
    follow = _NEXT.get(refusal.code)
    return sentence if follow is None else f"{sentence}\n  {follow.format(command=command)}"


def main(args: Args) -> None:
    """Run one command, or print its refusal and exit 2: words on a terminal, JSON for `--json` or a pipe."""
    from .rex_lua import RexLuaRefused

    command = str(args["seq"])
    # `hooks --store` reads the record of MCP events, which every build keeps.
    acts = command in _ACTS and not (command == "hooks" and args.get("store_path") is not None)
    if acts and not feature_available(Feature.SIDE_AGENTS_MCP):
        raise EditionUnavailable(Feature.SIDE_AGENTS_MCP)
    try:
        for flag, commands in _FLAGS.items():
            if args.get(flag) not in (None, False) and command not in commands:
                raise RexActionRefused("invalid_request", "scope", f"rex {command} does not take {flag.replace('_', '-')}")
        _COMMANDS[command](args)
    except (RexActionRefused, RexLayerError, RexLuaRefused, RexClientError) as refusal:
        print_error(refusal.payload(), words=refusal_text(command, refusal), as_json=args.get("as_json") is True)
        raise SystemExit(2) from refusal
