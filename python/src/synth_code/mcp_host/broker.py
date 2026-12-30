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
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from ..limits import LIMITS
from ..transport import bind_socket, connect_socket
from .mcp_apps import AppProfileContext, McpAppBridge
from .modern_client import DeterministicToolCache
from .mrtr import DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS, MrtrDecision, MrtrPrompt
from .ops import OPS, Context
from .refusal import Code, McpRefusal, Stage, redact_tree
from .registry import Home
from .registry import workspace as load_workspace

__all__ = [
    "SOCKET_MODE",
    "call_broker",
    "serve_broker",
]

SOCKET_MODE: Final = 0o600
_DIR_MODE: Final = 0o700
_MAX_CLIENTS: Final = 64
_ALLOWED_ENVELOPE_KEYS: Final = frozenset({"op", "workspace", "role", "run", "turn", "request"})


def _prepare_socket_path(socket_path: Path) -> None:
    parent = socket_path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
    parent_info = parent.lstat()
    if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.getuid():
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, "Expected an owned broker directory")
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
    text = json.dumps(redact_tree(payload), ensure_ascii=True, sort_keys=True)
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
    tool_cache: DeterministicToolCache,
    app_bridges: dict[str, McpAppBridge],
    profile_loader: Callable[[str], AppProfileContext] | None = None,
    mrtr_decision: Callable[[MrtrPrompt], MrtrDecision] | None = None,
    tranche_cap_usd_micros: int = DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS,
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
    turn = envelope.get("turn")
    if ws_raw is not None and not isinstance(ws_raw, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'workspace' must be a string or null")
    if role is not None and not isinstance(role, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'role' must be a string or null")
    if run is not None and not isinstance(run, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'run' must be a string or null")
    if turn is not None and not isinstance(turn, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'turn' must be a string or null")
    request = envelope.get("request", {})
    if not isinstance(request, dict):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "broker frame 'request' must be a JSON object")
    ctx = Context(
        home=home,
        workspace=load_workspace(Path(ws_raw) if ws_raw is not None else None, role, run, turn),
        call_timeout=call_timeout,
        run_timeout=run_timeout,
        tool_cache=tool_cache,
        app_bridges=app_bridges,
        profile_loader=profile_loader,
        mrtr_decision=mrtr_decision,
        tranche_cap_usd_micros=tranche_cap_usd_micros,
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
    profile_loader: Callable[[str], AppProfileContext] | None = None,
    mrtr_decision: Callable[[MrtrPrompt], MrtrDecision] | None = None,
    tranche_cap_usd_micros: int = DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS,
) -> None:
    """Run the Unix-socket MCP broker until `shutdown` or `idle_timeout` seconds of inactivity."""
    resolved_home = home or Home()
    timeout = float(LIMITS.mcp_broker_idle_timeout_seconds) if idle_timeout is None else idle_timeout
    if timeout <= 0:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "idle_timeout must be positive")
    _prepare_socket_path(socket_path)
    stop = asyncio.Event()
    activity = asyncio.get_running_loop().time()
    tool_cache = DeterministicToolCache()
    app_bridges: dict[str, McpAppBridge] = {}

    clients: set[asyncio.Task[None]] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal activity
        task = asyncio.current_task()
        assert task is not None
        try:
            if stop.is_set() or len(clients) >= _MAX_CLIENTS:
                refusal = McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, "Broker unavailable")
                writer.write(_encode_reply(refusal.payload()))
                return
            clients.add(task)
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
                        tool_cache=tool_cache,
                        app_bridges=app_bridges,
                        profile_loader=profile_loader,
                        mrtr_decision=mrtr_decision,
                        tranche_cap_usd_micros=tranche_cap_usd_micros,
                    )
                except McpRefusal as refusal:
                    reply = refusal.payload()
                except Exception:  # noqa: BLE001 - never forward a dispatcher traceback
                    reply = McpRefusal(Code.TRANSPORT_FAILED, Stage.CALL, "Broker call failed").payload()
                writer.write(_encode_reply(reply))
                await writer.drain()
                if stop.is_set():
                    break
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, TimeoutError):
                writer.transport.abort()
            finally:
                clients.discard(task)

    listener = socket.socket(socket.AF_UNIX)
    try:
        bind_socket(listener, socket_path)
        # The long-path helper binds a basename in its own cwd. Only unlink our verified full path.
        cleanup = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
        server = await asyncio.start_unix_server(
            handle, sock=listener, limit=LIMITS.mcp_host_stdin_bytes_max + 2, start_serving=False, **cleanup,
        )
    except BaseException:
        listener.close()
        raise
    identity = socket_path.lstat()
    try:
        os.chmod(socket_path, SOCKET_MODE)
        await server.start_serving()
        if ready is not None:
            ready.set()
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
        stop.set()
        server.close()
        pending = tuple(clients)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()
        try:
            meta = os.lstat(socket_path)
            if stat.S_ISSOCK(meta.st_mode) and os.path.samestat(identity, meta):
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
    turn: str | None = None,
    timeout: float = LIMITS.mcp_call_timeout_seconds,
) -> dict[str, Any]:
    """Send one JSON-line request to a running MCP broker and return its decoded JSON reply."""
    envelope: dict[str, Any] = {
        "op": op,
        "workspace": None if workspace is None else str(workspace),
        "role": role,
        "run": run,
        "turn": turn,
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
        with connect_socket(socket_path, timeout=timeout) as conn:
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
