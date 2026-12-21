"""Command line and return-to-run terminal for Synth Code."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import traceback
from collections.abc import Mapping
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from . import approvals, history, installer, runtimes, ui_trace
from .approval_errors import DeliveryState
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
    require_skill_action,
)
from .operator import preview
from .permission_mode import PermissionMode
from .runtime_refusal import RuntimeUnreachable
from .runtimes import RuntimeControlRefused
from .session import connect, edit, message, state_for, validate_message
from .synth_extra import SynthExtraMissing
from .terminal import terminal
from .view import TerminalRequiredError, WorkspaceViewBusy, run_curses, workspace_view

# CLI commands that need the optional ``synth`` extra, keyed to the module it provides.
_SYNTH_EXTRA_MODULES = {
    "account": "synth_ai",
    "index": "synth_ai",
    "login": "synth_ai",
    "logout": "synth_ai",
    "mcp": "mcp",  # lane:mcphost
    "mcp-events": "mcp",  # lane:mcphost
}


def require_synth_extra(op):
    """Refuse a command whose ``synth`` extra module is not installed, naming the extra."""
    module = _SYNTH_EXTRA_MODULES.get(op)
    if module is not None and find_spec(module) is None:
        raise SynthExtraMissing(op)


def _view_command(
    launcher, workspace, client, *, explicit_state, opened_workspace, view, rex_server=None
):
    command = list(launcher or [str(Path(sys.argv[0]).absolute())])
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
    command = list(launcher or [str(Path(sys.argv[0]).absolute())])
    command.extend([
        "--workspace", str(workspace), "--state", str(client.state),
        "--run", client.run, "--wire-version", str(client.version),
        "--resume", view,
    ])
    if rex_server is not None:
        command.extend(["--rex-server", rex_server])
    command.extend(ui_trace.forwarded_args())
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
        print(line)
        parser.exit(0)


class CliInputError(Exception):
    """Typed refusal for invalid CLI boundary inputs (missing paths, bad flags, etc.)."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        hint: str | None = None,
        ids: dict[str, object] | None = None,
        exit_code: int = 2,
        plain: bool = False,
    ):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.hint = hint
        self.ids = ids
        self.exit_code = exit_code
        self.plain = plain

    def plain_text(self) -> str:
        """The refusal as plain sentences, without its internal code (SYN-6701)."""
        return self.detail + (" " + self.hint if self.hint else "")

    def payload(self) -> dict[str, object]:
        body: dict[str, object] = {
            "code": self.code,
            "service": "synth-code-cli",
            "stage": "cli",
            "detail": self.detail,
        }
        if self.hint:
            body["hint"] = self.hint
        if self.ids:
            body["ids"] = self.ids
        return body


def _resolve_workspace(raw: Path) -> Path:
    """Validate and resolve a --workspace path, raising a typed CliInputError on failure."""
    raw_str = str(raw)
    if not raw_str or "\x00" in raw_str:
        raise CliInputError(
            "workspace_invalid",
            f"Invalid workspace path: {raw_str!r}",
            hint="Pass a valid existing directory path to --workspace.",
            ids={"workspace": raw_str},
        )
    try:
        resolved = raw.resolve()
        exists = resolved.exists()
    except (OSError, ValueError) as exc:
        raise CliInputError(
            "workspace_invalid",
            f"Workspace path cannot be resolved ({type(exc).__name__}): {raw_str}",
            hint="Pass a valid existing directory path to --workspace.",
            ids={"workspace": raw_str},
        ) from exc
    if not exists:
        raise CliInputError(
            "workspace_not_found",
            f"Workspace path does not exist: {resolved}",
            hint="Pass an existing directory with --workspace or create it first.",
            ids={"workspace": str(resolved)},
        )
    try:
        is_dir = resolved.is_dir()
    except OSError as exc:
        raise CliInputError(
            "workspace_not_readable",
            f"Workspace path cannot be inspected ({type(exc).__name__}): {resolved}",
            ids={"workspace": str(resolved)},
        ) from exc
    if not is_dir:
        raise CliInputError(
            "workspace_not_directory",
            f"Workspace path is not a directory: {resolved}",
            hint="Pass a directory path to --workspace.",
            ids={"workspace": str(resolved)},
        )
    if not os.access(resolved, os.R_OK):
        raise CliInputError(
            "workspace_not_readable",
            f"Workspace directory is not readable: {resolved}",
            hint="Check directory permissions on the workspace path.",
            ids={"workspace": str(resolved)},
        )
    return resolved


def _default_open_workspace(cwd: Path) -> Path:
    home = Path.home().resolve()
    if cwd != home or not state_for(home).resolve().is_relative_to(home):
        return cwd

    # The native runtime requires workspace and private state to be disjoint.
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    workspace = data_home / "synth-code" / "workspace"
    try:
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise CliInputError(
            "default_workspace_unavailable",
            "The default Synth Code workspace could not be created.",
            hint="Open Synth Code from a project directory or pass --workspace.",
        ) from error
    return workspace


def _read_viewer_key(path: Path) -> str:
    """Read a --viewer-key file or raise a typed CliInputError."""
    raw_str = str(path)
    if not raw_str or "\x00" in raw_str:
        raise CliInputError(
            "viewer_key_invalid",
            f"Invalid viewer key path: {raw_str!r}",
            ids={"viewer_key": raw_str},
        )
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise CliInputError(
            "viewer_key_unreadable",
            f"Viewer key file cannot be read ({type(exc).__name__}): {raw_str}",
            hint="Pass a readable UTF-8 file to --viewer-key.",
            ids={"viewer_key": raw_str},
        ) from exc


def _read_json_file(path: Path, field_name: str) -> object:
    """Read and parse a JSON file argument, raising a typed CliInputError on failure."""
    raw_str = str(path)
    if not raw_str or "\x00" in raw_str:
        raise CliInputError(
            "input_file_invalid",
            f"Invalid {field_name} path: {raw_str!r}",
            ids={field_name: raw_str},
        )
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise CliInputError(
            "input_file_not_found",
            f"{field_name} file does not exist: {raw_str}",
            ids={field_name: raw_str},
        ) from exc
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise CliInputError(
            "input_file_unreadable",
            f"{field_name} file cannot be read ({type(exc).__name__}): {raw_str}",
            ids={field_name: raw_str},
        ) from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliInputError(
            "input_json_invalid",
            f"{field_name} is not valid JSON: {exc}",
            ids={field_name: raw_str},
        ) from exc


def _read_bytes_file(path: Path, field_name: str) -> bytes:
    """Read a binary file argument, raising a typed CliInputError on failure."""
    raw_str = str(path)
    if not raw_str or "\x00" in raw_str:
        raise CliInputError(
            "input_file_invalid",
            f"Invalid {field_name} path: {raw_str!r}",
            ids={field_name: raw_str},
        )
    try:
        return path.read_bytes()
    except FileNotFoundError as exc:
        raise CliInputError(
            "input_file_not_found",
            f"{field_name} file does not exist: {raw_str}",
            ids={field_name: raw_str},
        ) from exc
    except (OSError, ValueError) as exc:
        raise CliInputError(
            "input_file_unreadable",
            f"{field_name} file cannot be read ({type(exc).__name__}): {raw_str}",
            ids={field_name: raw_str},
        ) from exc


def _replace_command(effect: str, name: str) -> str:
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
    raise CliInputError(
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
    if not apply:
        result = client.send("approve", effect=effect, digest=digest)
        print(json.dumps({
            "effect": effect,
            "approved": True,
            "applied": False,
            "next": f"synth-code execute {effect}",
            **({"result": result} if result is not None else {}),
        }, ensure_ascii=True))
        return
    try:
        outcome = approvals.approve_with_receipt(client, effect, digest)
    except approvals.ApprovalStale as stale:
        raise CliInputError(
            stale.code,
            str(stale),
            hint="Run `synth-code approvals --json` and approve with the current digest.",
            ids={"op": "approve", "effect": effect, "shown": digest, "current": stale.card.digest},
        ) from stale
    except approvals.ApprovalFailed as failed:
        hint = failed.recovery or (
            f"Run `synth-code approvals --json` to see whether {effect} is still pending, "
            "and `synth-code trace` for the record."
        )
        raise CliInputError(
            failed.code,
            str(failed),
            hint=hint,
            ids={"op": failed.stage.value, "effect": effect,
                 "delivery_state": failed.delivery_state.value, "retryable": failed.retryable},
        ) from failed
    receipt = outcome.receipt
    uncertain = receipt is not None and receipt.delivery_state == DeliveryState.DELIVERY_UNCERTAIN.value
    print(json.dumps({
        "effect": effect,
        "approved": True,
        "applied": not uncertain,
        "message": outcome.message,
        **({"receipt": receipt.to_dict()} if receipt is not None else {}),
        **({"next": f"Run `synth-code approvals --json` and `synth-code trace` to see whether {effect} "
                    "was applied; do not approve it again."} if uncertain else {}),
    }, ensure_ascii=True))
    if uncertain:
        raise SystemExit(APPROVE_UNCERTAIN_EXIT)


def _write_crash_report(failure: BaseException) -> tuple[str, Path]:
    """Persist an unexpected CLI traceback to a log file and return (report_id, log_path)."""
    report_id = f"sc-{uuid4().hex[:12]}"
    formatted = "".join(traceback.format_exception(type(failure), failure, failure.__traceback__))
    candidates = [
        Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        / "synth-code"
        / "crash-reports",
        Path(tempfile.gettempdir()) / "synth-code-crash-reports",
    ]
    for directory in candidates:
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            log_path = directory / f"{report_id}.log"
            log_path.write_text(formatted, encoding="utf-8")
            return report_id, log_path
        except OSError:
            continue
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
        raise CliInputError("invalid_project_id", "Project ID must be a non-empty string.")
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
            "adapted_suggestion",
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
        PreferenceStore,
        validate_preference_key_value,
    )

    project_id = _resolve_memory_project_id(args.get("memory_project"), workspace)
    assignments: list[str] = list(args.get("pref_set") or [])
    do_reset = bool(args.get("pref_reset"))
    if do_reset and assignments:
        raise CliInputError("conflicting_options", "Cannot combine --reset and --set in the same command.")

    parsed_pairs: list[tuple[str, str]] = []
    for raw_item in assignments:
        if "=" not in raw_item:
            raise CliInputError(
                "invalid_preference_assignment",
                f"Expected KEY=VALUE for --set, got {_redact_text(raw_item)!r}.",
            )
        raw_key, _, raw_val = raw_item.partition("=")
        try:
            key, val = validate_preference_key_value(raw_key, raw_val)
        except PreferenceAuthorityForbiddenError as error:
            allowed_keys = ", ".join(sorted(ALLOWED_PREFERENCE_DOMAINS))
            raise CliInputError(
                error.code,
                _redact_text(error.detail),
                hint=f"Only interaction preference keys are allowed ({allowed_keys}).",
                ids={"key": _redact_text(error.key)},
            ) from error
        except PreferenceError as error:
            raise CliInputError(error.code, _redact_text(error.detail)) from error
        parsed_pairs.append((key, val))

    store_path = Path(args["memory_store_path"]) if args.get("memory_store_path") is not None else (
        _synth_code_home() / "interaction-preferences.json"
    )
    clean_reason = _redact_text(str(args.get("pref_reason") or ""))
    layer = str(args.get("pref_layer") or "project_setting")

    try:
        store = PreferenceStore(store_path)
        applied = []
        if do_reset:
            applied.append(
                store.reset_project(project_id, reason=clean_reason or "CLI reset project preferences")
            )
        for key, val in parsed_pairs:
            applied.append(store.set_preference(project_id, key, val, layer=layer, reason=clean_reason))
        resolved = store.resolve_all(project_id)
        history_entries = store.history(project_id)
    except PreferenceAuthorityForbiddenError as error:
        raise CliInputError(
            error.code,
            _redact_text(error.detail),
            ids={"key": _redact_text(error.key)},
        ) from error
    except PreferenceError as error:
        raise CliInputError(error.code, _redact_text(error.detail)) from error

    payload = _redact_payload(
        {
            "schema": PREFERENCE_STORE_SCHEMA,
            "project_id": project_id,
            "store_path": str(store_path),
            "adaptation_opt_in": store.is_adaptation_opt_in(project_id),
            "adaptation_paused": store.is_adaptation_paused(project_id),
            "effective": {k: resolved[k].to_dict() for k in sorted(resolved)},
            "values": {k: resolved[k].value for k in sorted(resolved)},
            "revisions_applied": [rev.to_dict() for rev in applied],
            "revision_count": len(history_entries),
            "redacted": True,
        }
    )
    if args.get("memory_json"):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"Interaction preferences (project={payload['project_id']}, "
            f"adaptation_opt_in={payload['adaptation_opt_in']}, "
            f"adaptation_paused={payload['adaptation_paused']}):"
        )
        for key, entry in payload["effective"].items():
            print(f"  {key}: {entry['value']} ({entry['source_layer']}, rev={entry['revision']})")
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
        raise CliInputError(error.code, _redact_text(error.detail)) from error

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
            print(f"Budgeted recall disabled for project {payload['project_id']} (workspace opt-in is off).")
        elif not payload["selected"]:
            print(
                f"No matching recall entries for project {payload['project_id']} "
                f"(omitted={payload['omitted_count']})."
            )
        else:
            print(
                f"Budgeted recall (project={payload['project_id']}, "
                f"tokens={payload['tokens_used']}/{payload['budget_tokens']}, "
                f"bytes={payload['bytes_used']}/{payload['budget_bytes']}, "
                f"omitted={payload['omitted_count']}):"
            )
            for item in payload["selected"]:
                print(
                    f"  [{item['kind']}] {item['entry_id']}: {item['summary']} "
                    f"(receipt={item['audit_receipt_id']})"
                )
    return 0


def _run_memory_forget(args: dict[str, Any], *, workspace: Path) -> int:
    from .budgeted_recall import RECALL_STORE_SCHEMA, BudgetedRecallStore, RecallError

    entry_id = str(args["entry_id"]).strip()
    if not entry_id or "\x00" in args["entry_id"]:
        raise CliInputError("invalid_entry_id", "Recall entry ID must be a non-empty string.")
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
            raise CliInputError(
                "entry_not_found",
                f"Recall entry {_redact_text(entry_id)!r} was not found.",
                ids={"entry_id": _redact_text(entry_id)},
            )
        if project_filter is not None and existing.workspace_id != project_filter:
            raise CliInputError(
                "entry_project_mismatch",
                f"Recall entry {_redact_text(entry_id)!r} does not belong to project {_redact_text(project_filter)!r}.",
                ids={"entry_id": _redact_text(entry_id), "project_id": _redact_text(project_filter)},
            )
        forgotten = store.forget_optional(entry_id)
    except RecallError as error:
        raise CliInputError(error.code, _redact_text(error.detail)) from error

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
        print(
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
    raise CliInputError("unknown_memory_action", f"Unsupported memory action: {verb!r}.")


def _add_mcp_events_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="mcp_events_action", required=True)
    p_health = sub.add_parser("health", help="Show redacted MCP event subscription stream health")
    p_health.add_argument("--home", dest="mcp_events_home", type=Path, default=None, help="Path to MCP home directory")
    p_health.add_argument("--server", dest="mcp_events_server", default=None, help="Filter diagnostics to one server id")
    p_health.add_argument("--json", dest="mcp_events_json", action="store_true", help="Emit JSON output")

    p_match = sub.add_parser("match", help="Evaluate an MCP event selector against a candidate event")
    p_match.add_argument("selector", help="Selector (e.g. mcp:codex/draft_ready or mcp:codex/event:draft_ready)")
    p_match.add_argument("--event-json", default=None, help="JSON object representing a normalized McpEvent")
    p_match.add_argument("--server", dest="mcp_events_server", default=None, help="Event server id")
    p_match.add_argument("--method", default="notifications/events/event", help="MCP notification method")
    p_match.add_argument("--kind", default=None, help="Explicit McpEventKind value")
    p_match.add_argument("--event-name", default=None, help="Named SEP-3415 event name")
    p_match.add_argument("--event-id", default="evt-cli", help="Event id")
    p_match.add_argument("--json", dest="mcp_events_json", action="store_true", help="Emit JSON output")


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

    p_lua = sub.add_parser("lua-check", help="Validate Lua syntax via luac -p and preview sandboxed dry-run")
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


def _observe_local_experimental_catalog(workspace: Path | None = None):
    from .readiness_snapshot import (
        HillclimbGepaProbe,
        LocalIndexProbe,
        build_experimental_catalog,
    )

    gepa_ai_available = find_spec("synth_code_plugins.gepa_ai") is not None
    hillclimb_installed = find_spec("synth_code_plugins.hillclimb") is not None
    local_index_installed = find_spec("synth_code.local_index_readonly") is not None
    docker_available = shutil.which("docker") is not None
    snapshot_candidates = [_synth_code_home() / "index.sqlite"]
    if workspace is not None:
        snapshot_candidates.append(Path(workspace) / ".synth-code" / "index.sqlite")
    present_snapshot = next((p for p in snapshot_candidates if p.is_file()), None)
    snapshot_present = present_snapshot is not None
    snapshot_readable = bool(present_snapshot is not None and os.access(present_snapshot, os.R_OK))
    return build_experimental_catalog(
        experiments_enabled=False,
        gepa_ai_available=gepa_ai_available,
        gepa_ai_enabled=gepa_ai_available,
        hillclimb=HillclimbGepaProbe(
            opt_in_enabled=False,
            installed=hillclimb_installed,
            docker_available=docker_available,
            python_available=True,
            python_version_compatible=sys.version_info >= (3, 11),
            customer_api_key_present=_customer_api_key_present(),
        ),
        local_index=LocalIndexProbe(
            opt_in_enabled=False,
            installed=local_index_installed,
            python_available=True,
            snapshot_present=snapshot_present,
            snapshot_readable=snapshot_readable,
        ),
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
            candidates.append(state_for(Path(workspace).expanduser().resolve()))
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

    catalog = _observe_local_experimental_catalog(workspace)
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
        docker_available=shutil.which("docker") is not None,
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
        installed=shutil.which("rex") is not None,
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
    except CliInputError as refusal:
        if refusal.plain:
            print(refusal.plain_text(), file=sys.stderr)
        else:
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        raise SystemExit(refusal.exit_code) from refusal
    except installer.InstallRefused as refusal:
        installer.print_refusal(refusal)
        raise SystemExit(2) from refusal
    except RuntimeControlRefused as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except EditionUnavailable as refusal:
        error = {"code": refusal.code, "feature": refusal.feature.value, "detail": str(refusal)}
        print(json.dumps({"error": error}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except AutoApproveUnavailable as refusal:
        error = {"code": refusal.code, "stage": refusal.stage, "detail": str(refusal)}
        print(json.dumps({"error": error}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except RuntimeUnreachable as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except approvals.ApprovalsUnavailable as refusal:
        cause = refusal.cause
        error = (cause.payload() if isinstance(cause, RuntimeUnreachable)
                 else {"code": refusal.code, "detail": str(refusal)})
        print(json.dumps({"error": error}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except TerminalRequiredError as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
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
        print(json.dumps({"error": error}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except SynthExtraMissing as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        raise SystemExit(2) from refusal
    except Exception as failure:
        from .native import NativeRuntimeRefused

        if isinstance(failure, NativeRuntimeRefused):
            error = {
                "code": "native_runtime_refused",
                "service": "synth-code-runtime",
                "stage": "cli",
                "detail": str(failure),
            }
            print(json.dumps({"error": error}), file=sys.stderr)
            raise SystemExit(2) from failure
        # grading.py is beta-only; a GradingRefused can exist only once it is loaded.
        grading = sys.modules.get("synth_code.grading")
        if grading is not None and isinstance(failure, grading.GradingRefused):
            print(json.dumps({"error": failure.payload()}), file=sys.stderr)
            raise SystemExit(2) from failure
        # freeze.py is beta-only too (freeze-policies, verifier-dispatch, compare-policies).
        freeze = sys.modules.get("synth_code.freeze")
        if freeze is not None and isinstance(failure, freeze.FreezeRefused):
            print(json.dumps({"error": failure.payload()}), file=sys.stderr)
            raise SystemExit(2) from failure
        from .account_refusal import account_refusal

        refusal = account_refusal(failure)
        if refusal is not None:
            print(json.dumps({"error": refusal}), file=sys.stderr)
            raise SystemExit(2) from failure
        if isinstance(failure, PermissionError):
            error = {
                "code": "permission_denied",
                "service": "synth-code-cli",
                "stage": "cli",
                "path": str(failure.filename) if failure.filename else None,
                "detail": f"Permission denied: {failure.filename or failure.strerror or failure}",
            }
            print(json.dumps({"error": error}), file=sys.stderr)
            raise SystemExit(2) from failure
        report_id, log_path = _write_crash_report(failure)
        error = {
            "code": "internal_error",
            "service": "synth-code-cli",
            "stage": "cli",
            "report_id": report_id,
            "log_path": str(log_path),
            "exception_type": type(failure).__name__,
            "detail": f"Unexpected CLI error ({type(failure).__name__}); see {log_path}",
        }
        print(json.dumps({"error": error}), file=sys.stderr)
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
    options.add_argument("--resume", dest="resume_view", metavar="VIEW")
    options.add_argument("--viewer-key", type=Path)
    options.add_argument("--offline", action="store_true", help="Disable release network checks")
    options.add_argument("--profile", dest="profile_override", type=Path, default=None, help="Profile JSON path override")
    options.add_argument("--rex-server", dest="rex_server", default=None, help="Explicit isolated unix:// Rex endpoint")
    options.add_argument("--ui-trace", type=Path, help=argparse.SUPPRESS)
    return options


def _omitted_commands() -> frozenset[str]:
    return frozenset(
        name for name, feature in FEATURE_COMMANDS.items() if not feature_available(feature)
    )


def _refuse_omitted_command(argv, omitted) -> None:
    """Refuse typed when the command names a feature this edition omits.

    Runs before the full parser, which does not register omitted commands, and before
    any import of the feature's modules.
    """
    probe = argparse.ArgumentParser(parents=[_global_options()], add_help=False)
    probe.add_argument("op", nargs="?")
    probe.add_argument("verb", nargs="?")
    parsed = probe.parse_known_args(argv)[0]
    if parsed.op in omitted:
        raise EditionUnavailable(FEATURE_COMMANDS[parsed.op])
    if parsed.op == "skill":
        require_skill_action(parsed.verb)
    if parsed.op == "job":
        require_job_action(parsed.verb)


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
    if feature_available(Feature.INDEX):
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


def build_parser(omitted: frozenset[str], *, prog: str | None = None) -> argparse.ArgumentParser:
    """The full CLI parser for this edition; omitted feature commands are not registered."""
    parser = argparse.ArgumentParser(prog=prog, parents=[_global_options()])
    parser.add_argument("--version", action=_ProductVersion)
    subs = parser.add_subparsers(dest="op")
    update = subs.add_parser("update", help="Install a release or restore the previous one")
    release = update.add_mutually_exclusive_group()
    release.add_argument("--version")
    release.add_argument("--rollback", action="store_true")
    release.add_argument("--channel", type=installer.ReleaseChannel, choices=list(installer.ReleaseChannel))
    from . import plugin_commands, profile_cli, side_agents_preference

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
    runtimes.parsers(subs.add_parser("runtimes", help="List or stop the workspace runtimes running on this machine"))
    side_agents_preference.parsers(
        subs.add_parser("side-agents", help="Show or toggle default-on side agents")
    )
    if "mcp" not in omitted:
        require_feature(Feature.MCP).parsers(subs.add_parser("mcp", help="Add, sign in to and inspect MCP servers"))
    if "mcp-events" not in omitted:
        _add_mcp_events_arguments(
            subs.add_parser("mcp-events", help="Inspect MCP event stream health and test event selectors")
        )
    if "desktop" not in omitted:
        from . import desktop

        desktop.parsers(subs.add_parser("desktop", help="Build and manage the local macOS app"))
    if "side-angel" not in omitted:
        from .companion import cli as companion_cli

        companion_cli.parsers(subs.add_parser("side-angel", help="Manage a paired session and local views"))
    auth_session_parser = subs.add_parser(
        "auth-session", help="Run a typed client auth-session operation over a private pipe"
    )
    auth_session_parser.add_argument(
        "--input", dest="auth_session_input", default="-", help="JSON request object, or - to read NDJSON from stdin"
    )
    if "serve-mcp" not in omitted:
        external = subs.add_parser("serve-mcp", help="Serve side agents to an external MCP host over stdio")
        external.add_argument(
            "--role", dest="roles", action="append", choices=("advisor", "manager", "visualizer"),
            help="Enable a side role. Repeat for multiple roles. Default is Advisor.",
        )
        external.add_argument("--provider", choices=("synth", "codex"), default="synth")
        external.add_argument("--structured-verifier", action="store_true", help="Expose structured draft verification")
        external.add_argument(
            "--spend-cap-usd-micros",
            type=_non_negative_int,
            default=None,
            help=argparse.SUPPRESS,
        )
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
    opened.add_argument("--effort", choices=("low", "medium", "high", "xhigh"), help="Select initial reasoning effort")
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
    attach = subs.add_parser("attach")
    attach.add_argument("--view")
    attach.add_argument("--event", type=int)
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
    sub = subs.add_parser("turn")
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
    sub = subs.add_parser("swarm-start")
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
    from .account import USAGE_PERIODS

    account_parser = subs.add_parser("account")
    account_parser.add_argument("--chatgpt-usage", action="store_true", help="Show ChatGPT subscription windows as JSON")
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
        feedback_parser.add_argument("--report-id", type=UUID, help="Reuse an unconfirmed report ID")
    add_login_parser(subs)
    subs.add_parser("html")
    export_parser = subs.add_parser("export")
    export_parser.add_argument("--format", choices=("metadata", "atif-v2", "atif-v2-events", "atif", "glyph", "trace-bundle"), default="metadata")
    export_parser.add_argument(
        "--output", type=Path, help="New producer file for Glyph export, or new directory for the eval trace bundle"
    )
    export_parser.add_argument("--ui-trace", type=Path, help="ui_trace frames to copy into the trace bundle's screen/")
    for verb in ("logout", "snapshot", "rpc"):
        subs.add_parser(verb)
    for verb in ("ask", "edit", "create"):
        sub = subs.add_parser(verb)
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
    sub = subs.add_parser("deny")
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

    author_parser = subs.add_parser("plugin-author", help="Preview, propose, and test conversational workspace plugins")
    author_actions = author_parser.add_subparsers(dest="plugin_author_action", required=True)
    author_actions.add_parser("preview", help="Discover installed workspace and user plugins")
    pa_propose = author_actions.add_parser("propose", help="Stage a plugin proposal from a conversational brief")
    pa_propose.add_argument("prompt", help="Conversational description of the plugin to stage")
    pa_propose.add_argument("--plugin-id", default=None, help="Optional explicit plugin identifier")
    pa_propose.add_argument("--max-seeds", type=int, default=None, help="Optional bounded seed cap")
    pa_propose.add_argument("--max-steps", type=int, default=None, help="Optional bounded step cap")
    pa_test = author_actions.add_parser("test", help="Stage and run isolated offline sandbox tests for a plugin brief")
    pa_test.add_argument("prompt", help="Conversational description of the plugin to test")
    pa_test.add_argument("--plugin-id", default=None, help="Optional explicit plugin identifier")
    pa_test.add_argument("--authorized", action="store_true", help="Authorize isolated offline sandbox execution")
    # Commands whose feature this edition omits are not registered, so neither usage,
    # choices nor help names them; _refuse_omitted_command already refused them typed.
    # The memory commands are never registered when omitted: their modules may be absent.
    for name in omitted:
        subs.choices.pop(name, None)
    return parser


def _main(*, launcher):
    omitted = _omitted_commands()
    _refuse_omitted_command(sys.argv[1:], omitted)
    parser = build_parser(omitted)
    research = require_feature(Feature.RESEARCH) if feature_available(Feature.RESEARCH) else None
    args = vars(parser.parse_args())
    if args["workspace"] is None:
        cwd = Path.cwd()
        if args["op"] is None and args["resume_view"] is None and args["state"] is None:
            cwd = _default_open_workspace(cwd)
        args["workspace"] = cwd
    offline = args.pop("offline")
    trace_path = args.pop("ui_trace")
    if args["op"] == "desktop":
        from . import desktop

        return desktop.run(args, parser)
    if args["op"] == "feedback":
        feedback = require_feature(Feature.FEEDBACK)

        if offline:
            raise CliInputError("feedback_offline", "Feedback requires a connection to Synth.")
        report_id = args["report_id"] or uuid4()
        try:
            receipt = feedback.submit(args["message"], report_id)
        except feedback.FeedbackError as error:
            raise CliInputError(
                "feedback_unconfirmed" if error.uncertain else "feedback_refused",
                str(error),
                ids={"report_id": str(report_id)},
            ) from error
        print(json.dumps(receipt))
        return
    if trace_path is not None and args.get("op") != "export":
        ui_trace.install(ui_trace.TraceFile(trace_path.resolve()))
    export_ui_trace = trace_path if args.get("op") == "export" else None
    if args["op"] == "visuals":
        from . import visuals_cli
        from .visuals_registry import RegistryError

        if args["viewer_key"] is not None:
            raise CliInputError("viewer_read_only", "Visuals Registry requires local owner scope")
        workspace = _resolve_workspace(args["workspace"])
        state = args["state"] or state_for(workspace)
        try:
            if args["visuals_action"] == "serve-counter":
                from .studio_counter_fork import launch_counter_producer

                with Client(state.resolve(), args["run"], args["version"]) as client:
                    launch_counter_producer(client, workspace, args["source_dir"], args["panel_id"],
                                            args["seed"], args["checkpoint_count"], args["target"])
                return
            print(json.dumps(visuals_cli.run(args, workspace=workspace, state=state), ensure_ascii=True))
        except RegistryError as error:
            raise CliInputError(error.code.value, error.detail) from error
        except (OSError, ValueError) as error:
            raise CliInputError("visuals_input_refused", str(error)) from error
        return
    if args["op"] == "marketplace":
        from .marketplace import CatalogFilter, MarketplaceClient, MarketplaceError, PackageSourceKind

        workspace = _resolve_workspace(args["workspace"])
        client = MarketplaceClient(workspace, offline=offline, auto_discover_bundled=True)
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
            raise CliInputError(error.code.value, error.detail) from error
        return
    if args["op"] == "plugin-author":
        from .plugin_authoring import (
            AuthoringError,
            ClientOrigin,
            ConversationalPluginLifecycle,
            preview_workspace_plugins,
        )

        workspace = _resolve_workspace(args["workspace"])
        action = args["plugin_author_action"]
        try:
            if action == "preview":
                discovered = preview_workspace_plugins(workspace)
                payload = {
                    "plugins": [
                        {
                            "plugin_id": item.plugin_id,
                            "version": item.version,
                            "scope": item.scope.value,
                            "path": str(item.path),
                        }
                        for item in discovered
                    ]
                }
                print(json.dumps(payload, ensure_ascii=True))
                return
            lifecycle = ConversationalPluginLifecycle(workspace)
            record = lifecycle.propose(
                args["prompt"],
                client=ClientOrigin.CLI,
                plugin_id=args.get("plugin_id"),
                max_seeds=args.get("max_seeds"),
                max_steps=args.get("max_steps"),
            )
            if action == "test":
                report = lifecycle.run_isolated_test(
                    record.proposal_id,
                    client=ClientOrigin.CLI,
                    authorized=bool(args.get("authorized")),
                )
                print(json.dumps(report.to_dict(), ensure_ascii=True))
                return
            print(
                json.dumps(
                    {
                        "proposal_id": record.proposal_id,
                        "plugin_id": record.plugin_id,
                        "status": record.status.value,
                        "revision_digest": record.review_packet.revision_digest,
                        "staged_files": list(record.review_packet.staged_files),
                        "review_packet": record.review_packet.to_dict(),
                    },
                    ensure_ascii=True,
                )
            )
        except AuthoringError as error:
            raise CliInputError(error.code.value, error.detail) from error
        return
    if args["op"] == "update":
        if args["viewer_key"] is not None:
            parser.error("update requires owner scope")
        workspace = _resolve_workspace(args["workspace"])
        state = args["state"] or state_for(workspace)
        from .native import product_version

        installer.update(
            version=args["version"], rollback=args["rollback"],
            state=state, workspace=workspace, offline=offline,
            installed_version=product_version(), channel=args["channel"],
        )
        return
    if args["op"] == "glyph-recipe":
        from synth_code_plugins.glyph.recipe_cli import run as run_recipe
        from synth_code_plugins.glyph.recipe_host import RecipeHostError

        if args["viewer_key"] is not None:
            raise CliInputError("viewer_read_only", "Glyph recipe authoring requires local owner scope")
        try:
            print(run_recipe(args))
        except RecipeHostError as error:
            raise CliInputError(error.code, str(error)) from error
        except (OSError, ValueError) as error:
            raise CliInputError("recipe_input_refused", str(error)) from error
        return
    if args["op"] == "memory":
        if args.get("memory_verb") in {"preferences", "recall", "forget"}:
            return _run_memory_preferences_or_recall(args, workspace=_resolve_workspace(args["workspace"]))
        from .memory import cli as memory_cli

        return memory_cli.run(args, workspace=_resolve_workspace(args["workspace"]))
    if args["op"] == "readiness":
        from .readiness_snapshot import render_readiness_text

        snapshot = _observe_local_readiness_snapshot(
            args.get("workspace"),
            state=args.get("state"),
            run=args.get("run"),
        )
        if args.get("as_json"):
            print(snapshot.to_json(indent=2))
        else:
            print(render_readiness_text(snapshot))
        return
    if args["op"] == "experimental":
        from .readiness_snapshot import render_experimental_text

        catalog = _observe_local_experimental_catalog(args.get("workspace"))
        if args.get("as_json"):
            print(catalog.to_json(indent=2))
        else:
            print(render_experimental_text(catalog))
        return
    if args["op"] == "acp":
        if args["viewer_key"] is not None:
            raise CliInputError("viewer_read_only", "ACP stdio server requires local owner scope")
        from .acp import run_acp_stdio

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
            acp_argv.extend(["--state-home", str(Path(args["state"]).resolve())])
        if args.get("edition") is not None:
            acp_argv.extend(["--edition", str(args["edition"])])
        if args.get("allow_host_approvals"):
            acp_argv.append("--allow-host-approvals")
        return int(run_acp_stdio(acp_argv))
    if args["op"] == "surfaces":
        from .panel_mux_runner import PanelMuxError
        from .surface_graph import SurfaceGraphError
        from .surface_lua import SurfaceLuaError
        from .surface_runtime import run_surfaces_cli

        default_store = _synth_code_home() / "surfaces" / "graph.json"
        try:
            output, exit_code = run_surfaces_cli(args, default_store_path=default_store)
        except SurfaceGraphError as error:
            raise CliInputError(error.code, error.detail, ids=error.payload()) from error
        except SurfaceLuaError as error:
            raise CliInputError(error.code, error.detail, ids=error.to_dict()) from error
        except PanelMuxError as error:
            raise CliInputError(error.code, str(error)) from error
        print(output)
        if exit_code:
            raise SystemExit(exit_code)
        return
    if args["op"] == "mcp-events":
        require_synth_extra("mcp-events")
        require_feature(Feature.MCP)
        from . import mcp_events_bridge

        action = args["mcp_events_action"]
        bridge_argv: list[str] = [action]
        if action == "health":
            home_path = args.get("mcp_events_home")
            if home_path is None and os.environ.get("SYNTH_CODE_HOME", "").strip():
                home_path = _synth_code_home() / "mcp"
            if home_path is not None:
                bridge_argv.extend(["--home", str(home_path)])
            if args.get("mcp_events_server") is not None:
                bridge_argv.extend(["--server", args["mcp_events_server"]])
            if args.get("mcp_events_json"):
                bridge_argv.append("--json")
        else:
            bridge_argv.append(args["selector"])
            if args.get("event_json") is not None:
                bridge_argv.extend(["--event-json", args["event_json"]])
            if args.get("mcp_events_server") is not None:
                bridge_argv.extend(["--server", args["mcp_events_server"]])
            if args.get("method") is not None:
                bridge_argv.extend(["--method", args["method"]])
            if args.get("kind") is not None:
                bridge_argv.extend(["--kind", args["kind"]])
            if args.get("event_name") is not None:
                bridge_argv.extend(["--event-name", args["event_name"]])
            if args.get("event_id") is not None:
                bridge_argv.extend(["--event-id", args["event_id"]])
            if args.get("mcp_events_json"):
                bridge_argv.append("--json")
        code = mcp_events_bridge.main(bridge_argv)
        if code:
            raise SystemExit(code)
        return
    if args["op"] == "runtimes":
        code = runtimes.run_cli(args)
        if code:
            raise SystemExit(code)
        return
    if args["op"] == "rex" and args.get("seq") in {
        "doctor",
        "status",
        "privacy",
        "back",
        "actions",
        "recipes",
        "hooks",
    }:
        from .rex_client_ops import RexClientError, get_apple_privacy_status
        from .rex_doctor import run_doctor
        from .rex_lua import (
            RexLuaRefused,
            format_focus_back,
            format_hooks_listing,
            format_privacy_status,
            format_recipes_listing,
            inspect_event_hooks,
            list_workspace_recipes,
        )
        from .rex_protocol import RexProtocolRefused, validate_unix_endpoint
        from .rex_view import return_to_previous_block

        subcmd = args["seq"]
        rex_server = args.get("rex_server")
        if rex_server is not None:
            try:
                validate_unix_endpoint(rex_server)
            except RexProtocolRefused as error:
                raise CliInputError(error.code, str(error)) from error
        if args.get("force") or args.get("capture_selection"):
            refusal = RexLuaRefused(
                "invalid_request",
                "scope",
                f"--force and --capture-selection are not supported by rex {subcmd}",
            )
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2)
        if (args.get("mcp_tools") or args.get("describe") is not None) and subcmd != "actions":
            refusal = RexLuaRefused(
                "invalid_request",
                "scope",
                f"--mcp-tools and --describe are not supported by rex {subcmd}",
            )
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2)
        if args.get("store_path") is not None and subcmd not in {"recipes", "hooks"}:
            refusal = RexLuaRefused(
                "invalid_request",
                "scope",
                f"--store is not supported by rex {subcmd}",
            )
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2)
        if subcmd == "actions":
            if (
                args.get("session") is not None
                or args.get("block") is not None
                or args.get("window") is not None
                or args.get("config_dir") is not None
            ):
                refusal = RexLuaRefused(
                    "invalid_request",
                    "scope",
                    "--session, --block, --window, and --dir are not supported by rex actions",
                )
                print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
                raise SystemExit(2)
            from . import rex_action_catalog

            catalog_argv: list[str] = []
            if args.get("as_json"):
                catalog_argv.append("--json")
            if args.get("mcp_tools"):
                catalog_argv.append("--mcp-tools")
            if args.get("describe") is not None:
                catalog_argv.extend(["--describe", args["describe"]])
            code = rex_action_catalog.main(catalog_argv)
            if code:
                raise SystemExit(code)
            return
        if subcmd in {"recipes", "hooks"}:
            if (
                args.get("session") is not None
                or args.get("block") is not None
                or args.get("window") is not None
                or args.get("config_dir") is not None
            ):
                refusal = RexLuaRefused(
                    "invalid_request",
                    "scope",
                    f"--session, --block, --window, and --dir are not supported by rex {subcmd}",
                )
                print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
                raise SystemExit(2)
            if subcmd == "recipes":
                from .rex_workspace_recipes import WorkspaceRecipeError

                try:
                    payload = list_workspace_recipes(args.get("store_path"))
                except WorkspaceRecipeError as error:
                    print(json.dumps({"error": error.payload()}), file=sys.stderr)
                    raise SystemExit(2) from error
                if args.get("as_json"):
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(format_recipes_listing(payload))
                return
            from .rex_event_hooks import RexEventHookError, redact_text

            try:
                payload = inspect_event_hooks(args.get("store_path"))
            except RexEventHookError as error:
                safe_detail, _ = redact_text(str(error))
                print(
                    json.dumps(
                        {
                            "error": {
                                "service": "rex_event_hooks",
                                "stage": "hooks",
                                "code": "hook_storage_error",
                                "detail": safe_detail,
                            }
                        }
                    ),
                    file=sys.stderr,
                )
                raise SystemExit(2) from error
            if args.get("as_json"):
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(format_hooks_listing(payload))
            return
        if subcmd in {"doctor", "status"}:
            if args.get("window") is not None:
                refusal = RexLuaRefused(
                    "invalid_request",
                    "scope",
                    f"--window is not supported by rex {subcmd}",
                )
                print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
                raise SystemExit(2)
            report = run_doctor(config_dir=args.get("config_dir"), server=rex_server)
            if args.get("as_json"):
                print(json.dumps(report.to_dict(), indent=2))
            else:
                print(report.format_text())
            if report.exit_code:
                raise SystemExit(report.exit_code)
            return
        if args.get("config_dir") is not None:
            refusal = RexLuaRefused(
                "invalid_request",
                "scope",
                f"--dir is not supported by rex {subcmd}",
            )
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2)
        if subcmd == "privacy":
            if (
                args.get("session") is not None
                or args.get("block") is not None
                or args.get("window") is not None
            ):
                refusal = RexLuaRefused(
                    "invalid_request",
                    "scope",
                    "--session, --block, and --window are not supported by rex privacy",
                )
                print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
                raise SystemExit(2)
            try:
                privacy = get_apple_privacy_status(server=rex_server)
            except RexClientError as error:
                print(json.dumps({"error": error.payload()}), file=sys.stderr)
                raise SystemExit(2) from error
            if args.get("as_json"):
                print(json.dumps(privacy, indent=2))
            else:
                print(format_privacy_status(privacy))
            return
        if args.get("block") is not None:
            refusal = RexLuaRefused(
                "invalid_request",
                "scope",
                "--block is not supported by rex back",
            )
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2)
        try:
            focus_result = return_to_previous_block(
                session_id=args.get("session"),
                window_id=args.get("window"),
                server=rex_server,
            )
        except ValueError as error:
            refusal = RexLuaRefused("invalid_request", "back", str(error))
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from error
        except RexClientError as error:
            print(json.dumps({"error": error.payload()}), file=sys.stderr)
            raise SystemExit(2) from error
        if args.get("as_json"):
            print(json.dumps(focus_result, indent=2))
        else:
            print(format_focus_back(focus_result))
        return
    persistent_companion = (
        args["op"] == "auth-session"
        or (args["op"] == "side-angel" and args.get("angel_action") in {"app", "serve", "display", "auth-session"})
    )
    if args["op"] in (None, "open", "attach", "serve") or args.get("mcp_action") == "serve" or persistent_companion:
        if args["op"] in (None, "open", "attach") and "memory" not in omitted and args.get("viewer_key") is None:
            from .memory.index import migrate_shared_index
            from .memory.paths import memory_home
            migrate_shared_index(memory_home())
        return _dispatch(
            args, launcher=launcher, offline=offline, parser=parser, research=research,
            export_ui_trace=export_ui_trace,
        )
    with installer.command_guard():
        return _dispatch(
            args, launcher=launcher, offline=offline, parser=parser, research=research,
            export_ui_trace=export_ui_trace,
        )


def _dispatch(args, *, launcher, offline, parser, research, export_ui_trace=None):
    prompt = args.pop("prompt", None)
    if prompt is not None:
        try:
            validate_message(prompt)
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
            raise CliInputError(error.code, str(error)) from error
    workspace = _resolve_workspace(args.pop("workspace"))
    state = args.pop("state")
    client_type = Client
    if args.get("op") == "side-angel" and args.get("angel_action") == "app":
        from .client import DesktopPanelClient

        client_type = DesktopPanelClient
    client = client_type(
        state.resolve() if state else state_for(workspace),
        args.pop("run"),
        args.pop("version"),
        _read_viewer_key(viewer_key) if viewer_key else None,
    )
    from synth_code_plugins._sdk.public_adapter import owner

    scope = owner.set((client, workspace.resolve()))
    try:
        return _dispatch_owner(
            args, client, workspace, state, prompt, launcher, offline, parser, research,
            export_ui_trace=export_ui_trace, profile_override=profile_override, rex_server=rex_server,
        )
    finally:
        owner.reset(scope)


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
        raise CliInputError(error.code, error.detail, ids=error.ids) from error


def _dispatch_owner(
    args, client, workspace, state, prompt, launcher, offline, parser, research, *,
    export_ui_trace=None, profile_override=None, rex_server=None,
):
    resume_view = args.pop("resume_view")
    op = args.pop("op")
    if resume_view is not None:
        if op is not None:
            raise CliInputError(
                "resume_subcommand_conflict",
                "--resume requires no subcommand",
                hint="Remove the subcommand when passing --resume.",
            )
        args["view"] = resume_view
        op = "attach"
    op = op or "open"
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
        raise CliInputError(
            "viewer_read_only",
            f"Viewer scope is read-only; '{op}' is not permitted.",
            hint="Remove --viewer-key or use a read-only subcommand.",
            ids={"op": op},
        )
    require_synth_extra(op)
    if op == "profile":
        from .profile_cli import ProfileCliRefused
        from .profile_cli import run_cli as run_profile_cli

        try:
            print(run_profile_cli(args, workspace=workspace, state_dir=state))
        except ProfileCliRefused as error:
            raise CliInputError(error.code, error.detail, ids=error.ids) from error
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
        model = context_panel.gather(client.run, view, workspace, core_model)
        if args.get("json"):
            print(context_panel.to_json(model))
        else:
            print(context_panel.plain(context_panel.render(model, args.get("width") or 120)))
        return
    if op == "side-agents":
        from .side_agents_preference import SideAgentsPreferenceError, run_cli

        try:
            journal_state = args.get("side_agents_state") or client.state
            print(run_cli(args, state_dir=state, journal_state=journal_state, run=client.run))
        except SideAgentsPreferenceError as error:
            raise CliInputError(error.code, error.detail) from error
        return
    if op == "serve" and args["foreground"]:
        from .rex_protocol import scrub_osc7577_env
        from .session import daemon_command

        client.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        command = daemon_command()
        os.execve(command[0], [*command, client.state, workspace], scrub_osc7577_env())
    if op == "serve":
        with client, installer.command_guard():
            connect(client, workspace, _initial_profile(state or client.state, workspace=workspace, profile_override=profile_override))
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
                raise CliInputError("invalid_glyph_panel", str(error)) from error
            glyph_binding = mounts.binding
        elif declarations:
            raise CliInputError("glyph_panel_requires_owner", "--glyph-panel requires owner scope")
        with client:
            if client.viewer is None:
                with installer.command_guard():
                    connect(client, workspace, _initial_profile(state or client.state, workspace=workspace, profile_override=profile_override))
            server(client, glyph_binding=glyph_binding).run(transport="stdio")
        return
    if op == "mcp":
        code = require_feature(Feature.MCP).run_cli(args)
        if code:
            raise SystemExit(code)
        return
    if op == "auth-session":
        from .auth_session.pipe import run_pipe_operation, serve_pipe_session

        raw_arg = args.get("auth_session_input", "-")
        if raw_arg == "-":
            serve_pipe_session(sys.stdin.buffer, sys.stdout.buffer)
            return
        code = run_pipe_operation(str(raw_arg).encode("utf-8"), sys.stdout.buffer)
        if code != 0:
            raise SystemExit(code)
        return
    if op == "side-angel":
        require_feature(Feature.SIDE_AGENTS_MCP)
        from .companion import cli as companion_cli

        with client:
            return companion_cli.run(client, workspace, offline=offline, **args)
    if op == "serve-mcp":
        external = require_feature(Feature.SIDE_AGENTS_MCP)
        try:
            with installer.command_guard(), client:
                external.serve(client, workspace, **args)
        except external.BindingRefused as refusal:
            raise CliInputError(refusal.code, str(refusal), ids={"run": client.run}) from refusal
        return
    if op == "verify-draft":
        from .draft_verifier import VerificationRefused, read_request, verify_draft
        from .side_agents_mcp import BindingRefused

        try:
            request = read_request(args["request"])
            with installer.command_guard(), client:
                result = verify_draft(client, workspace, args["provider"], request)
        except (BindingRefused, VerificationRefused) as refusal:
            raise CliInputError(refusal.code, str(refusal), ids={"run": client.run}) from refusal
        print(json.dumps(result, ensure_ascii=False))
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
            connect(client, workspace, _initial_profile(client.state, workspace=workspace, profile_override=profile_override))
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
            raise CliInputError(error.code, str(error), ids={"pack": args["pack"]}) from error
        print(json.dumps(result))
        return
    if op == "plugins":
        from synth_code_plugins._sdk.backend_process import BackendRefused

        from .plugin_commands import run

        if not state:
            connect(client, workspace, _initial_profile(client.state, workspace=workspace, profile_override=profile_override))
        try:
            with client:
                result = run(client, workspace, **args)
        except BackendRefused as refusal:
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from refusal
        print(json.dumps(result, ensure_ascii=True))
        return
    if op == "job":
        from .research_job_cli import run_jobs

        with client:
            result = run_jobs(client, workspace, **args)
        if result is not None:
            print(json.dumps(result))
        return
    if op == "rune-tutor":
        from synth_code_plugins._sdk.discovery import bundled_entries

        if not any(e.name == "econ" for e in bundled_entries("synth_code.bundled_packs")):
            raise CliInputError("pack_unavailable", "Install the matching Econ pack to open Rune tutor")
        from synth_code_plugins.econ.rune_native import open_tutor
        from synth_code_plugins.econ.rune_session import lessons

        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise CliInputError("terminal_required", "Rune tutor requires an interactive terminal")
        if args["lesson"] is not None and args["lesson"] not in lessons():
            raise CliInputError("unknown_lesson", "Unknown Rune puzzle ID")
        return open_tutor(client.state, args["actor"], args["lesson"])
    if op == "econ":
        from synth_code_plugins._sdk.discovery import bundled_entries

        if not any(e.name == "econ" for e in bundled_entries("synth_code.bundled_packs")):
            raise CliInputError("pack_unavailable", "Matching Econ pack unavailable")
        from synth_code_plugins.econ.backend.synth_econ_project import Project
        from synth_code_plugins.econ.library import select
        from synth_code_plugins.econ.studio import launch
        from synth_code_plugins.econ.workspace import intake

        native = not args["reader"] and sys.stdin.isatty() and sys.stdout.isatty()
        if args.get("manifest_sha256"):
            if args["project"] is None or args["new"]:
                raise CliInputError("invalid_archive", "Expected a version directory without --new")
            from synth_code_plugins.econ.backend.synth_econ_archive import import_result

            project = import_result(
                args["project"], client.state / "econ-projects", args["manifest_sha256"]
            )
        elif args["project"] is None:
            if args["new"] or not native:
                raise CliInputError("missing_project", "Expected a private project directory")
            project = select(client.state, args["actor"])
            if project is None:
                return
        elif args["new"]:
            project = intake(args["project"], args["actor"], args["new"])
        else:
            project = Project(args["project"])

        from synth_code_plugins.econ.backend.synth_econ_project import EconError

        try:
            return launch(
                project, state=client.state, workspace=workspace,
                actor=args["actor"], agent=args["collaborator"], grader=args["grader"],
                run=client.run, open_browser=not args["no_browser"],
                native=native,
            )
        except KeyboardInterrupt:
            return
        except EconError as refusal:
            # qvd55: a side agent's panel held right.top, and the studio's refusal (`… needs four
            # free panel slots. Existing layout preserved.`) crashed as internal_error. It is the
            # owner's refusal row, in its own words: close a panel and open the desk again.
            raise CliInputError("econ_refused", str(refusal), plain=True) from refusal
    if op == "source-feed":
        from synth_code_plugins._sdk.backend_process import BackendRefused
        from synth_code_plugins._sdk.contracts import ContractError
        from synth_code_plugins._sdk.glyph_follow import GlyphSourceError

        from .extension_downloads import DownloadRefused
        from .pack_source import attach_source

        results_file = args.pop("results_file")
        if results_file is not None:
            if args["plugin"] != "hillclimb":
                raise ValueError("--results-file requires the Hillclimb pack")
            if args["source_spec"] not in (None, "hillclimb"):
                raise CliInputError(
                    "invalid_results_source_spec",
                    "Retained Hillclimb results require the hillclimb source specification",
                    ids={"plugin": args["plugin"], "subject": args["source_spec"]},
                )
            args["endpoint"] = results_file.absolute().as_uri()
        if args.pop("journal"):
            if args["plugin"] != "glyph":
                raise CliInputError(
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
            raise CliInputError(error.code, error.cause, ids={"stage": error.stage}) from error
        except DownloadRefused as error:
            raise CliInputError(error.code, str(error), ids={"pack": args["plugin"]}) from error
        except GlyphSourceError as error:
            raise CliInputError(
                "plugin_backend_refused",
                str(error),
                ids={"plugin": args["plugin"], "subject": "payload_invalid"},
            ) from error
        except ContractError as error:
            refusal = error.refusal
            raise CliInputError(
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
            raise CliInputError(
                "history_source_not_found",
                f"Legacy journal does not exist: {journal_path}",
                ids={"journal": str(journal_path)},
            )
        destination = args["destination"]
        if not destination.parent.exists():
            raise CliInputError(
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
            print(json.dumps({"error": {"code": refusal.code.value, "detail": refusal.detail}}), file=sys.stderr)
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
            rendered = render_plan(result, width) if width is not None else json.dumps(result, ensure_ascii=False)
        except ResourcePlanError as error:
            raise CliInputError(error.code, str(error), ids={"effect": args["effect"]}) from error
        print(rendered)
        return
    if op == "resource-dispute":
        from . import resource_dispute_cli
        from .resource_dispute import ResourceDisputeError

        try:
            with client:
                result = resource_dispute_cli.run(client, args)
        except ResourceDisputeError as error:
            raise CliInputError(error.code.value, error.detail, ids={"source": args["source"]}) from error
        print(json.dumps(result, ensure_ascii=False))
        return
    if op == "review-workflow":
        workflow = require_feature(Feature.REVIEW_WORKFLOW)
        from .workflow_runtime import WorkflowError

        try:
            result = workflow.run(client, args, workspace=workspace)
        except WorkflowError as error:
            raise CliInputError(error.code.value, error.detail, ids=error.context) from error
        except workflow.ReviewWorkflowRefused as error:
            raise CliInputError(error.code, error.detail, ids={"stage": error.stage}) from error
        print(json.dumps(result))
        return
    if research is not None and op in research.COMMANDS:
        result = research.run(client, op, args)
        print(result if isinstance(result, str) else json.dumps(result))
        return
    if op == "follow":
        if (
            args.get("until") is None
            and not sys.stdin.isatty()
            and os.environ.get("SYNTH_CODE_ALLOW_UNBOUNDED_FOLLOW") != "1"
        ):
            raise CliInputError(
                "unbounded_follow_requires_tty_or_until",
                "`synth-code follow` without --until streams indefinitely and requires an interactive terminal.",
                hint="Pass `--until <seq>` for bounded non-interactive output, or use `synth-code trace --after <seq>`.",
                ids={"op": "follow"},
            )
        from .stream import follow

        for row in follow(client, **args):
            print(json.dumps(row), flush=True)
        return
    if op == "viewer":
        from .stream import viewer

        viewer_file = args["file"]
        if viewer_file.is_dir():
            raise CliInputError(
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
            raise CliInputError(
                "viewer_file_unreadable",
                f"Viewer operation failed ({type(exc).__name__}): {exc}",
                ids={"file": str(viewer_file)},
            ) from exc
        return
    if op == "diagnostics":
        from .stream import diagnostic

        print(
            json.dumps(
                diagnostic(client, args["directory"], args["after"], args["ttl"])
            )
        )
        return
    if op == "purge-diagnostics":
        from .stream import purge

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
            updated_launcher = installer.startup(
                installed_version, offline=offline, state=client.state, workspace=workspace,
                entrypoint=Path(sys.argv[0]).absolute(),
                offer_managed=launcher is None and channel(installed_version) == "stable",
            )
            if updated_launcher is not None:
                os.execv(updated_launcher, [str(updated_launcher), *sys.argv[1:]])
        except NativeRuntimeRefused:
            pass  # Explicit source-tree launchers can lack distribution metadata.
        if (notice := runtimes.startup_notice(workspace)) is not None:
            print(notice)
    if op == "open" or (op in ("ask", "edit", "create", "start") and not state):
        from . import slash, subscriptions

        initial_profile = _initial_profile(state or client.state, workspace=workspace, profile_override=profile_override)
        if provider_choice is not None:
            bound = subscriptions.BINDINGS[provider_choice]
            initial_profile = initial_profile | {"core": bound, "side": bound}
        with installer.command_guard():
            connect(client, workspace, initial_profile)
        if op == "open" and (
            provider_choice is not None
            or model_choice is not None
            or effort_choice is not None
            or yolo_choice
        ):
            view = client.send("owner_view")
            active_profile = view.get("profile") or initial_profile
            revision = view.get("profile_revision")
            if yolo_choice:
                if not auto_approve_available(getattr(client, "edition", Edition.PUBLIC)):
                    raise AutoApproveUnavailable()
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
            if model_choice is not None or effort_choice is not None:
                selections = []
                for role in ("core", "side"):
                    role_provider = active_profile.get(role)
                    if not role_provider:
                        continue
                    catalog = subscriptions.available_models(role_provider)
                    if model_choice is not None and model_choice not in catalog:
                        raise CliInputError(
                            "invalid_provider_model",
                            f"{model_choice} is unavailable as an initial model for {role}.",
                            hint=(
                                "Choose a model shared by Core and side agents, "
                                "or use /model to select for one role."
                            ),
                            ids={"role": role, "provider": role_provider, "model": model_choice},
                        )
                    selected_model = model_choice if model_choice is not None else next(iter(catalog))
                    selections.append((role, role_provider, selected_model))
                for role, role_provider, selected_model in selections:
                    client.send(
                        "set_model",
                        role=role,
                        provider=role_provider,
                        model=selected_model,
                        effort=effort_choice,
                    )
        if op == "open":
            op = "attach"
            args.setdefault("view", "main")
    if op in ("ask", "edit", "create"):
        try:
            validate_message(args["text"])
        except ValueError as error:
            raise CliInputError(
                "invalid_message",
                str(error),
                hint="Pass a non-empty message within the allowed length.",
                ids={"op": op},
            ) from error
        if op == "ask":
            try:
                result = message(client, args["subject"], args["text"], args["id"])
            except Rejected as refusal:
                if isinstance(refusal.refusal, dict) and refusal.refusal.get("code") == "open_delegated_node_required":
                    refusal.refusal = {**refusal.refusal, "target": args["subject"]}
                raise
        else:
            result = edit(
                client,
                args["id"] or uuid4().hex,
                args["subject"],
                args["text"],
                create=op == "create",
            )
        print(json.dumps(result))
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
            raise CliInputError(error.code.value, error.detail) from error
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
            raise CliInputError(refusal.code, str(refusal), ids={"verb": args["verb"], "name": args["name"]}) from refusal
        except GuideOperatorOnly as refusal:
            raise CliInputError(refusal.code, str(refusal), ids={"verb": args["verb"], "name": args["name"]}) from refusal
        except RexRefusal as refusal:
            error = {"code": refusal.code, "stage": refusal.stage, "detail": str(refusal)}
            print(json.dumps({"error": error}), file=sys.stderr)
            raise SystemExit(2) from refusal
        except ValueError as refusal:
            raise CliInputError(
                "skill_not_found",
                str(refusal),
                ids={"verb": args["verb"], "name": args["name"]},
            ) from refusal
        print(result if isinstance(result, str) else json.dumps(result))
        return
    if op == "rpc":
        from .stdio import serve

        serve(client, sys.stdin.buffer, sys.stdout)
        return
    if op == "query":
        for row in history.query(client, **args):
            print(json.dumps(row))
        return
    if op == "export":
        format_name, destination = args["format"], args["output"]
        if (format_name in {"glyph", "trace-bundle"}) != (destination is not None):
            raise CliInputError(
                "invalid_export_options",
                "Only Glyph and trace-bundle exports require --output",
                hint="Pass --output <path> with --format glyph or trace-bundle, or omit --output for other formats.",
                ids={"format": format_name},
            )
        if format_name == "metadata":
            for row in history.export(client):
                print(json.dumps(row))
            return
        if format_name == "trace-bundle":
            from .trace_bundle import write_bundle

            print(json.dumps(write_bundle(client, destination, ui_trace=export_ui_trace), allow_nan=False))
            return
        if format_name in ("atif-v2", "atif-v2-events"):
            from .portals.trajectory import export
            print(export(client, format_name).decode("utf-8"), end="")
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
                from .rex_remote_canvas import forward

                args.pop("action")
                result = forward(client.run, **args)
            elif action == "remote-tunnel":
                from .rex_remote import remote_tunnel

                args.pop("action")
                result = remote_tunnel(client.run, **args)
            else:
                result = job_action(client, workspace, **args)
        except RexLuaRefused as refusal:
            emit_lab_refusal(refusal, as_json=as_json)
            raise SystemExit(2) from refusal
        except RexJobRefused as refusal:
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from refusal
        if result is not None:
            print(json.dumps(result))
        return
    if op == "rex":
        from .rex_lua import RexLuaRefused
        from .rex_lua import run as run_rex
        from .rex_view import RexJobRefused

        try:
            result = run_rex(client, **args, launcher=launcher)
            if result is not None:
                print(json.dumps(result))
        except (RexLuaRefused, RexJobRefused) as refusal:
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from refusal
        except Rejected as refusal:
            detail = refusal.refusal or refusal.fault or {"code": "engine_refused"}
            print(json.dumps({"error": detail}), file=sys.stderr)
            raise SystemExit(2) from refusal
        except OSError as error:
            print(json.dumps({"error": {
                "service": "rex", "stage": "local_io", "code": "io_error", "detail": str(error),
            }}), file=sys.stderr)
            raise SystemExit(2) from error
        return
    if op == "publish":
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        from .artifact_record import ArtifactRefused

        publish = artifacts.publish_brief if args.pop("brief", False) else artifacts.publish
        try:
            print(json.dumps(publish(client, **args)))
        except ArtifactRefused as refusal:
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from refusal
        return
    if op == "pin":
        require_feature(Feature.HOSTED_ARTIFACTS)
        from .panel_pin import PinRefused, pin_panel

        try:
            print(json.dumps(pin_panel(client, **args)))
        except PinRefused as refusal:
            print(json.dumps({"error": {
                "service": refusal.service, "stage": refusal.stage, "code": refusal.code.value,
                "detail": refusal.cause,
            }}), file=sys.stderr)
            raise SystemExit(2) from refusal
        return
    if op in ("share", "unshare"):
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        from .artifact_record import ArtifactRefused

        try:
            print(json.dumps(artifacts.share(client, args["seq"], revoke=op == "unshare")))
        except ArtifactRefused as refusal:
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from refusal
        return
    if op in ("archive-artifact", "restore-artifact"):
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        from .artifact_record import ArtifactRefused

        try:
            print(json.dumps(artifacts.set_archived(client, args["seq"], archived=op == "archive-artifact")))
        except ArtifactRefused as refusal:
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from refusal
        return
    if op == "swarm-file":
        print(require_feature(Feature.HOSTED_SERVICES).swarm_file(client, args["seq"]))
        return
    if op == "artifact":
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        if args["source"] is None and args["cite"] is None and args["classification"] is None:
            if args["seq"] is None:
                parser.error("artifact requires a publication sequence or --source")
            print(artifacts.fetch(client, args["seq"]))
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
            print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
            raise SystemExit(2) from refusal
        print(json.dumps(result))
        return
    if op == "preview":
        print(preview(client, args["subject"]))
        return
    if op == "propose" and args["action"] == "create":
        _refuse_create_on_existing(client, args["effect"], args["name"])
    if op == "execute":
        _execute(client, args["effect"])
        return
    if op == "approve":
        _approve(client, args["effect"], args["digest"], apply=not args["no_apply"])
        return
    if op == "approvals":
        data = approvals.listing(client, history.events(client), include_effect_state=True)
        print(json.dumps(data) if args["json"] else approvals.format_listing(data, full_digest=True))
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
        args["operation"] = args["operation"] or uuid4().hex
    if op == "resume-provider":
        op = "resume_provider"
        args = {"provider": args["subject"]}
    if op == "logout":
        from .account import lifecycle

        print(json.dumps(lifecycle("logout")))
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
                raise CliInputError("offline", "ChatGPT usage requires a connection.")
            from .codex_sub import desktop_usage

            print(json.dumps(desktop_usage()))
            return
        since, until, cursor = args["since"], args["until"], args["cursor"]
        if (since is None) != (until is None) or (cursor is not None and since is None):
            raise CliInputError(
                "usage_window_required",
                "Set both --since and --until when supplying custom bounds or a records cursor.",
            )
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

            print("\n".join(account_summary_lines(status)))
        return
    if op == "login":
        from .account import InvalidInferenceConsent, lifecycle, login_line
        from .oauth import SignInTimedOut

        plain = not args["json"]
        try:
            result = lifecycle(
                "login",
                **login_lifecycle_options(args),
                allow_browser_login=sys.stdin.isatty() and sys.stderr.isatty(),
            )
        except InvalidInferenceConsent as error:
            raise CliInputError(
                "invalid_inference_consent",
                "The Inkling spending limit asked for this sign-in is not allowed. "
                "Run `synth-code login` with no other options to use the standard limit.",
                ids={"op": "login"},
                plain=plain,
            ) from error
        except SignInTimedOut as error:
            raise CliInputError(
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
            raise CliInputError(
                str(error).removeprefix(prefix),
                "Sign-in could not finish. Check your connection and run `synth-code login` again.",
                ids={"op": "login"},
                plain=plain,
            ) from error
        print(json.dumps(result) if args["json"] else login_line(result))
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
        print(
            json.dumps(
                client.send(
                    "turn", id=identity, role="swarm-dispatch", cause=seq["seq"]
                )
            )
        )
        return
    if op == "swarm-result":
        services = require_feature(Feature.HOSTED_SERVICES)
        print(json.dumps(services.remember_result(client, args["remote_run"])))
        return
    if op == "skills":
        from .skills import setup

        skill_workspace = args["skill_workspace"]
        if not skill_workspace.exists():
            raise CliInputError(
                "skills_dir_not_found",
                f"Skills workspace directory does not exist: {skill_workspace}",
                hint="Pass an existing project directory, e.g. `synth-code skills .`",
                ids={"path": str(skill_workspace)},
            )
        if not skill_workspace.is_dir():
            raise CliInputError(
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
        print(report(events))
        return
    for field in ("profile", "pair"):
        if field in args:
            args[field] = _read_json_file(args[field], field)
    if op == "attach":
        from .journal_glyph import journal_projection
        from .research_actions import resume_glyph_feeds
        from .rex_protocol import capture_osc7577_token, reload_osc7577_env

        capture_osc7577_token()
        workspace = bound_workspace(client)
        if args.get("event") is None:
            try:
                resume_glyph_feeds(client, workspace)
            except (OSError, ValueError) as error:
                print(f"Glyph observer recovery: {error}", file=sys.stderr)
        os.environ.setdefault("ESCDELAY", "25")
        while True:
            reload_state = {}
            try:
                with (
                    workspace_view(client.state, client.run, args["view"]) as (saved, save),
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

                    next_run = run_curses(
                        partial(
                            terminal, prompt=prompt, development=launcher is not None,
                            after_first_paint=start_projection,
                            trial_environ=os.environ, rex_server=rex_server,
                        ),
                        client, saved, save_for_reload, workspace,
                        mouse=True,
                        state_dir=client.state,
                    )
            except WorkspaceViewBusy as exc:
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
                client.close()
                view = args["view"]
                if view is None:
                    view = f"terminal-{uuid4().hex[:12]}"
                    with workspace_view(client.state, client.run, view) as (_, save_reload):
                        save_reload(reload_state)
                command = _reload_command(launcher, workspace, client, view, rex_server=rex_server)
                os.execvpe(command[0], command, reload_osc7577_env(os.environ))
            if next_run is None:
                return
            args["event"] = None
            client = Client(client.state, next_run, client.version)
            prompt = None
    result = (
        client.page(args["after"])
        if op == "inspect"
        else client.send(op, **args)
    )
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    raise SystemExit(main())
