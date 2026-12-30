"""The `run` op (P5, read-only code mode): the model's script chains read calls in a sandbox.

The child (`script_sandbox`) has no network and no credentials; each bound function is one RPC frame
to this process, which makes the real call over one session and enforces, per frame: the workspace
enable and trust record, the per-role grant, the pinned read class, the argument schema and the call
count. Only the script's stdout (capped, spilled over the cap) and the call count leave the host.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Final

import anyio

from ..limits import LIMITS
from ..process_group import signal_group
from .bundled import admit_notebook_read, caller_meta, for_caller
from .calls import call, check_arguments, check_live_digest, pinned_tool, shape, spill
from .catalog import pinned
from .outgoing import check_read_text
from .refusal import Code, McpRefusal, Stage, redact
from .registry import ServerDef, ToolClass
from .script_sandbox import SandboxUnsupported, command, killed_by
from .session import connect, translate

if TYPE_CHECKING:
    from .ops import Context

# A refusal on one of these ends the whole run: the script may not continue past a grant, trust, auth
# or drift failure. Anything else (bad arguments, a tool error, a read timeout) reaches the script as
# `McpToolError`, which it may catch.
_FATAL: Final = frozenset({
    Code.SERVER_UNKNOWN, Code.SERVER_DISABLED, Code.WORKSPACE_UNTRUSTED, Code.TOOL_NOT_GRANTED,
    Code.CALLER_UNNAMED, Code.AUTH_REQUIRED, Code.AUTH_FAILED, Code.SCOPE_INSUFFICIENT, Code.CATALOG_DRIFT,
    Code.TEXT_NEEDS_APPROVAL,
})
_KILLED_BY_LIMIT: Final = frozenset({signal.SIGXCPU, signal.SIGKILL})


def _value(shaped: dict[str, Any]) -> Any:
    """What a bound function returns: the text result (parsed when it is JSON), else `structured`."""
    texts = [block["text"] for block in shaped["content"] if block.get("type") == "text"]
    if not texts:
        return shaped["structured"]
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except ValueError:
        return text


class _Run:
    def __init__(self, ctx: Context, server: ServerDef, digest: str, recheck: Callable[[], ServerDef]) -> None:
        self.ctx, self.server, self.digest, self.recheck = ctx, server, digest, recheck
        self.calls = 0

    async def frame(self, line: str, live: Any) -> dict[str, Any]:
        self.calls += 1
        if self.calls > LIMITS.mcp_run_calls_max:
            raise McpRefusal(Code.RUN_CALL_LIMIT, Stage.RUN, f"the script made more than {LIMITS.mcp_run_calls_max} calls")
        try:
            frame = json.loads(line)
            tool, arguments = frame["tool"], frame["arguments"]
            if not isinstance(tool, str):
                raise TypeError("tool")
        except (ValueError, KeyError, TypeError):
            raise McpRefusal(Code.RUN_SCRIPT_ERROR, Stage.RUN, "malformed call frame from the script") from None
        try:
            return {"ok": True, "value": _value(await self._call(tool, arguments, live))}
        except McpRefusal as refusal:
            if refusal.code in _FATAL or refusal.code is Code.RUN_WRITE_REFUSED:
                raise
            return {"ok": False, "code": str(refusal.code), "cause": refusal.cause}

    async def _call(self, tool: str, arguments: object, live: Any) -> dict[str, Any]:
        self.recheck()  # enable + trust, per call
        entry = pinned_tool(self.ctx.home, self.server, self.digest, tool)
        self.ctx.workspace.check_tool(self.server.id, tool)
        if entry["class"] != ToolClass.READ:
            raise McpRefusal(
                Code.RUN_WRITE_REFUSED, Stage.RUN,
                f"{tool!r} is a write; mcp_run binds read tools only. Call it with mcp_call so it gets an approval card",
            )
        checked = check_arguments(entry, arguments)
        check_read_text(self.server, tool, ToolClass.READ, checked)
        admit_notebook_read(self.ctx.home, self.server, self.ctx.workspace)
        try:
            meta = caller_meta(self.server, self.ctx.workspace)
            if live.modern is not None:
                result = await live.modern.call_tool_raw(
                    entry["name"], checked, timeout=self.ctx.call_timeout, meta=meta, write=False
                )
            else:
                result = await call(live.session, entry, checked, self.ctx.call_timeout, meta)
        except McpRefusal:
            raise
        except Exception as error:  # noqa: BLE001
            raise translate(error, live.auth, Stage.CALL) from None
        shaped = shape(self.ctx.home, self.server, entry, result)
        if shaped["is_error"]:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{tool} returned an error: {json.dumps(shaped['content'])[:512]}",
                             retryable=False)
        return shaped


def _kill(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        signal_group(process.pid, signal.SIGKILL)
    process.wait()


def _tail(stream: IO[bytes]) -> str:
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(max(0, size - LIMITS.mcp_run_traceback_bytes_max))
    text = stream.read().decode("utf-8", errors="replace").strip()
    lines = text.splitlines()
    return "\n".join([lines[-1], *lines[:-1]]) if lines else "the script exited non-zero with no stderr"


def _stdout(ctx: Context, server: ServerDef, stream: IO[bytes], calls: int) -> dict[str, Any]:
    stream.seek(0)
    data = stream.read(LIMITS.mcp_run_output_bytes_max)
    response: dict[str, Any] = {"ok": True, "server": server.id, "calls": calls, "bytes": len(data),
                                "truncated": False, "spill_path": None}
    # Mask the complete bounded output before a preview boundary can split a credential.
    clean = redact(data.decode("utf-8", errors="replace"))
    data = clean.encode("utf-8")
    if len(data) <= LIMITS.mcp_run_stdout_bytes_max:
        return {**response, "stdout": clean}
    head = data[: LIMITS.mcp_run_stdout_bytes_max].decode("utf-8", errors="ignore")
    return {**response, "stdout": head, "truncated": True, "spill_path": spill(ctx.home, server, data)}


async def run_script(ctx: Context, server: ServerDef, digest: str, script: str,
                     recheck: Callable[[], ServerDef]) -> dict[str, Any]:
    if len(script.encode()) > LIMITS.mcp_run_script_bytes_max:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "script over mcp_run_script_bytes_max")
    catalog = pinned(ctx.home, server, digest)
    if catalog is None:
        raise McpRefusal(Code.CATALOG_DRIFT, Stage.CATALOG, f"no pinned catalog {digest!r}; re-run catalog")
    granted = [t for t in catalog["tools"] if ctx.workspace.permits(server.id, t["name"])]
    setup = {
        "server": server.id, "script": script,
        "reads": sorted(t["name"] for t in granted if t["class"] == ToolClass.READ),
        "writes": sorted(t["name"] for t in granted if t["class"] != ToolClass.READ),
        "cpu": LIMITS.mcp_run_cpu_seconds, "memory": LIMITS.mcp_run_memory_bytes_max,
        "output": LIMITS.mcp_run_output_bytes_max,
    }
    state = _Run(ctx, server, digest, recheck)
    work = ctx.home.private_dir(ctx.home.state / "run")
    with tempfile.TemporaryFile(dir=work) as out, tempfile.TemporaryFile(dir=work) as err:
        deadline = anyio.current_time() + ctx.run_timeout
        async with connect(ctx.home, for_caller(ctx.home, server, ctx.workspace), ctx.mode, **ctx.auth_options) as live:
            await check_live_digest(
                ctx.home, live.session, server, live.instructions, digest, discover_result=live.discover_result
            )
            # The wall clock is caught inside the session: `connect` maps anything else to a transport fault.
            with anyio.CancelScope(deadline=deadline) as wall:
                status = await _drive(state, setup, live, out, err)
            if wall.cancelled_caught:
                raise McpRefusal(Code.RUN_TIMEOUT, Stage.RUN, f"the script ran past {ctx.run_timeout} s")
            captured = live.events.drain()
            dropped = live.events.dropped
        if killed_by(status, _KILLED_BY_LIMIT):
            raise McpRefusal(Code.RUN_TIMEOUT, Stage.RUN, f"the script hit its {LIMITS.mcp_run_cpu_seconds} s CPU limit")
        if status != 0:
            raise McpRefusal(Code.RUN_SCRIPT_ERROR, Stage.RUN, _tail(err))
        response = _stdout(ctx, server, out, state.calls)
        if captured or dropped > 0:
            response["events"] = [event.to_wire() for event in captured]
            if dropped > 0:
                response["events_dropped"] = dropped
        return response


def _spawn_sandbox(
    argv: list[str], child_in: int, child_out: int, empty: Path, out: IO[bytes], err: IO[bytes]
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        argv,
        pass_fds=(child_in, child_out),
        env={"LC_ALL": "C"},
        cwd=empty,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=err,
        start_new_session=True,
    )


async def _drive(state: _Run, setup: dict[str, Any], live: Any, out: IO[bytes], err: IO[bytes]) -> int:
    """Start the sandboxed child, serve its frames, and return its exit status."""
    child_in, parent_out = os.pipe()
    parent_in, child_out = os.pipe()
    try:
        argv = command(child_in, child_out)
    except SandboxUnsupported as error:
        for fd in (child_in, parent_out, parent_in, child_out):
            os.close(fd)
        raise McpRefusal(Code.RUN_SCRIPT_ERROR, Stage.RUN, f"no offline sandbox on {error}; mcp_run refuses to run") from None
    empty = Path(tempfile.mkdtemp(dir=state.ctx.home.state / "run"))
    try:
        process = await anyio.to_thread.run_sync(
            _spawn_sandbox, argv, child_in, child_out, empty, out, err
        )
    finally:
        os.close(child_in)
        os.close(child_out)
    to_child = os.fdopen(parent_out, "w", encoding="utf-8")
    from_child = os.fdopen(parent_in, "r", encoding="utf-8")
    try:
        to_child.write(json.dumps(setup) + "\n")
        to_child.flush()
        while True:
            line = await anyio.to_thread.run_sync(from_child.readline, LIMITS.mcp_host_stdin_bytes_max,
                                                  abandon_on_cancel=True)
            if not line:
                break
            reply = await state.frame(line, live)
            try:
                to_child.write(redact(json.dumps(reply, ensure_ascii=True)) + "\n")
                to_child.flush()
            except BrokenPipeError:
                break
        return await anyio.to_thread.run_sync(process.wait, abandon_on_cancel=True)
    finally:
        _kill(process)
        for stream in (to_child, from_child):
            try:
                stream.close()
            except OSError:
                pass
        empty.rmdir()
