"""Opt-in Rex Lua installation and the scoped JSON CLI used by Rex."""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import ui_trace
from .client import Client, Rejected
from .limits import LIMITS
from .omission import clip_chars

_MODULE = "synth_code.lua"
_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_KEY = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
_LINK = re.compile(rf"synth://trial/({_KEY})/({_KEY})@rev=([1-9][0-9]{{0,18}})")
_REQUEST_BYTES_MAX = LIMITS.rex_lua_request_bytes_max
_SHIPPED_DIGEST_PREFIX = b"-- synth-code-shipped-sha256: "
_SHIPPED_DIGEST_RE = re.compile(rb"^-- synth-code-shipped-sha256: ([0-9a-f]{64})\n")

CUSTOM_ACTION_SCHEMA = "synth-code.rex-custom-action.v1"
CUSTOM_ACTION_ALLOWLIST: frozenset[str] = frozenset(
    {"open", "follow", "compare", "pin", "focus", "status", "snapshot"}
)
CUSTOM_ACTION_FORBIDDEN: frozenset[str] = frozenset(
    {
        "approve",
        "approve_request",
        "deny",
        "deny_request",
        "dispatch_job",
        "exec",
        "exec_shell",
        "execute",
        "launch",
        "launch_job",
        "raw_rex_do",
        "set_budget",
        "shell",
        "shell_exec",
        "spend",
        "start_job",
        "terminal_write",
    }
)
_CUSTOM_ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_CUSTOM_PARAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CUSTOM_ACTION_KEYS = frozenset({"schema", "action", "name", "capability", "params", "token"})
_CUSTOM_ACTION_REQUIRED_KEYS = frozenset({"schema", "action", "name", "capability"})
_CUSTOM_ACTIONS_MAX = LIMITS.rex_pick_choices_max
_CUSTOM_PARAMS_MAX = LIMITS.rex_pick_choices_max
_CUSTOM_TITLE_CHARS_MAX = LIMITS.rex_pick_choice_chars_max

MCP_EVENTS_BRIDGE_SCHEMA = "synth-code.mcp-events-rex-action.v1"
MCP_EVENTS_BRIDGE_ACTIONS: frozenset[str] = frozenset(
    {"mcp_events_hooks", "mcp_events_dispatch"}
)
_MCP_EVENTS_HOOKS_KEYS = frozenset({"schema", "action", "token"})
_MCP_EVENTS_DISPATCH_KEYS = frozenset(
    {
        "schema",
        "action",
        "dry_run",
        "duration_seconds",
        "max_events",
        "server",
        "subscription_id",
        "token",
    }
)
_MCP_EVENTS_MAX_DURATION_SECONDS = LIMITS.mcp_dispatch_seconds
_MCP_EVENTS_MAX_EVENTS = LIMITS.mcp_dispatch_events


class RexLuaRefused(ValueError):
    def __init__(self, code: str, stage: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.stage = stage

    def payload(self) -> dict:
        return {
            "service": "rex",
            "stage": self.stage,
            "code": self.code,
            "detail": str(self),
        }


# `rex` exits 3 when a session or block target is not found; every other non-zero
# exit is Rex itself failing (server unreachable, socket path, config) and must not
# be reported as a missing block.
_REX_TARGET_NOT_FOUND = 3


def _lookup_refusal(returncode: int, stderr: bytes | str | None) -> RexLuaRefused:
    """Map a failed scoped `rex block call` to a typed refusal carrying Rex's own error."""
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr or ""
    reason = clip_chars(" ".join(text.strip().splitlines()[-1:]), LIMITS.rex_lua_refusal_reason_chars) or f"rex exited {returncode}"
    if returncode == _REX_TARGET_NOT_FOUND:
        return RexLuaRefused(
            "block_unavailable",
            "listen",
            f"Rex could not resolve the block in this session · {reason}",
        )
    return RexLuaRefused(
        "rex_unavailable", "listen", f"Rex failed (exit {returncode}) · {reason}"
    )


def _mode(value: str) -> int | str:
    if value in {
        "setup",
        "status",
        "doctor",
        "privacy",
        "back",
        "actions",
        "recipes",
        "hooks",
        "listen",
        "bridge",
        "agent-tools",
        "lab-lua",
        "lab-install",
    }:
        return value
    try:
        sequence = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "Expected an event sequence, setup, status, doctor, privacy, back, actions, recipes, hooks, lab-install or listen"
        ) from error
    if sequence < 1:
        raise argparse.ArgumentTypeError("Expected a positive event sequence")
    return sequence


def register_parser(parser: argparse.ArgumentParser) -> None:
    help_text = (
        "Event sequence, setup, status, doctor, privacy, back, actions, recipes, hooks, lab-install or listen"
        if sys.platform == "darwin"
        else "Event sequence, status, doctor, privacy, back, actions, recipes or hooks"
    )
    parser.add_argument("seq", type=_mode, help=help_text)
    parser.add_argument("--session")
    parser.add_argument("--block")
    parser.add_argument(
        "--window",
        default=None,
        help="Optional Rex window:<id> filter (back)",
    )
    parser.add_argument(
        "--dir",
        dest="config_dir",
        type=Path,
        default=None,
        help="Target Rex config directory (setup, status, doctor, and lab-install)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Back up and overwrite an existing Rex Lua module (setup and lab-install)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output machine-readable JSON (doctor, status, privacy, back, actions, recipes, hooks)",
    )
    parser.add_argument(
        "--mcp-tools",
        dest="mcp_tools",
        action="store_true",
        help="Export MCP tool schemas for the Rex action catalog (actions)",
    )
    parser.add_argument(
        "--describe",
        metavar="ACTION",
        default=None,
        help="Describe a single Rex catalog action schema (actions)",
    )
    parser.add_argument(
        "--store",
        dest="store_path",
        type=Path,
        default=None,
        help="Override local JSON store path (recipes, hooks)",
    )
    if sys.platform == "darwin":
        parser.add_argument(
            "--capture-selection",
            action="store_true",
            help="Stage copied selections in a private, short-lived buffer (listen only)",
        )


def format_privacy_status(status: Mapping[str, Any]) -> str:
    """Format a ``get_apple_privacy_status`` result for human-readable terminal output."""
    if not status.get("supported"):
        reason = status.get("reason") or "unsupported"
        return f"macOS privacy status unavailable ({reason})."
    services = status.get("services") or {}
    lines = ["macOS privacy permissions:"]
    for name in sorted(services):
        lines.append(f"  {name}: {services[name]}")
    responsible = status.get("responsible_path")
    if isinstance(responsible, str) and responsible:
        lines.append(f"  responsible_path: {responsible}")
    return "\n".join(lines)


def format_focus_back(result: Mapping[str, Any]) -> str:
    """Format a ``focus_history.reverse`` result for human-readable terminal output."""
    if not result.get("reversed"):
        return "No previous block in Rex focus history."
    block_id = result.get("block_id")
    session_id = result.get("session_id")
    window_id = result.get("window_id")
    parts = [f"Returned focus to {block_id or 'previous block'}"]
    context = [item for item in (session_id, window_id) if isinstance(item, str) and item]
    if context:
        parts.append(f"({', '.join(context)})")
    return " ".join(parts) + "."


def _synth_code_home() -> Path:
    explicit = os.environ.get("SYNTH_CODE_HOME")
    if explicit and explicit.strip():
        return Path(explicit).expanduser()
    return Path.home() / ".synth-code"


def default_recipes_store_path() -> Path:
    """Default local atomic 0o600 store path for named Rex workspace recipes."""
    return _synth_code_home() / "rex" / "workspace-recipes.json"


def default_hooks_store_path() -> Path:
    """Default local atomic 0o600 state store path for bounded Rex event hooks."""
    return _synth_code_home() / "rex" / "event-hooks.json"


def list_workspace_recipes(store_path: Path | None = None) -> dict[str, Any]:
    """List saved local Rex workspace recipes with secret-scrubbed output."""
    from .readiness_snapshot import scrub_mapping
    from .rex_workspace_recipes import (
        WORKSPACE_RECIPE_STORE_SCHEMA,
        WorkspaceRecipeStore,
    )

    resolved_path = Path(store_path) if store_path is not None else default_recipes_store_path()
    recipes = WorkspaceRecipeStore(resolved_path).list_recipes()
    entries = [scrub_mapping(recipe.to_dict()) for recipe in recipes]
    return {
        "schema": WORKSPACE_RECIPE_STORE_SCHEMA,
        "store_path": str(resolved_path),
        "count": len(entries),
        "recipes": entries,
    }


def format_recipes_listing(payload: Mapping[str, Any]) -> str:
    """Format a ``list_workspace_recipes`` payload for human-readable terminal output."""
    recipes = payload.get("recipes") or ()
    store_path = payload.get("store_path") or ""
    if not recipes:
        return f"No saved Rex workspace recipes found ({store_path})."
    lines = [f"Rex workspace recipes ({len(recipes)}):"]
    for item in recipes:
        if not isinstance(item, Mapping):
            continue
        status = "disabled" if item.get("disabled") else "enabled"
        panels = item.get("panels")
        panel_count = len(panels) if isinstance(panels, list) else 0
        lines.append(
            f"  {item.get('name', '?')} [{status}] "
            f"id={item.get('recipe_id', '?')} "
            f"project={item.get('project_id', '?')} "
            f"rev={item.get('revision', 1)} "
            f"panels={panel_count}"
        )
    return "\n".join(lines)


def inspect_event_hooks(store_path: Path | None = None) -> dict[str, Any]:
    """Inspect durable local Rex event hook states and strictly redacted diagnostics."""
    from .rex_event_hooks import (
        DIAGNOSTIC_SCHEMA_VERSION,
        STATE_SCHEMA_VERSION,
        HookStateStore,
        redact_mapping,
        redact_text,
    )

    resolved_path = Path(store_path) if store_path is not None else default_hooks_store_path()
    state = HookStateStore(resolved_path).load()

    hooks_list: list[dict[str, Any]] = []
    active_count = 0
    paused_count = 0
    revoked_count = 0
    for hook_id in sorted(state.hooks):
        hs = state.hooks[hook_id]
        if hs.revoked:
            status = "revoked"
            revoked_count += 1
        elif hs.paused:
            status = "paused"
            paused_count += 1
        else:
            status = "active"
            active_count += 1
        safe_reason = redact_text(hs.revoked_reason)[0] if hs.revoked_reason else None
        hooks_list.append(
            {
                "hook_id": hs.hook_id,
                "profile_id": hs.profile_id,
                "status": status,
                "paused": hs.paused,
                "revoked": hs.revoked,
                "revoked_reason": safe_reason,
                "committed_seq": hs.committed_seq,
                "committed_seq_by_project": dict(hs.committed_seq_by_project),
                "total_runs": hs.total_runs,
                "processed_event_count": len(hs.processed_event_ids),
            }
        )

    redacted_traces = [redact_mapping(trace)[0] for trace in state.traces]
    redacted_refusals = [redact_mapping(refusal)[0] for refusal in state.policy_refusals]
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "diagnostic_schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "store_path": str(resolved_path),
        "redacted": True,
        "disabled": state.disabled,
        "uninstalled": state.uninstalled,
        "active_project_id": state.active_project_id,
        "active_generations": dict(state.active_generations),
        "revoked_profiles": list(state.revoked_profiles),
        "summary": {
            "total": len(hooks_list),
            "active": active_count,
            "paused": paused_count,
            "revoked": revoked_count,
            "traces": len(redacted_traces),
            "policy_refusals": len(redacted_refusals),
        },
        "hooks": hooks_list,
        "diagnostics": {
            "traces": redacted_traces,
            "policy_refusals": redacted_refusals,
        },
    }


def format_hooks_listing(payload: Mapping[str, Any]) -> str:
    """Format an ``inspect_event_hooks`` payload for human-readable terminal output."""
    summary = payload.get("summary") or {}
    hooks = payload.get("hooks") or ()
    store_path = payload.get("store_path") or ""
    disabled_flag = "disabled" if payload.get("disabled") else "enabled"
    lines = [
        (
            f"Rex event hooks ({disabled_flag}, "
            f"active={summary.get('active', 0)}, "
            f"paused={summary.get('paused', 0)}, "
            f"revoked={summary.get('revoked', 0)}, "
            f"traces={summary.get('traces', 0)}, "
            f"refusals={summary.get('policy_refusals', 0)}):"
        )
    ]
    if not hooks:
        lines.append(f"  No registered hooks in store ({store_path}).")
        return "\n".join(lines)
    for hook in hooks:
        if not isinstance(hook, Mapping):
            continue
        reason = hook.get("revoked_reason")
        suffix = f" reason={reason}" if reason else ""
        lines.append(
            f"  {hook.get('hook_id', '?')} [{hook.get('status', '?')}] "
            f"profile={hook.get('profile_id', 'default')} "
            f"seq={hook.get('committed_seq', -1)} "
            f"runs={hook.get('total_runs', 0)}{suffix}"
        )
    return "\n".join(lines)


def inspect_mcp_events_hooks(
    *,
    home: Any | None = None,
    hooks_store_path: Path | None = None,
    dispatcher_state_dir: Path | None = None,
    dispatcher: Any | None = None,
) -> dict[str, Any]:
    """Inspect strictly redacted Rex event hooks and `McpEventsRexDispatcher` status/metrics."""
    from .mcp_events_rex import default_dispatcher_state_dir, inspect_dispatcher_state
    from .mcp_host.registry import Home

    resolved_home = (
        home
        if home is not None
        else (dispatcher.home if dispatcher is not None and dispatcher.home is not None else Home())
    )
    resolved_hooks_path = (
        Path(hooks_store_path)
        if hooks_store_path is not None
        else (
            Path(dispatcher.hook_engine.state_path)
            if dispatcher is not None and dispatcher.hook_engine.state_path is not None
            else default_hooks_store_path()
        )
    )
    resolved_state_dir = (
        Path(dispatcher_state_dir)
        if dispatcher_state_dir is not None
        else (
            Path(dispatcher.state_dir)
            if dispatcher is not None and dispatcher.state_dir is not None
            else default_dispatcher_state_dir(resolved_home)
        )
    )
    hooks_payload = inspect_event_hooks(resolved_hooks_path)
    dispatcher_payload = inspect_dispatcher_state(
        state_dir=resolved_state_dir,
        home=resolved_home,
        dispatcher=dispatcher,
    )
    return {
        "schema": MCP_EVENTS_BRIDGE_SCHEMA,
        "action": "mcp_events_hooks",
        "redacted": True,
        "hooks": hooks_payload,
        "dispatcher": dispatcher_payload,
    }


def dispatch_mcp_events_once(
    *,
    home: Any | None = None,
    hooks_store_path: Path | None = None,
    dispatcher_state_dir: Path | None = None,
    dispatcher: Any | None = None,
    dry_run: bool = False,
    duration_seconds: float = 2.0,
    max_events: int | None = 25,
    server_id: str | None = None,
    subscription_id: str | None = None,
    rex_session_id: str | None = None,
    panel_controller: Any | None = None,
) -> dict[str, Any]:
    """Run one safe bounded `McpEventsRexDispatcher` pass (or dry-run preview) with redacted output."""
    from .mcp_events_rex import (
        McpRexDispatchError,
        default_dispatcher_state_dir,
        run_bounded_dispatch,
    )
    from .mcp_host.registry import Home

    resolved_home = (
        home
        if home is not None
        else (dispatcher.home if dispatcher is not None and dispatcher.home is not None else Home())
    )
    resolved_hooks_path = (
        Path(hooks_store_path)
        if hooks_store_path is not None
        else (
            Path(dispatcher.hook_engine.state_path)
            if dispatcher is not None and dispatcher.hook_engine.state_path is not None
            else default_hooks_store_path()
        )
    )
    resolved_state_dir = (
        Path(dispatcher_state_dir)
        if dispatcher_state_dir is not None
        else (
            Path(dispatcher.state_dir)
            if dispatcher is not None and dispatcher.state_dir is not None
            else default_dispatcher_state_dir(resolved_home)
        )
    )
    try:
        result = run_bounded_dispatch(
            home=resolved_home,
            dispatcher=dispatcher,
            hooks_store_path=resolved_hooks_path,
            state_dir=resolved_state_dir,
            dry_run=dry_run,
            duration_seconds=duration_seconds,
            max_events_per_subscription=max_events,
            server_id=server_id,
            subscription_id=subscription_id,
            rex_session_id=rex_session_id,
            panel_controller=panel_controller,
            raise_on_failure=False,
        )
    except (McpRexDispatchError, ValueError) as error:
        raise RexLuaRefused("mcp_events_dispatch_failed", "mcp_events", str(error)) from error
    return {
        "schema": MCP_EVENTS_BRIDGE_SCHEMA,
        "action": "mcp_events_dispatch",
        **result,
    }


def _validate_optional_mcp_identifier(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or not value.strip() or len(value) > 128:
        raise RexLuaRefused(
            "invalid_request",
            "mcp_events",
            f"Field {field_name!r} must be a non-empty string (<= 128 chars)",
        )
    if any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value):
        raise RexLuaRefused(
            "invalid_request",
            "mcp_events",
            f"Field {field_name!r} contains disallowed control characters",
        )
    return value.strip()


def dispatch_mcp_events_bridge_action(
    request: Mapping[str, Any],
    *,
    session: str,
    block: str,
    expected_token: str | None = None,
    home: Any | None = None,
    hooks_store_path: Path | None = None,
    dispatcher_state_dir: Path | None = None,
    dispatcher: Any | None = None,
) -> dict[str, Any]:
    """Validate and execute a typed MCP events Rex Lua bridge action."""
    if not isinstance(request, Mapping):
        raise RexLuaRefused(
            "invalid_request", "mcp_events", "MCP events Rex request must be an object"
        )
    schema = request.get("schema")
    if schema is not None and schema != MCP_EVENTS_BRIDGE_SCHEMA:
        raise RexLuaRefused(
            "invalid_request", "mcp_events", f"Unsupported MCP events schema {schema!r}"
        )
    if expected_token is not None and request.get("token") != expected_token:
        raise RexLuaRefused("stale_listener", "scope", "Stale Rex listener binding")

    action = request.get("action")
    keys = set(request.keys())
    if action == "mcp_events_hooks":
        if not ({"action"} <= keys <= _MCP_EVENTS_HOOKS_KEYS):
            raise RexLuaRefused(
                "invalid_request", "mcp_events", "Unsupported fields for mcp_events_hooks"
            )
        receipt = inspect_mcp_events_hooks(
            home=home,
            hooks_store_path=hooks_store_path,
            dispatcher_state_dir=dispatcher_state_dir,
            dispatcher=dispatcher,
        )
        return {**receipt, "session": session, "block": block}

    if action == "mcp_events_dispatch":
        if not ({"action"} <= keys <= _MCP_EVENTS_DISPATCH_KEYS):
            raise RexLuaRefused(
                "invalid_request", "mcp_events", "Unsupported fields for mcp_events_dispatch"
            )
        raw_dry_run = request.get("dry_run", False)
        if type(raw_dry_run) is not bool:
            raise RexLuaRefused(
                "invalid_request", "mcp_events", "Field 'dry_run' must be a boolean"
            )
        raw_duration = request.get("duration_seconds", 2.0)
        if (
            type(raw_duration) not in (int, float)
            or not math.isfinite(float(raw_duration))
            or float(raw_duration) < 0.0
            or float(raw_duration) > _MCP_EVENTS_MAX_DURATION_SECONDS
        ):
            raise RexLuaRefused(
                "invalid_request",
                "mcp_events",
                f"Field 'duration_seconds' must be between 0 and {_MCP_EVENTS_MAX_DURATION_SECONDS:g}",
            )
        raw_max_events = request.get("max_events", 25)
        if raw_max_events is not None and (
            type(raw_max_events) is not int
            or raw_max_events < 1
            or raw_max_events > _MCP_EVENTS_MAX_EVENTS
        ):
            raise RexLuaRefused(
                "invalid_request",
                "mcp_events",
                f"Field 'max_events' must be an integer between 1 and {_MCP_EVENTS_MAX_EVENTS}",
            )
        server_id = _validate_optional_mcp_identifier(request.get("server"), "server")
        subscription_id = _validate_optional_mcp_identifier(
            request.get("subscription_id"), "subscription_id"
        )
        receipt = dispatch_mcp_events_once(
            home=home,
            hooks_store_path=hooks_store_path,
            dispatcher_state_dir=dispatcher_state_dir,
            dispatcher=dispatcher,
            dry_run=raw_dry_run,
            duration_seconds=float(raw_duration),
            max_events=raw_max_events,
            server_id=server_id,
            subscription_id=subscription_id,
            rex_session_id=session,
        )
        return {**receipt, "session": session, "block": block}

    raise RexLuaRefused(
        "invalid_request", "mcp_events", f"Unsupported MCP events action {action!r}"
    )


def _config_dir() -> Path:
    explicit = os.environ.get("REX_CONFIG")
    if explicit:
        return Path(explicit).expanduser().absolute().parent
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "rex"


def _stamp_shipped_module(body: bytes) -> bytes:
    digest = hashlib.sha256(body).hexdigest().encode("ascii")
    return _SHIPPED_DIGEST_PREFIX + digest + b"\n" + body


def _is_unmodified_shipped_module(existing: bytes) -> bool:
    match = _SHIPPED_DIGEST_RE.match(existing)
    if match is None:
        return False
    recorded = match.group(1)
    body = existing[match.end() :]
    actual = hashlib.sha256(body).hexdigest().encode("ascii")
    return hmac.compare_digest(recorded, actual)


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write_module(target: Path, data: bytes) -> None:
    parent = target.parent
    tmp_path = parent / f".{target.name}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as staging:
            fd = -1
            staging.write(data)
            staging.flush()
            os.fsync(staging.fileno())
        os.replace(tmp_path, target)
        _fsync_dir(parent)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _read_regular_module(path: Path) -> bytes | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RexLuaRefused("config_conflict", "setup", "Rex module path must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise RexLuaRefused("config_conflict", "setup", "Rex module must not be a symlink") from error
        raise RexLuaRefused("io_error", "setup", f"Could not read Rex module: {error}") from error
    with os.fdopen(fd, "rb") as stream:
        return stream.read()


def setup(
    config_dir: Path,
    *,
    force: bool = False,
    source_bytes: bytes | None = None,
) -> dict:
    """Install or cleanly upgrade the bundled module (`0o600`), preserving local edits unless `force=True`."""
    config_dir = Path(config_dir)
    target = config_dir / _MODULE
    if source_bytes is None:
        from .rex_selection import ENABLED

        raw = files("synth_code").joinpath(_MODULE).read_bytes()
        if ENABLED:
            raw = raw.replace(
                b"local selection_enabled = false", b"local selection_enabled = true"
            )
    else:
        raw = source_bytes
    contents = _stamp_shipped_module(raw)
    try:
        dir_info = os.lstat(config_dir)
    except FileNotFoundError:
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        dir_info = os.lstat(config_dir)
    if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
        raise RexLuaRefused("config_conflict", "setup", "Rex config directory must be a real directory")
    existing = _read_regular_module(target)
    receipt: dict[str, Any] = {"module": str(target), "enable": 'require("synth_code")'}
    if existing is None:
        _atomic_write_module(target, contents)
        return receipt
    if existing == contents:
        return receipt
    if _is_unmodified_shipped_module(existing) or force:
        backup = target.with_name(f"{_MODULE}.bak")
        _read_regular_module(backup)
        _atomic_write_module(backup, existing)
        _atomic_write_module(target, contents)
        receipt["upgraded"] = True
        receipt["backup"] = str(backup)
        return receipt
    raise RexLuaRefused(
        "config_conflict",
        "setup",
        "Rex module already exists with local modifications; pass --force to back up and replace",
    )


def _scope(session: str | None, block: str | None) -> tuple[str, str]:
    if not (
        session
        and re.fullmatch(rf"session:{_ID}", session)
        and block
        and re.fullmatch(rf"block:{_ID}", block)
    ):
        raise RexLuaRefused(
            "scope_required",
            "scope",
            "Explicit full Rex session and block IDs are required",
        )
    return session, block


def _bindings() -> Path:
    # The directory is local to this user's OS session. The owner-only locked
    # file exists for the lifetime of the explicitly started listener.
    # A Rex UI action and a shell may inherit different temporary directories.
    directory = Path.home() / "Library" / "Caches" / "ai.synth.code" / "rex-bindings"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise RexLuaRefused(
            "unsafe_binding_dir", "scope", "Rex binding directory must be private"
        )
    return directory


def _binding_path(session: str, block: str) -> Path:
    return _bindings() / f"{session}-{block}.json"


@contextmanager
def _bind(path: Path, data: dict):
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RexLuaRefused(
                "already_listening", "listen", "A listener already owns this Rex block"
            ) from error
        lease.truncate(0)
        json.dump(data, lease)
        lease.flush()
        try:
            yield
        finally:
            # Keep the inode for racing readers and retryers. Clear data while
            # still holding the lease, so a stopped listener cannot be reused.
            lease.seek(0)
            lease.truncate(0)


def _read_binding(path: Path) -> dict:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor) as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                data = json.loads(lease.read(_REQUEST_BYTES_MAX))
                if isinstance(data, dict):
                    return data
    except (FileNotFoundError, ValueError):
        pass
    raise RexLuaRefused(
        "listener_required",
        "scope",
        "Start a scoped Synth Code Rex listener for this block",
    )


_LISTENER_POLL_SECONDS = LIMITS.rex_lua_listener_poll_seconds
_LISTENER_STOP_GRACE_SECONDS = LIMITS.rex_lua_listener_stop_grace_seconds


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt(signal.Signals(signum).name)


def _run_listener(argv: list[str], environment: dict) -> int:
    """Run `rex do` and stop it promptly on SIGINT or SIGTERM.

    A blocking waitpid() is not interrupted when the OS delivers the signal to
    another thread, such as the client's subscription reader. Poll instead, so
    the main thread runs the Python handler, then forward the stop to `rex do`
    and bound its exit before the binding is cleared.
    """
    child = subprocess.Popen(argv, env=environment)
    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous[signal.SIGTERM] = signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        while True:
            try:
                return child.wait(timeout=_LISTENER_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        if child.poll() is None:
            child.send_signal(signal.SIGINT)
            try:
                child.wait(timeout=_LISTENER_STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        raise
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def listener_launcher(launcher) -> list[str]:
    """The ``synth-code`` prefix the Lua listener runs (``synth_code.lua`` appends the
    subcommand), carrying this process's top-level ``--ui-trace`` so relaunched views trace."""
    return [*(launcher or [str(Path(sys.argv[0]).absolute())]), *ui_trace.forwarded_args()]


def listen(
    client: Client,
    session: str,
    block: str,
    *,
    launcher=None,
    capture_selection: bool = False,
) -> dict:
    module = _config_dir() / _MODULE
    if not module.is_file():
        raise RexLuaRefused(
            "module_missing",
            "listen",
            "Install the Synth Code Rex module with synth-code rex setup",
        )
    # Check both IDs using the scoped Rex terminal API before creating a binding.
    from .rex_protocol import scrub_osc7577_env

    environment = scrub_osc7577_env()
    environment.pop("REX_SERVER", None)
    environment.pop("REX_BLOCK", None)
    try:
        verified = subprocess.run(
            [
                "rex",
                "--autostart=false",
                "block",
                "call",
                "-s",
                session,
                "-b",
                block,
                "process",
                "{}",
            ],
            capture_output=True,
            timeout=LIMITS.rex_lua_process_call_timeout_seconds,
            check=False,
            env=environment,
        )
    except subprocess.TimeoutExpired as error:
        raise RexLuaRefused(
            "block_lookup_timeout", "listen", "Rex block lookup timed out"
        ) from error
    if verified.returncode:
        raise _lookup_refusal(verified.returncode, verified.stderr)
    from .client import bound_workspace
    from .rex_selection import selection_path

    workspace = bound_workspace(client)
    token = uuid4().hex
    data = {
        "state": str(client.state),
        "run": client.run,
        "version": client.version,
        "workspace": str(workspace),
        "token": token,
        "selection_capture": capture_selection,
        "launcher": listener_launcher(launcher),
    }
    # Keep command and arguments separate. The token binds listener events to
    # this exact invocation when a listener is replaced for the same pane.
    script_args = {
        "listen": True,
        "token": token,
        "selection_capture": capture_selection,
        "launcher": listener_launcher(launcher),
    }
    path = _binding_path(session, block)
    with _bind(path, data):
        try:
            returncode = _run_listener(
                [
                    "rex",
                    "--autostart=false",
                    "do",
                    "-s",
                    session,
                    "-b",
                    block,
                    str(module),
                    "--args",
                    json.dumps(script_args),
                    "--fail-fast",
                ],
                environment,
            )
        finally:
            if capture_selection:
                selection_path(path, token).unlink(missing_ok=True)
    if returncode:
        raise RexLuaRefused(
            "listener_exited",
            "listen",
            f"Rex listener exited with status {returncode}",
        )
    return {"session": session, "block": block, "stopped": True}


def verified_trial_fact(client: Client, run: str, trial: str, sequence: int) -> tuple[str, dict]:
    """Resolve an exact trial coordinate through the listener's owned journal."""
    if run != client.run:
        raise RexLuaRefused(
            "foreign_run", "link", "Trial URI targets a different Synth Code run"
        )
    if sequence > 2**63 - 1:
        raise RexLuaRefused(
            "malformed_trial_uri", "link", "Trial revision is out of range"
        )
    try:
        event = client.event(sequence)
    except Rejected:
        raise
    except ValueError as error:
        raise RexLuaRefused(
            "unknown_revision", "link", "Trial revision was not found"
        ) from error
    envelope = event["payload"]
    source = envelope.get("source")
    body = envelope.get("payload")
    if (
        event["kind"] != "source.fact"
        or not isinstance(source, str)
        or not isinstance(body, dict)
    ):
        raise RexLuaRefused(
            "trial_revision_mismatch", "link", "Revision is not a retained source fact"
        )
    trials = body.get("trials")
    if body.get("trial_id") != trial and not (
        isinstance(trials, list)
        and any(isinstance(row, dict) and row.get("id") == trial for row in trials)
    ):
        raise RexLuaRefused(
            "trial_revision_mismatch",
            "link",
            "Revision does not belong to the linked trial",
        )

    return source, body


def _lab_initial_coordinate(client: Client, target: Any):
    from .rex_lab import Coordinate

    if target is not None:
        coordinate = Coordinate.from_payload(target, stage="open")
        verified_trial_fact(client, coordinate.run_id, coordinate.trial_id, coordinate.revision)
        return coordinate

    layout = client.send("ui_manage", action="observe", args={})["layout"]
    selected = next((c["key"] for c in layout.get("cursors", ()) if c["channel"] == "trial"), None)
    mounted = dict.fromkeys(mount["source_id"] for mount in layout.get("mounts", ()))
    candidates = []
    for source in mounted:
        source_snapshot = client.send("source.snapshot", source=source)
        state = source_snapshot.get("facts", {}).get("state") or {}
        fact = state.get("fact") or {}
        body = fact.get("payload")
        sequence = state.get("seq")
        if not isinstance(body, dict) or type(sequence) is not int:
            continue
        raw_trials = body.get("trials")
        trial_ids = {
            row["id"] for row in raw_trials if isinstance(row, dict) and isinstance(row.get("id"), str)
        } if isinstance(raw_trials, list) else set()
        if isinstance(body.get("trial_id"), str):
            trial_ids.add(body["trial_id"])
        for trial in trial_ids:
            if selected is None or trial == selected:
                candidates.append(Coordinate(client.run, trial, sequence))
    if len(candidates) != 1:
        raise RexLuaRefused("cursor_state_missing", "state", "Select a retained trial before opening the Rex lab")
    coordinate = candidates[0]
    verified_trial_fact(client, coordinate.run_id, coordinate.trial_id, coordinate.revision)
    return coordinate


def _select_trial(client: Client, session: str, block: str, url: str) -> dict:
    match = _LINK.fullmatch(url)
    if match is None:
        raise RexLuaRefused(
            "malformed_trial_uri", "link", "Expected a revision-pinned Synth trial URI"
        )
    run, trial, revision = match.groups()
    sequence = int(revision)
    source, _ = verified_trial_fact(client, run, trial, sequence)

    layout = client.send("ui_manage", action="observe", args={})
    view = _evidence_view(layout["layout"], run, source)
    if view is None:
        raise RexLuaRefused(
            "source_view_unbound",
            "evidence",
            "Mount or pin a view of the linked trial source",
        )

    client.send(
        "ui_manage",
        action="apply",
        args={
            "expected_revision": layout["revision"],
            "changes": [{"change": "select_cursor", "channel": "trial", "key": trial}],
        },
    )
    key = json.dumps(
        [session, block, run, source, view, trial, sequence], separators=(",", ":")
    )
    effect = "rex-trial-" + hashlib.sha256(key.encode()).hexdigest()[:48]
    evidence = client.send(
        "rex_open_view",
        effect_id=effect,
        source_id=source,
        view_id=view,
        session_id=session,
        parent_block_id=block,
        expected_label=f"Trial Evidence #{sequence}",
        trial=trial,
        revision=sequence,
    )
    if evidence.get("phase") == "succeeded":
        _float_evidence(client, session, effect, evidence["block_id"])
    return {"run": run, "trial": trial, "revision": sequence, "evidence": evidence}


def _float_evidence(client, session, effect, block):
    owned = client.send("rex_lookup_view", effect_id=effect)
    if owned.get("phase") != "succeeded" or owned.get("block_id") != block:
        raise RexLuaRefused(
            "foreign_block", "float_evidence", "Evidence pane ownership changed"
        )
    from .rex_protocol import OSC7577_TOKEN_ENV

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
    }
    command = ["rex", "--autostart=false", "api", "call", "-s", session]

    def call(method, args):
        result = subprocess.run(
            [*command, method, json.dumps(args)],
            env=env,
            capture_output=True,
            timeout=LIMITS.rex_lua_api_call_timeout_seconds,
            check=False,
        )
        if result.returncode:
            raise RexLuaRefused(
                "evidence_layout_unavailable",
                "float_evidence",
                "Could not inspect or float the evidence pane",
            )
        return json.loads(result.stdout)

    view = call("session.view", {})
    for window in view["windows"]:
        for layer in window["layers"]:
            if any(item["block_id"] == block for item in layer["blocks"]):
                if layer["kind"] != "floating":
                    call(
                        "session.float_block",
                        {"block_id": block, "bounds": [0.1, 0.1, 0.8, 0.8]},
                    )
                return
    raise RexLuaRefused(
        "evidence_block_missing", "float_evidence", "Evidence pane left this session"
    )


def _evidence_view(layout: dict, run: str, source: str) -> str | None:
    mounts = [mount for mount in layout["mounts"] if mount["source_id"] == source]
    for mount in mounts:
        if mount.get("consumes") == {"channel": "trial"}:
            return mount["view_id"]
    for pin in layout["pins"]:
        if pin["run"] == run and pin["source_id"] == source:
            return pin["view_id"]
    return mounts[0]["view_id"] if mounts else None


def _request() -> dict:
    from .rex_selection import ACTIONS, REQUEST_BYTES_MAX

    data = sys.stdin.buffer.read(REQUEST_BYTES_MAX + 1)
    try:
        if len(data) > REQUEST_BYTES_MAX:
            raise ValueError("Rex request exceeds byte limit")
        request = json.loads(data)
        if not isinstance(request, dict):
            raise TypeError("Rex request must be an object")
        if len(data) > _REQUEST_BYTES_MAX and request.get("action") not in tuple(
            ACTIONS
        ):
            raise ValueError("Rex request exceeds byte limit")
        return request
    except (ValueError, TypeError) as error:
        raise RexLuaRefused("invalid_request", "decode", str(error)) from error


def _blocked_blocks(session: str) -> dict:
    from .approvals import listing

    blocks = []
    prefix = session + "-"
    for path in _bindings().glob(prefix + "block:*.json"):
        block = path.stem.removeprefix(prefix)
        if not re.fullmatch(rf"block:{_ID}", block):
            continue
        try:
            binding = _read_binding(path)
        except RexLuaRefused:
            continue
        with Client(
            Path(binding["state"]), binding["run"], binding["version"]
        ) as client:
            if listing(client)["pending"]:
                blocks.append(block)
    return {"blocks": blocks}


def validate_custom_capability(capability: object) -> str:
    """Validate that a custom Rex Lua action targets the closed read-only/navigation allowlist (SYN-6643)."""
    if type(capability) is not str or not capability:
        raise RexLuaRefused(
            "invalid_custom_action",
            "custom_action",
            "Custom action capability must be a non-empty string (SYN-6643)",
        )
    lowered = capability.strip().lower()
    if capability in CUSTOM_ACTION_FORBIDDEN or lowered in CUSTOM_ACTION_FORBIDDEN:
        raise RexLuaRefused(
            "privileged_action_forbidden",
            "custom_action",
            f"Action capability {capability!r} is forbidden across the Rex Lua bridge (SYN-6643)",
        )
    if capability not in CUSTOM_ACTION_ALLOWLIST:
        raise RexLuaRefused(
            "unsupported_custom_capability",
            "custom_action",
            f"Action capability {capability!r} is outside the read-only/navigation allowlist (SYN-6643)",
        )
    return capability


@dataclass(frozen=True, slots=True)
class CustomActionSpec:
    """Registered user Rex Lua custom action bound to a read-only/navigation capability (SYN-6643)."""

    name: str
    capability: str
    title: str = ""

    def __post_init__(self) -> None:
        if type(self.name) is not str or _CUSTOM_ACTION_NAME_RE.fullmatch(self.name) is None:
            raise RexLuaRefused(
                "invalid_custom_action",
                "custom_action",
                "Custom action name must be a lowercase identifier (SYN-6643)",
            )
        if self.name.strip().lower() in CUSTOM_ACTION_FORBIDDEN:
            raise RexLuaRefused(
                "privileged_action_forbidden",
                "custom_action",
                f"Custom action name {self.name!r} is forbidden (SYN-6643)",
            )
        validate_custom_capability(self.capability)
        if type(self.title) is not str or len(self.title) > _CUSTOM_TITLE_CHARS_MAX:
            raise RexLuaRefused(
                "invalid_custom_action",
                "custom_action",
                "Custom action title is invalid (SYN-6643)",
            )


@dataclass(frozen=True, slots=True)
class CustomActionRequest:
    """Validated custom Rex Lua navigation/read-only invocation envelope (SYN-6643)."""

    name: str
    capability: str
    params: dict[str, str | int | float | bool | None]
    session: str
    block: str


CustomActionHandler = Callable[[CustomActionRequest], Mapping[str, Any]]


class CustomActionRegistry:
    """Bounded registry of opt-in read-only/navigation custom Rex Lua actions (SYN-6643)."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[CustomActionSpec, CustomActionHandler | None]] = {}

    def register(
        self,
        spec: CustomActionSpec,
        handler: CustomActionHandler | None = None,
    ) -> CustomActionSpec:
        if not isinstance(spec, CustomActionSpec):
            raise RexLuaRefused("invalid_custom_action", "custom_action", "Expected CustomActionSpec (SYN-6643)")
        validate_custom_capability(spec.capability)
        if spec.name in self._entries:
            raise RexLuaRefused(
                "duplicate_custom_action",
                "custom_action",
                f"Custom action {spec.name!r} is already registered (SYN-6643)",
            )
        if len(self._entries) >= _CUSTOM_ACTIONS_MAX:
            raise RexLuaRefused(
                "custom_action_limit_exceeded",
                "custom_action",
                "Registered custom action count exceeds limit (SYN-6643)",
            )
        self._entries[spec.name] = (spec, handler)
        return spec

    def resolve(self, name: str) -> tuple[CustomActionSpec, CustomActionHandler | None]:
        entry = self._entries.get(name)
        if entry is None:
            raise RexLuaRefused(
                "unknown_custom_action",
                "custom_action",
                f"Custom action {name!r} is not registered (SYN-6643)",
            )
        return entry

    def specs(self) -> tuple[CustomActionSpec, ...]:
        return tuple(self._entries[name][0] for name in sorted(self._entries))


def _validate_custom_params(raw: object) -> dict[str, str | int | float | bool | None]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise RexLuaRefused("invalid_custom_action", "custom_action", "Custom action params must be an object (SYN-6643)")
    if len(raw) > _CUSTOM_PARAMS_MAX:
        raise RexLuaRefused("invalid_custom_action", "custom_action", "Custom action params exceed field limit (SYN-6643)")
    clean: dict[str, str | int | float | bool | None] = {}
    for key, value in raw.items():
        if type(key) is not str or _CUSTOM_PARAM_KEY_RE.fullmatch(key) is None:
            raise RexLuaRefused("invalid_custom_action", "custom_action", f"Invalid custom action param key {key!r} (SYN-6643)")
        if value is None or type(value) in (bool, int):
            clean[key] = value
        elif type(value) is float:
            if not math.isfinite(value):
                raise RexLuaRefused("invalid_custom_action", "custom_action", f"Param {key!r} must be finite (SYN-6643)")
            clean[key] = value
        elif type(value) is str:
            if len(value.encode("utf-8")) > _REQUEST_BYTES_MAX or any(
                ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value
            ):
                raise RexLuaRefused("invalid_custom_action", "custom_action", f"Param {key!r} contains disallowed text (SYN-6643)")
            clean[key] = value
        else:
            raise RexLuaRefused("invalid_custom_action", "custom_action", f"Param {key!r} must be scalar (SYN-6643)")
    return clean


def dispatch_custom_action(
    request: Mapping[str, Any],
    registry: CustomActionRegistry,
    *,
    session: str,
    block: str,
    expected_token: str | None = None,
) -> dict[str, Any]:
    """Validate and dispatch a registered read-only/navigation custom Rex Lua action (SYN-6643)."""
    if not isinstance(request, Mapping):
        raise RexLuaRefused("invalid_custom_action", "custom_action", "Custom action request must be an object (SYN-6643)")
    raw_capability = request.get("capability")
    if isinstance(raw_capability, str) and raw_capability.strip().lower() in CUSTOM_ACTION_FORBIDDEN:
        validate_custom_capability(raw_capability)
    raw_name = request.get("name")
    if isinstance(raw_name, str) and raw_name.strip().lower() in CUSTOM_ACTION_FORBIDDEN:
        raise RexLuaRefused(
            "privileged_action_forbidden",
            "custom_action",
            f"Custom action {raw_name!r} is forbidden across the Rex Lua bridge (SYN-6643)",
        )
    keys = set(request.keys())
    if not (_CUSTOM_ACTION_REQUIRED_KEYS <= keys <= _CUSTOM_ACTION_KEYS):
        raise RexLuaRefused("invalid_custom_action", "custom_action", "Unsupported custom action fields (SYN-6643)")
    if request["schema"] != CUSTOM_ACTION_SCHEMA or request["action"] != "custom_action":
        raise RexLuaRefused("invalid_custom_action", "custom_action", "Invalid custom action schema or envelope (SYN-6643)")
    if expected_token is not None and request.get("token") != expected_token:
        raise RexLuaRefused("stale_listener", "scope", "Stale Rex listener binding")
    capability = validate_custom_capability(raw_capability)
    if type(raw_name) is not str or _CUSTOM_ACTION_NAME_RE.fullmatch(raw_name) is None:
        raise RexLuaRefused("invalid_custom_action", "custom_action", "Custom action name is invalid (SYN-6643)")
    spec, handler = registry.resolve(raw_name)
    if spec.capability != capability:
        raise RexLuaRefused(
            "capability_mismatch",
            "custom_action",
            f"Custom action {spec.name!r} is bound to {spec.capability!r}, not {capability!r} (SYN-6643)",
        )
    params = _validate_custom_params(request.get("params"))
    envelope = CustomActionRequest(name=spec.name, capability=spec.capability, params=params, session=session, block=block)
    base: dict[str, Any] = {
        "schema": CUSTOM_ACTION_SCHEMA,
        "action": "custom_action",
        "name": spec.name,
        "capability": spec.capability,
        "session": session,
        "block": block,
        "params": dict(params),
        "read_only": True,
    }
    if handler is not None:
        base["result"] = dict(handler(envelope))
    return base


def bridge(
    session: str,
    block: str,
    request: dict,
    *,
    custom_registry: CustomActionRegistry | None = None,
    binding_path: Path | None = None,
    mcp_home: Any | None = None,
    hooks_store_path: Path | None = None,
    dispatcher_state_dir: Path | None = None,
    dispatcher: Any | None = None,
) -> dict:
    raw_action = request.get("action")
    if isinstance(raw_action, str) and raw_action.strip().lower() in CUSTOM_ACTION_FORBIDDEN:
        raise RexLuaRefused(
            "privileged_action_forbidden",
            "custom_action",
            f"Action {raw_action!r} is forbidden across the Rex Lua bridge (SYN-6643)",
        )
    if request == {"action": "blocked_blocks"}:
        return _blocked_blocks(session)
    from .rex_selection import ACTIONS, dispatch, selection_path

    path = _binding_path(session, block) if binding_path is None else binding_path
    binding = _read_binding(path)
    if request.get("schema") == CUSTOM_ACTION_SCHEMA or raw_action == "custom_action":
        return dispatch_custom_action(
            request,
            CustomActionRegistry() if custom_registry is None else custom_registry,
            session=session,
            block=block,
            expected_token=binding["token"] if "token" in request else None,
        )
    if (
        request.get("schema") == MCP_EVENTS_BRIDGE_SCHEMA
        or raw_action in MCP_EVENTS_BRIDGE_ACTIONS
    ):
        return dispatch_mcp_events_bridge_action(
            request,
            session=session,
            block=block,
            expected_token=binding["token"] if "token" in request else None,
            home=mcp_home,
            hooks_store_path=hooks_store_path,
            dispatcher_state_dir=dispatcher_state_dir,
            dispatcher=dispatcher,
        )
    from .rex_lab import (
        LAB_BRIDGE_ACTIONS,
        REX_LAB_CONTRACT_SCHEMA,
        LabStateStore,
        RexLabRefused,
        dispatch_lab_action,
    )

    if (
        request.get("schema") == REX_LAB_CONTRACT_SCHEMA
        or request.get("action") in LAB_BRIDGE_ACTIONS
    ):
        run_digest = hashlib.sha256(str(binding["run"]).encode("utf-8")).hexdigest()
        store = LabStateStore(Path(binding["state"]) / f"{run_digest}.rex-lab.json")
        expected_token = binding["token"] if "token" in request else None
        if "token" in request and request["token"] != expected_token:
            raise RexLabRefused("stale_listener", "scope", "Stale Rex listener binding")
        initial_active = None
        if raw_action == "lab_open":
            try:
                store.read()
            except RexLabRefused as error:
                if error.code != "cursor_state_missing":
                    raise
                with Client(Path(binding["state"]), binding["run"], binding["version"]) as client:
                    initial_active = _lab_initial_coordinate(client, request.get("target"))
        receipt = dispatch_lab_action(
            store, request, session_id=session, block_id=block,
            expected_token=expected_token, initial_active=initial_active,
        )
        if receipt["action"] in {"lab_open", "lab_compare"} and not receipt.get("idempotent_replay", False):
            from .rex_lab_cli import _pane_specs_from_receipt

            receipt = {**receipt, "layout_commands": _pane_specs_from_receipt(
                receipt, session_id=session, block_id=block, state_dir=Path(binding["state"]),
                cli_argv=binding.get("launcher") or listener_launcher(None),
            )}
        return receipt
    if request.get("action") == "select_tool":
        from .rex_tool_selection import stage_tool_click

        return stage_tool_click(path, block, binding, request)
    with Client(Path(binding["state"]), binding["run"], binding["version"]) as client:
        action = request.get("action")
        if isinstance(action, str) and action in ACTIONS:
            return dispatch(
                client,
                selection_path(path, binding["token"]),
                session,
                block,
                binding,
                request,
            )
        if action == "interaction":
            from .rex_provenance import observe

            return observe(client, session, block, binding, request)
        if action == "open_trial" and request.keys() == {"action", "token", "url"}:
            if request["token"] != binding["token"]:
                raise RexLuaRefused(
                    "stale_listener", "scope", "Stale Rex listener binding"
                )
            if not isinstance(request["url"], str):
                raise RexLuaRefused(
                    "invalid_request", "link", "Trial URI must be a string"
                )
            return _select_trial(client, session, block, request["url"])
        if action in ("jobs", "float_job"):
            return _jobs(client, Path(binding["workspace"]), session, block, request)
    raise RexLuaRefused("invalid_request", "decode", "Unsupported Rex action or fields")


def _jobs(
    client: Client, workspace: Path, session: str, block: str, request: dict
) -> dict:
    from .rex_view import job_action

    scope = {"anchor_block": block}
    if request == {"action": "jobs"}:
        result = job_action(client, workspace, action="list", **scope)
        return {
            "jobs": [
                job
                for job in result["jobs"]
                if job["session_id"] == session and job["state"] == "running"
            ]
        }
    operation = request.get("operation")
    if (
        request.keys() != {"action", "operation"}
        or not isinstance(operation, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", operation)
    ):
        raise RexLuaRefused(
            "invalid_request", "job", "Expected a registered Rex job operation"
        )
    result = job_action(client, workspace, action="list", **scope)
    if not any(
        job["session_id"] == session
        and job["operation"] == operation
        and job["state"] == "running"
        for job in result["jobs"]
    ):
        raise RexLuaRefused(
            "foreign_job", "job", "Job is not active in this Rex session"
        )
    return job_action(client, workspace, action="float", operation=operation, **scope)


def run(
    client: Client,
    seq: int | str,
    session: str | None,
    block: str | None,
    *,
    launcher=None,
    capture_selection: bool = False,
    config_dir: Path | None = None,
    force: bool = False,
    as_json: bool = False,
    window: str | None = None,
    server: str | None = None,
    mcp_tools: bool = False,
    describe: str | None = None,
    store_path: Path | None = None,
):
    if capture_selection and seq != "listen":
        raise RexLuaRefused(
            "invalid_request", "scope", "Selection capture requires rex listen"
        )
    if as_json and seq not in {"doctor", "status", "privacy", "back", "actions", "recipes", "hooks"}:
        raise RexLuaRefused(
            "invalid_request",
            "scope",
            "--json requires rex doctor, status, privacy, back, actions, recipes, or hooks",
        )
    if (mcp_tools or describe is not None) and seq != "actions":
        raise RexLuaRefused(
            "invalid_request",
            "scope",
            "--mcp-tools and --describe require rex actions",
        )
    if store_path is not None and seq not in {"recipes", "hooks"}:
        raise RexLuaRefused(
            "invalid_request",
            "scope",
            "--store requires rex recipes or rex hooks",
        )
    if window is not None and seq != "back":
        raise RexLuaRefused(
            "invalid_request", "scope", "--window requires rex back"
        )
    if force and seq not in {"setup", "lab-install"}:
        raise RexLuaRefused(
            "invalid_request",
            "scope",
            "--force requires rex setup or rex lab-install",
        )
    if config_dir is not None and seq not in {"setup", "status", "doctor", "lab-install"}:
        raise RexLuaRefused(
            "invalid_request",
            "scope",
            "--dir requires rex setup, rex status, rex doctor, or rex lab-install",
        )
    if isinstance(seq, int):
        if not session or not block:
            raise RexLuaRefused(
                "scope_required",
                "scope",
                "Explicit Rex session and block IDs are required",
            )
        from .rex_view import show

        return show(client, seq, session, block)
    if seq == "actions":
        from .rex_action_catalog import default_action_catalog

        catalog = default_action_catalog()
        if mcp_tools:
            return catalog.export_mcp_tools()
        if describe is not None:
            spec = catalog.describe_action(describe)
            return {"schema_version": catalog.schema_version, "action": spec.to_dict()}
        return catalog.export_cli_json()
    if seq == "recipes":
        return list_workspace_recipes(store_path)
    if seq == "hooks":
        return inspect_event_hooks(store_path)
    if seq in {"doctor", "status"}:
        from .rex_doctor import run_doctor

        return run_doctor(config_dir=config_dir, server=server).to_dict()
    if seq == "privacy":
        from .rex_client_ops import get_apple_privacy_status

        return get_apple_privacy_status(server=server)
    if seq == "back":
        from .rex_view import return_to_previous_block

        return return_to_previous_block(
            session_id=session, window_id=window, server=server
        )
    if sys.platform != "darwin":
        raise RexLuaRefused(
            "unsupported_platform", "platform", "Rex integration is available on macOS"
        )
    if seq == "setup":
        return setup(config_dir or _config_dir(), force=force)
    if seq == "lab-install":
        from .rex_lab_lua import install_rex_lab_lua

        return install_rex_lab_lua(config_dir or _config_dir(), force=force)
    if seq == "lab-lua":
        from .rex_lab import REX_LAB_CONTRACT_SCHEMA
        from .rex_lab_lua import generate_rex_lab_lua

        return {"schema": REX_LAB_CONTRACT_SCHEMA, "lua": generate_rex_lab_lua()}
    session, block = _scope(session, block)
    if seq == "agent-tools":
        from .rex_agent_tools import server

        server(client, session, block).run(transport="stdio")
        return None
    if seq == "listen":
        return listen(
            client,
            session,
            block,
            launcher=launcher,
            capture_selection=capture_selection,
        )
    return bridge(session, block, _request())
