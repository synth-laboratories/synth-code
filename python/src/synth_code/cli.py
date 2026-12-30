"""Command line and return-to-run terminal for Synth Code."""

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from .client import Client, Rejected, bound_workspace
from .edition import (
    BUILD_EDITION,
    FEATURE_COMMANDS,
    FEATURE_JOB_ACTIONS,
    FEATURE_SKILL_ACTIONS,
    AutoApproveUnavailable,
    Edition,
    EditionUnavailable,
    Feature,
    auto_approve_available,
    feature_available,
    require_feature,
    require_job_action,
    require_rex_view_action,
    require_skill_action,
)
from .offline import is_offline, offline_invocation
from .runtime_refusal import RuntimeDisconnected, RuntimeUnreachable
from .synth_extra import SynthExtraMissing
from .terminal_output import json_text, print_text


def _which(name: str) -> str | None:
    import shutil

    return shutil.which(name)


def _approvals():
    mod = globals().get("approvals")
    if mod is None:
        from . import approvals as mod

        globals()["approvals"] = mod
    return mod


def _history():
    mod = globals().get("history")
    if mod is None:
        from . import history as mod

        globals()["history"] = mod
    return mod


def _installer():
    mod = globals().get("installer")
    if mod is None:
        from . import installer as mod

        globals()["installer"] = mod
    return mod


def _runtimes():
    mod = globals().get("runtimes")
    if mod is None:
        from . import runtimes as mod

        globals()["runtimes"] = mod
    return mod


def _session_attr(name: str):
    value = globals().get(name)
    if value is None:
        from . import session

        value = getattr(session, name)
        globals()[name] = value
    return value


def _view_attr(name: str):
    value = globals().get(name)
    if value is None:
        from . import view

        value = getattr(view, name)
        globals()[name] = value
    return value


def _ui_trace():
    mod = globals().get("ui_trace")
    if mod is None:
        from . import ui_trace as mod

        globals()["ui_trace"] = mod
    return mod


def _cli_refusal():
    mod = globals().get("_cli_refusal_mod")
    if mod is None:
        from . import cli_refusal as mod

        globals()["_cli_refusal_mod"] = mod
    return mod


def _cli_refusal_attr(name: str):
    value = globals().get(name)
    if value is None:
        value = getattr(_cli_refusal(), name)
        globals()[name] = value
    return value


def _fault_words_attr(name: str):
    value = globals().get(name)
    if value is None:
        from . import fault_words

        value = getattr(fault_words, name)
        globals()[name] = value
    return value


def _cli_input_error(*args, **kwargs):
    return _cli_refusal_attr("CliInputError")(*args, **kwargs)


def _print_error(*args, **kwargs):
    return _cli_refusal_attr("print_error")(*args, **kwargs)


def _failed_line(*args, **kwargs):
    return _fault_words_attr("failed_line")(*args, **kwargs)


def _crash_line(*args, **kwargs):
    return _fault_words_attr("crash_line")(*args, **kwargs)


class _LazyCommandParser(argparse.ArgumentParser):
    """Avoid importing `cli_refusal` (and its label/account graph) unless argparse hits an error."""

    def _check_value(self, action: argparse.Action, value: object) -> None:
        if action.choices is None or value in action.choices or not sys.stderr.isatty():
            super()._check_value(action, value)
            return
        _cli_refusal().CommandParser._check_value(self, action, value)

    def _get_value(self, action: argparse.Action, arg_string: str) -> object:
        try:
            return super()._get_value(action, arg_string)
        except argparse.ArgumentError as error:
            said = error.__context__
            if not sys.stderr.isatty() or (isinstance(said, argparse.ArgumentTypeError) and action.option_strings):
                raise
            if isinstance(said, argparse.ArgumentTypeError):
                raise argparse.ArgumentError(None, str(said)) from error
            wanted = {int: "a whole number", float: "a number"}.get(action.type, "valid")
            name = _cli_refusal()._name(action)
            raise argparse.ArgumentError(None, f"{name} is not {wanted}: {arg_string}") from error

    def error(self, message: str):
        if not sys.stderr.isatty():
            super().error(message)
        refusal = _cli_refusal()
        said = (
            refusal.CommandParser._lacks(self, message.removeprefix(refusal._REQUIRED).split(", "))
            if message.startswith(refusal._REQUIRED)
            else message
        )
        print_text(f"{refusal._sentence(said)}\n  {self.prog} --help", file=sys.stderr)
        raise SystemExit(2)


def __getattr__(name: str):
    if name == "ui_trace":
        return _ui_trace()
    if name in ("CliInputError", "CommandParser", "print_error"):
        return _cli_refusal_attr(name)
    if name in ("crash_line", "failed_line"):
        return _fault_words_attr(name)
    if name == "approvals":
        return _approvals()
    if name == "history":
        return _history()
    if name == "installer":
        return _installer()
    if name == "runtimes":
        return _runtimes()
    if name in ("connect", "edit", "message", "state_for", "validate_message"):
        return _session_attr(name)
    if name in ("TerminalRequiredError", "WorkspaceViewBusy", "run_curses", "workspace_view"):
        return _view_attr(name)
    if name == "DeliveryState":
        from .approval_errors import DeliveryState

        globals()[name] = DeliveryState
        return DeliveryState
    if name == "PermissionMode":
        from .permission_mode import PermissionMode

        globals()[name] = PermissionMode
        return PermissionMode
    if name == "RuntimeControlRefused":
        from .runtimes import RuntimeControlRefused

        globals()[name] = RuntimeControlRefused
        return RuntimeControlRefused
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# CLI commands that need the optional ``synth`` extra, keyed to the module it provides.
_SYNTH_EXTRA_MODULES = {
    "account": "synth_ai",
    "index": "synth_ai",
    "login": "synth_ai",
    "logout": "synth_ai",
    "mcp": "mcp",  # lane:mcphost
    "mcp-events": "mcp",  # lane:mcphost
}


def terminal(*args, **options):
    """Attach the interactive terminal. Its modules take 0.3 s to load and no other command needs them."""
    from .terminal_start import terminal as attach

    return attach(*args, **options)


def require_synth_extra(op):
    """Refuse a command whose ``synth`` extra module is not installed, naming the extra."""
    module = _SYNTH_EXTRA_MODULES.get(op)
    if module is not None and find_spec(module) is None:
        raise SynthExtraMissing(op)


def _view_command(
    launcher, workspace, client, *, explicit_state, opened_workspace, view, rex_server=None
):
    from .relaunch import program_argv

    command = program_argv(launcher)
    if is_offline():
        command.append("--offline")
    command.extend(["--workspace", str(workspace), "--run", client.run])
    if explicit_state:
        command.extend(["--state", str(client.state)])
    command.extend(["--wire-version", str(client.version)])
    if rex_server is not None:
        command.extend(["--rex-server", rex_server])
    if not opened_workspace:
        command.append("attach")
    if view is not None and (not opened_workspace or view != "main"):
        if opened_workspace:
            command.append("open")
        command.extend(["--view", view])
    return command


def _reload_command(launcher, workspace, client, view: str, *, rex_server=None) -> list[str]:
    """The argv the TUI re-execs on reload: same run and view, and the same UI trace sink."""
    from .relaunch import program_argv

    command = program_argv(launcher)
    if is_offline():
        command.append("--offline")
    command.extend([
        "--workspace", str(workspace), "--state", str(client.state),
        "--run", client.run, "--wire-version", str(client.version),
        "--resume", view,
    ])
    if rex_server is not None:
        command.extend(["--rex-server", rex_server])
    trace_mod = globals().get("ui_trace") or sys.modules.get("synth_code.ui_trace")
    if trace_mod is not None:
        command.extend(trace_mod.forwarded_args())
    return command


class _ProductVersion(argparse.Action):
    """Print the installed product version and release channel, then exit."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, argparse.SUPPRESS, nargs=0, default=argparse.SUPPRESS)

    def __call__(self, parser, namespace, values, option_string=None):
        from .native import NativeRuntimeRefused, version_line

        try:
            line = version_line()
        except NativeRuntimeRefused as refusal:
            parser.exit(1, f"{refusal}\n")
        print_text(line)
        parser.exit(0)


def _resolve_workspace(raw: Path) -> Path:
    """Validate and resolve a --workspace path, raising a typed CliInputError on failure."""
    raw_str = str(raw)
    if not raw_str or "\x00" in raw_str:
        raise _cli_input_error(
            "workspace_invalid",
            f"Invalid workspace path: {raw_str!r}",
            hint="Pass a valid existing directory path to --workspace.",
            ids={"workspace": raw_str},
        )
    try:
        resolved = raw.resolve()
        exists = resolved.exists()
    except (OSError, ValueError) as exc:
        raise _cli_input_error(
            "workspace_invalid",
            f"Workspace path cannot be resolved ({type(exc).__name__}): {raw_str}",
            hint="Pass a valid existing directory path to --workspace.",
            ids={"workspace": raw_str},
        ) from exc
    if not exists:
        raise _cli_input_error(
            "workspace_not_found",
            f"Workspace path does not exist: {resolved}",
            hint="Pass an existing directory with --workspace or create it first.",
            ids={"workspace": str(resolved)},
        )
    try:
        is_dir = resolved.is_dir()
    except OSError as exc:
        raise _cli_input_error(
            "workspace_not_readable",
            f"Workspace path cannot be inspected ({type(exc).__name__}): {resolved}",
            ids={"workspace": str(resolved)},
        ) from exc
    if not is_dir:
        raise _cli_input_error(
            "workspace_not_directory",
            f"Workspace path is not a directory: {resolved}",
            hint="Pass a directory path to --workspace.",
            ids={"workspace": str(resolved)},
        )
    if not os.access(resolved, os.R_OK):
        raise _cli_input_error(
            "workspace_not_readable",
            f"Workspace directory is not readable: {resolved}",
            hint="Check directory permissions on the workspace path.",
            ids={"workspace": str(resolved)},
        )
    return resolved


def _xdg_dir(variable: str, default: Path) -> Path:
    raw = (os.environ.get(variable) or "").strip()
    return Path(raw).expanduser() if raw else default


def _default_open_workspace(cwd: Path) -> Path:
    home = Path.home().resolve()
    if cwd != home or not _session_attr("state_for")(home).resolve().is_relative_to(home):
        return cwd

    # The native runtime requires workspace and private state to be disjoint.
    data_home = _xdg_dir("XDG_DATA_HOME", home / ".local/share")
    workspace = data_home / "synth-code" / "workspace"
    try:
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise _cli_input_error(
            "default_workspace_unavailable",
            "The default Synth Code workspace could not be created.",
            hint="Open Synth Code from a project directory or pass --workspace.",
        ) from error
    return workspace


def _read_viewer_key(path: Path) -> str:
    """Read a --viewer-key file or raise a typed CliInputError."""
    raw_str = str(path)
    if not raw_str or "\x00" in raw_str:
        raise _cli_input_error(
            "viewer_key_invalid",
            f"Invalid viewer key path: {raw_str!r}",
            ids={"viewer_key": raw_str},
        )
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise _cli_input_error(
            "viewer_key_unreadable",
            f"Viewer key file cannot be read ({type(exc).__name__}): {raw_str}",
            hint="Pass a readable UTF-8 file to --viewer-key.",
            ids={"viewer_key": raw_str},
        ) from exc


def _read_json_file(path: Path, field_name: str) -> object:
    """Read and parse a JSON file argument, raising a typed CliInputError on failure."""
    raw_str = str(path)
    if not raw_str or "\x00" in raw_str:
        raise _cli_input_error(
            "input_file_invalid",
            f"Invalid {field_name} path: {raw_str!r}",
            ids={field_name: raw_str},
        )
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise _cli_input_error(
            "input_file_not_found",
            f"{field_name} file does not exist: {raw_str}",
            ids={field_name: raw_str},
        ) from exc
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise _cli_input_error(
            "input_file_unreadable",
            _failed_line(f"{field_name} file cannot be read", exc) + f": {raw_str}",
            ids={field_name: raw_str},
        ) from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _cli_input_error(
            "input_json_invalid",
            f"{field_name} is not valid JSON: {exc}",
            ids={field_name: raw_str},
        ) from exc


def _read_bytes_file(path: Path, field_name: str) -> bytes:
    """Read a binary file argument, raising a typed CliInputError on failure."""
    raw_str = str(path)
    if not raw_str or "\x00" in raw_str:
        raise _cli_input_error(
            "input_file_invalid",
            f"Invalid {field_name} path: {raw_str!r}",
            ids={field_name: raw_str},
        )
    try:
        return path.read_bytes()
    except FileNotFoundError as exc:
        raise _cli_input_error(
            "input_file_not_found",
            f"{field_name} file does not exist: {raw_str}",
            ids={field_name: raw_str},
        ) from exc
    except (OSError, ValueError) as exc:
        raise _cli_input_error(
            "input_file_unreadable",
            _failed_line(f"{field_name} file cannot be read", exc) + f": {raw_str}",
            ids={field_name: raw_str},
        ) from exc


def _replace_command(effect: str, name: str) -> str:
    import shlex

    def quote(value: str) -> str:
        return value if value.startswith("<") else shlex.quote(value)

    return (
        f"synth-code read {quote(name)}  # copy its sha256, then\n"
        f"synth-code propose {quote(effect)} {quote(name)} <content> "
        "--action replace --before <sha256>"
    )


def _refuse_create_on_existing(client: Client, effect: str, name: str) -> None:
    """Refuse `propose --action create` before approval when the target already exists (SYN-6407).

    The daemon resolves names against its bound workspace, so check there; `lexists` also
    catches a dangling symlink, which the daemon's create refuses too.
    """
    target = bound_workspace(client) / name
    if not os.path.lexists(target):
        return
    raise _cli_input_error(
        "target_already_exists",
        f"Cannot propose --action create for {name}: the file already exists. "
        "Nothing was proposed.",
        hint="To change the existing file, use --action replace with its current sha256:\n"
        + _replace_command(effect, name),
        ids={"op": "propose", "effect": effect, "name": name, "path": str(target),
             "failed_check": "target_absent"},
    )


def _execute(client: Client, effect: str) -> None:
    """Execute an approved effect; a refusal names its cause, the decision's state and the next step."""
    try:
        result = client.send("execute", effect=effect)
    except Rejected as refusal:
        detail = refusal.refusal or refusal.fault
        if not isinstance(detail, dict):
            raise
        code = detail.get("code")
        if code == "target_already_exists":
            hint = (
                f"Effect {effect} was refused and its approval is used up; executing it again "
                "returns the same refusal. Propose the change under a new effect ID:\n"
                + _replace_command(f"{effect}-replace", "<name>")
            )
        elif code == "target_revision_conflict":
            hint = (
                f"The file changed after {effect} was proposed; its approval is used up. "
                "Read the current sha256 and propose again under a new effect ID:\n"
                + _replace_command(f"{effect}-retry", "<name>")
            )
        elif code in {"mcp_server_disabled", "mcp_workspace_untrusted", "mcp_tool_not_granted"}:
            hint = (
                f"MCP access was revoked before sending {effect}. Its approval is used up. "
                "Check workspace access with `synth-code mcp list` before proposing a new effect."
            )
        else:
            hint = (
                f"Run `synth-code approvals --json` to see whether {effect} is still pending, "
                f"and `synth-code trace` for the execute record."
            )
        detail.setdefault("hint", hint)
        detail.setdefault("ids", {})
        if isinstance(detail["ids"], dict):
            detail["ids"].setdefault("effect", effect)
        detail.setdefault("op", "execute")
        raise
    print(json.dumps(result, ensure_ascii=True))


# `approve` approved the effect but could not confirm it was applied: not a failure, not a success.
APPROVE_UNCERTAIN_EXIT = 3


def _approve(client: Client, effect: str, digest: str, *, apply: bool) -> None:
    """Approve EFFECT if DIGEST still matches, then apply it the way the app's approve key does.

    With `apply=False` the effect is only approved, and the output names the `execute` step
    still needed. A refusal keeps the daemon's code, the stage it stopped at and the next step.
    """
    from .approval_errors import DeliveryState

    approvals_mod = _approvals()
    try:
        pending = approvals_mod.waiting(client, effect)
        if not apply:
            approvals_mod.readable(client, effect, digest, pending)
            result = client.send("approve", effect=effect, digest=digest)
            print(json.dumps({
                "effect": effect,
                "approved": True,
                "applied": False,
                "next": f"synth-code execute {effect}",
                **({"result": result} if result is not None else {}),
            }, ensure_ascii=True))
            return
        outcome = approvals_mod.approve_with_receipt(client, effect, digest, pending=pending)
    except approvals_mod.ApprovalStale as stale:
        raise _cli_input_error(
            stale.code,
            str(stale),
            hint="Run `synth-code approvals --json` and approve with the current digest.",
            ids={"op": "approve", "effect": effect, "shown": digest, "current": stale.card.digest},
        ) from stale
    except approvals_mod.ApprovalFailed as failed:
        hint = failed.recovery or (
            f"Run `synth-code approvals --json` to see whether {effect} is still pending, "
            "and `synth-code trace` for the record."
        )
        raise _cli_input_error(
            failed.code,
            str(failed),
            hint=hint,
            ids={"op": failed.stage.value, "effect": effect,
                 "delivery_state": failed.delivery_state.value, "retryable": failed.retryable},
        ) from failed
    receipt = outcome.receipt
    uncertain = receipt is not None and receipt.delivery_state == DeliveryState.DELIVERY_UNCERTAIN.value
    installed = None if outcome.pack is None else outcome.pack.installed
    print(json.dumps({
        "effect": effect,
        "approved": True,
        "applied": not uncertain,
        "message": outcome.message,
        **({"receipt": receipt.to_dict()} if receipt is not None else {}),
        **({"next": f"Run `synth-code approvals --json` and `synth-code trace` to see whether {effect} "
                    "was applied; do not approve it again."} if uncertain else {}),
        **({"installed": installed} if installed is not None else {}),
    }, ensure_ascii=True))
    if uncertain:
        raise SystemExit(APPROVE_UNCERTAIN_EXIT)
    if outcome.pack is not None and outcome.pack.refused is not None:
        from .plugin_commands import refusal_fields

        _print_error(refusal_fields(outcome.pack.refused))
        raise SystemExit(2)


# Shown by the help of every command that runs a turn and waits for its end.
TURN_EXIT_STATUS = (
    "Exit status: 0 when the turn completed; 2 when it was refused, failed or was stopped, with the "
    "error on standard error. The result of a turn that started is on standard output either way."
)
_TURN_CARD_STATUS = " A turn that waits for an approval also ends this command with 0, and says awaiting_approval."


def _refuse_unfinished_turn(result: Mapping[str, Any]) -> None:
    """End the command as refused when RESULT is that of a failed or stopped turn.

    The runtime stores a `fault` with every turn that did not complete, and with no other
    (`TurnResult` in src/turn_settlement.rs). A failure is not an input refusal, so the error
    also carries the turn's `outcome`: `failed` or `cancelled`.
    """
    if "fault" not in result:
        return
    fault = result["fault"]
    _print_error({**fault, "detail": fault["label"], "outcome": result["outcome"]})
    raise SystemExit(2)


def _write_crash_report(failure: BaseException) -> tuple[str, Path]:
    """Persist an unexpected CLI traceback to a private log file and return (report_id, log_path)."""
    import stat
    import tempfile
    import traceback
    from uuid import uuid4

    report_id = f"sc-{uuid4().hex[:12]}"
    # Keep frame locations without persisting source excerpts or local paths.
    frames = [f"{frame.f_code.co_name} line {line}" for frame, line in traceback.walk_tb(failure.__traceback__)]
    frames.extend(traceback.format_exception_only(type(failure), failure))
    formatted = _redact_text("\n".join(frames))
    encoded = formatted.encode("utf-8")
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    def _write_private_file(directory: Path) -> Path | None:
        try:
            dir_fd = os.open(directory, dir_flags)
        except OSError:
            return None
        try:
            try:
                st = os.fstat(dir_fd)
            except OSError:
                return None
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0:
                return None
            filename = f"{report_id}.log"
            try:
                fd = os.open(filename, open_flags, 0o600, dir_fd=dir_fd)
            except OSError:
                return None
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encoded)
                return directory / filename
            except OSError:
                try:
                    os.unlink(filename, dir_fd=dir_fd)
                except OSError:
                    pass
                return None
        finally:
            os.close(dir_fd)

    state_root = _xdg_dir("XDG_STATE_HOME", Path.home() / ".local/state")
    synth_dir = state_root / "synth-code"
    primary = synth_dir / "crash-reports"
    try:
        if not state_root.is_symlink() and not synth_dir.is_symlink() and not primary.is_symlink():
            state_root.mkdir(parents=True, exist_ok=True)
            if not synth_dir.is_symlink():
                synth_dir.mkdir(mode=0o700, exist_ok=True)
            if not synth_dir.is_symlink() and not primary.is_symlink():
                primary.mkdir(mode=0o700, exist_ok=True)
            if (
                not synth_dir.is_symlink()
                and not primary.is_symlink()
                and primary.resolve() == state_root.resolve() / "synth-code" / "crash-reports"
            ):
                written = _write_private_file(primary)
                if written is not None:
                    return report_id, written
    except OSError:
        pass

    # Fallback: create a fresh, unpredictable 0o700 directory (never a shared predictable /tmp dir).
    # Respect explicit TMPDIR so a read-only TMPDIR cannot silently escape to /tmp.
    explicit_tmp = (os.environ.get("TMPDIR") or "").strip() or None
    private_dir: Path | None = None
    try:
        private_dir = Path(tempfile.mkdtemp(prefix="synth-code-crash-", dir=explicit_tmp))
        written = _write_private_file(private_dir)
        if written is not None:
            return report_id, written
    except OSError:
        pass
    if private_dir is not None:
        try:
            private_dir.rmdir()
        except OSError:
            pass
    return report_id, Path(f"<unwritable:{report_id}.log>")


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected a non-negative integer, got {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"Expected a non-negative integer, got {parsed}")
    return parsed


def _synth_code_home() -> Path:
    explicit = os.environ.get("SYNTH_CODE_HOME")
    if explicit and explicit.strip():
        return Path(explicit).expanduser()
    return Path.home() / ".synth-code"


_DEFAULT_RECALL_SOURCES: tuple[str, ...] = ("owner", "local")


def _redact_text(text: str) -> str:
    from .redact import redact

    cleaned, _ = redact(text)
    return cleaned


def _redact_payload(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_payload(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _redact_payload(v) for k, v in value.items()}
    return value


def _default_memory_project_id(workspace: Path) -> str:
    from .memory.paths import RepoKey

    return RepoKey.for_repo(workspace).value


def _resolve_memory_project_id(raw_project: str | None, workspace: Path) -> str:
    if raw_project is None:
        return _default_memory_project_id(workspace)
    cleaned = raw_project.strip()
    if not cleaned or "\x00" in raw_project:
        raise _cli_input_error("invalid_project_id", "Project ID must be a non-empty string.")
    return cleaned


def _add_memory_preferences_and_recall_arguments(memory_parser: argparse.ArgumentParser) -> None:
    """Attach zero-daemon `preferences`, `recall`, and `forget` subcommands to `synth-code memory`."""
    verbs = next(
        action
        for action in memory_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    prefs = verbs.add_parser(
        "preferences",
        help="Inspect, update, or reset project-isolated interaction preferences (local)",
    )
    prefs.add_argument("--project", dest="memory_project", default=None, help="Project namespace ID")
    prefs.add_argument(
        "--set",
        dest="pref_set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Set an interaction preference (repeatable, e.g. length=concise)",
    )
    prefs.add_argument(
        "--layer",
        dest="pref_layer",
        choices=(
            "accessibility_pin",
            "human_pin",
            "explicit_correction",
            "project_setting",
            "user_default",
        ),
        default="project_setting",
        help="Precedence layer for --set updates",
    )
    prefs.add_argument(
        "--reason",
        dest="pref_reason",
        default="",
        help="Optional reason recorded in the preference audit history",
    )
    prefs.add_argument(
        "--reset",
        dest="pref_reset",
        action="store_true",
        help="Reset all interaction preferences for this project",
    )
    prefs.add_argument(
        "--store",
        dest="memory_store_path",
        type=Path,
        default=None,
        help="Override local preference store file path",
    )
    prefs.add_argument("--json", dest="memory_json", action="store_true", help="Emit JSON output")

    rec = verbs.add_parser(
        "recall",
        help="Run permission-filtered budgeted recall for a project (local)",
    )
    rec.add_argument("--project", dest="memory_project", default=None, help="Project namespace ID")
    rec.add_argument("--query", dest="recall_query", default="", help="Task or keyword query for recall ranking")
    rec.add_argument(
        "--budget-tokens",
        dest="budget_tokens",
        type=_non_negative_int,
        default=512,
        help="Maximum token budget for recalled entries",
    )
    rec.add_argument(
        "--budget-bytes",
        dest="budget_bytes",
        type=_non_negative_int,
        default=None,
        help="Maximum UTF-8 byte budget for recalled entries",
    )
    rec.add_argument(
        "--source",
        dest="recall_sources",
        action="append",
        default=[],
        help="Permitted recall source ID (repeatable; defaults to owner and local)",
    )
    rec.add_argument(
        "--tag",
        dest="recall_tags",
        action="append",
        default=[],
        help="Additional task tag for deterministic recall ranking (repeatable)",
    )
    rec.add_argument(
        "--version-tag",
        dest="recall_version_tag",
        default="",
        help="Version tag for exact-version ranking match",
    )
    rec.add_argument(
        "--store",
        dest="memory_store_path",
        type=Path,
        default=None,
        help="Override local budgeted recall store file path",
    )
    rec.add_argument("--json", dest="memory_json", action="store_true", help="Emit JSON output")

    fgt = verbs.add_parser(
        "forget",
        help="Purge optional recall content from disk while preserving audit receipt metadata",
    )
    fgt.add_argument("entry_id", help="Recall entry ID to forget optional content for")
    fgt.add_argument("--project", dest="memory_project", default=None, help="Verify entry belongs to this project ID")
    fgt.add_argument(
        "--store",
        dest="memory_store_path",
        type=Path,
        default=None,
        help="Override local budgeted recall store file path",
    )
    fgt.add_argument("--json", dest="memory_json", action="store_true", help="Emit JSON output")


def _run_memory_preferences(args: dict[str, Any], *, workspace: Path) -> int:
    from .interaction_preferences import (
        ALLOWED_PREFERENCE_DOMAINS,
        PREFERENCE_STORE_SCHEMA,
        PreferenceAuthorityForbiddenError,
        PreferenceError,
        preferences_path,
        validate_preference_key_value,
    )
    from .memory_command import interaction_settings
    from .memory_labels import disagreement_row, source_label
    from .preference_migration import open_preferences, open_store, standing_disagreements

    project_id = _resolve_memory_project_id(args.get("memory_project"), workspace)
    assignments: list[str] = list(args.get("pref_set") or [])
    do_reset = bool(args.get("pref_reset"))
    if do_reset and assignments:
        raise _cli_input_error("conflicting_options", "Cannot combine --reset and --set in the same command.")

    parsed_pairs: list[tuple[str, str]] = []
    for raw_item in assignments:
        if "=" not in raw_item:
            raise _cli_input_error(
                "invalid_preference_assignment",
                f"Expected KEY=VALUE for --set, got {_redact_text(raw_item)!r}.",
            )
        raw_key, _, raw_val = raw_item.partition("=")
        try:
            key, val = validate_preference_key_value(raw_key, raw_val)
        except PreferenceAuthorityForbiddenError as error:
            allowed_keys = ", ".join(sorted(ALLOWED_PREFERENCE_DOMAINS))
            raise _cli_input_error(
                error.code,
                _redact_text(error.detail),
                hint=f"Only interaction preference keys are allowed ({allowed_keys}).",
                ids={"key": _redact_text(error.key)},
            ) from error
        except PreferenceError as error:
            raise _cli_input_error(error.code, _redact_text(error.detail)) from error
        parsed_pairs.append((key, val))

    store_path = Path(args["memory_store_path"]) if args.get("memory_store_path") is not None else (
        preferences_path()
    )
    clean_reason = _redact_text(str(args.get("pref_reason") or ""))
    layer = str(args.get("pref_layer") or "project_setting")

    try:
        # Another project's name says nothing about where its side-angel files are.
        own = args.get("memory_store_path") is None and args.get("memory_project") is None
        store = open_preferences(workspace, state=args.get("state")) if own else open_store(store_path)
        applied = []
        if do_reset:
            applied.append(
                store.reset_project(project_id, reason=clean_reason or "CLI reset project preferences")
            )
        for key, val in parsed_pairs:
            applied.append(store.set_preference(project_id, key, val, layer=layer, reason=clean_reason))
        resolved = store.resolve_all(project_id)
        history_entries = store.history(project_id)
        disagreements = standing_disagreements(store, project_id)
        interactions = interaction_settings(store, project_id)
    except PreferenceAuthorityForbiddenError as error:
        raise _cli_input_error(
            error.code,
            _redact_text(error.detail),
            ids={"key": _redact_text(error.key)},
        ) from error
    except PreferenceError as error:
        raise _cli_input_error(error.code, _redact_text(error.detail)) from error

    payload = _redact_payload(
        {
            "schema": PREFERENCE_STORE_SCHEMA,
            "project_id": project_id,
            "store_path": str(store_path),
            "effective": {k: resolved[k].to_dict() for k in sorted(resolved)},
            "interactions": [item.to_dict() for item in interactions],
            "disagreements": [item.to_dict() for item in disagreements],
            "values": {k: resolved[k].value for k in sorted(resolved)},
            "revisions_applied": [rev.to_dict() for rev in applied],
            "revision_count": len(history_entries),
            "redacted": True,
        }
    )
    if args.get("memory_json"):
        print(json.dumps(payload, indent=2))
    else:
        print_text(f"Interaction preferences (project={payload['project_id']}):")
        for key, row in sorted(resolved.items()):
            why = _redact_text(row.reason)
            print_text(f"  {key}: {row.value} ({row.scope.value} scope, {source_label(row)}, rev={row.revision}, {why})")
        for scoped in interactions:
            print_text(f"  interaction {scoped.session[:12]}: {', '.join(f'{k}={v}' for k, v in scoped.settings.items())}")
        for item in disagreements:
            print_text(f"  0.0.6: {disagreement_row(item)}")
    return 0


def _run_memory_recall(args: dict[str, Any], *, workspace: Path) -> int:
    from .budgeted_recall import RECALL_STORE_SCHEMA, BudgetedRecallStore, RecallError

    project_id = _resolve_memory_project_id(args.get("memory_project"), workspace)
    store_path = Path(args["memory_store_path"]) if args.get("memory_store_path") is not None else (
        _synth_code_home() / "budgeted-recall.json"
    )
    query_text = str(args.get("recall_query") or "").strip()
    task_id = query_text or "default"
    query_tokens = [tok for tok in re.findall(r"[A-Za-z0-9_-]+", query_text.lower()) if len(tok) >= 2]
    explicit_tags = [str(tag).strip() for tag in (args.get("recall_tags") or []) if str(tag).strip()]
    task_tags = tuple(dict.fromkeys([*explicit_tags, *query_tokens]))
    raw_sources = [str(src).strip() for src in (args.get("recall_sources") or []) if str(src).strip()]
    permitted_sources = tuple(dict.fromkeys(raw_sources)) if raw_sources else _DEFAULT_RECALL_SOURCES
    max_tokens = int(args["budget_tokens"])
    max_bytes = int(args["budget_bytes"]) if args.get("budget_bytes") is not None else max_tokens * 4
    version_tag = str(args.get("recall_version_tag") or "").strip()

    try:
        store = BudgetedRecallStore(store_path)
        selection = store.select(
            workspace_id=project_id,
            task_id=task_id,
            permitted_sources=permitted_sources,
            max_bytes=max_bytes,
            max_tokens=max_tokens,
            task_tags=task_tags,
            version_tag=version_tag,
        )
        opted_in = store.is_workspace_opted_in(project_id)
    except RecallError as error:
        raise _cli_input_error(error.code, _redact_text(error.detail)) from error

    payload = _redact_payload(
        {
            "schema": RECALL_STORE_SCHEMA,
            "project_id": project_id,
            "store_path": str(store_path),
            "query": query_text,
            "workspace_opt_in": opted_in,
            "permitted_sources": sorted(set(permitted_sources)),
            "budget_tokens": max_tokens,
            "budget_bytes": max_bytes,
            **selection.to_dict(),
            "redacted": True,
        }
    )
    if args.get("memory_json"):
        print(json.dumps(payload, indent=2))
    else:
        if not payload["workspace_opt_in"]:
            print_text(f"Budgeted recall disabled for project {payload['project_id']} (workspace opt-in is off).")
        elif not payload["selected"]:
            print_text(
                f"No matching recall entries for project {payload['project_id']} "
                f"(omitted={payload['omitted_count']})."
            )
        else:
            print_text(
                f"Budgeted recall (project={payload['project_id']}, "
                f"tokens={payload['tokens_used']}/{payload['budget_tokens']}, "
                f"bytes={payload['bytes_used']}/{payload['budget_bytes']}, "
                f"omitted={payload['omitted_count']}):"
            )
            for item in payload["selected"]:
                print_text(
                    f"  [{item['kind']}] {item['entry_id']}: {item['summary']} "
                    f"(receipt={item['audit_receipt_id']})"
                )
    return 0


def _run_memory_forget(args: dict[str, Any], *, workspace: Path) -> int:
    from .budgeted_recall import RECALL_STORE_SCHEMA, BudgetedRecallStore, RecallError

    entry_id = str(args["entry_id"]).strip()
    if not entry_id or "\x00" in args["entry_id"]:
        raise _cli_input_error("invalid_entry_id", "Recall entry ID must be a non-empty string.")
    explicit_project = args.get("memory_project")
    project_filter = (
        _resolve_memory_project_id(explicit_project, workspace) if explicit_project is not None else None
    )
    store_path = Path(args["memory_store_path"]) if args.get("memory_store_path") is not None else (
        _synth_code_home() / "budgeted-recall.json"
    )

    try:
        store = BudgetedRecallStore(store_path)
        existing = store.get_entry(entry_id)
        if existing is None:
            raise _cli_input_error(
                "entry_not_found",
                f"Recall entry {_redact_text(entry_id)!r} was not found.",
                ids={"entry_id": _redact_text(entry_id)},
            )
        if project_filter is not None and existing.workspace_id != project_filter:
            raise _cli_input_error(
                "entry_project_mismatch",
                f"Recall entry {_redact_text(entry_id)!r} does not belong to project {_redact_text(project_filter)!r}.",
                ids={"entry_id": _redact_text(entry_id), "project_id": _redact_text(project_filter)},
            )
        forgotten = store.forget_optional(entry_id)
    except RecallError as error:
        raise _cli_input_error(error.code, _redact_text(error.detail)) from error

    payload = _redact_payload(
        {
            "schema": RECALL_STORE_SCHEMA,
            "action": "forget_optional",
            "entry_id": forgotten.entry_id,
            "project_id": forgotten.workspace_id,
            "status": forgotten.status,
            "audit_receipt_id": forgotten.audit_receipt_id,
            "evidence_ref": forgotten.evidence_ref,
            "optional_content_purged": forgotten.optional_content is None and forgotten.summary == "",
            "store_path": str(store_path),
            "redacted": True,
        }
    )
    if args.get("memory_json"):
        print(json.dumps(payload, indent=2))
    else:
        print_text(
            f"Forgotten optional content for entry {payload['entry_id']} "
            f"(project={payload['project_id']}, receipt={payload['audit_receipt_id']})."
        )
    return 0


def _run_memory_preferences_or_recall(args: dict[str, Any], *, workspace: Path) -> int:
    require_feature(Feature.MEMORY)
    verb = args.get("memory_verb")
    if verb == "preferences":
        return _run_memory_preferences(args, workspace=workspace)
    if verb == "recall":
        return _run_memory_recall(args, workspace=workspace)
    if verb == "forget":
        return _run_memory_forget(args, workspace=workspace)
    raise _cli_input_error("unknown_memory_action", f"Unsupported memory action: {verb!r}.")


def _add_surfaces_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="surfaces_action", required=True)

    p_list = sub.add_parser("list", help="List surfaces or emit host projection")
    p_list.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_list.add_argument("--host", dest="surfaces_host", choices=("mac-pill", "tui"), default=None, help="Project surfaces for a host adapter")
    p_list.add_argument("--include-retired", dest="surfaces_include_retired", action="store_true", help="Include retired surfaces")
    p_list.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_show = sub.add_parser("show", help="Show a surface in the store")
    p_show.add_argument("surface_id", help="Stable semantic surface identifier")
    p_show.add_argument("--placement", dest="surfaces_placement", default=None, help="Placement hint (beside_pill, floating, split, rex_layer)")
    p_show.add_argument("--host", dest="surfaces_active_host", default=None, help="Target host adapter identifier")
    p_show.add_argument("--user-typing", dest="surfaces_user_typing", action="store_true", help="Defer and badge chip while user is typing")
    p_show.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_show.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_hide = sub.add_parser("hide", help="Hide a surface warm without losing state")
    p_hide.add_argument("surface_id", help="Stable semantic surface identifier")
    p_hide.add_argument("--minimized", dest="surfaces_minimized", action="store_true", help="Mark visibility as minimized instead of hidden_warm")
    p_hide.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_hide.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_hide_all = sub.add_parser("hide-all", help="Hide all visible surfaces warm")
    p_hide_all.add_argument("--keep-pinned", dest="surfaces_keep_pinned", action="store_true", help="Keep pinned surfaces visible")
    p_hide_all.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_hide_all.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_scene = sub.add_parser("scene", help="Apply or roll back a named surface scene")
    p_scene.add_argument("scene_name", help="Named scene preset to apply or roll back")
    p_scene.add_argument("--lua", dest="surfaces_lua", type=Path, default=None, help="Optional Lua orchestration script declaring the scene")
    p_scene.add_argument("--show", dest="surfaces_scene_show", action="append", default=None, help="Surface ID to show (repeatable)")
    p_scene.add_argument("--warm-hidden", dest="surfaces_scene_hidden", action="append", default=None, help="Surface ID to keep warm-hidden (repeatable)")
    p_scene.add_argument("--rollback", dest="surfaces_scene_rollback", action="store_true", help="Roll back a previously applied scene checkpoint")
    p_scene.add_argument("--user-typing", dest="surfaces_user_typing", action="store_true", help="Defer and badge chips while user is typing")
    p_scene.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_scene.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_lua = sub.add_parser("lua-check", help="Validate Lua syntax and preview sandboxed dry-run")
    p_lua.add_argument("script", type=Path, help="Path to Lua orchestration script")
    p_lua.add_argument("--event", dest="surfaces_event", default=None, help="Event type to preview (local or mcp:<server>/<event>)")
    p_lua.add_argument("--payload", dest="surfaces_payload", default=None, help="JSON object payload for the preview event")
    p_lua.add_argument("--dry-run", dest="surfaces_dry_run", action="store_true", help="Run sandboxed dry-run preview without mutating state")
    p_lua.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Optional SurfaceGraph store for read-only preview context")
    p_lua.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")

    p_shot = sub.add_parser("screenshot", help="Capture a 0600 PNG status screenshot for one surface or all surfaces")
    p_shot.add_argument("surface_id", nargs="?", default=None, help="Surface ID to capture (omit or pass --overview for grid overview)")
    p_shot.add_argument("--overview", dest="surfaces_overview", action="store_true", help="Capture a multiplexer overview grid PNG of all surfaces")
    p_shot.add_argument("--out", dest="surfaces_out", type=Path, default=None, help="Destination file path (or directory) for the 0600 PNG screenshot")
    p_shot.add_argument("--include-retired", dest="surfaces_include_retired", action="store_true", help="Include retired surfaces in overview screenshots")
    p_shot.add_argument("--store", dest="surfaces_store", type=Path, default=None, help="Path to SurfaceGraph JSON store")
    p_shot.add_argument("--json", dest="surfaces_json", action="store_true", help="Emit JSON output")


def _customer_api_key_present() -> bool:
    return any(
        bool(os.environ.get(name, "").strip())
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY")
    )


def _observe_local_experimental_catalog(workspace: Path | None = None, *, state: Path | None = None, run: str | None = None):
    """The list `/experimental` shows, read from this project's saved grants without a session."""
    from .readiness_snapshot import (
        HillclimbGepaProbe,
        LocalIndexProbe,
        build_experimental_catalog,
    )

    hillclimb_enabled, local_index = False, LocalIndexProbe(opt_in_enabled=False, installed=False)
    # A build without the companion keeps no record of an owner's grant, so neither can be on.
    if feature_available(Feature.SIDE_AGENTS_MCP):
        from .companion import index_setup
        from .companion.catalog import project_catalog
        from .companion.storage import AtRest, Local
        from .plugin_registry import RegistryContext
        from .session_command import session_command

        root = _resolve_workspace(workspace or Path.cwd())
        saved = AtRest(state=(state or _session_attr("state_for")(root)).expanduser().resolve(), run=run or "main")
        local = Local(saved, root)
        context = RegistryContext(workspace=root, state_dir=saved.state, local=local)
        listed = {item["id"]: item for item in project_catalog(context, experimental=True)["integrations"]}
        hillclimb_enabled, index = listed["hillclimb"]["enabled"], listed["local-index"]
        source = root / str(local.get("index").get("path", "")) if index["enabled"] else None
        local_index = LocalIndexProbe(
            opt_in_enabled=index["enabled"],
            installed=index["present"],
            python_available=True,
            snapshot_present=source is not None and source.exists(),
            snapshot_readable=source is not None and os.access(source, os.R_OK),
            preview_command=session_command(saved, root, "side-angel", "index-preview"),
            enable_command=session_command(saved, root, "side-angel", "index-enable"),
            result_files=None if index["enabled"] else tuple(s.path for s in index_setup.find(root).sources),
        )
    gepa_ai_available = find_spec("synth_code_plugins.gepa_ai") is not None
    return build_experimental_catalog(
        experiments_enabled=hillclimb_enabled or local_index.opt_in_enabled,
        gepa_ai_available=gepa_ai_available,
        gepa_ai_enabled=gepa_ai_available,
        hillclimb=HillclimbGepaProbe(
            opt_in_enabled=hillclimb_enabled,
            installed=find_spec("synth_code_plugins.hillclimb") is not None,
            docker_available=_which("docker") is not None,
            python_available=True,
            python_version_compatible=sys.version_info >= (3, 11),
            customer_api_key_present=_customer_api_key_present(),
        ),
        local_index=local_index,
    )


def _observe_saved_sign_in(path: Path):
    """Observe only the current origin's OAuth record. Never refresh it or infer a grant."""
    from .readiness_snapshot import build_account_route_readiness
    from .synth_authority import AuthorityRefused, SynthAuthority, sdk_error

    unavailable = build_account_route_readiness(
        stale_or_unavailable=True,
        reason="Local sign-in could not be checked.",
    )
    if path.is_symlink() or not path.is_file():
        return unavailable
    try:
        synth_error = sdk_error("readiness")
    except SynthExtraMissing:
        return unavailable
    try:
        authority = SynthAuthority.for_build()
        if authority.token_path() != path:
            return unavailable
        record = authority.read_tokens().get(authority.api_base)
    except (AuthorityRefused, OSError, ValueError, synth_error):
        return unavailable
    if record is None:
        return build_account_route_readiness()
    return build_account_route_readiness(
        credential_present=True,
        stale_or_unavailable=True,
        reason="Local sign-in detected. Account status is unverified.",
    )


def _observe_local_account_route():
    from .edition import beta_env
    from .readiness_snapshot import build_account_route_readiness, scrub_secret_text
    from .synth_authority import default_credential_file

    candidates: list[Path] = []
    explicit_auth = beta_env("SYNTH_AUTH_FILE")
    override = None
    if explicit_auth and explicit_auth.strip():
        override = Path(explicit_auth).expanduser()
        if override.is_symlink():
            return _observe_saved_sign_in(override)
        candidates.append(override)
    else:
        primary = default_credential_file()
        if primary.exists() or primary.is_symlink():
            return _observe_saved_sign_in(primary)
    candidates.extend([
        _synth_code_home() / "auth.json",
        Path.home() / ".synth-ai" / "auth.json",
    ])
    for auth_path in candidates:
        if not auth_path.is_file():
            continue
        try:
            parsed = json.loads(auth_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return build_account_route_readiness(
                configured_route="synth_account",
                credential_present=False,
                stale_or_unavailable=True,
                reason="Local auth file could not be parsed.",
            )
        if isinstance(parsed, Mapping) and any(
            parsed.get(k) for k in ("access_token", "token", "api_key", "account_id", "email", "org_id")
        ):
            raw_principal = parsed.get("email") or parsed.get("account_id") or parsed.get("org_id")
            principal = scrub_secret_text(str(raw_principal)) if isinstance(raw_principal, str) and raw_principal.strip() else None
            raw_plan = parsed.get("plan")
            plan = scrub_secret_text(str(raw_plan)) if isinstance(raw_plan, str) and raw_plan.strip() else None
            return build_account_route_readiness(
                configured_route="synth_account",
                credential_present=True,
                verified_principal=principal,
                plan=plan,
                stale_or_unavailable=True,
                reason="Local credential detected; live account verification skipped in observational CLI mode.",
            )
        if auth_path == override:
            # A beta override can also point to the SDK's per-origin store.
            return _observe_saved_sign_in(auth_path)
    return build_account_route_readiness(
        configured_route="synth_account",
        credential_present=False,
    )


def _read_private_json_readonly(path: Path) -> Mapping[str, Any] | None:
    """Read a regular non-symlink JSON object without creating files or directories."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _observe_side_agents_binding(
    *,
    workspace: Path | None = None,
    state: Path | None = None,
    run: str | None = None,
) -> tuple[Mapping[str, Any] | None, int | None, int | None]:
    """Read-only observation of persisted side-agents-mcp bind receipt & spend-cap ledger.

    Returns ``(receipt_dict, generation, remaining_cap_micros)`` or ``(None, None, None)``.
    Never creates directories, locks, sockets, or SQLite files.
    """
    candidates: list[Path] = []
    if state is not None:
        candidates.append(Path(state).expanduser().resolve())
    elif workspace is not None:
        try:
            candidates.append(_session_attr("state_for")(Path(workspace).expanduser().resolve()))
        except OSError:
            pass

    resolved_workspace = (
        str(Path(workspace).expanduser().resolve()) if workspace is not None else None
    )
    selected_path: Path | None = None
    selected_receipt: Mapping[str, Any] | None = None

    for state_root in candidates:
        mcp_root = state_root / "side-agents-mcp"
        if mcp_root.is_symlink() or not mcp_root.is_dir():
            continue
        if isinstance(run, str) and run.strip() and run != "main":
            import hashlib

            run_key = hashlib.sha256(run.encode("utf-8")).hexdigest()
            direct = mcp_root / run_key / "side_agents_bind_receipt.json"
            parsed = _read_private_json_readonly(direct)
            if parsed is not None:
                selected_path = direct
                selected_receipt = parsed
                break
            continue

        matched: list[tuple[str, Path, Mapping[str, Any]]] = []
        fallback: list[tuple[str, Path, Mapping[str, Any]]] = []
        try:
            entries = sorted(mcp_root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            receipt_path = entry / "side_agents_bind_receipt.json"
            parsed = _read_private_json_readonly(receipt_path)
            if parsed is None:
                continue
            sort_ts = str(parsed.get("revoked_at") or parsed.get("bound_at") or "")
            if resolved_workspace and str(parsed.get("workspace") or "") == resolved_workspace:
                matched.append((sort_ts, receipt_path, parsed))
            else:
                fallback.append((sort_ts, receipt_path, parsed))
        pool = matched or fallback
        if pool:
            _, selected_path, selected_receipt = max(pool, key=lambda item: item[0])
            break

    if selected_receipt is None or selected_path is None:
        return None, None, None

    generation = 1
    cap_raw = selected_receipt.get("spend_cap_usd_micros")
    remaining: int | None = cap_raw if type(cap_raw) is int and cap_raw >= 0 else None

    ledger = _read_private_json_readonly(selected_path.parent / "advisor_spend_cap.json")
    if ledger is not None:
        ledger_gen = ledger.get("generation")
        if type(ledger_gen) is int and ledger_gen >= 1:
            generation = ledger_gen
        ledger_cap = ledger.get("spend_cap_usd_micros")
        if type(ledger_cap) is int and ledger_cap >= 0:
            settled = 0
            reserved = 0
            raw_steps = ledger.get("steps")
            if isinstance(raw_steps, list):
                for step in raw_steps:
                    if not isinstance(step, Mapping):
                        continue
                    step_status = step.get("status")
                    if step_status == "settled":
                        amt = step.get("settled_micros")
                        if type(amt) is int and amt >= 0:
                            settled += amt
                    elif step_status == "reserved":
                        amt = step.get("reserved_micros")
                        if type(amt) is int and amt >= 0:
                            reserved += amt
                    elif step_status == "unresolved":
                        res_amt = step.get("reserved_micros")
                        set_amt = step.get("settled_micros")
                        res_val = res_amt if type(res_amt) is int and res_amt >= 0 else 0
                        set_val = set_amt if type(set_amt) is int and set_amt >= 0 else 0
                        reserved += max(res_val, set_val)
            cap_remaining = ledger_cap - settled - reserved
            envelope = ledger.get("overall_envelope_micros")
            if type(envelope) is int and envelope >= 0:
                cap_remaining = min(cap_remaining, envelope - settled - reserved)
            remaining = max(0, cap_remaining)

    return selected_receipt, generation, remaining


def _observe_local_external_host(
    *,
    workspace: Path | None = None,
    state: Path | None = None,
    run: str | None = None,
):
    from .readiness_snapshot import build_external_host_readiness, scrub_secret_text

    state_path = _synth_code_home() / "integrations.json"
    if state_path.is_file():
        parsed = _read_private_json_readonly(state_path)
        if isinstance(parsed, Mapping):
            integrations = parsed.get("integrations")
            codex_entry = integrations.get("codex") if isinstance(integrations, Mapping) else None
            if isinstance(codex_entry, Mapping):
                status_val = str(codex_entry.get("status") or "")
                registered = status_val in {"installed", "enabled", "registered", "active", "ready"}
                generation = codex_entry.get("generation")
                gen_int = generation if type(generation) is int and generation >= 0 else 0
                return build_external_host_readiness(
                    host_kind="codex",
                    registered=registered,
                    binding_active=registered and gen_int > 0,
                    generation=gen_int,
                    revoked=status_val == "revoked",
                )

    receipt, generation, _ = _observe_side_agents_binding(
        workspace=workspace,
        state=state,
        run=run,
    )
    if receipt is not None:
        raw_host = receipt.get("host")
        host_kind = (
            scrub_secret_text(str(raw_host)).strip()
            if isinstance(raw_host, str) and raw_host.strip()
            else "codex"
        )
        if not host_kind or "[REDACTED]" in host_kind:
            host_kind = "codex"
        status_val = str(receipt.get("status") or "")
        revoked = status_val == "revoked"
        active = status_val == "active"
        return build_external_host_readiness(
            host_kind=host_kind,
            registered=True,
            binding_active=active,
            generation=generation or 1,
            revoked=revoked,
        )

    return build_external_host_readiness(host_kind="codex")


def _observe_local_readiness_snapshot(
    workspace: Path | None = None,
    *,
    state: Path | None = None,
    run: str | None = None,
):
    from .readiness_snapshot import (
        MicrophonePermission,
        build_advisor_funding_readiness,
        build_local_speech_readiness,
        build_optimizer_launch_readiness,
        build_rex_integration_readiness,
        observe_readiness_snapshot,
    )

    catalog = _observe_local_experimental_catalog(workspace, state=state, run=run)
    account_route = _observe_local_account_route()
    binding_receipt, _, remaining_cap_micros = _observe_side_agents_binding(
        workspace=workspace,
        state=state,
        run=run,
    )
    binding_revoked = (
        binding_receipt is not None and str(binding_receipt.get("status") or "") == "revoked"
    )
    advisor_funding = build_advisor_funding_readiness(
        account_route,
        remaining_cap_micros=0 if binding_revoked else remaining_cap_micros,
        revoked=binding_revoked,
    )
    optimizer_launch = build_optimizer_launch_readiness(
        customer_api_key_present=_customer_api_key_present(),
        docker_available=_which("docker") is not None,
        launch_consent_granted=False,
    )
    external_host = _observe_local_external_host(
        workspace=workspace,
        state=state,
        run=run,
    )
    on_device_speech = sys.platform == "darwin"
    local_speech = build_local_speech_readiness(
        on_device_supported=on_device_speech,
        microphone_permission=(
            MicrophonePermission.NOT_DETERMINED
            if on_device_speech
            else MicrophonePermission.UNSUPPORTED
        ),
    )
    rex_integration = build_rex_integration_readiness(
        installed=_which("rex") is not None,
    )
    return observe_readiness_snapshot(
        account_route=account_route,
        advisor_funding=advisor_funding,
        optimizer_launch=optimizer_launch,
        external_host=external_host,
        local_speech=local_speech,
        rex_integration=rex_integration,
        plugins=catalog.plugin_readiness_entries(),
    )


def _add_glyph_recipe_arguments(parser) -> None:
    commands = parser.add_subparsers(dest="recipe_action", required=True)
    for action in ("schema", "preview", "save", "reopen"):
        command = commands.add_parser(action)
        command.add_argument("recording", type=Path)
        command.add_argument("--cursor", type=int, required=action != "reopen")
        if action == "schema":
            command.add_argument("--source-path", default="rows")
            continue
        command.add_argument("--view", type=Path, required=True)
        command.add_argument("--select")
        command.add_argument("--width", type=int, action="append")
        command.add_argument("--surface", default="shell")
        if action != "save":
            command.add_argument("--plain", action="store_true")
        if action == "save":
            command.add_argument("--question", required=True)
            command.add_argument("--output", type=Path, required=True)
            command.add_argument("--previous", type=Path)
        elif action == "reopen":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--transfer", action="store_true")
            mode.add_argument("--finding", type=Path)


def main(*, launcher=None):
    try:
        return _main(launcher=launcher)
    except _cli_refusal_attr("CliInputError") as refusal:
        if refusal.plain:
            print_text(refusal.plain_text(), file=sys.stderr)
        else:
            _print_error(refusal.payload())
        raise SystemExit(refusal.exit_code) from refusal
    except EditionUnavailable as refusal:
        error = {"code": refusal.code, "feature": refusal.feature.value, "detail": str(refusal)}
        _print_error(error)
        raise SystemExit(2) from refusal
    except AutoApproveUnavailable as refusal:
        error = {"code": refusal.code, "stage": refusal.stage, "detail": str(refusal)}
        _print_error(error)
        raise SystemExit(2) from refusal
    except (RuntimeUnreachable, RuntimeDisconnected) as refusal:
        _print_error(refusal.payload())
        raise SystemExit(2) from refusal
    except Rejected as refusal:
        detail = refusal.refusal or refusal.fault
        if isinstance(detail, dict):
            error = {
                "service": "synth-code-runtime",
                "stage": "cli",
                **detail,
                "code": str(detail.get("code") or str(refusal) or "engine_refused"),
            }
        else:
            error = {
                "code": str(refusal) or "engine_refused",
                "service": "synth-code-runtime",
                "stage": "cli",
                "detail": str(refusal),
            }
        if error["code"] in {"open_delegated_node_required", "invalid_request"}:
            error.setdefault("supported_models", ["inkling-2-mini"])
            error.setdefault(
                "hint",
                "Use a supported role/model (for example `synth-code ask core ...` with `inkling-2-mini`).",
            )
        _print_error(error)
        raise SystemExit(2) from refusal
    except SynthExtraMissing as refusal:
        _print_error(refusal.payload())
        raise SystemExit(2) from refusal
    except Exception as failure:
        # InstallRefused can also escape install_generation before installer loads.
        inst = globals().get("installer") or sys.modules.get("synth_code.install_errors")
        if isinstance(failure, getattr(inst, "InstallRefused", ())):
            inst.print_refusal(failure)
            raise SystemExit(2) from failure
        rt = globals().get("runtimes") or sys.modules.get("synth_code.runtimes")
        if isinstance(failure, getattr(rt, "RuntimeControlRefused", ())):
            _print_error(failure.payload())
            raise SystemExit(2) from failure
        appr = globals().get("approvals") or sys.modules.get("synth_code.approvals")
        if isinstance(failure, getattr(appr, "ApprovalsUnavailable", ())):
            cause = failure.cause
            error = (cause.payload() if isinstance(cause, RuntimeUnreachable)
                     else {"code": failure.code, "detail": str(failure)})
            _print_error(error)
            raise SystemExit(2) from failure
        view_mod = sys.modules.get("synth_code.view")
        if isinstance(failure, getattr(view_mod, "TerminalRequiredError", ())):
            _print_error(failure.payload())
            raise SystemExit(2) from failure
        from .native import NativeRuntimeRefused

        if isinstance(failure, NativeRuntimeRefused):
            _print_error(failure.payload())
            raise SystemExit(2) from failure
        # grading.py is beta-only; a GradingRefused can exist only once it is loaded.
        grading = sys.modules.get("synth_code.grading")
        if grading is not None and isinstance(failure, grading.GradingRefused):
            _print_error(failure.payload())
            raise SystemExit(2) from failure
        # freeze.py is beta-only too (freeze-policies, verifier-dispatch, compare-policies).
        freeze = sys.modules.get("synth_code.freeze")
        if freeze is not None and isinstance(failure, freeze.FreezeRefused):
            _print_error(failure.payload())
            raise SystemExit(2) from failure
        accounts = sys.modules.get("synth_code.core_accounts")
        if accounts is not None and isinstance(failure, accounts.SignInRequired):
            _print_error(_cli_input_error(failure.code, "Sign in first. Nothing was started or sent.",
                                      hint="Run `synth-code login`.").payload())
            raise SystemExit(2) from failure
        from .account_refusal import account_refusal

        refusal = account_refusal(failure)
        if refusal is not None:
            _print_error(refusal)
            raise SystemExit(2) from failure
        if isinstance(failure, PermissionError):
            error = {
                "code": "permission_denied",
                "service": "synth-code-cli",
                "stage": "cli",
                "path": str(failure.filename) if failure.filename else None,
                "detail": f"Permission denied: {failure.filename or failure.strerror or failure}",
            }
            _print_error(error)
            raise SystemExit(2) from failure
        report_id, log_path = _write_crash_report(failure)
        error = {
            "code": "internal_error",
            "service": "synth-code-cli",
            "stage": "cli",
            "report_id": report_id,
            "log_path": str(log_path),
            "exception_type": type(failure).__name__,
            "detail": _redact_text(_crash_line(failure)),
            "hint": f"Report · {log_path}",
        }
        _print_error(error)
        raise SystemExit(1) from failure


class _RexResumeRun(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        from .rex_protocol import decode_resume_run

        try:
            run = decode_resume_run(values)
        except ValueError as error:
            raise argparse.ArgumentError(self, "invalid encoded run label") from error
        setattr(namespace, self.dest, run)


def _global_options() -> argparse.ArgumentParser:
    """Top-level options that take a value, shared by the parser and the command probe."""
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument("--state", type=Path)
    options.add_argument("--workspace", type=Path)
    runs = options.add_mutually_exclusive_group()
    runs.add_argument("--run", default="main")
    runs.add_argument("--rex-run-hex", dest="run", nargs=2, action=_RexResumeRun,
                      default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    options.add_argument("--wire-version", dest="version", type=int, default=2)
    options.add_argument("--resume", dest="resume_view", metavar="THREAD",
                         help="Open a thread of this workspace again, by its id")
    options.add_argument("--viewer-key", type=Path)
    options.add_argument("--offline", action="store_true", help="Disable network commands and launch new runtimes offline")
    # The Mac app starts sessions and its terminal with it: no release check here, and the session keeps its network.
    options.add_argument("--local-client", action="store_true", help=argparse.SUPPRESS)
    options.add_argument("--profile", dest="profile_override", type=Path, default=None, help="Profile JSON path override")
    options.add_argument("--rex-server", dest="rex_server", default=None, help="Explicit isolated unix:// Rex endpoint")
    options.add_argument("--ui-trace", type=Path, help=argparse.SUPPRESS)
    return options


def _omitted_commands() -> frozenset[str]:
    # Several commands share one feature. Probe it once per invocation, never across launches.
    missing = {feature for feature in dict.fromkeys(FEATURE_COMMANDS.values()) if not feature_available(feature)}
    return frozenset(name for name, feature in FEATURE_COMMANDS.items() if feature in missing)


def _refuse_omitted_command(argv, omitted) -> tuple[str | None, str | None]:
    """Refuse typed when the command names a feature this edition omits.

    Runs before the full parser, which does not register omitted commands, and before
    any import of the feature's modules.
    """
    probe = _global_options()
    probe.add_argument("op", nargs="?")
    probe.add_argument("verb", nargs="?")
    parsed = probe.parse_known_args(argv)[0]
    if parsed.op in omitted:
        raise EditionUnavailable(FEATURE_COMMANDS[parsed.op])
    if parsed.op == "skill":
        require_skill_action(parsed.verb)
    if parsed.op == "job":
        require_job_action(parsed.verb)
    if parsed.op == "rex-view":
        require_rex_view_action(parsed.verb)
    return parsed.op, parsed.verb


def add_login_parser(subs: Any) -> argparse.ArgumentParser:
    """Register ``synth-code login`` and its options on ``subs``.

    Spending and lease options stay for internal scripts but are hidden from public
    help (SYN-6702); a plain ``synth-code login`` is the public sign-in.
    """
    login = subs.add_parser("login")
    login.add_argument("--device", action="store_true")
    login.add_argument(
        "--json", action="store_true", help="Print the full account receipt as JSON"
    )
    login.add_argument(
        "--with-inkling",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    login.add_argument(
        "--account-only",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    if feature_available(Feature.INDEX_TOOLS):
        login.add_argument(
            "--with-index",
            action="store_true",
            help="Request Index read and search access",
        )
    login.add_argument("--ceiling-micros", type=int, help=argparse.SUPPRESS)
    login.add_argument(
        "--allow-paid",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    login.add_argument(
        "--renew",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return login


def login_lifecycle_options(args: Mapping[str, Any]) -> dict[str, Any]:
    """``account.lifecycle("login")`` options for parsed ``synth-code login`` arguments.

    A plain login enrolls Inkling like ``/login synth`` (SYN-6699); only ``--account-only``
    skips enrollment and revokes an existing lease.
    """
    return {
        "device": args["device"],
        "account_only": args["account_only"],
        "ceiling_micros": args["ceiling_micros"],
        "allow_paid": args["allow_paid"],
        "renew": args["renew"],
        "with_index": args.get("with_index", False),
    }


def _add_serve_mcp_arguments(parser: argparse.ArgumentParser) -> None:
    """Register flags for ``synth-code serve-mcp``."""
    parser.add_argument(
        "--role",
        dest="roles",
        action="append",
        choices=("advisor", "manager", "visualizer"),
        help="Enable a side role. Repeat for multiple roles. Default is Advisor.",
    )
    parser.add_argument("--provider", choices=("synth", "codex"), default="synth")
    parser.add_argument("--structured-verifier", action="store_true", help="Expose structured draft verification")
    parser.add_argument(
        "--advisor-profile",
        choices=("evidence", "taste"),
        default="evidence",
        help="Advisor's prompt, tools and wakes",
    )
    parser.add_argument("--inference-grant", type=Path, default=None, help="Scoped grant file for side agents")
    parser.add_argument("--confined", action="store_true", help="Run the reviewers in a sandbox of their own")
    if feature_available(Feature.MCP):
        from .mcp_cli_support import add_workspace_options

        add_workspace_options(parser)
        parser.add_argument(
            "--workspace-objects",
            action="store_true",
            default=False,
            help="Expose local synth.research.object.v1 objects, notebook blocks, proofs, offline skills, Server Card, and events/*",
        )
    parser.add_argument("--spend-cap-usd-micros", type=_non_negative_int, default=None, help=argparse.SUPPRESS)


def _add_companion_parser(subs: Any) -> None:
    from .companion import cli as companion_cli

    companion_cli.parsers(subs.add_parser("side-angel", help="Manage a paired session and local views"))


def _add_attach_parser(subs: Any) -> None:
    attach = subs.add_parser("attach")
    attach.add_argument("--view")
    attach.add_argument("--event", type=int)


def _invocation_parser(argv: list[str], omitted: frozenset[str]) -> argparse.ArgumentParser:
    """Desktop pipes and terminal reattachments need only their own commands."""
    op, verb = _refuse_omitted_command(argv, omitted)
    pipe = op == "side-angel" and verb in ("app", "auth-session")
    if (op == "attach" or pipe) and {"-h", "--help"}.isdisjoint(argv):
        parser = _command_root()
        subs = parser.add_subparsers(dest="op")
        if pipe:
            _add_companion_parser(subs)
        else:
            _add_attach_parser(subs)
        return parser
    return build_parser(omitted)


def _command_root(prog: str | None = None) -> argparse.ArgumentParser:
    parser_cls = globals().get("CommandParser") or _LazyCommandParser
    parser = parser_cls(prog=prog, parents=[_global_options()])
    parser.add_argument("--version", action=_ProductVersion)
    return parser


def build_parser(omitted: frozenset[str], *, prog: str | None = None) -> argparse.ArgumentParser:
    """Register commands available in this edition. Help always uses the full parser."""
    parser = _command_root(prog)
    subs = parser.add_subparsers(dest="op")
    if feature_available(Feature.NOTEBOOK):
        require_feature(Feature.NOTEBOOK).parsers(
            subs.add_parser("notebook", help="Capture, search or open a local research notebook")
        )
        from . import notebook_graph_cli

        notebook_graph_cli.register_parser(
            subs.add_parser("graph", help="Inspect, stage, diff, and commit local research graph state")
        )
    update = subs.add_parser("update", help="Install a release or restore the previous one")
    release = update.add_mutually_exclusive_group()
    release.add_argument("--version")
    release.add_argument("--rollback", action="store_true")
    inst = _installer()
    release.add_argument("--channel", type=inst.ReleaseChannel, choices=list(inst.ReleaseChannel))
    from . import block_cli, plugin_commands, profile_cli, research_run_cli, side_agents_preference

    plugin_commands.parsers(subs.add_parser("plugins"))
    profile_cli.parsers(subs.add_parser("profile", help="Initialize, show or revert the workspace profile"))
    context_parser = subs.add_parser("context", help="Inspect effective loaded context sources for this workspace")
    context_parser.add_argument("--json", action="store_true", help="Print structured JSON transparency payload")
    context_parser.add_argument("--width", type=int, default=120, help="Render width for text output")
    readiness_parser = subs.add_parser("readiness", help="Inspect observational, secret-redacted readiness snapshot")
    readiness_parser.add_argument("--json", dest="as_json", action="store_true", help="Print structured JSON readiness snapshot")
    experimental_parser = subs.add_parser("experimental", help="Inspect supported local-only experimental features")
    experimental_parser.add_argument("--json", dest="as_json", action="store_true", help="Print structured JSON local experiment catalog")
    _add_surfaces_arguments(
        subs.add_parser("surfaces", help="Inspect and manage local surfaces, scenes, and Lua orchestration")
    )
    block_cli.parsers(subs.add_parser("blocks", help="Read, filter, sort and select in this session's panels"))
    research_run_cli.parsers(subs.add_parser("research", help="Run research workflows and open research environments"))
    _runtimes().parsers(subs.add_parser("runtimes", help="List or stop the workspace runtimes running on this machine"))
    model_parser = subs.add_parser("model", help="Show the models built into this version")
    model_parser.add_argument("verb", choices=("matrix",), help="Price, context, efforts and status of each model")
    from .lite_plugins import commands as lite_commands

    lite_commands.parsers(subs.add_parser("lite", help="Install the local research plugins and turn them on"))
    side_agents_preference.parsers(
        subs.add_parser("side-agents", help="Show or toggle default-on side agents")
    )
    closed = subs.add_parser("off-limits", help="Folders that no agent reads, searches or changes")
    closed_actions = closed.add_subparsers(dest="off_limits_action")
    for action, words in (("list", "Show the folders"), ("add", "Close a folder to every agent, from now on"),
                          ("remove", "Let agents read a folder again; asks you first")):
        change = closed_actions.add_parser(action, help=words)
        if action != "list":
            change.add_argument("path")
    access = subs.add_parser("model-access", help="Models that may get this project's code")
    access_actions = access.add_subparsers(dest="model_access_action")
    for action, words in (("list", "Show the models and the companies behind them"),
                          ("allow", "Let the project's models get its code; asks you first"),
                          ("remove", "Take that back; what was sent stays sent")):
        access_actions.add_parser(action, help=words)
    security = subs.add_parser("security", help="Which companies may get this project's text")
    security.add_argument("words", nargs="*", help="open-source, standard, no-training, local-only, stop COMPANY or use COMPANY")
    box = subs.add_parser("box", help="Run a new session in a closed box, on a copy of this folder")
    box.add_argument("words", nargs="*", help="start [FOLDER], changes [PATH], copy, download or package PROPOSAL.toml; each asks you first")
    leak = subs.add_parser("leak", help="Something got out: who got what, cut a company off, replace the key")
    leak.add_argument("words", nargs="*", help="COMPANY, block COMPANY, unblock COMPANY or remove-key COMPANY")
    auto_approve = subs.add_parser("auto-approve", help="A second model looks at what waits for your yes")
    auto_approve.add_argument("words", nargs="*", help="off, advice REVIEWER, low [until HH:MM] REVIEWER or report; REVIEWER is codex MODEL, inkling MODEL or local URL MODEL")
    sites = subs.add_parser("sites", help="Sites that commands may reach")
    sites.add_argument("words", nargs="*", help="add SITE (asks you first) or remove SITE")
    command_keys = subs.add_parser("command-keys", help="Keys that commands use without seeing them")
    command_keys.add_argument("words", nargs="*", help="add SERVICE (asks for the key, not shown) or remove SERVICE")
    if "mcp" not in omitted:
        mcp_mod = require_feature(Feature.MCP)
        mcp_mod.parsers(subs.add_parser("mcp", help="Add, sign in to and inspect MCP servers"))
    if "chq" not in omitted:
        require_feature(Feature.MCP).chq_parsers(
            subs.add_parser("chq", help="Preview and human-promote Chautauqua (CHQ) contributions")
        )
    if "mcp-events" not in omitted:
        from .mcp_cli_support import add_mcp_events_arguments

        add_mcp_events_arguments(
            subs.add_parser("mcp-events", help="Inspect MCP event stream health and test event selectors")
        )
    if "desktop" not in omitted:
        from . import desktop

        desktop.parsers(subs.add_parser("desktop", help="Build and manage the local macOS app"))
    if "side-angel" not in omitted:
        _add_companion_parser(subs)
    auth_session_parser = subs.add_parser(
        "auth-session", help="Run a typed client auth-session operation over a private pipe"
    )
    auth_session_parser.add_argument(
        "--input", dest="auth_session_input", default="-", help="JSON request object, or - to read NDJSON from stdin"
    )
    if "serve-mcp" not in omitted:
        _add_serve_mcp_arguments(subs.add_parser("serve-mcp", help="Serve side agents or local workspace tools"))
    if "verify-draft" not in omitted:
        verifier = subs.add_parser("verify-draft", help="Review a dated draft with the native Advisor")
        verifier.add_argument("request", type=Path, help="JSON review request")
        verifier.add_argument("--provider", choices=("synth", "codex"), default="synth")
    if "memory" not in omitted:
        from .memory import cli as memory_cli

        memory_parser = subs.add_parser("memory", help="Read and record Synth Code memory (local)")
        memory_cli.parsers(memory_parser)
        _add_memory_preferences_and_recall_arguments(memory_parser)
    if "pressure" not in omitted:
        from synth_code_plugins.pressure import cli as pressure_cli

        pressure_cli.parsers(subs.add_parser("pressure", help="Record and retrieve Pressure feedback (pack)"))
    if "tanha" not in omitted:
        from synth_code_plugins.tanha import cli as tanha_cli

        tanha_cli.parsers(subs.add_parser("tanha", help="Retrieve, propose and apply approved Tanha entries (pack)"))
    serve = subs.add_parser("serve", help="Start or reuse a headless workspace server and print its connection receipt")
    serve.add_argument("--foreground", action="store_true", help="Run the daemon under this process supervisor")
    serve.add_argument("--profile", dest="profile_override", type=Path, default=argparse.SUPPRESS, help="Profile JSON path override")
    acp_parser = subs.add_parser("acp", help="Expose authorized Synth Code sessions over ACP v1 stdio JSON-RPC")
    acp_parser.add_argument("--root", action="append", default=[], help="Authorized workspace root path (repeatable; defaults to workspace)")
    acp_parser.add_argument("--state-home", default=None, help="Local Synth Code state home directory for passive session discovery")
    acp_parser.add_argument("--edition", choices=("beta", "public"), default=BUILD_EDITION.value, help="Runtime edition policy governing approval capabilities")
    acp_parser.add_argument("--allow-host-approvals", action="store_true", default=False, help="Allow an explicitly preview-capable ACP host to participate in scoped approvals")
    opened = subs.add_parser("open")
    opened.add_argument("--view", default="main")
    opened.add_argument("--profile", dest="profile_override", type=Path, default=argparse.SUPPRESS, help="Profile JSON path override")
    opened.add_argument("--prompt", help="Send an initial message to Core")
    opened.add_argument("--provider", choices=("synth", "codex"), help="Assign Synth or Codex subscription for Core and side agents")
    opened.add_argument("--model", help="Select initial model for Core and side agents")
    from .model_routes import CHATGPT, provider_routes

    route = provider_routes(CHATGPT)
    levels = tuple(level.value for level in route.efforts.levels) if route else ("low", "medium", "high", "xhigh")
    opened.add_argument("--effort", choices=levels, help="Select initial reasoning effort")
    opened.add_argument(
        "--yolo",
        action="store_true",
        help=(
            "Auto-approve core workspace mutations, pack actions, and external file reads (beta only)"
            if auto_approve_available(BUILD_EDITION)
            else argparse.SUPPRESS
        ),
    )
    actions = subs.add_parser("agent-actions", help="Read the run's native agent actions")
    actions.add_argument("--json", action="store_true")
    _add_attach_parser(subs)
    _add_glyph_recipe_arguments(subs.add_parser("glyph-recipe", help="Author or reopen a local Glyph recipe"))
    econ = subs.add_parser("econ", help="Mount the Econ studio in this run")
    econ.add_argument("project", nargs="?", type=Path)
    econ.add_argument("--manifest-sha256", help="Import a pinned result directory as a private reading copy")
    econ.add_argument("--new", metavar="QUESTION", help="Start a private project")
    econ.add_argument("--actor", default="reader")
    econ.add_argument("--collaborator", type=Path, help="Trusted local research and tutoring executable")
    econ.add_argument("--grader", type=Path, help="Independent local grading executable")
    econ.add_argument("--reader", action="store_true", help="Use the local math reader instead of the terminal panel")
    econ.add_argument("--no-browser", action="store_true")
    rune = subs.add_parser("rune-tutor", help="Open Rune's Socratic tutor")
    rune.add_argument("lesson", nargs="?", help="Jane Street puzzle ID")
    rune.add_argument("--actor", default="reader")
    source_feed = subs.add_parser("source-feed")
    source_feed.add_argument("plugin")
    source_feed.add_argument("source")
    source_feed.add_argument("--source-spec", help="Use a source specification declared by the pack")
    source_endpoint = source_feed.add_mutually_exclusive_group()
    source_endpoint.add_argument("--endpoint")
    source_endpoint.add_argument("--journal", action="store_true")
    source_endpoint.add_argument("--results-file", type=Path, help="Read a retained Hillclimb results JSON document")
    source_feed.add_argument("--turn")
    source_feed.add_argument("--tool-id")
    source_view = subs.add_parser("source-view")
    source_view.add_argument("--revision", type=int)
    source_view.add_argument("--trial")
    source_view.add_argument("--panel", help="Select a mounted panel by ID")
    source_view.add_argument("--source", required=True)
    source_view.add_argument("--view", required=True)
    source_view.add_argument("--instance", help="Stable per-pane view instance identifier")
    for op in ("start", "describe"):
        sub = subs.add_parser(op)
        if op == "start":
            sub.add_argument("--profile", dest="profile_override", type=Path, default=argparse.SUPPRESS, help="Profile JSON path override")
    for op in ("trace", "inspect"):
        sub = subs.add_parser(op)
        sub.add_argument("--after", type=int, default=0)
    archive = subs.add_parser("convert-v1-history", help="Save a read-only HTML transcript of a legacy run")
    archive.add_argument("destination", type=Path)
    public_archive = subs.add_parser(
        "convert-v0.01-history", help="Save a read-only HTML transcript of a public v0.01 store"
    )
    public_archive.add_argument("store", type=Path)
    public_archive.add_argument("destination", type=Path)
    sub = subs.add_parser(
        "propose",
        help="Propose a file effect for approval",
        description=(
            "Propose a file effect that runs only after `synth-code approve`. "
            "Create a new file with the default --action create. To change an existing file, "
            "run `synth-code read <name>` and pass its sha256 as "
            "`--action replace --before <sha256>`."
        ),
    )
    sub.add_argument("effect", help="New effect ID; approve and execute refer to it")
    sub.add_argument("name", help="Workspace-relative target path")
    sub.add_argument("content", help="Full new file content (empty for count_bytes)")
    sub.add_argument(
        "--before",
        metavar="SHA256",
        help=(
            "sha256 of the file's current content, from `synth-code read <name>`; "
            "required by replace and count_bytes, refused for create"
        ),
    )
    sub.add_argument(
        "--action",
        choices=["create", "replace", "count_bytes"],
        default="create",
        help=(
            "create: write a file that does not exist yet (default; refused if the path exists). "
            "replace: overwrite an existing file whose sha256 matches --before. "
            "count_bytes: count an existing file's bytes; content must be empty"
        ),
    )
    subs.add_parser("read").add_argument("name")
    sub = subs.add_parser("search")
    sub.add_argument("name")
    sub.add_argument("query")
    subs.add_parser("approvals").add_argument("--json", action="store_true")
    sub = subs.add_parser(
        "approve",
        help="Approve a pending effect and apply it",
        description="Approve EFFECT if DIGEST still matches what synth-code approvals showed, then apply it.",
    )
    sub.add_argument("effect", help="Pending effect ID from synth-code approvals")
    sub.add_argument("digest", help="Full digest from synth-code approvals")
    sub.add_argument(
        "--no-apply",
        action="store_true",
        help="Approve only; apply later with synth-code execute EFFECT",
    )
    subs.add_parser("execute").add_argument("effect")
    sub = subs.add_parser("record")
    for key in ("id", "kind", "summary"):
        sub.add_argument(key)
    sub.add_argument("cause", type=int)
    sub = subs.add_parser("configure")
    sub.add_argument("profile", type=Path)
    sub = subs.add_parser("turn", epilog=TURN_EXIT_STATUS + _TURN_CARD_STATUS)
    sub.add_argument("id")
    sub.add_argument("role")
    sub.add_argument("cause", type=int)
    sub = subs.add_parser("assess")
    sub.add_argument("id")
    sub.add_argument("constraint", type=int)
    sub.add_argument("pair", type=Path)
    sub = subs.add_parser("skills")
    sub.add_argument("skill_workspace", type=Path)
    sub.add_argument("--rex", action="store_true")
    sub = subs.add_parser("swarm-start", epilog=TURN_EXIT_STATUS)
    sub.add_argument("id")
    sub.add_argument("cause", type=int)
    sub.add_argument("ceiling")
    sub.add_argument("question")
    sub = subs.add_parser("swarm-result")
    sub.add_argument("remote_run")
    sub = subs.add_parser("index")
    sub.add_argument("arguments", type=Path)
    sub.add_argument("--id")
    sub.add_argument("--cause", type=int, default=1)
    from . import side_grant_cli
    from .account import USAGE_PERIODS

    account_parser = subs.add_parser("account")
    account_parser.add_argument("--chatgpt-usage", action="store_true", help="Show ChatGPT subscription windows as JSON")
    account_parser.add_argument("--usage", action="store_true", help="Show the limits of connected subscriptions")
    account_parser.add_argument("--core", help="Provider that Core uses, with --usage")
    side_grant_cli.add_arguments(account_parser)
    account_parser.add_argument("--period", choices=USAGE_PERIODS, default="current")
    account_parser.add_argument("--records", action="store_true")
    account_parser.add_argument("--since", help="UTC usage window start (RFC 3339)")
    account_parser.add_argument("--until", help="UTC usage window end (RFC 3339)")
    account_parser.add_argument("--cursor", help="Continuation cursor for usage records")
    account_parser.add_argument(
        "--json", action="store_true", help="Print the full account receipt as JSON"
    )
    if "feedback" not in omitted:
        feedback_parser = subs.add_parser("feedback", help="Send feedback to Synth")
        feedback_parser.add_argument("message")
        from uuid import UUID

        feedback_parser.add_argument("--report-id", type=UUID, help="Reuse an unconfirmed report ID")
    add_login_parser(subs)
    subs.add_parser("html")
    export_parser = subs.add_parser("export")
    export_parser.add_argument("--format", choices=("metadata", "atif-v2", "atif-v2-events", "atif", "glyph", "trace-bundle"), default="metadata")
    export_parser.add_argument(
        "--output", type=Path, help="New producer file for Glyph export, or new directory for the eval trace bundle"
    )
    export_parser.add_argument("--ui-trace", type=Path, help="ui_trace frames to copy into the trace bundle's screen/")
    subs.add_parser("logout").add_argument("--json", action="store_true", dest="as_json")
    for verb in ("snapshot", "rpc"):
        subs.add_parser(verb)
    for verb in ("ask", "edit", "create"):
        sub = subs.add_parser(verb, epilog=TURN_EXIT_STATUS)
        sub.add_argument("subject")
        sub.add_argument("text")
        sub.add_argument("--id")
    managed = subs.add_parser("managed-run", help="Inspect or monitor a retained managed-run receipt")
    managed_actions = managed.add_subparsers(dest="managed_action", required=True)
    for action in ("inspect", "publish", "river-discovery"):
        command = managed_actions.add_parser(action)
        command.add_argument("receipt", type=Path)
        command.add_argument("--sha256", required=True)
        if action == "publish":
            command.add_argument("--glyph", type=Path)
    sub = subs.add_parser("skill")
    sub.add_argument(
        "verb",
        choices=tuple(
            verb
            for verb in ("show", "read", "list", "search", "setup", "preview", "pin", "unpin", "download")
            if verb not in FEATURE_SKILL_ACTIONS or feature_available(FEATURE_SKILL_ACTIONS[verb])
        ),
    )
    sub.add_argument("name", nargs="?")
    sub.add_argument("--commit", help="Exact commit from the Synth release lock for a download")
    sub.add_argument("--sha256", help="SHA-256 from the Synth release lock for a download")
    sub = subs.add_parser("note")
    for key in ("kind", "scope", "key"):
        sub.add_argument(key)
    sub.add_argument("expected", type=int)
    sub.add_argument("text")
    sub.add_argument("--id")
    sub = subs.add_parser("documents")
    sub.add_argument("scope")
    sub.add_argument("--id")
    sub.add_argument("--revision", type=int)
    sub.add_argument("--after", default="")
    sub = subs.add_parser("query")
    sub.add_argument("--after", type=int, default=0)
    sub.add_argument("--actor")
    sub.add_argument("--turn")
    sub.add_argument("--cause", type=int)
    sub.add_argument("--until", type=int)
    for verb in ("preview", "cancel", "resume-provider"):
        subs.add_parser(verb).add_argument("subject")
    sub = subs.add_parser("iterate")
    sub.add_argument("game", choices=("nethack", "craftax_classic", "craftax_full"))
    sub.add_argument("arm", choices=("core", "pair"))
    sub.add_argument("id")
    sub.add_argument("filename")
    sub.add_argument("policy_sha")
    sub.add_argument("public_summary", type=Path)
    sub = subs.add_parser("end")
    sub.add_argument("id")
    sub.add_argument("--cancel", action="store_true")
    if sys.platform == "darwin":
        from .rex_lua import register_parser as parse_rex

        parse_rex(subs.add_parser("rex"))
        from .rex_lab_cli import register_lab_parsers

        rex_view = subs.add_parser("rex-view").add_subparsers(dest="action", required=True)
        register_lab_parsers(rex_view)
        for action in ("lookup", "close"):
            rex_view.add_parser(action).add_argument("effect_id")
        jobs_parsers = [rex_view.add_parser("list")]
        for action in ("float", "minimize", "ports", "tunnel", "events"):
            command = rex_view.add_parser(action)
            command.add_argument("operation")
            jobs_parsers.append(command)
        for action in ("launch", "harbor", "modal-logs"):
            rex_job = rex_view.add_parser(action)
            jobs_parsers.append(rex_job)
            rex_job.add_argument("operation")
            rex_job.add_argument("--turn")
            rex_job.add_argument("--tool-id")
            if action == "modal-logs":
                from .research_job_modal import TIMEOUT_SECONDS

                rex_job.add_argument("--timeout-seconds", type=int, default=TIMEOUT_SECONDS)
                log_mode = rex_job.add_mutually_exclusive_group()
                log_mode.add_argument("--tail", type=int)
                log_mode.add_argument("--follow", action="store_true")
            else:
                rex_job.add_argument("--timeout-seconds", type=int, required=True)
                if action == "launch":
                    rex_job.add_argument("argv", nargs="+")
                else:
                    rex_job.add_argument("--task", required=True)
                    rex_job.add_argument("--agent", required=True)
        pull = rex_view.add_parser("pull")
        pull.add_argument("operation")
        pull.add_argument("artifact", choices=("output", "harbor-result"))
        pull.add_argument("destination", type=Path)
        jobs_parsers.append(pull)
        for command in jobs_parsers:
            command.add_argument("--session", dest="session_id")
            command.add_argument("--block", dest="anchor_block")
        if feature_available(Feature.REX_REMOTE):
            canvas = rex_view.add_parser("remote-canvas")
            for field in ("server", "session", "block"):
                canvas.add_argument("--" + field, required=True)
            canvas.add_argument("--url-only", action="store_true")
            remote_tunnel = rex_view.add_parser("remote-tunnel")
            remote_tunnel.add_argument("operation")
            for field in ("server", "session", "block", "remote-state", "remote-workspace"):
                remote_tunnel.add_argument(f"--{field}", required=True)
    sub = subs.add_parser("steer")
    sub.add_argument("id")
    sub.add_argument("message")
    sub.add_argument("--operation", default=None)
    for answer in ("deny", "later"):
        sub = subs.add_parser(answer)
        sub.add_argument("effect", help="Pending effect ID from synth-code approvals")
        sub.add_argument("digest", help="Full digest from synth-code approvals")
    sub = subs.add_parser("spawn")
    for field in ("id", "parent", "kind", "goal"):
        sub.add_argument(field)
    sub = subs.add_parser("close")
    sub.add_argument("id")
    sub.add_argument("result")
    sub.add_argument("--cancel", action="store_true")
    sub = subs.add_parser("publish")
    sub.add_argument("notebook")
    sub.add_argument("cursor", type=int)
    sub.add_argument("--brief", action="store_true", help="Publish a retained Glyph InsightBrief")
    sub = subs.add_parser("pin", help="Pin a panel's view state and trial receipt as a hosted revision")
    sub.add_argument("notebook")
    sub.add_argument("panel_id")
    sub.add_argument("cursor", type=int)
    sub.add_argument("trial_seq", type=int)
    sub.add_argument("--trial-sha256", dest="trial_sha256", default=None)
    artifact = subs.add_parser("artifact")
    artifact.add_argument("seq", type=int, nargs="?")
    access = artifact.add_mutually_exclusive_group()
    access.add_argument("--cite", metavar="ID", help="Save a workspace citation of a shared revision")
    access.add_argument("--source", metavar="ID", help="Read a cited revision with current access")
    artifact.add_argument("--classification", choices=("personal-preference", "company-priority"))
    for verb in ("share", "unshare", "swarm-file"):
        subs.add_parser(verb).add_argument("seq", type=int)
    if feature_available(Feature.REVIEW_WORKFLOW):
        from . import review_selection

        review_selection.parser(subs.add_parser("review-selection", help="Ask and evaluate from two pinned episodes"))
        require_feature(Feature.REVIEW_WORKFLOW).parser(
            subs.add_parser("review-workflow", help="Save, preview, revise, replay and explain a Temper review")
        )
    resource_plan = subs.add_parser("resource-plan", help="Inspect a native compute plan and its receipts")
    resource_plan.add_argument("effect")
    resource_plan.add_argument("--previous", help="Compare an earlier denied or stale plan")
    resource_plan.add_argument("--width", type=int, help="Render the plan at this width instead of JSON")
    resource_plan.add_argument("--mount-event", type=int, help="Read the matching Glyph mount observation")
    from .resource_dispute_cli import parser as resource_dispute_parser

    resource_dispute_parser(subs.add_parser("resource-dispute", help="Review a local resource receipt"))
    subs.add_parser("archive-artifact", help="Archive a hosted artifact's catalog entry").add_argument("seq", type=int)
    subs.add_parser("restore-artifact", help="Restore a hosted artifact catalog entry").add_argument("seq", type=int)
    # Research commands exist only where the edition ships them; elsewhere argparse
    # reports them as unknown choices.
    research = require_feature(Feature.RESEARCH) if feature_available(Feature.RESEARCH) else None
    if research is not None:
        research.parsers(subs)
    # Detached jobs are public (SYN-6289); research-only actions are omitted here and
    # were already refused typed by _refuse_omitted_command.
    from .research_job_cli import parse_jobs

    parse_jobs(
        subs.add_parser("job", help="Manage detached jobs"),
        omit=frozenset(
            name for name, feature in FEATURE_JOB_ACTIONS.items()
            if not feature_available(feature)
        ),
    )
    for verb in ("composition", "resume"):
        subs.add_parser(verb)
    sub = subs.add_parser("follow")
    sub.add_argument("--after", type=int, default=0)
    sub.add_argument("--until", type=int)
    sub = subs.add_parser("checkpoint")
    sub.add_argument("id")
    sub.add_argument("through", type=int)
    sub.add_argument("summary")
    sub = subs.add_parser("viewer")
    sub.add_argument("id")
    sub.add_argument("file", type=Path)
    sub.add_argument("--revoke", action="store_true")
    sub = subs.add_parser("diagnostics")
    sub.add_argument("directory", type=Path)
    sub.add_argument("--after", type=int, default=0)
    sub.add_argument("--ttl", type=int, default=3600)
    sub = subs.add_parser("purge-diagnostics")
    sub.add_argument("directory", type=Path)
    from . import visuals_cli

    visuals_cli.register_parser(subs.add_parser("visuals", help="Retain and reopen Glyph snapshots"))
    marketplace_parser = subs.add_parser("marketplace", help="Browse, search, and inspect plugin marketplace listings")
    marketplace_actions = marketplace_parser.add_subparsers(dest="marketplace_action", required=True)
    mp_browse = marketplace_actions.add_parser("browse", help="Browse bundled, local, and cached listings")
    mp_browse.add_argument("--query", default=None, help="Filter listings by keyword")
    mp_browse.add_argument("--source", choices=("bundled", "local", "community"), default=None, help="Filter by package source")
    mp_browse.add_argument("--compatible-only", action="store_true", help="Show only compatible listings")
    mp_search = marketplace_actions.add_parser("search", help="Search marketplace listings")
    mp_search.add_argument("query", help="Search query text")
    mp_search.add_argument("--source", choices=("bundled", "local", "community"), default=None, help="Filter by package source")
    mp_search.add_argument("--compatible-only", action="store_true", help="Show only compatible listings")
    mp_inspect = marketplace_actions.add_parser("inspect", help="Inspect one marketplace listing")
    mp_inspect.add_argument("package_id", help="Package identifier")
    mp_inspect.add_argument("--version", dest="package_version", default=None, help="Specific package version")
    marketplace_actions.add_parser("installed", help="List marketplace packages installed in this workspace")

    from . import plugin_author_cli
    from .swarms_offered import SWARMS_OFFERED

    plugin_author_cli.register_parser(
        subs.add_parser("plugin-author", help="List, write from a template and test workspace plugins")
    )
    if BUILD_EDITION is Edition.BETA:
        connections = subs.add_parser("connections", help="Compare reviewed local runs in this thread")
        connections.add_argument("--source", type=Path, required=True, help="Workspace selection file")
        connections.add_argument(
            "--modal-observation", metavar="NAME",
            help="Review a previously captured status from this thread's private store",
        )
        connections.add_argument("--stdio", action="store_true", help=argparse.SUPPRESS)
    if SWARMS_OFFERED:
        from . import jesterky_swarms_cli

        jesterky_swarms_cli.register_swarm_cli(
            subs.add_parser("swarm", help="Launch and manage local Temper and Jesterky native-harness swarms")
        )
    else:
        from . import swarms_left

        swarms_left.register(subs.add_parser("swarm"))
    # Commands whose feature this edition omits are not registered, so neither usage,
    # choices nor help names them; _refuse_omitted_command already refused them typed.
    # The memory commands are never registered when omitted: their modules may be absent.
    for name in omitted:
        subs.choices.pop(name, None)
    return parser


def _no_runtime(operation, **_):
    raise _cli_input_error("auto_approve_refused", f"{operation} needs a session")


def _auto_approve(words, workspace, send):
    from . import auto_approve_command, auto_approve_settings, project_rules

    try:
        auto_approve_command.run_cli(" ".join(words), workspace, sys.stdin, sys.stdout, send)
    except (auto_approve_command.AutoApproveRefused, auto_approve_settings.SettingUnreadable, project_rules.RulesUnreadable) as refused:
        raise _cli_input_error("auto_approve_refused", str(refused)) from refused


# These can start model work, so under `--offline` they connect to an offline runtime only.
_OFFLINE_CONVERSATION_OPS = frozenset({None, "open", "attach", "skill", "spawn", "steer", "swarm-start"})
_OFFLINE_NETWORK_OPS = frozenset({
    "login",
    "publish",
    "pin",
    "share",
    "unshare",
    "archive-artifact",
    "restore-artifact",
    "artifact",
    "index",
    "swarm-file",
    "swarm-result",
})


def _env_offline() -> bool:
    return is_offline()


def _enforce_offline_gate(op: str, *, offline: bool) -> None:
    """Centralized offline gate blocking remote-egressing CLI subcommands before dispatch."""
    if not offline:
        return
    if op in _OFFLINE_NETWORK_OPS:
        raise _cli_input_error(
            "offline",
            f"`synth-code {op}` requires a connection (disabled in --offline / SYNTH_CODE_OFFLINE mode).",
            ids={"op": op},
        )


def _offline_logout() -> dict[str, Any]:
    """Perform local-only credential and lease cleanup while offline without remote network calls."""
    from . import account, enrollment
    from .side_grant_retire import retire

    sdk = account.authority()
    with enrollment.changing_credentials(create=False):
        status_before = sdk.status()
        removed = (
            enrollment.forget(sdk=sdk, base=None, bearer=None)
            if status_before.base_url == account.PRODUCTION
            else None
        )
        retired = retire(sdk.token_path(), lambda: (None, None))
        stored = status_before.source == "oauth"
        read_tokens = getattr(sdk, "read_tokens", None)
        if callable(read_tokens):
            try:
                stored = status_before.base_url in read_tokens()
            except Exception:  # noqa: BLE001 - fall back to status().source if unreadable
                stored = status_before.source == "oauth"
        local_cleaned_up = account._ensure_local_credentials_removed(sdk, status_before.base_url)
        remote_revocation = "incomplete" if stored else "not_applicable"
        account._sync_auth_session_logout(sdk, removed, remote_revocation=remote_revocation)
        status = sdk.status().model_dump(mode="json")
        status["account_state"] = "logged_out"
        status["inference_grant"] = "logged_out"
        status["local_cleaned_up"] = local_cleaned_up
        status["remote_revocation"] = remote_revocation
        status["offline"] = True
        if removed:
            status["inference_logout"] = removed
        if retired is not None:
            status["side_grant"] = retired.receipt()
        return status


def _main(*, launcher):
    omitted = _omitted_commands()
    if sys.argv[1:]:
        parser = _invocation_parser(sys.argv[1:], omitted)
    else:
        # A bare launch needs the real global defaults but no command registrations.
        parser = _command_root()
        parser.set_defaults(op=None)
    args = vars(parser.parse_args())
    offline, local_client = args.pop("offline"), args.pop("local_client")
    # The app, Rex and an outside agent's settings call `--offline side-angel …` beside a normal session. There it
    # stops this command's own release check only. A person who wants no network sets it for the session.
    whole_session = offline and args["op"] != "side-angel"
    with offline_invocation(whole_session) as inherited:
        return _run_invocation(args, parser=parser, launcher=launcher, omitted=omitted,
                               offline=offline or local_client or inherited)


def _validate_invocation(args):
    # Check path components before any state read or runtime connection.
    for label, value in (
        ("--state", args.get("state")),
        ("SYNTH_CODE_HOME", os.environ.get("SYNTH_CODE_HOME")),
        ("XDG_STATE_HOME", os.environ.get("XDG_STATE_HOME")),
    ):
        if not value:
            continue
        try:
            root = Path(value).expanduser()
            if any(path.exists() and not path.is_dir() for path in (root, *root.parents)):
                raise _cli_input_error("invalid_state_dir", f"{label} must name a directory")
        except (OSError, RuntimeError) as exc:
            raise _cli_input_error("invalid_state_dir", f"Cannot access the directory for {label}") from exc
    op = args["op"]
    if op == "diagnostics" and (args["after"] < 0 or not 1 <= args["ttl"] <= 86400):
        raise _cli_input_error("invalid_diagnostic_bounds", "Choose a nonnegative cursor and a TTL of 1 to 86400 seconds")
    if op == "query" and (args["after"] < 0 or args["until"] is not None and args["until"] < args["after"]):
        raise _cli_input_error("invalid_cursor", "Choose a nonnegative cursor and an end at or after it")
    if op == "preference" and args.get("mode") is None and any(
        args.get(key) is not None for key in ("expected", "note", "id")
    ):
        raise _cli_input_error("preference_mode_required", "Choose a preference mode when setting a correction")
    if op == "job" and args.get("job_command") == "modal-logs" and not 1 <= args["tail"] <= 1000:
        raise _cli_input_error("invalid_log_limit", "Choose a log limit of 1 to 1000 entries")


def _run_invocation(args, *, parser, launcher, omitted, offline):
    _validate_invocation(args)
    research = (
        require_feature(Feature.RESEARCH)
        if args["op"] not in (None, "open", "attach") and feature_available(Feature.RESEARCH)
        else None
    )
    if (
        args["op"] == "serve-mcp" and args.get("workspace_objects") and args["run"] == "main"
        and not args.get("roles") and not args.get("structured_verifier")
    ):
        # Resolve the workspace before choosing client state. Never redirect an explicit --workspace.
        args["workspace_from_env"] = False
        if args["workspace"] is None:
            from .mcp_cli_support import standalone_workspace_path

            try:
                args["workspace"] = standalone_workspace_path(Path.cwd())
            except RuntimeError as exc:
                raise _cli_input_error("workspace_invalid", "Invalid SYNTH_WORKSPACE_DIR") from exc
    if args["workspace"] is None:
        cwd = Path.cwd()
        if args["op"] is None and args["resume_view"] is None and args["state"] is None:
            cwd = _default_open_workspace(cwd)
        args["workspace"] = cwd
    trace_path = args.pop("ui_trace")
    if args["op"] == "notebook":
        notebook = require_feature(Feature.NOTEBOOK)
        from .notebook_provider_registry import ProviderRegistryError

        try:
            return notebook.run_cli({**args, "offline": offline})
        except ProviderRegistryError as refused:
            raise _cli_input_error(refused.code, refused.detail or refused.code) from refused
        except notebook.NavigationError as refused:
            from .labels import refusal_words

            raise _cli_input_error(str(refused), f"Notebook · {refusal_words(str(refused))}") from refused
    if args["op"] == "graph":
        from . import notebook_graph_cli

        try:
            return notebook_graph_cli.run_cli(args)
        except notebook_graph_cli.GraphCLIError as refused:
            raise _cli_input_error(refused.code, refused.detail) from refused
    if args["op"] == "swarm":
        from .swarms_offered import SWARMS_OFFERED

        if not SWARMS_OFFERED or "words" in args:  # Swarms are not offered; one of an earlier build may still run.
            from . import swarms_left

            try:
                return swarms_left.run(args.get("words", ()))
            except swarms_left.SwarmsLeftError as refused:
                raise _cli_input_error(refused.code, refused.detail) from refused
        from . import jesterky_swarms, jesterky_swarms_cli

        workspace = _resolve_workspace(args["workspace"])
        state = args["state"].resolve() if args.get("state") else None
        try:
            return jesterky_swarms_cli.run_swarm_cli(args, workspace=workspace, state=state, run=args.get("run"))
        except (jesterky_swarms.SwarmError, jesterky_swarms.swarms_left.SwarmsLeftError) as refused:
            raise _cli_input_error(refused.code, refused.detail) from refused
    if args["op"] == "off-limits":
        from . import off_limits_edit
        from .off_limits import OffLimitsUnreadable

        try:
            off_limits_edit.run_cli(args["off_limits_action"], args.get("path"), sys.stdin, sys.stdout)
        except (off_limits_edit.OffLimitsRefused, OffLimitsUnreadable) as refused:
            raise _cli_input_error("off_limits_refused", str(refused)) from refused
        return None
    if args["op"] == "leak":
        from . import leak_command, project_rules

        try:
            leak_command.run_cli(" ".join(args["words"]), sys.stdin, sys.stdout)
        except (leak_command.LeakRefused, project_rules.RulesUnreadable) as refused:
            raise _cli_input_error("leak_refused", str(refused)) from refused
        return None
    if args["op"] == "auto-approve":
        from . import auto_approve_command

        # Switching it off never needs a runtime.
        if not auto_approve_command.needs_runtime(" ".join(args["words"])):
            workspace = _resolve_workspace(args["workspace"])
            return _auto_approve(args["words"], workspace, _no_runtime)
    if args["op"] == "command-keys":
        from getpass import getpass

        from . import command_keys_cli
        from .key_store import StoreFailed, keychain

        try:
            command_keys_cli.run(args["words"], keychain(), sys.stdin, sys.stdout, getpass)
        except (command_keys_cli.KeysRefused, StoreFailed) as refused:
            raise _cli_input_error("command_keys_refused", str(refused)) from refused
        return None
    if args["op"] == "sites":
        from . import egress_sites_edit
        from .egress_sites import SitesUnreadable

        workspace = _resolve_workspace(args["workspace"])
        try:
            egress_sites_edit.run_cli(args["words"], workspace, sys.stdin, sys.stdout)
        except (egress_sites_edit.SitesRefused, SitesUnreadable) as refused:
            raise _cli_input_error("sites_refused", str(refused)) from refused
        return None
    if args["op"] in ("model-access", "security"):
        from . import model_access, project_rules, security_command, subscriptions
        from .model_routes import provider_routes

        workspace = _resolve_workspace(args["workspace"])
        profile = subscriptions.starting_profile(_initial_profile(_session_attr("state_for")(workspace), workspace=workspace))
        starting = [provider_routes(profile.get(role)) for role in ("core", "side")]
        used = tuple(dict.fromkeys(
            model_access.Route(routes.id, routes.default_model) for routes in starting if routes is not None))
        try:
            if args["op"] == "security":
                security_command.run_cli(" ".join(args["words"]), workspace, used, sys.stdin, sys.stdout)
            else:
                chosen = args["model_access_action"]
                model_access.run_cli(None if chosen == "list" else chosen, workspace, used, sys.stdin, sys.stdout)
        except (security_command.SecurityRefused, project_rules.RulesUnreadable) as refused:
            raise _cli_input_error("security_refused", str(refused)) from refused
        except model_access.ModelAccessRefused as refused:
            raise _cli_input_error("model_access_refused", str(refused)) from refused
        return None
    if args["op"] == "desktop":
        from . import desktop

        return desktop.run(args, parser)
    if args["op"] == "feedback":
        feedback = require_feature(Feature.FEEDBACK)

        if offline:
            raise _cli_input_error("feedback_offline", "Feedback requires a connection to Synth.")
        from uuid import uuid4

        from . import share_check

        workspace = _resolve_workspace(args["workspace"])
        report_id = args["report_id"] or uuid4()
        try:
            receipt = feedback.submit(args["message"], report_id, share_check.at_terminal(workspace, sys.stdin, sys.stderr))
        except share_check.ShareRefused as refused:
            raise _cli_input_error("feedback_refused", str(refused)) from refused
        except feedback.FeedbackError as error:
            raise _cli_input_error(
                "feedback_unconfirmed" if error.uncertain else "feedback_refused",
                str(error),
                ids={"report_id": str(report_id)},
            ) from error
        print(json.dumps(receipt))
        return
    if trace_path is not None and args.get("op") != "export":
        trace_mod = _ui_trace()
        trace_mod.install(trace_mod.TraceFile(trace_path.resolve()))
    export_ui_trace = trace_path if args.get("op") == "export" else None
    if args["op"] == "visuals":
        from . import visuals_cli
        from .visuals_registry import RegistryError

        if args["viewer_key"] is not None:
            raise _cli_input_error("viewer_read_only", "Visuals Registry requires local owner scope")
        workspace = _resolve_workspace(args["workspace"])
        state = args["state"] or _session_attr("state_for")(workspace)
        try:
            if args["visuals_action"] == "serve-counter":
                from .studio_counter_fork import launch_counter_producer

                with Client(state.resolve(), args["run"], args["version"]) as client:
                    launch_counter_producer(client, workspace, args["source_dir"], args["panel_id"],
                                            args["seed"], args["checkpoint_count"], args["target"])
                return
            print(json.dumps(visuals_cli.run(args, workspace=workspace, state=state), ensure_ascii=True))
        except RegistryError as error:
            raise _cli_input_error(error.code.value, error.detail) from error
        except (OSError, ValueError) as error:
            raise _cli_input_error("visuals_input_refused", str(error)) from error
        return
    if args["op"] == "marketplace":
        from .marketplace import (
            CatalogFilter,
            MarketplaceClient,
            MarketplaceError,
            PackageSourceKind,
        )
        from .plugin_sdk import PackageError

        workspace = _resolve_workspace(args["workspace"])
        client = MarketplaceClient(
            workspace, store_root=workspace / ".synth" / "plugins", offline=offline, auto_discover_bundled=True
        )
        action = args["marketplace_action"]
        try:
            if action == "installed":
                installed = [
                    {
                        "package_id": rec.package_id,
                        "version": rec.version,
                        "bundle_sha256": rec.bundle_sha256,
                        "install_path": str(rec.install_path),
                    }
                    for rec in client.list_installed()
                ]
                print(json.dumps({"installed": installed}, ensure_ascii=True))
                return
            if action == "inspect":
                listing = client.inspect(args["package_id"], version=args["package_version"])
                print(json.dumps(listing.to_dict(), ensure_ascii=True))
                return
            source_kind = PackageSourceKind(args["source"]) if args.get("source") else None
            if action == "search":
                result = client.search(
                    args["query"],
                    source_kind=source_kind,
                    compatible_only=bool(args.get("compatible_only")),
                )
            else:
                result = client.browse(
                    CatalogFilter(
                        query=args.get("query"),
                        source_kind=source_kind,
                        compatible_only=bool(args.get("compatible_only")),
                    )
                )
            payload = {
                "state": result.state.value,
                "public_launch_held": result.public_launch_held,
                "catalog_revision": result.catalog_revision,
                "from_cache": result.from_cache,
                "status_label": result.status_label,
                "source_counts": dict(result.source_counts),
                "listings": [item.to_dict() for item in result.listings],
            }
            print(json.dumps(payload, ensure_ascii=True))
        except MarketplaceError as error:
            raise _cli_input_error(error.code.value, error.detail, hint="synth-code marketplace list") from error
        except PackageError as error:
            code = error.code.value if hasattr(error.code, "value") else str(error.code)
            detail = getattr(error, "detail", None) or str(error)
            raise _cli_input_error(code, detail, hint="synth-code marketplace installed") from error
        return
    if args["op"] == "plugin-author":
        from . import plugin_author_cli
        from .plugin_authoring import AuthoringError

        try:
            workspace = _resolve_workspace(args["workspace"])
            return plugin_author_cli.run(args, workspace, args["state"] or _session_attr("state_for")(workspace))
        except AuthoringError as error:
            raise _cli_input_error(error.code.value, error.detail) from error
    if args["op"] == "update":
        if args["viewer_key"] is not None:
            parser.error("update requires owner scope")
        workspace = _resolve_workspace(args["workspace"])
        state = args["state"] or _session_attr("state_for")(workspace)
        from .native import product_version

        _installer().update(
            version=args["version"], rollback=args["rollback"],
            state=state, workspace=workspace, offline=offline,
            installed_version=product_version(), channel=args["channel"],
        )
        return
    if args["op"] == "glyph-recipe":
        from synth_code_plugins.glyph.recipe_cli import run as run_recipe
        from synth_code_plugins.glyph.recipe_host import RecipeHostError

        if args["viewer_key"] is not None:
            raise _cli_input_error("viewer_read_only", "Glyph recipe authoring requires local owner scope")
        try:
            print_text(run_recipe(args))
        except RecipeHostError as error:
            raise _cli_input_error(error.code, str(error)) from error
        except (OSError, ValueError) as error:
            raise _cli_input_error("recipe_input_refused", str(error)) from error
        return
    if args["op"] == "memory":
        if args.get("memory_verb") in {"preferences", "recall", "forget"}:
            return _run_memory_preferences_or_recall(args, workspace=_resolve_workspace(args["workspace"]))
        from .memory import cli as memory_cli

        return memory_cli.run(args, workspace=_resolve_workspace(args["workspace"]))
    if args["op"] == "lite":
        from .lite_plugins import commands as lite_commands
        from .lite_plugins.installer import LiteInstallRefused

        if args["viewer_key"] is not None:
            raise _cli_input_error("viewer_read_only", "Lite plugins require local owner scope")
        try:
            print_text(lite_commands.run(args, workspace=_resolve_workspace(args["workspace"])))
        except (LiteInstallRefused, lite_commands.LiteRunFailed) as error:
            raise _cli_input_error(error.code, str(error)) from error
        return
    if args["op"] == "model":
        from .model_matrix import render_text

        return print_text(render_text())
    if args["op"] == "readiness":
        from .readiness_snapshot import render_readiness_text

        snapshot = _observe_local_readiness_snapshot(
            args.get("workspace"),
            state=args.get("state"),
            run=args.get("run"),
        )
        if args.get("as_json"):
            print_text(snapshot.to_json(indent=2))
        else:
            from .sandbox_readiness import sandbox_row

            print_text(render_readiness_text(snapshot) + "\n" + sandbox_row())
        return
    if args["op"] == "experimental":
        from .readiness_snapshot import render_experimental_text

        catalog = _observe_local_experimental_catalog(args.get("workspace"), state=args.get("state"), run=args.get("run"))
        if args.get("as_json"):
            print_text(catalog.to_json(indent=2))
        else:
            print_text(render_experimental_text(catalog))
        return
    if args["op"] == "acp":
        if args["viewer_key"] is not None:
            raise _cli_input_error("viewer_read_only", "ACP stdio server requires local owner scope")
        from .acp import AcpProtocolError, run_acp_stdio

        acp_argv: list[str] = []
        roots = args.get("root") or []
        if roots:
            for root_path in roots:
                acp_argv.extend(["--root", str(root_path)])
        elif args.get("workspace") is not None:
            acp_argv.extend(["--root", str(_resolve_workspace(args["workspace"]))])
        state_home = args.get("state_home")
        if state_home is not None:
            acp_argv.extend(["--state-home", str(state_home)])
        elif args.get("state") is not None:
            acp_argv.extend(["--state", str(Path(args["state"]).resolve())])
        if args.get("edition") is not None:
            acp_argv.extend(["--edition", str(args["edition"])])
        if args.get("allow_host_approvals"):
            acp_argv.append("--allow-host-approvals")
        try:
            return run_acp_stdio(acp_argv)
        except AcpProtocolError as error:
            raise _cli_input_error(error.error_code, error.message, ids=error.data) from error
    if args["op"] == "surfaces":
        from .panel_mux_runner import PanelMuxError
        from .surface_graph import SurfaceGraphError
        from .surface_lua import SurfaceLuaError
        from .surface_runtime import run_surfaces_cli

        try:
            if args.get("surfaces_store") is None:
                from .surface_store_path import surface_store

                here = _resolve_workspace(args["workspace"])
                with Client((args["state"] or _session_attr("state_for")(here)).resolve(), args["run"], args["version"]) as client:
                    default_store = surface_store(client, _synth_code_home())
            else:
                default_store = args["surfaces_store"]
            output, exit_code = run_surfaces_cli(args, default_store_path=default_store)
        except SurfaceGraphError as error:
            raise _cli_input_error(error.code, error.detail, ids=error.payload()) from error
        except SurfaceLuaError as error:
            raise _cli_input_error(error.code, error.detail, ids=error.to_dict()) from error
        except PanelMuxError as error:
            raise _cli_input_error(error.code, str(error)) from error
        print_text(output)
        if exit_code:
            raise SystemExit(exit_code)
        return
    if args["op"] == "mcp-events":
        require_synth_extra("mcp-events")
        require_feature(Feature.MCP)
        from .mcp_cli_support import run_mcp_events_cli

        code = run_mcp_events_cli(args, synth_code_home=_synth_code_home)
        if code:
            raise SystemExit(code)
        return
    if args["op"] == "chq":
        if args.get("viewer_key") is not None:
            raise _cli_input_error("viewer_read_only", "CHQ requires owner scope.", ids={"op": "chq"})
        code = require_feature(Feature.MCP).run_chq_cli(args)
        if code:
            raise SystemExit(code)
        return
    if args["op"] == "runtimes":
        code = _runtimes().run_cli(args)
        if code:
            raise SystemExit(code)
        return
    if args["op"] == "rex":
        from . import rex_cli

        if args["seq"] in rex_cli.LOCAL:
            return rex_cli.main(args)
    persistent_companion = (
        args["op"] == "auth-session"
        or (args["op"] == "side-angel" and args.get("angel_action") in {"app", "serve", "display", "auth-session"})
    )
    if args["op"] in (None, "open", "attach", "serve", "box") or args.get("mcp_action") == "serve" or persistent_companion:
        if args["op"] in (None, "open", "attach") and "memory" not in omitted and args.get("viewer_key") is None:
            from .memory.index import migrate_shared_index
            from .memory.paths import memory_home
            migrate_shared_index(memory_home())
        return _dispatch(
            args, launcher=launcher, offline=offline, parser=parser, research=research,
            export_ui_trace=export_ui_trace,
        )
    with _installer().command_guard():
        return _dispatch(
            args, launcher=launcher, offline=offline, parser=parser, research=research,
            export_ui_trace=export_ui_trace,
        )


def _dispatch(args, *, launcher, offline, parser, research, export_ui_trace=None):
    prompt = args.pop("prompt", None)
    if prompt is not None:
        try:
            _session_attr("validate_message")(prompt)
        except ValueError as error:
            parser.error(f"--prompt: {error}")
    viewer_key = args.pop("viewer_key")
    profile_override = args.pop("profile_override", None)
    rex_server = args.pop("rex_server", None)
    if rex_server is not None:
        from .rex_protocol import RexProtocolRefused, validate_unix_endpoint

        try:
            validate_unix_endpoint(rex_server)
        except RexProtocolRefused as error:
            raise _cli_input_error(error.code, str(error)) from error
    workspace = _resolve_workspace(args.pop("workspace"))
    state = args.pop("state")
    if args["resume_view"] is not None and args["op"] is None:
        _choose_resumed(args, state.resolve() if state else _session_attr("state_for")(workspace))
    if args["op"] == "box" and args["words"][:1] == ["start"] and args["run"] == parser.get_default("run"):
        from .slash import new_run_name

        args["run"] = new_run_name(args["run"])
    client_type = Client
    if args.get("op") == "side-angel" and args.get("angel_action") == "app":
        from .client import DesktopPanelClient

        client_type = DesktopPanelClient
    client = client_type(
        state.resolve() if state else _session_attr("state_for")(workspace),
        args.pop("run"),
        args.pop("version"),
        _read_viewer_key(viewer_key) if viewer_key else None,
    )
    client.must_be_offline = is_offline() and args["op"] in _OFFLINE_CONVERSATION_OPS
    from synth_code_plugins._sdk.public_adapter import owner

    scope = owner.set((client, workspace.resolve()))
    try:
        return _dispatch_owner(
            args, client, workspace, state, prompt, launcher, offline, parser, research,
            export_ui_trace=export_ui_trace, profile_override=profile_override, rex_server=rex_server,
        )
    finally:
        owner.reset(scope)


def _choose_resumed(args: dict[str, object], state: Path) -> None:
    """Turn `--resume NAME` into the run and view it means; refuse a name that means neither."""
    from .resume_target import ResumeRefused, SavedView, resume_target
    from .session_client.errors import SessionAttachError

    try:
        target = resume_target(state, args["run"], args["resume_view"])
    except SessionAttachError as error:
        raise _cli_input_error(error.code, str(error), ids={"stage": ResumeRefused.stage, "thread": args["resume_view"]}) from error
    except ResumeRefused as error:
        raise _cli_input_error(
            error.code, error.detail, hint="/resume lists the threads of this workspace.",
            ids={"stage": error.stage, "cause": error.cause.value, "thread": error.name},
        ) from error
    if isinstance(target, SavedView):
        return
    # A thread opens as its own run does, so its runtime starts where none is running.
    args.update(run=target.run, resume_view=None, op="open")


def _offer_box_changes(client: Client) -> None:
    """The person leaves: name what a box changed and nobody copied. It is kept."""
    from .agent_box import offer

    if client.viewer is not None or not sys.stderr.isatty():
        return
    try:
        owner = client.send("owner_view")
    except (OSError, Rejected):
        return  # the runtime is gone; the changes are kept and `/box` names them next time
    if (line := offer(owner, client.run)) is not None:
        print_text(line, file=sys.stderr)


def _account_first(client: Client, *, asks: bool) -> None:
    """No new run without an account. A saved run still opens, to be read."""
    from .core_accounts import SignInRequired, require_account
    from .session_client.attachment import LocalRunDiscovery
    from .sign_in_choice import sign_in_first

    try:
        sign_in_first() if asks else require_account()
    except SignInRequired as error:
        if client.run not in LocalRunDiscovery.saved_run_ids(client.state):
            raise _cli_input_error(error.code, error.code) from error


def _initial_profile(
    state: Path | None = None,
    *,
    workspace: Path | None = None,
    profile_override: Path | None = None,
) -> dict:
    from .profile_cli import ProfileCliRefused, resolve_initial_profile

    try:
        return resolve_initial_profile(workspace, state_dir=state, override_path=profile_override)
    except ProfileCliRefused as error:
        raise _cli_input_error(error.code, error.detail, ids=error.ids) from error


def _dispatch_owner(
    args, client, workspace, state, prompt, launcher, offline, parser, research, *,
    export_ui_trace=None, profile_override=None, rex_server=None,
    reach=None, show=None,  # `open`'s connection and the attached screen; None is the real one
):
    resume_view = args.pop("resume_view")
    op = args.pop("op")
    if resume_view is not None:
        if op is not None:
            raise _cli_input_error(
                "resume_subcommand_conflict",
                "--resume requires no subcommand",
                hint="Remove the subcommand when passing --resume.",
            )
        args["view"] = resume_view
        op = "attach"
    op = op or "open"
    attached = op == "attach"  # `open` becomes an attach to its own run further down
    serving_mcp = op == "mcp" and args.get("mcp_action") == "serve"
    opens_advisor_draft = op == "review-selection" and args.get("selection_verb") == "open-advisor"
    if client.viewer is not None and not serving_mcp and not opens_advisor_draft and op not in (
        "rpc",
        "follow",
        "query",
        "export",
        "html",
        "panel",
        "source-view",
    ):
        raise _cli_input_error(
            "viewer_read_only",
            f"Viewer scope is read-only; '{op}' is not permitted.",
            hint="Remove --viewer-key or use a read-only subcommand.",
            ids={"op": op},
        )
    require_synth_extra(op)
    _enforce_offline_gate(op, offline=offline)
    if offline and op == "mcp" and args.get("mcp_action") in {
        "app-open", "broker", "discover", "events", "events-list", "events-poll",
        "events-subscribe", "events-watch", "login", "task", "tools",
    }:
        raise _cli_input_error("offline", "This MCP operation requires a connection.", ids={"op": op})
    if op == "connections" and BUILD_EDITION is Edition.BETA:
        from . import connections_command

        if profile_override is not None or rex_server is not None or prompt is not None:
            raise _cli_input_error("connections_scope", "Connections needs an existing local thread.")
        try:
            with client:
                return connections_command.run(
                    client, workspace, args["source"], stdio=args["stdio"], observation=args["modal_observation"],
                )
        except PermissionError as error:
            raise _cli_input_error(
                "connections_owner_required", "Connections needs owner access.",
                hint="Reopen the local thread in the installed desktop and review the selection.",
            ) from error
        except FileNotFoundError as error:
            raise _cli_input_error(
                "connections_missing", "A local Connections file is missing.",
                hint="Check the installation and reopen the workspace.",
            ) from error
        except TimeoutError as error:
            raise _cli_input_error(
                "connections_timeout", "Connections timed out.", hint="Check the local runtime and retry.",
            ) from error
        except ValueError as error:
            raise _cli_input_error(
                "connections_input", "Invalid Connections request.", hint="Refresh the selection and try again.",
            ) from error
        except (OSError, RuntimeError) as error:
            raise _cli_input_error("connections_unavailable", "Connections is unavailable for this selection.") from error
    # `box start` opens a session, in a box, before anything is said in it. The rest is about the box of a session.
    box_words = args.pop("words") if op == "box" else None
    if box_words is not None:
        from . import box_command

        if box_words[:1] == ["start"]:
            op = "open"
        else:
            try:
                with client:
                    box_command.run_cli(box_words, client, sys.stdin, sys.stdout)
            except box_command.BoxRefused as refused:
                raise _cli_input_error("box_refused", str(refused)) from refused
            return
    if op == "profile":
        from .profile_cli import ProfileCliRefused
        from .profile_cli import run_cli as run_profile_cli

        try:
            print_text(run_profile_cli(args, workspace=workspace, state_dir=state))
        except ProfileCliRefused as error:
            raise _cli_input_error(error.code, error.detail, ids=error.ids) from error
        return
    if op == "context":
        from . import context_panel
        from .slash import binding_detail

        view: dict[str, object] = {"cursor": 0}
        if client.state.exists():
            try:
                view = client.send("owner_view")
            except (FileNotFoundError, ConnectionRefusedError, OSError, Rejected):
                view = {"cursor": 0}
        profile = view.get("profile") if view.get("profile_revision") is not None else None
        core_model = (
            binding_detail(profile["core"])
            if isinstance(profile, Mapping) and "core" in profile
            else "unconfigured"
        )
        model = context_panel.gather(client.run, view, workspace, core_model, state=client.state)
        if args.get("json"):
            print_text(context_panel.to_json(model))
        else:
            print_text(context_panel.plain(context_panel.render(model, args.get("width") or 120)))
        return
    if op == "side-agents":
        from .side_agents_preference import SideAgentsPreferenceError, run_cli

        try:
            journal_state = args.get("side_agents_state") or client.state
            print_text(run_cli(args, state_dir=state, journal_state=journal_state, run=client.run))
        except SideAgentsPreferenceError as error:
            raise _cli_input_error(error.code, error.detail) from error
        return
    if op == "serve" and args["foreground"]:
        from .rex_protocol import scrub_osc7577_env
        from .session import daemon_command

        client.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        command = daemon_command()
        os.execve(command[0], [*command, client.state, workspace], scrub_osc7577_env())
    if op == "serve":
        with client, _installer().command_guard():
            _session_attr("connect")(client, workspace, _initial_profile(state or client.state, workspace=workspace, profile_override=profile_override))
            print(json.dumps({"workspace": str(workspace), "run": client.run, "state": str(client.state),
                              "wire_version": client.version, "ready": True}))
        return
    if serving_mcp:
        from .session_glyph import GlyphPanelMounts
        from .session_mcp import server

        glyph_binding = None
        declarations = args.get("glyph_panel", ())
        if client.viewer is None:
            try:
                mounts = GlyphPanelMounts.from_cli(client, workspace, declarations)
            except (OSError, ValueError) as error:
                raise _cli_input_error("invalid_glyph_panel", str(error)) from error
            glyph_binding = mounts.binding
        elif declarations:
            raise _cli_input_error("glyph_panel_requires_owner", "--glyph-panel requires owner scope")
        with client:
            if client.viewer is None:
                with _installer().command_guard():
                    _session_attr("connect")(client, workspace, _initial_profile(state or client.state, workspace=workspace, profile_override=profile_override))
            server(client, glyph_binding=glyph_binding).run(transport="stdio")
        return
    if op == "mcp" and args.get("mcp_action") == "results":
        if not 1 <= args["limit"] <= 40:
            raise _cli_input_error("invalid_limit", "MCP results require a limit between 1 and 40.")
        with client:
            print(json.dumps(client.send("mcp.results", limit=args["limit"], before=args["before"])))
        return
    if op == "mcp" and args.get("mcp_action") == "approvals":
        from . import mcp_answers

        try:
            mcp_answers.run_cli(mcp_answers.AnswerChoice.of_person(client.state, client.run), args["choice"], sys.stdin, sys.stdout)
        except mcp_answers.ChoiceRefused as refused:
            raise _cli_input_error("mcp_approvals_need_a_terminal", str(refused)) from refused
        return
    if op == "mcp":
        code = require_feature(Feature.MCP).run_cli(args)
        if code:
            raise SystemExit(code)
        return
    if op == "auth-session":
        from .auth_session.pipe import run_pipe_operation, serve_pipe_session
        from .auth_session.service import AuthSessionService

        service = AuthSessionService(offline=offline)
        raw_arg = args.get("auth_session_input", "-")
        if raw_arg == "-":
            serve_pipe_session(sys.stdin.buffer, sys.stdout.buffer, service=service)
            return
        code = run_pipe_operation(str(raw_arg).encode("utf-8"), sys.stdout.buffer, service=service)
        if code != 0:
            raise SystemExit(code)
        return
    if op == "blocks":
        from . import block_cli
        from .blocks import BlockRefused

        try:
            with client:
                print_text(block_cli.run(client, args))
        except BlockRefused as refused:
            raise _cli_input_error(refused.code.value, str(refused), ids=refused.payload()) from refused
        return
    if op == "research":
        from . import research_run_cli
        from .research_runs.errors import ResearchRefused

        try:
            with client:
                print_text(research_run_cli.run(client, workspace, args))
        except ResearchRefused as refused:
            raise _cli_input_error(refused.code.value, str(refused), ids=refused.payload()) from refused
        return
    if op == "side-angel":
        if not feature_available(Feature.SIDE_AGENTS_MCP):  # Its module starts an MCP server and takes 0.3 s to load.
            raise EditionUnavailable(Feature.SIDE_AGENTS_MCP)
        from .companion import cli as companion_cli

        with client:
            return companion_cli.run(client, workspace, offline=offline, **args)
    if op == "serve-mcp":
        external = require_feature(Feature.SIDE_AGENTS_MCP)
        try:
            with _installer().command_guard(), client:
                external.serve(client, workspace, **args)
        except external.SERVE_REFUSALS as refusal:
            raise _cli_input_error(refusal.code, str(refusal), ids={"run": client.run}) from refusal
        return
    if op == "verify-draft":
        from .draft_verifier import VerificationRefused, read_request, verify_draft
        from .side_agents_mcp import BindingRefused

        try:
            request = read_request(args["request"])
            with _installer().command_guard(), client:
                result = verify_draft(client, workspace, args["provider"], request)
        except (BindingRefused, VerificationRefused) as refusal:
            raise _cli_input_error(refusal.code, str(refusal), ids={"run": client.run}) from refusal
        print(json_text(result))
        return
    if op == "agent-actions":
        from .research_actions import readback

        with client:
            print(json.dumps(readback(client), ensure_ascii=True))
        return 0
    if op in ("pressure", "tanha"):
        from importlib import import_module

        from .plugin_commands import run

        pack_cli = import_module(f"synth_code_plugins.{op}.cli")
        if not state:
            _session_attr("connect")(client, workspace, _initial_profile(client.state, workspace=workspace, profile_override=profile_override))
        with client:
            status = run(client, workspace, plugin_action="status", pack=op)
            code = pack_cli.run(args, client=client, workspace=workspace, pack_status=status.get("status"))
        if code:
            raise SystemExit(code)
        return
    if op == "plugins" and args["plugin_action"] == "download":
        from . import downloaded_packs
        from .extension_downloads import DownloadRefused

        try:
            if client.viewer is not None:
                raise DownloadRefused("pack_owner_required", "Downloading a pack requires owner scope")
            result = downloaded_packs.download(args["pack"], args["commit"], args["sha256"], offline=offline)
        except DownloadRefused as error:
            raise _cli_input_error(error.code, str(error), ids={"pack": args["pack"]}) from error
        print(json.dumps(result))
        return
    if op == "plugins":
        from synth_code_plugins._sdk.backend_process import BackendRefused

        from .plugin_commands import answer_text, cannot_start_line, refusal_fields, run

        local_withdrawal = args["plugin_action"] == "runtime" and args.get("runtime_action") in (
            "revoke", "revocation-status",
        )
        if not state and not local_withdrawal:
            _session_attr("connect")(client, workspace, _initial_profile(client.state, workspace=workspace, profile_override=profile_override))
        try:
            with client:
                result = run(client, workspace, **args)
        except BackendRefused as refusal:
            _print_error(refusal_fields(refusal))
            raise SystemExit(2) from refusal
        print_text(answer_text(result, terminal=sys.stdout.isatty()))
        if result.get("status") == "approval_required" and "effect" in result:
            from .session_command import session_command

            approve = session_command(client, workspace, "approve", result["effect"], result["digest"])
            print_text(f"Waiting for your approval: {approve}", file=sys.stderr)
            if args["plugin_action"] == "enable" and (missing := cannot_start_line(args["pack"])) is not None:
                print_text(missing, file=sys.stderr)
        return
    if op == "job":
        from .research_job_cli import ResearchJobUnknown, run_jobs

        with client:
            try:
                result = run_jobs(client, workspace, **args)
            except ResearchJobUnknown as unknown:
                raise _cli_input_error("research_job_unknown", str(unknown)) from unknown
        if result is not None:
            print(json.dumps(result))
        return
    if op == "rune-tutor":
        from synth_code_plugins._sdk.discovery import bundled_entries

        if not any(e.name == "econ" for e in bundled_entries("synth_code.bundled_packs")):
            raise _cli_input_error("pack_unavailable", "Install the matching Econ pack to open Rune tutor")
        from synth_code_plugins.econ.rune_native import open_tutor
        from synth_code_plugins.econ.rune_session import lessons

        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise _cli_input_error("terminal_required", "Rune tutor requires an interactive terminal")
        if args["lesson"] is not None and args["lesson"] not in lessons():
            raise _cli_input_error("unknown_lesson", "Unknown Rune puzzle ID")
        return open_tutor(client.state, args["actor"], args["lesson"])
    if op == "econ":
        from synth_code_plugins._sdk.discovery import bundled_entries

        if not any(e.name == "econ" for e in bundled_entries("synth_code.bundled_packs")):
            raise _cli_input_error("pack_unavailable", "Matching Econ pack unavailable")
        from synth_code_plugins.econ.backend.synth_econ_project import EconError
        from synth_code_plugins.econ.opening import OpenRefused, Request, open_studio

        if not state:
            _session_attr("connect")(client, workspace, _initial_profile(client.state, workspace=workspace, profile_override=profile_override))
        try:
            with client:
                open_studio(client, workspace, Request(
                    project=args["project"], question=args["new"], manifest_sha256=args["manifest_sha256"],
                    actor=args["actor"], collaborator=args["collaborator"], grader=args["grader"],
                    reader=args["reader"], open_browser=not args["no_browser"],
                ))
        except KeyboardInterrupt:
            return
        except OpenRefused as refusal:
            raise _cli_input_error(refusal.code.value, str(refusal), plain=True) from refusal
        except EconError as refusal:
            # qvd55: a side agent's panel held right.top, and the studio's refusal (`… needs four
            # free panel slots. Existing layout preserved.`) crashed as internal_error. It is the
            # owner's refusal row, in its own words: close a panel and open the desk again.
            raise _cli_input_error("econ_refused", str(refusal), plain=True) from refusal
        return
    if op == "source-feed":
        from synth_code_plugins._sdk.backend_process import BackendRefused
        from synth_code_plugins._sdk.contracts import ContractError
        from synth_code_plugins._sdk.glyph_follow import GlyphSourceError
        from synth_code_plugins._sdk.tools import PackLoadError

        from .extension_downloads import DownloadRefused
        from .pack_source import attach_source

        results_file = args.pop("results_file")
        if results_file is not None:
            if args["plugin"] != "hillclimb":
                raise _cli_input_error("invalid_results_file_plugin", "--results-file requires the Hillclimb pack")
            if args["source_spec"] not in (None, "hillclimb"):
                raise _cli_input_error(
                    "invalid_results_source_spec",
                    "Retained Hillclimb results require the hillclimb source specification",
                    ids={"plugin": args["plugin"], "subject": args["source_spec"]},
                )
            args["endpoint"] = results_file.absolute().as_uri()
        if args.pop("journal"):
            if args["plugin"] != "glyph":
                raise _cli_input_error(
                    "invalid_source_feed_plugin",
                    "Journal projection can only be followed by the Glyph pack",
                    ids={"plugin": args["plugin"]},
                )
            from .journal_glyph import journal_producer_path

            args["endpoint"] = str(journal_producer_path(client))
            args["journal_projection"] = True
        try:
            with client:
                attach_source(client, **args)
        except BackendRefused as error:
            raise _cli_input_error(error.code, error.cause, ids={"stage": error.stage}) from error
        except DownloadRefused as error:
            raise _cli_input_error(error.code, str(error), ids={"pack": args["plugin"]}) from error
        except PackLoadError as error:
            raise _cli_input_error("pack_load_failed", str(error), ids={"pack": args["plugin"]}) from error
        except GlyphSourceError as error:
            raise _cli_input_error(
                "plugin_backend_refused",
                str(error),
                ids={"plugin": args["plugin"], "subject": "payload_invalid"},
            ) from error
        except ContractError as error:
            refusal = error.refusal
            raise _cli_input_error(
                refusal.code.value,
                refusal.detail,
                ids={"plugin": refusal.plugin, "subject": refusal.subject},
            ) from error
        return
    if op == "source-view":
        from .source_view import open_source_view

        with client:
            open_source_view(
                client,
                args["source"],
                args["view"],
                revision=args["revision"],
                trial=args["trial"],
                panel=args["panel"],
                instance_id=args["instance"],
            )
        return
    if op == "convert-v1-history":
        from .legacy_history import convert

        journal_path = client.state / "journal.sqlite"
        if not journal_path.is_file():
            raise _cli_input_error(
                "history_source_not_found",
                f"Legacy journal does not exist: {journal_path}",
                ids={"journal": str(journal_path)},
            )
        destination = args["destination"]
        if not destination.parent.exists():
            raise _cli_input_error(
                "destination_parent_not_found",
                f"Destination parent directory does not exist: {destination.parent}",
                ids={"destination": str(destination)},
            )
        archive = convert(journal_path, client.run, destination)
        print(json.dumps({"rows": archive.rows, "unreadable": archive.unreadable}))
        return
    if op == "convert-v0.01-history":
        from .v001_history import V001Refusal, convert_v001

        try:
            public = convert_v001(args["store"], args["destination"])
        except V001Refusal as refusal:
            _print_error({"code": refusal.code.value, "detail": refusal.detail})
            raise SystemExit(2) from refusal
        print(json.dumps({
            "rows": public.rows,
            "unreadable": public.unreadable,
            "unsupported": [
                {"stream": r.stream, "sequence": r.sequence, "reason": r.reason.value, "label": r.label}
                for r in public.unsupported
            ],
        }))
        return
    if op == "review-selection":
        from . import review_selection

        print(json.dumps(review_selection.run(client, args)))
        return
    if op == "resource-plan":
        from .resource_plan import ResourcePlanError, read_plan, render_plan

        width = args.pop("width")
        try:
            with client:
                result = read_plan(client, **args)
            rendered = render_plan(result, width) if width is not None else json_text(result)
        except ResourcePlanError as error:
            raise _cli_input_error(error.code, str(error), ids={"effect": args["effect"]}) from error
        print_text(rendered)
        return
    if op == "resource-dispute":
        from . import resource_dispute_cli
        from .resource_dispute import ResourceDisputeError

        try:
            with client:
                result = resource_dispute_cli.run(client, args)
        except ResourceDisputeError as error:
            raise _cli_input_error(error.code.value, error.detail, ids={"source": args["source"]}) from error
        print(json_text(result))
        return
    if op == "review-workflow":
        workflow = require_feature(Feature.REVIEW_WORKFLOW)
        from .workflow_runtime import WorkflowError

        try:
            result = workflow.run(client, args, workspace=workspace)
        except WorkflowError as error:
            raise _cli_input_error(error.code.value, error.detail, ids=error.context) from error
        except workflow.ReviewWorkflowRefused as error:
            raise _cli_input_error(error.code, error.detail, ids={"stage": error.stage}) from error
        print(json.dumps(result))
        return
    if research is not None and op in research.COMMANDS:
        result = research.run(client, op, args)
        print_text(result if isinstance(result, str) else json.dumps(result))
        return
    if op == "follow":
        if (
            args.get("until") is None
            and not sys.stdin.isatty()
            and os.environ.get("SYNTH_CODE_ALLOW_UNBOUNDED_FOLLOW") != "1"
        ):
            raise _cli_input_error(
                "unbounded_follow_requires_tty_or_until",
                "`synth-code follow` without --until streams indefinitely and requires an interactive terminal.",
                hint="Pass `--until <seq>` for bounded non-interactive output, or use `synth-code trace --after <seq>`.",
                ids={"op": "follow"},
            )
        from .stream import follow, say_no_runtime

        for row in follow(client, **args, waiting=say_no_runtime):
            print(json.dumps(row), flush=True)
        return
    if op == "viewer":
        from .stream import viewer

        viewer_file = args["file"]
        if viewer_file.is_dir():
            raise _cli_input_error(
                "viewer_file_invalid",
                f"Viewer file path is a directory: {viewer_file}",
                ids={"file": str(viewer_file)},
            )
        try:
            print(json.dumps(viewer(client, args["id"], viewer_file, args["revoke"])))
        except RuntimeUnreachable:
            # Runtime refusals are already typed; never relabel them as a file error.
            raise
        except OSError as exc:
            raise _cli_input_error(
                "viewer_file_unreadable",
                _failed_line("The viewer file cannot be used", exc),
                ids={"file": str(viewer_file)},
            ) from exc
        return
    if op == "diagnostics":
        from .stream import diagnostic

        try:
            result = diagnostic(client, args["directory"], args["after"], args["ttl"])
        except RuntimeUnreachable:
            raise
        except (OSError, ValueError) as error:
            raise _cli_input_error("diagnostics_refused", str(error)) from error
        print(json.dumps(result))
        return
    if op == "purge-diagnostics":
        from .stream import purge

        if not args["directory"].is_dir():
            raise _cli_input_error("diagnostics_folder_missing", f"Folder not found: {args['directory']}")
        print(json.dumps({"removed": purge(args["directory"])}))
        return
    provider_choice = args.pop("provider", None)
    model_choice = args.pop("model", None)
    effort_choice = args.pop("effort", None)
    yolo_choice = args.pop("yolo", False)
    if yolo_choice and not auto_approve_available(BUILD_EDITION):
        raise AutoApproveUnavailable()
    opened_workspace = op == "open"
    if opened_workspace and sys.stdout.isatty():
        from .native import NativeRuntimeRefused, channel, product_version

        try:
            installed_version = product_version()
            updated_launcher = _installer().startup(
                installed_version, offline=offline, state=client.state, workspace=workspace,
                entrypoint=Path(sys.argv[0]).absolute(),
                offer_managed=launcher is None and channel(installed_version) == "stable",
            )
            if updated_launcher is not None:
                os.execv(updated_launcher, [str(updated_launcher), *sys.argv[1:]])
        except NativeRuntimeRefused:
            pass  # Explicit source-tree launchers can lack distribution metadata.
        if (notice := _runtimes().startup_notice(workspace)) is not None:
            print_text(notice)
    if op == "open" or (op in ("ask", "edit", "create", "start") and not state):
        _account_first(
            client, asks=not offline and op == "open" and sys.stdin.isatty() and sys.stdout.isatty()
        )
        from . import slash, subscriptions

        initial_profile = _initial_profile(state or client.state, workspace=workspace, profile_override=profile_override)
        if provider_choice is not None:
            bound = subscriptions.BINDINGS[provider_choice]
            initial_profile = initial_profile | {"core": bound, "side": bound}
        elif profile_override is None:
            initial_profile = subscriptions.starting_profile(initial_profile)
        with _installer().command_guard():
            (reach or _session_attr("connect"))(client, workspace, initial_profile)
        if op == "open" and (
            provider_choice is not None
            or model_choice is not None
            or effort_choice is not None
            or yolo_choice
        ):
            view = client.send("owner_view")
            active_profile = view.get("profile") or initial_profile
            revision = view.get("profile_revision")
            selections = []
            if model_choice is not None or effort_choice is not None:
                from . import model_refresh
                from .model_routes import CHATGPT, provider_routes

                # Verify both assignments before changing permissions or moving either role.
                requested = subscriptions.BINDINGS.get(provider_choice)
                by_provider = {}
                for role in ("core", "side"):
                    role_provider = requested or active_profile.get(role)
                    if not role_provider:
                        continue
                    if role_provider != CHATGPT and effort_choice in ("none", "max"):
                        raise _cli_input_error("invalid_reasoning_effort", f"{effort_choice} requires Codex on {role}.")
                    if role_provider not in by_provider:
                        by_provider[role_provider] = model_refresh.initial_selection(
                            client, role_provider, model_choice, effort_choice,
                        )
                    selection = by_provider[role_provider]
                    if selection is None:
                        route = provider_routes(CHATGPT) if role_provider == CHATGPT else None
                        name = model_choice if model_choice is not None else route.default_model if route else None
                        effort = f" at {effort_choice} effort" if effort_choice else ""
                        raise _cli_input_error(
                            "invalid_provider_model",
                            f"{name or 'A model'}{effort} is unavailable as an initial model for {role}.",
                            hint=(
                                "Choose a model shared by Core and side agents, "
                                "or use /model to select for one role."
                            ),
                            ids={"role": role, "provider": role_provider, "model": name},
                        )
                    selections.append((role, role_provider, *selection))
            if yolo_choice:
                if not auto_approve_available(getattr(client, "edition", Edition.PUBLIC)):
                    raise AutoApproveUnavailable()
                from .permission_mode import PermissionMode

                if active_profile.get("permissions") != PermissionMode.YOLO.value:
                    slash.permissions(client, active_profile, revision, PermissionMode.YOLO)
                    view = client.send("owner_view")
                    active_profile = view.get("profile") or active_profile
                    revision = view.get("profile_revision")
            if provider_choice is not None:
                bound = subscriptions.BINDINGS[provider_choice]
                if active_profile.get("core") != bound or active_profile.get("side") != bound:
                    subscriptions.assign(client, f"set {provider_choice} both", active_profile, revision)
                    view = client.send("owner_view")
                    active_profile = view.get("profile") or active_profile
            if any(active_profile.get(role) != provider for role, provider, _, _ in selections):
                raise _cli_input_error("invalid_provider_model", "The provider changed before model selection.")
            for role, role_provider, selected_model, selected_effort in selections:
                client.send(
                    "set_model",
                    role=role,
                    provider=role_provider,
                    model=selected_model,
                    effort=selected_effort,
                )
        if op == "open":
            if sys.stdin.isatty() and sys.stdout.isatty():
                from . import model_access

                model_access.ask_first(workspace, model_access.routes_of(client.send("snapshot")["model_targets"]))
            if box_words is not None:
                try:
                    if not box_command.run_cli(box_words, client, sys.stdin, sys.stdout):
                        return
                except box_command.BoxRefused as refused:
                    raise _cli_input_error("box_refused", str(refused)) from refused
            op = "attach"
            args.setdefault("view", "main")
    if op in ("ask", "edit", "create"):
        try:
            _session_attr("validate_message")(args["text"])
        except ValueError as error:
            raise _cli_input_error(
                "invalid_message",
                str(error),
                hint="Pass a non-empty message within the allowed length.",
                ids={"op": op},
            ) from error
        if op == "ask":
            try:
                result = _session_attr("message")(client, args["subject"], args["text"], args["id"])
            except Rejected as refusal:
                if isinstance(refusal.refusal, dict) and refusal.refusal.get("code") == "open_delegated_node_required":
                    refusal.refusal = {**refusal.refusal, "target": args["subject"]}
                raise
        else:
            from uuid import uuid4

            result = _session_attr("edit")(
                client,
                args["id"] or uuid4().hex,
                args["subject"],
                args["text"],
                create=op == "create",
            )
        print(json.dumps(result))
        _refuse_unfinished_turn(result)
        return
    if op == "note":
        from .session import revise

        print(
            json.dumps(
                revise(
                    client,
                    args["kind"],
                    args["scope"],
                    args["key"],
                    args["expected"],
                    args["text"],
                    args["id"],
                )
            )
        )
        return
    if op == "managed-run":
        from .managed_run_observation import (
            load_receipt,
            observe,
            observe_river_discovery,
            publish,
        )
        from .managed_runs import ManagedRunError

        try:
            action = args["managed_action"]
            if action == "river-discovery":
                result = observe_river_discovery(args["receipt"], args["sha256"])
            else:
                receipt = load_receipt(args["receipt"], args["sha256"])
                result = observe(receipt) if action == "inspect" else publish(receipt, args["glyph"])
        except ManagedRunError as error:
            raise _cli_input_error(error.code.value, error.detail) from error
        print(json.dumps(result))
        return
    if op == "skill":
        from . import downloaded_skills
        from .extension_downloads import DownloadRefused
        from .skills import GuideOperatorOnly, RexRefusal, action

        try:
            if args["verb"] == "download":
                if client.viewer is not None or not all(args[key] for key in ("name", "commit", "sha256")):
                    raise DownloadRefused(
                        "skill_download_invalid", "Owner scope, skill name, --commit and --sha256 are required",
                    )
                result = downloaded_skills.download(args["name"], args["commit"], args["sha256"], offline=offline)
            else:
                if args["commit"] is not None or args["sha256"] is not None:
                    raise DownloadRefused("skill_download_invalid", "Download pins require the download action")
                result = action(client, args["verb"], args["name"], workspace)
        except DownloadRefused as refusal:
            hint = "synth-code skill list" if refusal.code == "skill_not_installed" else None
            raise _cli_input_error(refusal.code, str(refusal), hint=hint, ids={"verb": args["verb"], "name": args["name"]}) from refusal
        except GuideOperatorOnly as refusal:
            raise _cli_input_error(refusal.code, str(refusal), ids={"verb": args["verb"], "name": args["name"]}) from refusal
        except RexRefusal as refusal:
            error = {"code": refusal.code, "stage": refusal.stage, "detail": str(refusal)}
            _print_error(error)
            raise SystemExit(2) from refusal
        except ValueError as refusal:
            raise _cli_input_error(
                "skill_not_found",
                str(refusal),
                ids={"verb": args["verb"], "name": args["name"]},
            ) from refusal
        print_text(result if isinstance(result, str) else json.dumps(result))
        return
    if op == "rpc":
        from .stdio import serve

        serve(client, sys.stdin.buffer, sys.stdout)
        return
    if op == "query":
        for row in _history().query(client, **args):
            print(json.dumps(row))
        return
    if op == "export":
        format_name, destination = args["format"], args["output"]
        if (format_name in {"glyph", "trace-bundle"}) != (destination is not None):
            raise _cli_input_error(
                "invalid_export_options",
                "Only Glyph and trace-bundle exports require --output",
                hint="Pass --output <path> with --format glyph or trace-bundle, or omit --output for other formats.",
                ids={"format": format_name},
            )
        if format_name == "metadata":
            for row in _history().export(client):
                print(json.dumps(row))
            return
        if format_name == "trace-bundle":
            from .trace_bundle import write_bundle

            print(json.dumps(write_bundle(client, destination, ui_trace=export_ui_trace), allow_nan=False))
            return
        if format_name in ("atif-v2", "atif-v2-events"):
            from .portals.trajectory import export
            print_text(export(client, format_name).decode("utf-8"), end="")
            return
        from .trajectory_export import export_atif, export_glyph

        result = export_atif(client) if format_name == "atif" else export_glyph(client, destination)
        print(json.dumps(result, allow_nan=False))
        return
    if op == "iterate":
        iteration = require_feature(Feature.ITERATION).iteration
        summary_bytes = _read_bytes_file(args["public_summary"], "public_summary")
        print(
            json.dumps(
                iteration(
                    client,
                    args["game"],
                    args["arm"],
                    args["id"],
                    args["filename"],
                    args["policy_sha"],
                    summary_bytes,
                )
            )
        )
        return
    if op == "rex-view":
        from .rex_lab_cli import (
            LAB_CLI_ACTIONS,
            emit_lab_refusal,
            emit_lab_result,
            extract_legacy_open_args,
            is_lab_open_invocation,
            run_lab_cli,
            run_lab_pane,
            run_studio_cli,
        )
        from .rex_lua import RexLuaRefused
        from .rex_view import RexJobRefused, custody, job_action

        action = args["action"]
        as_json = bool(args.get("as_json"))
        try:
            if action == "pane":
                return run_lab_pane(args, state_dir=client.state)
            if action in LAB_CLI_ACTIONS and (action != "open" or is_lab_open_invocation(args)):
                receipt = run_lab_cli(action, args, state_dir=client.state, launcher=launcher)
                emit_lab_result(receipt, as_json=as_json)
                return
            if action == "studio":
                receipt = run_studio_cli(args, client=client, workspace=workspace)
                emit_lab_result(receipt, as_json=as_json)
                return
            if action == "open":
                result = custody(client, **extract_legacy_open_args(args))
            elif action in {"lookup", "close"}:
                result = custody(client, **args)
            elif action == "remote-canvas":
                args.pop("action")
                result = require_feature(Feature.REX_REMOTE).remote_canvas(client.run, **args)
            elif action == "remote-tunnel":
                args.pop("action")
                result = require_feature(Feature.REX_REMOTE).remote_tunnel(client.run, **args)
            else:
                result = job_action(client, workspace, **args)
        except RexLuaRefused as refusal:
            emit_lab_refusal(refusal, as_json=as_json)
            raise SystemExit(2) from refusal
        except RexJobRefused as refusal:
            _print_error(refusal.payload())
            raise SystemExit(2) from refusal
        if result is not None:
            print(json.dumps(result))
        return
    if op == "rex":
        from .rex_lua import RexLuaRefused
        from .rex_lua import run as run_rex
        from .rex_view import RexJobRefused

        try:
            unused = {"window", "as_json", "mcp_tools", "describe", "action_args", "store_path"}
            result = run_rex(client, **{k: v for k, v in args.items() if k not in unused}, launcher=launcher)
            if result is not None:
                print(json.dumps(result))
        except (RexLuaRefused, RexJobRefused) as refusal:
            _print_error(refusal.payload())
            raise SystemExit(2) from refusal
        except Rejected as refusal:
            detail = refusal.refusal or refusal.fault or {"code": "engine_refused"}
            _print_error(detail)
            raise SystemExit(2) from refusal
        except OSError as error:
            _print_error({
                "service": "rex", "stage": "local_io", "code": "io_error", "detail": str(error),
            })
            raise SystemExit(2) from error
        return
    if op == "publish":
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        from . import share_check
        from .artifact_record import ArtifactRefused

        publish = artifacts.publish_brief if args.pop("brief", False) else artifacts.publish
        try:
            print(json.dumps(publish(client, **args, consent=share_check.at_terminal(workspace, sys.stdin, sys.stderr))))
        except (ArtifactRefused, share_check.ShareRefused) as refusal:
            _print_error(refusal.payload())
            raise SystemExit(2) from refusal
        return
    if op == "pin":
        require_feature(Feature.HOSTED_ARTIFACTS)
        from . import share_check
        from .panel_pin import PinRefused, pin_panel

        try:
            print(json.dumps(pin_panel(client, **args, consent=share_check.at_terminal(workspace, sys.stdin, sys.stderr))))
        except share_check.ShareRefused as refusal:
            _print_error(refusal.payload())
            raise SystemExit(2) from refusal
        except PinRefused as refusal:
            _print_error({
                "service": refusal.service, "stage": refusal.stage, "code": refusal.code.value,
                "detail": refusal.cause,
            })
            raise SystemExit(2) from refusal
        return
    if op in ("share", "unshare"):
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        from . import share_check
        from .artifact_record import ArtifactRefused

        try:
            consent = None if op == "unshare" else share_check.at_terminal(workspace, sys.stdin, sys.stderr)
            print(json.dumps(artifacts.share(client, args["seq"], consent, revoke=op == "unshare")))
        except (ArtifactRefused, share_check.ShareRefused) as refusal:
            _print_error(refusal.payload())
            raise SystemExit(2) from refusal
        return
    if op in ("archive-artifact", "restore-artifact"):
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        from .artifact_record import ArtifactRefused

        try:
            print(json.dumps(artifacts.set_archived(client, args["seq"], archived=op == "archive-artifact")))
        except ArtifactRefused as refusal:
            _print_error(refusal.payload())
            raise SystemExit(2) from refusal
        return
    if op == "swarm-file":
        print_text(require_feature(Feature.HOSTED_SERVICES).swarm_file(client, args["seq"]))
        return
    if op == "artifact":
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        if args["source"] is None and args["cite"] is None and args["classification"] is None:
            if args["seq"] is None:
                parser.error("artifact requires a publication sequence or --source")
            print_text(artifacts.fetch(client, args["seq"]))
            return
        require_feature(Feature.MEMORY)
        from .artifact_record import ArtifactRefused
        from .memory.errors import MemoryRefusal
        from .memory.hosted_source import SourceClassification, cite, retrieve

        try:
            if args["source"] is not None:
                if args["seq"] is not None or args["classification"] is not None:
                    parser.error("--source takes a citation ID without a sequence or classification")
                result = retrieve(client, workspace, args["source"])
            else:
                if args["seq"] is None or args["cite"] is None or args["classification"] is None:
                    parser.error("citing a source requires a publication sequence, --cite and --classification")
                result = cite(
                    client, workspace, args["seq"], args["cite"], SourceClassification(args["classification"]),
                )
        except (ArtifactRefused, MemoryRefusal) as refusal:
            _print_error(refusal.payload())
            raise SystemExit(2) from refusal
        print(json.dumps(result))
        return
    if op == "preview":
        from .operator import preview

        print_text(preview(client, args["subject"]))
        return
    if op == "propose" and args["action"] == "create":
        _refuse_create_on_existing(client, args["effect"], args["name"])
    if op == "execute":
        _execute(client, args["effect"])
        return
    if op == "approve":
        _approve(client, args["effect"], args["digest"], apply=not args["no_apply"])
        return
    if op == "auto-approve":
        _auto_approve(args["words"], bound_workspace(client), client.send)
        return
    if op == "approvals":
        approvals_mod = _approvals()
        data = approvals_mod.listing(client, _history().events(client), include_effect_state=True)
        print_text(json.dumps(data) if args["json"] else approvals_mod.format_listing(data, full_digest=True))
        return
    if op == "cancel":
        from .command_launch import (
            cancel_job,  # SYN-6712: a command job id cancels the job
        )

        cancelled = cancel_job(client.state, args["subject"])
        if cancelled is not None:
            print(json.dumps({"job": args["subject"], "cancelled": cancelled}))
            return
        args = {"id": args["subject"]}
    if op == "steer":
        from uuid import uuid4

        args["operation"] = args["operation"] or uuid4().hex
    if op == "later":
        op = "defer"
    if op == "resume-provider":
        op = "resume_provider"
        args = {"provider": args["subject"]}
    if op == "logout":
        from .account import lifecycle
        from .account_refusal import signed_out_line

        receipt = _offline_logout() if offline else lifecycle("logout")
        print_text(signed_out_line(receipt) if sys.stdout.isatty() and not args.get("as_json") else json.dumps(receipt))
        return
    if op == "search":
        file = client.send("read", name=args["name"])
        print(
            json.dumps(
                {
                    "sha256": file["sha256"],
                    "lines": [
                        i
                        for i, line in enumerate(file["content"].splitlines(), 1)
                        if args["query"] in line
                    ],
                }
            )
        )
        return
    if op == "index":
        import asyncio

        index = require_feature(Feature.INDEX)
        lookup, remember = index.lookup, index.remember
        payload = _read_json_file(args["arguments"], "arguments")
        print(
            json.dumps(
                asyncio.run(
                    remember(
                        client,
                        payload,
                        args["id"],
                        args["cause"],
                    )
                    if args["id"]
                    else lookup(payload)
                )
            )
        )
        return
    if op == "account":
        if args.get("chatgpt_usage"):
            if offline:
                raise _cli_input_error("offline", "ChatGPT usage requires a connection.")
            from .codex_sub import desktop_usage

            print(json.dumps(desktop_usage()))
            return
        from . import side_grant_cli

        if not side_grant_cli.terms_given(args):
            raise _cli_input_error("side_grant_terms_required", "--make-side-grant takes --grant-limit and --grant-lasts.")
        if side_grant_cli.asked(args):
            from .side_grant_owner import OwnerRefused

            if offline:
                raise _cli_input_error("offline", "Side grants require a connection.")
            try:
                print_text(side_grant_cli.run(args))
            except OwnerRefused as refused:
                known = {"upstream_status": refused.status, "grant_id": refused.grant_id}
                ids = {name: value for name, value in known.items() if value is not None}
                raise _cli_input_error(refused.code.value, refused.line, ids=ids or None) from refused
            return
        if args["core"] is not None and not args["usage"]:
            raise _cli_input_error("usage_required", "--core belongs to `synth-code account --usage`.")
        if args["usage"]:
            if offline:
                raise _cli_input_error("offline", "Reading limits requires a connection.")
            from .account_usage import command_text

            print_text(command_text(args["core"], as_json=args["json"]))
            return
        since, until, cursor = args["since"], args["until"], args["cursor"]
        if (since is None) != (until is None) or (cursor is not None and since is None):
            raise _cli_input_error(
                "usage_window_required",
                "Set both --since and --until when supplying custom bounds or a records cursor.",
            )
        if offline:
            if args["records"] or cursor is not None or since is not None or until is not None:
                raise _cli_input_error("offline", "Reading remote usage records requires a connection.", ids={"op": "account"})
            from .account import local_status

            status = local_status()
            if args["json"]:
                print(json.dumps(status))
            else:
                from .account_summary import account_summary_lines

                print_text("\n".join(account_summary_lines(status)))
            return
        options = {
            "period": args["period"],
            "include_records": args["records"] or cursor is not None,
            "cursor": cursor,
            "bounds": (since, until) if since is not None else None,
        }
        if feature_available(Feature.HOSTED_SERVICES):
            status = require_feature(Feature.HOSTED_SERVICES).account_status(**options)
        else:
            from .account import account_status

            status = account_status(**options)
        if args["json"] or options["include_records"]:
            print(json.dumps(status))
        else:
            from .account_summary import account_summary_lines

            print_text("\n".join(account_summary_lines(status)))
        return
    if op == "login":
        from .account import InvalidInferenceConsent, lifecycle, login_line
        from .oauth import SignInTimedOut, stop_words

        plain = not args["json"]
        try:
            result = lifecycle(
                "login",
                **login_lifecycle_options(args),
                allow_browser_login=sys.stdin.isatty() and sys.stderr.isatty(),
            )
        except InvalidInferenceConsent as error:
            raise _cli_input_error(
                "invalid_inference_consent",
                "The Inkling spending limit asked for this sign-in is not allowed. "
                "Run `synth-code login` with no other options to use the standard limit.",
                ids={"op": "login"},
                plain=plain,
            ) from error
        except SignInTimedOut as error:
            raise _cli_input_error(
                "login_timed_out",
                f"{error} Run `synth-code login` to try again, "
                "or `synth-code login --device` to sign in with a code instead.",
                ids={"op": "login"},
                plain=plain,
            ) from error
        except RuntimeError as error:
            prefix = "Synth account request failed: "
            if not str(error).startswith(prefix):
                raise
            code = str(error).removeprefix(prefix)
            ended = stop_words(code)
            raise _cli_input_error(
                code,
                f"{ended} Run `synth-code login` to try again." if ended else
                "Sign-in could not finish. Check your connection and run `synth-code login` again.",
                ids={"op": "login"},
                plain=plain,
            ) from error
        print_text(json.dumps(result) if args["json"] else login_line(result))
        return
    if op == "swarm-start":
        identity = args.pop("id")
        seq = client.send(
            "record",
            id=identity + "-request",
            kind="swarms.request",
            cause=args.pop("cause"),
            summary=json.dumps(args, sort_keys=True),
        )
        result = client.send("turn", id=identity, role="swarm-dispatch", cause=seq["seq"])
        print(json.dumps(result))
        _refuse_unfinished_turn(result)
        return
    if op == "swarm-result":
        services = require_feature(Feature.HOSTED_SERVICES)
        print(json.dumps(services.remember_result(client, args["remote_run"])))
        return
    if op == "skills":
        from .skills import setup

        skill_workspace = args["skill_workspace"]
        if not skill_workspace.exists():
            raise _cli_input_error(
                "skills_dir_not_found",
                f"Skills workspace directory does not exist: {skill_workspace}",
                hint="Pass an existing project directory, e.g. `synth-code skills .`",
                ids={"path": str(skill_workspace)},
            )
        if not skill_workspace.is_dir():
            raise _cli_input_error(
                "skills_dir_invalid",
                f"Skills workspace path is not a directory: {skill_workspace}",
                hint="Pass the project directory, not a file inside it",
                ids={"path": str(skill_workspace)},
            )
        print(json.dumps(setup(skill_workspace, args["rex"])))
        return
    if op == "html":
        from .report import report

        events = []
        while page := client.page(events[-1]["seq"] if events else 0):
            events.extend(page)
        print_text(report(events))
        return
    for field in ("profile", "pair"):
        if field in args:
            args[field] = _read_json_file(args[field], field)
    if op == "attach":
        from .journal_glyph import journal_projection
        from .relaunch import program_argv
        from .research_receipt import has_operations
        from .rex_protocol import capture_osc7577_token, reload_osc7577_env

        workspace_view_fn = _view_attr("workspace_view")
        run_curses_fn = _view_attr("run_curses")
        workspace_view_busy = _view_attr("WorkspaceViewBusy")
        capture_osc7577_token()
        try:
            workspace = bound_workspace(client)
        except (TimeoutError, ConnectionResetError):
            workspace = bound_workspace(client)
        if args.get("event") is None and client.viewer is None and has_operations(client.state):
            from .research_actions import resume_glyph_feeds

            try:
                resume_glyph_feeds(client, workspace)
            except (OSError, ValueError) as error:
                print_text(f"Glyph observer recovery: {error}", file=sys.stderr)
        if show is None:
            # Load interactive terminal modules before curses enters alt-screen
            # so slow imports never leave a blank 61-byte pane waiting for first paint.
            from . import terminal as _preload_terminal
            del _preload_terminal
        os.environ.setdefault("ESCDELAY", "25")
        while True:
            reload_state = {}
            try:
                with (
                    workspace_view_fn(client.state, client.run, args["view"]) as (saved, save),
                    journal_projection(client, defer=True) as start_projection,
                ):
                    if args.get("event") is not None:
                        at = args["event"]
                        client.event(at)
                        saved = saved | {"event": at, "detail_offset": 0}
                    def save_for_reload(fields, retained=reload_state):
                        if args["view"] is None:
                            retained.update(fields)
                        save(fields)

                    next_run = (show or run_curses_fn)(
                        partial(
                            terminal, prompt=prompt, development=launcher is not None,
                            after_first_paint=start_projection,
                            trial_environ=os.environ, rex_server=rex_server, attached=attached,
                            reload_program=program_argv(launcher)[0],
                        ),
                        client, saved, save_for_reload, workspace,
                        mouse=True,
                        state_dir=client.state,
                    )
            except workspace_view_busy as exc:
                import shlex
                from uuid import uuid4

                command = _view_command(
                    launcher,
                    workspace,
                    client,
                    explicit_state=state is not None,
                    opened_workspace=opened_workspace,
                    view=f"terminal-{uuid4().hex[:12]}", rex_server=rex_server,
                )
                if args.get("event") is not None:
                    command.extend(["--event", str(args["event"])])
                raise SystemExit(
                    f"{exc} Return to the original terminal or open a separate view:\n"
                    f"{shlex.join(command)}"
                ) from exc
            from .terminal_surfaces import TerminalExit

            if next_run is TerminalExit.RELOAD:
                from uuid import uuid4

                client.close()
                view = args["view"]
                if view is None:
                    view = f"terminal-{uuid4().hex[:12]}"
                    with workspace_view_fn(client.state, client.run, view) as (_, save_reload):
                        save_reload(reload_state)
                command = _reload_command(launcher, workspace, client, view, rex_server=rex_server)
                os.execvpe(command[0], command, reload_osc7577_env(os.environ))
            if next_run is None:
                _offer_box_changes(client)
                return
            args["event"] = None
            must_be_offline = client.must_be_offline
            client = Client(client.state, next_run, client.version)
            client.must_be_offline = must_be_offline
            prompt = None
    result = (
        client.page(args["after"])
        if op == "inspect"
        else client.send(op, **args)
    )
    print(json.dumps(result, ensure_ascii=True))
    if op in ("end", "cancel"):
        _offer_box_changes(client)
    if op == "turn":
        _refuse_unfinished_turn(result)


if __name__ == "__main__":
    raise SystemExit(main())
