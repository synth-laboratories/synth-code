"""Full-duplex ACP v1 JSON-RPC 2.0 stdio server and ``synth-code acp`` entry point (SUB-603).

Keeps the control path responsive during active prompt turns and full-history replay:
- ``initialize``, ``session/cancel``, and inbound client responses (e.g. answers to
  ``session/request_permission``) execute immediately on the reader loop.
- ``session/prompt`` and other session operations execute on bounded worker threads.
- Closing stdin/EOF detaches local attachments cleanly while leaving the Synth run alive.
"""

from __future__ import annotations

import argparse
import sys
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, BinaryIO

from .. import runtimes
from ..edition import BUILD_EDITION, Edition
from ..plugin_runtime.permissions import PermissionEnforcer
from ..structured_approvals import ApprovalCoordinator
from .approvals_bridge import emit_answer_refused
from .host_questions import DecidedElsewhere, HostQuestions, QuestionEnd
from .protocol import (
    MAX_ACP_FRAME_BYTES,
    AcpErrorCode,
    AcpMethod,
    AcpProtocolError,
    AuthorizedRoots,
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
from .refusals import as_protocol_error
from .session_bridge import AcpSessionBridge, AcpSessionRuntime
from .workspace_runtime import WORKSPACE_EXTENSIONS, WorkspaceAcpRuntime

__all__ = [
    "DEFAULT_MAX_WORKERS",
    "AcpStdioServer",
    "run_acp_stdio",
]

DEFAULT_MAX_WORKERS = 8
# Why a late answer was refused, by what had ended its question.
_LATE_ANSWER_CODES = {
    QuestionEnd.ANSWERED: "approval_already_answered",
    QuestionEnd.TURN_CANCELLED: "approval_cancelled",
    QuestionEnd.DECIDED_ELSEWHERE: "approval_already_settled",
}


class AcpStdioServer:
    """Line-delimited JSON-RPC 2.0 stdio server for the Synth Code ACP adapter."""

    def __init__(
        self,
        bridge: AcpSessionBridge,
        *,
        stdin: BinaryIO,
        stdout: BinaryIO,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self._bridge = bridge
        self._stdin = stdin
        self._stdout = stdout
        self._max_workers = max_workers

        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._questions = HostQuestions()
        self._closed = False
        self._worker_futures: set[Future[None]] = set()

    def _write_frame(self, raw: bytes) -> None:
        with self._write_lock:
            if self._closed:
                return
            try:
                self._stdout.write(raw)
                self._stdout.flush()
            except (OSError, ValueError):  # ValueError: the stream object was closed.
                self._closed = True
                self._questions.disconnect()

    def emit_notification(self, method: str, params: Mapping[str, Any]) -> None:
        """Emit a server -> client JSON-RPC notification line thread-safely."""
        self._write_frame(encode_jsonrpc_notification(method, params))

    def request_client(
        self, method: str, params: Mapping[str, Any], *, decided: DecidedElsewhere | None = None
    ) -> Mapping[str, Any]:
        """Send ``session/request_permission`` and wait for the owner's answer, however long it takes."""
        return self._questions.ask(
            lambda request_id: self._write_frame(encode_jsonrpc_request(request_id, method, params)),
            session_id=params["sessionId"],
            tool_call_id=params["toolCall"]["toolCallId"],
            decided=decided,
        )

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
        self._questions.disconnect()
        # Detach local attachments ONLY — leaves Synth runs alive!
        self._bridge.detach_all()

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
            self._cancel_questions(message.params)
            self._execute_request(message)
            return

        future = pool.submit(self._execute_request, message)
        with self._state_lock:
            self._worker_futures.add(future)
        future.add_done_callback(self._discard_future)

    def _discard_future(self, future: Future[None]) -> None:
        with self._state_lock:
            self._worker_futures.discard(future)

    def _cancel_questions(self, params: Mapping[str, Any]) -> None:
        session_id = params.get("sessionId")
        if isinstance(session_id, str):
            self._questions.cancel(session_id)

    def _deliver_client_response(self, response: JsonRpcResponse) -> None:
        try:
            late = self._questions.answer(response)
        except AcpProtocolError as exc:
            self._write_frame(encode_jsonrpc_error(None, exc.to_jsonrpc_error()))
            return
        if late is not None:
            emit_answer_refused(
                late.session_id,
                late.tool_call_id,
                _LATE_ANSWER_CODES[late.end],
                f"This request was already over: {late.end.value}",
                self.emit_notification,
            )

    def _handle_notification(self, notification: JsonRpcNotification) -> None:
        if notification.method != AcpMethod.SESSION_CANCEL.value:
            return
        self._cancel_questions(notification.params)
        try:
            self._bridge.cancel_session(notification.params)
        except Exception as exc:  # noqa: BLE001 - the editor gets every failure as a typed refusal
            refusal = as_protocol_error(exc, stage=notification.method)
            session_id = notification.params.get("sessionId")
            self.emit_notification(
                AcpMethod.SESSION_UPDATE.value,
                {
                    "sessionId": session_id if isinstance(session_id, str) else "",
                    "update": {
                        "sessionUpdate": "cancel_refused",
                        "errorCode": refusal.error_code,
                        "message": refusal.message,
                        "_meta": refusal.data,
                    },
                },
            )

    def _execute_request(self, request: JsonRpcRequest) -> None:
        try:
            frame = encode_jsonrpc_result(request.req_id, self._dispatch(request.method, request.params))
        except Exception as exc:  # noqa: BLE001 - a request always gets its answer, with the failure's code
            refusal = as_protocol_error(exc, stage=request.method)
            frame = encode_jsonrpc_error(request.req_id, refusal.to_jsonrpc_error())
        self._write_frame(frame)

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
    state = parser.add_mutually_exclusive_group()
    state.add_argument("--state-home", type=Path, default=None, help="Folder holding every workspace's state.")
    state.add_argument("--state", type=Path, default=None, help="State folder of the single --root workspace.")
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
        state_home = runtimes.state_home() if args.state_home is None else args.state_home.expanduser()
        runtime = WorkspaceAcpRuntime(state_home, authorized_roots, state=args.state)
        server_extensions = WORKSPACE_EXTENSIONS

    bridge = AcpSessionBridge(
        runtime,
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
