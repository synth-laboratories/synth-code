"""One explicit broker-backed macOS document. Web content never selects its transport."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from ..limits import LIMITS
from ..offline import is_offline
from .broker import call_broker
from .live_apps_chq import _is_html_app_mime
from .mcp_apps import assert_no_wake_flags, parse_ui_uri
from .refusal import Code, McpRefusal, Stage


def _failed(message: str) -> McpRefusal:
    return McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, message)


def _paired_binary(directory: Path) -> Path:
    from .. import desktop

    desktop._check_platform()
    app = directory.expanduser().resolve(strict=True) / f"{desktop.NAME}.app"
    actual = desktop._owned(app)
    expected = desktop._metadata(desktop._client_executable(), desktop._source_dir())
    if not actual or any(actual.get(k) != v for k, v in expected.items()):
        raise _failed("MCP App requires the paired desktop and CLI")
    if "McpAppsWebViewBridge.swift" not in expected["SynthCodeSourceManifest"]:
        raise _failed("Paired desktop does not include MCP Apps")
    desktop._verify(app)
    return desktop._require_regular_file(app / "Contents" / "MacOS" / desktop.NAME, "desktop executable")


@dataclass(frozen=True)
class _Route:
    socket: Path
    workspace: Path
    role: str
    run: str | None
    turn: str | None
    server: str
    account: str | None
    profile: str
    uri: str

    def call(self, op: str, **params: Any) -> dict[str, Any]:
        reply = call_broker(
            self.socket,
            op,
            {"server": self.server, "account": self.account, **params},
            workspace=self.workspace,
            role=self.role,
            run=self.run,
            turn=self.turn,
        )
        if reply.get("ok") is not True or reply.get("server") != self.server:
            raise _failed(f"MCP broker refused {op}")
        return reply

    def validate(self, opened: dict[str, Any]) -> None:
        html = opened.get("html")
        csp = opened.get("csp_header")
        if (
            opened.get("wake") is not False
            or opened.get("profile_id") != self.profile
            or opened.get("account_label") != self.account
            or opened.get("uri") != self.uri
            or not _is_html_app_mime(opened.get("mime_type"))
            or not isinstance(html, str)
            or not isinstance(csp, str)
            or not csp
            or csp not in html
            or not isinstance(opened.get("binding"), dict)
        ):
            raise _failed("MCP App document does not match requested profile, account or resource")


def _request(line: bytes, session: str) -> dict[str, Any]:
    if len(line) > LIMITS.mcp_host_stdin_bytes_max + 1 or not line.endswith(b"\n"):
        raise _failed("MCP App request incomplete or too large")
    frame = json.loads(line.decode("utf-8"))
    if not isinstance(frame, dict) or set(frame) != {"id", "jsonrpc", "method", "params"}:
        raise _failed("Unexpected MCP App frame")
    method, params = frame["method"], frame["params"]
    if frame["jsonrpc"] != "2.0" or type(frame["id"]) not in (int, str) or not isinstance(params, dict):
        raise _failed("Invalid MCP App RPC")
    fields = {"session_id", "wake"}
    if method == "ui/background_tool/call":
        fields.update(("tool", "arguments"))
    elif method != "ui/refresh":
        raise _failed("Unsupported MCP App method")
    if set(params) - fields or params.get("session_id", session) != session:
        raise _failed("Unexpected MCP App routing parameters")
    assert_no_wake_flags(frame, path="frame")
    params["session_id"] = session
    return frame


def _send(pipe: BinaryIO, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > LIMITS.mcp_host_stdout_bytes_max:
        raise _failed("MCP App reply too large")
    pipe.write(data + b"\n")
    pipe.flush()


def _relay(route: _Route, opened: dict[str, Any], source: BinaryIO, destination: BinaryIO) -> None:
    _send(destination, opened)
    while line := source.readline(LIMITS.mcp_host_stdin_bytes_max + 2):
        frame = _request(line, opened["session_id"])
        response = route.call("app_rpc", frame=frame).get("response")
        if not isinstance(response, dict) or response.get("id") != frame["id"] or response.get("jsonrpc") != "2.0":
            raise _failed("Mismatched MCP App response")
        result = response.get("result")
        if (
            not isinstance(result, dict)
            or result.get("wake") is not False
            or result.get("binding") != opened["binding"]
        ):
            raise _failed("MCP App response does not match the open document")
        _send(destination, response)


def _show(binary: Path, route: _Route, opened: dict[str, Any]) -> None:
    env = {name: os.environ[name] for name in ("HOME", "TMPDIR", "LANG") if name in os.environ}
    with subprocess.Popen(
        [str(binary), "--mcp-app-stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd="/"
    ) as child:
        try:
            assert child.stdin is not None and child.stdout is not None
            _relay(route, opened, child.stdout, child.stdin)
            child.stdin.close()
            if child.wait(timeout=LIMITS.mcp_connect_timeout_seconds) != 0:
                raise _failed("MCP App desktop failed")
        finally:
            if child.poll() is None:
                child.kill()


def _open(route: _Route, binary: Path) -> dict[str, Any]:
    opened = route.call("app_open", uri=route.uri, profile_id=route.profile, desktop=True)
    session = opened.get("session_id")
    if not isinstance(session, str) or not session:
        raise _failed("Missing broker document identity")
    try:
        route.validate(opened)
        _show(binary, route, opened)
    finally:
        closed = route.call("app_close", session_id=session)
    if closed.get("closed") is not True:
        raise _failed("MCP App closure was not acknowledged")
    return {"ok": True, "server": route.server, "uri": route.uri, "closed": True}


def run_desktop_session(args: dict[str, Any]) -> dict[str, Any]:
    """Open a single surface only after the installed client and workspace have been selected."""
    if is_offline() or args.get("offline"):
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "MCP App broker unavailable offline")
    try:
        route = _Route(
            args["broker_socket"].expanduser().absolute(),
            args["mcp_workspace"].expanduser().resolve(strict=True),
            args["role"],
            args.get("run"),
            args.get("turn"),
            args["server"],
            args.get("account_label"),
            args["profile_id"],
            parse_ui_uri(args["uri"]).raw,
        )
        if not route.workspace.is_dir() or not all(
            field.strip() for field in (route.role, route.server, route.profile)
        ):
            raise McpRefusal(
                Code.ARGUMENTS_INVALID, Stage.REQUEST, "MCP App requires workspace, role, profile and server"
            )
        return _open(route, _paired_binary(args["applications_dir"]))
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        raise _failed("MCP App desktop or broker transport unavailable") from exc
