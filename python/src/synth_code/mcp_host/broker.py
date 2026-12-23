"""Optional long-lived private Unix-socket MCP host broker (MCP_PLAN.md §8, SYN-6598).

Serves the exact same `OPS` contract as `python -I -m synth_code.mcp_host <op>`, while keeping
the default one-shot subprocess execution path untouched unless callers opt in.

Security invariants:
- Parent directory is created/chmodded `0o700`, socket file `0o600`.
- Symlink socket paths are refused fail-closed.
- Every request re-evaluates workspace grants, user trust, admin identity policy, and side-agent
  read-only enforcement; authorization is never cached across requests.
- Frames are bounded by `mcp_host_stdin_bytes_max` and `mcp_host_stdout_bytes_max` and redacted.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
from pathlib import Path
from typing import Any, Final

from ..limits import LIMITS
from .ops import OPS, Context
from .refusal import Code, McpRefusal, Stage, redact
from .registry import Home
from .registry import workspace as load_workspace

__all__ = [
    "SOCKET_MODE",
    "call_broker",
    "serve_broker",
]

SOCKET_MODE: Final = 0o600
_DIR_MODE: Final = 0o700
_ALLOWED_ENVELOPE_KEYS: Final = frozenset({"op", "workspace", "role", "run", "request"})


def _prepare_socket_path(socket_path: Path) -> None:
    parent = socket_path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
    os.chmod(parent, _DIR_MODE)
    try:
        meta = os.lstat(socket_path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISSOCK(meta.st_mode):
        raise McpRefusal(
            Code.TRANSPORT_FAILED,
            Stage.CONNECT,
            f"broker path {socket_path} exists and is not a regular Unix socket",
        )
    if meta.st_uid != os.getuid():
        raise McpRefusal(
            Code.TRANSPORT_FAILED,
            Stage.CONNECT,
            f"broker socket {socket_path} is not owned by the current user",
        )
    socket_path.unlink()


def _encode_reply(payload: dict[str, Any]) -> bytes:
    text = redact(json.dumps(payload, ensure_ascii=True, sort_keys=True))
    encoded = text.encode("utf-8")
    if len(encoded) > LIMITS.mcp_host_stdout_bytes_max:
        overflow = McpRefusal(Code.RESULT_TOO_LARGE, Stage.RESULT, "response over mcp_host_stdout_bytes_max").payload()
        encoded = json.dumps(overflow, ensure_ascii=True, sort_keys=True).encode("utf-8")
    return encoded + b"\n"


async def _dispatch_frame(
    raw: bytes,
    home: Home,
    stop: asyncio.Event,
    *,
    call_timeout: float,
    run_timeout: float,
) -> dict[str, Any]:
    if len(raw) > LIMITS.mcp_host_stdin_bytes_max:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request over mcp_host_stdin_bytes_max")
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"broker frame is not valid JSON: {error}") from None
    if not isinstance(envelope, dict):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame must be a JSON object")
    unknown = sorted(set(envelope) - _ALLOWED_ENVELOPE_KEYS)
    if unknown:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown broker frame keys: {', '.join(unknown)}")
    op = envelope.get("op")
    if not isinstance(op, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'op' must be a string")
    if op == "ping":
        return {"ok": True, "op": "ping", "ops": sorted(OPS)}
    if op == "shutdown":
        stop.set()
        return {"ok": True, "op": "shutdown"}
    handler = OPS.get(op)
    if handler is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown op {op!r}")
    ws_raw = envelope.get("workspace")
    role = envelope.get("role")
    run = envelope.get("run")
    if ws_raw is not None and not isinstance(ws_raw, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'workspace' must be a string or null")
    if role is not None and not isinstance(role, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'role' must be a string or null")
    if run is not None and not isinstance(run, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'run' must be a string or null")
    request = envelope.get("request", {})
    if not isinstance(request, dict):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'request' must be a JSON object")
    ctx = Context(
        home=home,
        workspace=load_workspace(Path(ws_raw) if ws_raw is not None else None, role, run),
        call_timeout=call_timeout,
        run_timeout=run_timeout,
    )
    return await handler(ctx, request)


async def serve_broker(
    socket_path: Path,
    *,
    home: Home | None = None,
    idle_timeout: float | None = None,
    ready: asyncio.Event | None = None,
    call_timeout: float = LIMITS.mcp_call_timeout_seconds,
    run_timeout: float = LIMITS.mcp_run_timeout_seconds,
) -> None:
    """Run the Unix-socket MCP broker until `shutdown` or `idle_timeout` seconds of inactivity."""
    resolved_home = home or Home()
    timeout = float(LIMITS.mcp_broker_idle_timeout_seconds) if idle_timeout is None else idle_timeout
    if timeout <= 0:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "idle_timeout must be positive")
    _prepare_socket_path(socket_path)
    stop = asyncio.Event()
    activity = asyncio.get_running_loop().time()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal activity
        try:
            while not stop.is_set():
                try:
                    line = await reader.readuntil(b"\n")
                except asyncio.IncompleteReadError as incomplete:
                    if not incomplete.partial:
                        break
                    reply = McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "missing newline delimiter").payload()
                    writer.write(_encode_reply(reply))
                    await writer.drain()
                    break
                except asyncio.LimitOverrunError:
                    reply = McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request over mcp_host_stdin_bytes_max").payload()
                    writer.write(_encode_reply(reply))
                    await writer.drain()
                    break
                activity = asyncio.get_running_loop().time()
                try:
                    reply = await _dispatch_frame(
                        line.rstrip(b"\r\n"),
                        resolved_home,
                        stop,
                        call_timeout=call_timeout,
                        run_timeout=run_timeout,
                    )
                except McpRefusal as refusal:
                    reply = refusal.payload()
                writer.write(_encode_reply(reply))
                await writer.drain()
                if stop.is_set():
                    break
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    server = await asyncio.start_unix_server(
        handle,
        path=str(socket_path),
        limit=LIMITS.mcp_host_stdin_bytes_max + 2,
    )
    os.chmod(socket_path, SOCKET_MODE)
    if ready is not None:
        ready.set()
    try:
        while not stop.is_set():
            elapsed = asyncio.get_running_loop().time() - activity
            remaining = timeout - elapsed
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=min(remaining, 0.25))
            except TimeoutError:
                continue
    finally:
        server.close()
        await server.wait_closed()
        try:
            meta = os.lstat(socket_path)
            if stat.S_ISSOCK(meta.st_mode):
                socket_path.unlink()
        except FileNotFoundError:
            pass


def call_broker(
    socket_path: Path,
    op: str,
    request: dict[str, Any] | None = None,
    *,
    workspace: Path | None = None,
    role: str | None = None,
    run: str | None = None,
    timeout: float = LIMITS.mcp_call_timeout_seconds,
) -> dict[str, Any]:
    """Send one JSON-line request to a running MCP broker and return its decoded JSON reply."""
    envelope: dict[str, Any] = {
        "op": op,
        "workspace": None if workspace is None else str(workspace),
        "role": role,
        "run": run,
        "request": {} if request is None else request,
    }
    encoded = json.dumps(envelope, ensure_ascii=True, sort_keys=True).encode("utf-8")
    if len(encoded) > LIMITS.mcp_host_stdin_bytes_max:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request over mcp_host_stdin_bytes_max")
    try:
        meta = os.lstat(socket_path)
    except OSError as error:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"broker socket unavailable: {error}") from None
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISSOCK(meta.st_mode) or meta.st_uid != os.getuid():
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, "broker socket failed ownership/type check")
    max_reply = LIMITS.mcp_host_stdout_bytes_max + 1
    chunks = bytearray()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(str(socket_path))
            conn.sendall(encoded + b"\n")
            while len(chunks) <= max_reply:
                part = conn.recv(65536)
                if not part:
                    break
                chunks.extend(part)
                if b"\n" in part:
                    break
    except TimeoutError:
        raise McpRefusal(Code.TIMEOUT, Stage.CONNECT, "broker request timed out") from None
    except OSError as error:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"broker transport error: {error}") from None
    if len(chunks) > max_reply:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.RESULT, "broker reply over mcp_host_stdout_bytes_max")
    line = bytes(chunks).split(b"\n", 1)[0]
    try:
        reply = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"broker returned invalid JSON: {error}") from None
    if not isinstance(reply, dict):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "broker reply must be a JSON object")
    return reply
