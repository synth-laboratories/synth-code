"""`python -I -m synth_code.mcp_host <op> [--workspace DIR] [--role CLASS] [--run ID] [--turn ID]`: JSON on stdin, JSON on stdout.

The workspace, role, run and turn come from Core as arguments. A request that names any of them changes nothing.

Exit code 0 whenever JSON was written; stdout is capped at `mcp_host_stdout_bytes_max`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

import anyio

from ..limits import LIMITS
from .ops import OPS, Context
from .refusal import Code, McpRefusal, Stage, redact, redact_tree
from .registry import workspace

_LOG = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="synth_code.mcp_host")
    parser.add_argument("op", choices=sorted((*OPS, "serve-broker")))
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--role")
    parser.add_argument("--run")
    parser.add_argument("--turn")
    parser.add_argument("--via-broker", type=Path, default=None, help="Forward op to a running MCP broker Unix socket")
    parser.add_argument("--socket", type=Path, default=None, help="Unix socket path for serve-broker")
    parser.add_argument("--idle-seconds", type=float, default=None, help="Idle timeout for serve-broker")
    return parser


def run(argv: list[str], stdin: str, ctx: Context | None = None) -> str:
    args = _build_parser().parse_args(argv)
    try:
        if args.op == "serve-broker":
            import asyncio

            from .broker import serve_broker

            if args.socket is None:
                raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "serve-broker requires --socket")
            resolved_home = ctx.home if ctx is not None else None
            asyncio.run(serve_broker(args.socket, home=resolved_home, idle_timeout=args.idle_seconds))
            return json.dumps({"ok": True, "socket": str(args.socket), "stopped": True}, ensure_ascii=True, sort_keys=True)
        if len(stdin.encode()) > LIMITS.mcp_host_stdin_bytes_max:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request over mcp_host_stdin_bytes_max")
        try:
            request = json.loads(stdin or "{}")
        except ValueError as error:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"request is not JSON: {error}") from None
        if not isinstance(request, dict):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request must be a JSON object")
        if args.via_broker is not None:
            from .broker import call_broker

            response = call_broker(
                args.via_broker, args.op, request, workspace=args.workspace, role=args.role, run=args.run, turn=args.turn
            )
        else:
            ctx = ctx or Context()
            ctx.workspace = workspace(args.workspace, args.role, args.run, args.turn)
            response = anyio.run(OPS[args.op], ctx, request)
    except McpRefusal as refusal:
        response = refusal.payload()
    text = json.dumps(redact_tree(response), ensure_ascii=True, sort_keys=True)
    if len(text.encode()) > LIMITS.mcp_host_stdout_bytes_max:
        text = json.dumps(McpRefusal(Code.RESULT_TOO_LARGE, Stage.RESULT, "response over mcp_host_stdout_bytes_max").payload())
    return text


def _publish_receipt(path: Path, response: str) -> None:
    """Publish the bounded, redacted host reply before the daemon can lose its pipe."""
    payload = response.encode()
    checksum = hashlib.sha256(path.name.encode() + payload).hexdigest()
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mcp-reply-") as pending:
        pending.write(checksum.encode() + b"\n" + payload)
        pending.flush()
        os.fsync(pending.fileno())
        os.link(pending.name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def main() -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(_Redact())
    receipt = os.environ.pop("SYNTH_MCP_WRITE_RECEIPT", None)
    argv = sys.argv[1:]
    response = run(argv, sys.stdin.read())
    if receipt:
        parsed = _build_parser().parse_args(argv)
        if parsed.op == "call":
            try:
                _publish_receipt(Path(receipt), response)
            except OSError as error:
                # Preserve the direct reply even when no durable copy can be made: the MCP write
                # already executed remotely, so discarding the reply would hide a completed side effect.
                _LOG.warning(
                    "MCP receipt unavailable (errno=%s, error=%s, receipt=%s)",
                    error.errno,
                    type(error).__name__,
                    Path(receipt).name,
                )
    sys.stdout.write(response + "\n")
    return 0


class _Redact(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


if __name__ == "__main__":
    raise SystemExit(main())
