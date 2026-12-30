"""CLI parser and dispatch helpers for workspace serving and MCP events."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .mcp_host.modern_client import MCP_PROTOCOL_VERSION_20260728, SUPPORTED_PROTOCOL_VERSIONS


def add_workspace_options(parser: argparse.ArgumentParser) -> None:
    """Expose standalone workspace controls only in MCP editions."""
    parser.add_argument("--read-only", action="store_true", help="Keep standalone workspace subscriptions passive")
    parser.add_argument(
        "--protocol-version", choices=sorted(SUPPORTED_PROTOCOL_VERSIONS),
        help="Protocol version for the standalone workspace server card and discovery",
    )


def resolve_serve_mcp_http_options(*, http: bool = False, port: int | None = None) -> tuple[bool, int]:
    """Treat an explicit port as valid only on an opt-in HTTP registration."""
    if type(http) is not bool or (port is not None and not http):
        raise ValueError("--port requires --http")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("--port must be between 1 and 65535")
    return http, 4170 if port is None else port


def standalone_workspace_path(fallback: Path) -> Path:
    """Resolve the standalone environment setting against the caller’s fallback directory."""
    root = os.environ.get("SYNTH_WORKSPACE_DIR", "").strip()
    return Path(root).expanduser() if root else fallback


def resolve_serve_mcp_runtime_options(
    workspace: Path, *, protocol_version: str | None = None, read_only: bool = False, workspace_from_env: bool = True,
) -> tuple[Path, str, bool]:
    """Resolve the standalone workspace and metadata version without changing peer negotiation."""
    path = standalone_workspace_path(workspace) if workspace_from_env else workspace
    if not path.is_dir():
        raise ValueError("Standalone MCP workspace must be an existing directory")
    version = protocol_version if protocol_version is not None else (
        os.environ.get("SYNTH_MCP_PROTOCOL_VERSION", "").strip() or MCP_PROTOCOL_VERSION_20260728
    )
    if version not in SUPPORTED_PROTOCOL_VERSIONS:
        raise ValueError("Unsupported standalone MCP protocol version")
    return path.resolve(), version, read_only


def add_mcp_events_arguments(parser: argparse.ArgumentParser) -> None:
    """Register subcommands for ``synth-code mcp-events``."""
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


def run_mcp_events_cli(
    args: dict[str, Any],
    *,
    synth_code_home: Callable[[], Path],
) -> int:
    """Translate parsed ``mcp-events`` arguments into ``mcp_events_bridge.main``."""
    from . import mcp_events_bridge

    action = args["mcp_events_action"]
    bridge_argv: list[str] = [action]
    if action == "health":
        home_path = args.get("mcp_events_home")
        if home_path is None and os.environ.get("SYNTH_CODE_HOME", "").strip():
            home_path = synth_code_home() / "mcp"
        if home_path is not None:
            bridge_argv.extend(["--home", str(home_path)])
        if args.get("mcp_events_server") is not None:
            bridge_argv.extend(["--server", args["mcp_events_server"]])
        if args.get("mcp_events_json"):
            bridge_argv.append("--json")
    else:
        bridge_argv.append(args["selector"])
        for arg_key, flag in (
            ("event_json", "--event-json"),
            ("mcp_events_server", "--server"),
            ("method", "--method"),
            ("kind", "--kind"),
            ("event_name", "--event-name"),
            ("event_id", "--event-id"),
        ):
            if args.get(arg_key) is not None:
                bridge_argv.extend([flag, args[arg_key]])
        if args.get("mcp_events_json"):
            bridge_argv.append("--json")
    return mcp_events_bridge.main(bridge_argv)
