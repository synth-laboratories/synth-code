"""Full-duplex ACP v1 JSON-RPC 2.0 stdio server and ``synth-code acp`` entry point (SUB-603).

Keeps the control path responsive during active prompt turns and full-history replay:
- ``initialize``, ``session/cancel``, and inbound client responses (e.g. answers to
  ``session/request_permission``) execute immediately on the reader loop.
- ``session/prompt`` and other session operations execute on bounded worker threads.
- Closing stdin/EOF detaches local attachments cleanly while leaving the Synth run alive.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from ..edition import BUILD_EDITION, Edition
from ..plugin_runtime.permissions import PermissionEnforcer
from ..structured_approvals import ApprovalCoordinator
from .protocol import (
    MAX_ACP_FRAME_BYTES,
    AcpErrorCode,
    AcpMethod,
    AcpProtocolError,
    AuthorizedRoots,
    JsonRpcError,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
    NegotiatedExtensions,
    encode_jsonrpc_error,
    encode_jsonrpc_notification,
    encode_jsonrpc_request,
    encode_jsonrpc_result,
    parse_jsonrpc_line,
)
from .session_bridge import AcpSessionBridge, AcpSessionRuntime, LocalAcpRuntime

__all__ = [
    "DEFAULT_CLIENT_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_MAX_WORKERS",
    "AcpStdioServer",
    "run_acp_stdio",
]

DEFAULT_MAX_WORKERS = 8
DEFAULT_CLIENT_REQUEST_TIMEOUT_SECONDS = 30.0


@dataclass(slots=True)
class _PendingClientCall:
    req_id: str
    session_id: str | None
    event: threading.Event = field(default_factory=threading.Event)
    response: JsonRpcResponse | None = None
    cancelled: bool = False


class AcpStdioServer:
    """Line-delimited JSON-RPC 2.0 stdio server for the Synth Code ACP adapter."""

    def __init__(
        self,
        bridge: AcpSessionBridge,
        *,
        stdin: BinaryIO,
        stdout: BinaryIO,
        max_workers: int = DEFAULT_MAX_WORKERS,
        client_request_timeout_s: float = DEFAULT_CLIENT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self._bridge = bridge
        self._stdin = stdin
        self._stdout = stdout
        self._max_workers = max_workers
        self._client_request_timeout_s = client_request_timeout_s

        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_server_req_id = 0
        self._pending_client_calls: dict[str, _PendingClientCall] = {}
        self._closed = False
        self._worker_futures: set[Future[None]] = set()

    def _write_frame(self, raw: bytes) -> None:
        with self._write_lock:
            if self._closed:
                return
            try:
                self._stdout.write(raw)
                self._stdout.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._closed = True

    def emit_notification(self, method: str, params: Mapping[str, Any]) -> None:
        """Emit a server -> client JSON-RPC notification line thread-safely."""
        self._write_frame(encode_jsonrpc_notification(method, params))

    def request_client(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, Any]:
        """Send a server -> client JSON-RPC request (e.g. ``session/request_permission``) and await reply."""
        with self._state_lock:
            if self._closed:
                raise AcpProtocolError(
                    AcpErrorCode.INTERNAL_ERROR,
                    "connection_closed",
                    "ACP stdio connection is closed",
                )
            self._next_server_req_id += 1
            req_id = f"srv-{self._next_server_req_id}"
            session_id = params.get("sessionId") if isinstance(params.get("sessionId"), str) else None
            pending = _PendingClientCall(req_id=req_id, session_id=session_id)
            self._pending_client_calls[req_id] = pending

        self._write_frame(encode_jsonrpc_request(req_id, method, params))
        wait_s = self._client_request_timeout_s if timeout_s is None else timeout_s
        signalled = pending.event.wait(timeout=wait_s)

        with self._state_lock:
            self._pending_client_calls.pop(req_id, None)

        if not signalled:
            raise AcpProtocolError(
                AcpErrorCode.DELIVERY_IN_DOUBT,
                "client_request_timeout",
                f"Timed out awaiting client response for {method} ({req_id})",
                data={"requestId": req_id, "method": method},
            )
        if pending.cancelled or pending.response is None:
            raise AcpProtocolError(
                AcpErrorCode.INTERNAL_ERROR,
                "client_request_cancelled",
                f"Client request {method} ({req_id}) cancelled or disconnected",
                data={"requestId": req_id, "method": method},
            )
        if pending.response.error is not None:
            raise AcpProtocolError(
                AcpErrorCode.INTERNAL_ERROR,
                "client_request_error",
                pending.response.error.message,
                data={"requestId": req_id, "clientErrorCode": pending.response.error.code},
            )
        if not isinstance(pending.response.result, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "invalid_client_response_result",
                f"Client response for {method} must return a JSON object result",
            )
        return pending.response.result

    def serve(self) -> int:
        """Read NDJSON frames from stdin until EOF, then detach cleanly without cancelling runs."""
        with ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="synth-acp") as pool:
            try:
                while True:
                    line = self._stdin.readline(MAX_ACP_FRAME_BYTES + 1)
                    if not line:
                        break
                    if len(line) > MAX_ACP_FRAME_BYTES and not line.endswith(b"\n"):
                        self._drain_oversized_line()
                        self._write_frame(
                            encode_jsonrpc_error(
                                None,
                                AcpProtocolError(
                                    AcpErrorCode.INVALID_REQUEST,
                                    "frame_too_large",
                                    f"JSON-RPC frame exceeds {MAX_ACP_FRAME_BYTES} bytes",
                                ).to_jsonrpc_error(),
                            )
                        )
                        continue
                    stripped = line.strip()
                    if not stripped:
                        continue
                    self._handle_raw_line(stripped, pool)
            finally:
                self._shutdown_on_eof()
        return 0

    def _drain_oversized_line(self) -> None:
        while True:
            chunk = self._stdin.readline(MAX_ACP_FRAME_BYTES + 1)
            if not chunk or chunk.endswith(b"\n"):
                break

    def _shutdown_on_eof(self) -> None:
        with self._state_lock:
            self._closed = True
            pending_calls = list(self._pending_client_calls.values())
            self._pending_client_calls.clear()
        for pending in pending_calls:
            pending.cancelled = True
            pending.event.set()
        # Detach local attachments ONLY — leaves Synth runs alive!
        self._bridge.detach_all()

    def _cancel_pending_client_calls(self, session_id: str | None) -> None:
        with self._state_lock:
            targets = [
                pending
                for pending in self._pending_client_calls.values()
                if session_id is None or pending.session_id == session_id
            ]
        for pending in targets:
            pending.cancelled = True
            pending.event.set()

    def _handle_raw_line(self, line: bytes, pool: ThreadPoolExecutor) -> None:
        try:
            message = parse_jsonrpc_line(line)
        except AcpProtocolError as exc:
            self._write_frame(encode_jsonrpc_error(None, exc.to_jsonrpc_error()))
            return

        if isinstance(message, JsonRpcResponse):
            self._deliver_client_response(message)
            return

        if isinstance(message, JsonRpcNotification):
            self._handle_notification(message)
            return

        # Fast-path control methods directly on the reader loop so they never queue behind prompts.
        if message.method == AcpMethod.INITIALIZE.value:
            self._execute_request(message)
            return
        if message.method == AcpMethod.SESSION_CANCEL.value:
            session_id = message.params.get("sessionId")
            self._cancel_pending_client_calls(session_id if isinstance(session_id, str) else None)
            self._execute_request(message)
            return

        future = pool.submit(self._execute_request, message)
        with self._state_lock:
            self._worker_futures.add(future)
        future.add_done_callback(self._discard_future)

    def _discard_future(self, future: Future[None]) -> None:
        with self._state_lock:
            self._worker_futures.discard(future)

    def _deliver_client_response(self, response: JsonRpcResponse) -> None:
        key = str(response.req_id) if response.req_id is not None else ""
        with self._state_lock:
            pending = self._pending_client_calls.get(key)
        if pending is None:
            return
        pending.response = response
        pending.event.set()

    def _handle_notification(self, notification: JsonRpcNotification) -> None:
        if notification.method == AcpMethod.SESSION_CANCEL.value:
            session_id = notification.params.get("sessionId")
            self._cancel_pending_client_calls(session_id if isinstance(session_id, str) else None)
            try:
                self._bridge.cancel_session(notification.params)
            except AcpProtocolError as exc:
                self.emit_notification(
                    AcpMethod.SESSION_UPDATE.value,
                    {
                        "sessionId": session_id if isinstance(session_id, str) else "",
                        "update": {
                            "sessionUpdate": "cancel_refused",
                            "errorCode": exc.error_code,
                            "message": exc.message,
                        },
                    },
                )

    def _execute_request(self, request: JsonRpcRequest) -> None:
        try:
            result = self._dispatch(request.method, request.params)
        except AcpProtocolError as exc:
            self._write_frame(encode_jsonrpc_error(request.req_id, exc.to_jsonrpc_error()))
            return
        except Exception as exc:
            err = JsonRpcError(
                code=int(AcpErrorCode.INTERNAL_ERROR),
                message=f"Internal ACP adapter error ({type(exc).__name__}): {exc}",
                data={"errorCode": "internal_error"},
            )
            self._write_frame(encode_jsonrpc_error(request.req_id, err))
            return
        self._write_frame(encode_jsonrpc_result(request.req_id, result))

    def _dispatch(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if method == AcpMethod.INITIALIZE.value:
            return self._bridge.initialize(params)
        if method == AcpMethod.SESSION_LIST.value:
            return self._bridge.list_sessions(params)
        if method == AcpMethod.SESSION_NEW.value:
            return self._bridge.new_session(params)
        if method == AcpMethod.SESSION_LOAD.value:
            return self._bridge.load_session(params, emit_notification=self.emit_notification)
        if method == AcpMethod.SESSION_RESUME.value:
            return self._bridge.resume_session(params)
        if method == AcpMethod.SESSION_PROMPT.value:
            return self._bridge.prompt_session(
                params,
                emit_notification=self.emit_notification,
                request_client=self.request_client,
            )
        if method == AcpMethod.SESSION_CANCEL.value:
            return self._bridge.cancel_session(params)
        if method == AcpMethod.SESSION_SET_CONFIG_OPTION.value:
            return self._bridge.set_config_option(params, emit_notification=self.emit_notification)
        if method in {
            AcpMethod.SYNTH_ROLES_LIST.value,
            AcpMethod.SYNTH_ROLES_SEND.value,
            AcpMethod.SYNTH_EVIDENCE_READ.value,
        }:
            return self._bridge.handle_extension(AcpMethod(method), params)
        raise AcpProtocolError(
            AcpErrorCode.METHOD_NOT_FOUND,
            "method_not_found",
            f"Unsupported ACP method {method!r}",
            data={"method": method},
        )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="synth-code acp",
        description="Expose authorized Synth Code sessions over ACP v1 stdio JSON-RPC.",
    )
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        help="Authorized workspace root path (repeatable; defaults to current working directory).",
    )
    parser.add_argument(
        "--state-home",
        default=None,
        help="Local Synth Code state home directory for passive session discovery.",
    )
    parser.add_argument(
        "--edition",
        choices=[Edition.BETA.value, Edition.PUBLIC.value],
        default=BUILD_EDITION.value,
        help="Runtime edition policy governing approval capabilities.",
    )
    parser.add_argument(
        "--allow-host-approvals",
        action="store_true",
        default=False,
        help="Allow an explicitly preview-capable ACP host to participate in scoped approvals.",
    )
    return parser


def run_acp_stdio(
    argv: Sequence[str] | None = None,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    runtime: AcpSessionRuntime | None = None,
    approval_coordinator: ApprovalCoordinator | None = None,
    permissions: PermissionEnforcer | None = None,
    server_extensions: NegotiatedExtensions | None = None,
) -> int:
    """CLI entry point wired by ``synth-code acp`` to serve ACP v1 over stdio."""
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else [])
    raw_roots = args.root if args.root else [str(Path.cwd())]
    authorized_roots = AuthorizedRoots.from_paths(raw_roots)

    if runtime is None:
        if args.state_home:
            state_home = Path(args.state_home).expanduser()
        else:
            xdg_state = os.environ.get("XDG_STATE_HOME")
            base = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
            state_home = base / "synth-code"
        resolved_runtime: AcpSessionRuntime = LocalAcpRuntime(state_home)
    else:
        resolved_runtime = runtime

    bridge = AcpSessionBridge(
        resolved_runtime,
        authorized_roots=authorized_roots,
        approval_coordinator=approval_coordinator,
        permissions=permissions,
        edition=Edition(args.edition),
        allow_host_approvals=bool(args.allow_host_approvals),
        server_extensions=server_extensions,
    )
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    server = AcpStdioServer(bridge, stdin=in_stream, stdout=out_stream)
    return server.serve()
