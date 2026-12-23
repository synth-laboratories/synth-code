"""One streamable-HTTP or sandboxed stdio `ClientSession` per op, through the pinned SDK, with typed failures."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import httpx
from mcp import ClientSession
from mcp.client.auth.exceptions import OAuthFlowError
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from ..limits import LIMITS
from . import policy
from .auth import Mode, SynthOAuthProvider, has_tokens, provider
from .events import EventCollector
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef
from .stdio_sandbox import build_env, wrap_command


@dataclass(slots=True)
class Connected:
    session: ClientSession
    instructions: str
    auth: SynthOAuthProvider | None
    events: EventCollector


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for inner in error.exceptions for leaf in _leaves(inner)]
    seen = [error]
    cause = error.__cause__ or error.__context__
    while cause is not None and cause not in seen and len(seen) < LIMITS.mcp_error_chain_max:
        seen.append(cause)
        cause = cause.__cause__ or cause.__context__
    return seen


def translate(error: BaseException, auth: SynthOAuthProvider | None, stage: Stage, *, write: bool = False) -> McpRefusal:
    """Map anything the SDK raised to one typed refusal. A write that failed mid-call is in doubt."""
    if auth is not None and auth.failure is not None:
        return auth.failure
    if auth is not None and auth.last_challenge == (403, "insufficient_scope"):
        return McpRefusal(Code.SCOPE_INSUFFICIENT, Stage.AUTH, "server still demands more scope after step-up")
    leaves = _leaves(error)
    for leaf in leaves:
        if isinstance(leaf, McpRefusal):
            return leaf
    in_doubt = write and stage is Stage.CALL
    for leaf in leaves:
        if isinstance(leaf, OAuthFlowError):
            return McpRefusal(Code.AUTH_FAILED, Stage.AUTH, f"{type(leaf).__name__}: {leaf}")
        if isinstance(leaf, (TimeoutError, httpx.TimeoutException)):
            if in_doubt:
                return McpRefusal(Code.CALL_IN_DOUBT, stage, "write timed out; outcome unknown, not retried")
            return McpRefusal(Code.TIMEOUT, stage, f"{type(leaf).__name__}")
        if isinstance(leaf, McpError) and leaf.error.code == httpx.codes.REQUEST_TIMEOUT:
            if in_doubt:
                return McpRefusal(Code.CALL_IN_DOUBT, stage, "write timed out; outcome unknown, not retried")
            return McpRefusal(Code.TIMEOUT, stage, leaf.error.message)
    if in_doubt:
        return McpRefusal(Code.CALL_IN_DOUBT, stage, f"write failed in transit ({type(leaves[0]).__name__}); outcome unknown")
    return McpRefusal(Code.TRANSPORT_FAILED, stage, f"{type(leaves[0]).__name__}: {leaves[0]}")


def _open_devnull():
    return os.fdopen(os.open(os.devnull, os.O_WRONLY), "w", encoding="utf-8")


def _never_answered(refusal: McpRefusal, server: ServerDef) -> McpRefusal:
    """A sandboxed server that stopped at its start may need a folder that nobody named yet. For one
    that ships with Synth Code there is nothing to name."""
    if not server.sandbox or server.bundled or refusal.code is not Code.TRANSPORT_FAILED:
        return refusal
    named = ", ".join(server.writes) or "no folder of yours"
    return McpRefusal(refusal.code, refusal.stage, f"{refusal.cause}; it may change {named}, more with `mcp add --write FOLDER`")


@contextmanager
def _own_folder(server: ServerDef) -> Iterator[tuple[tuple[Path, ...], dict[str, str]]]:
    """The folders a sandboxed server may change, and the environment that names its temporary one."""
    if not server.sandbox:
        yield (), {}
        return
    with TemporaryDirectory(prefix="synth-mcp-", ignore_cleanup_errors=True) as folder:
        yield (Path(folder), *map(Path, server.writes)), {"TMPDIR": folder}


def read_timeout_seconds(server: ServerDef, mode: Mode) -> int:
    """How long the session waits for one reply. An interactive one may wait for a sign-in."""
    if mode is not Mode.HEADLESS:
        return LIMITS.mcp_auth_timeout_seconds
    return server.call_timeout_seconds or LIMITS.mcp_call_timeout_seconds


@asynccontextmanager
async def connect(home: Home, server: ServerDef, mode: Mode, **auth_options: object) -> AsyncIterator[Connected]:
    policy.check(home, server)
    init_timeout = LIMITS.mcp_connect_timeout_seconds if mode is Mode.HEADLESS else LIMITS.mcp_auth_timeout_seconds
    read_timeout = read_timeout_seconds(server, mode)
    collector = EventCollector(server.id)
    if server.transport == "stdio":
        answered = False
        try:
            with _open_devnull() as devnull, _own_folder(server) as (folders, own):
                command, args = wrap_command(server.argv, home=home, sandbox=server.sandbox, writes=folders, files=server.files)
                params = StdioServerParameters(command=command, args=args, env=build_env(server.env_map) | own)
                async with (
                    stdio_client(params, errlog=devnull) as (read, write),
                    ClientSession(
                        read,
                        write,
                        read_timeout_seconds=timedelta(seconds=read_timeout),
                        message_handler=collector.handle_message,
                    ) as session,
                ):
                    with anyio.fail_after(init_timeout):
                        init = await session.initialize()
                    answered = True
                    yield Connected(session, init.instructions or "", None, collector)
        except McpRefusal:
            raise
        except BaseException as error:
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            refusal = translate(error, None, Stage.CONNECT)
            raise (refusal if answered else _never_answered(refusal, server)) from None
        return
    if server.transport != "streamable_http":
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"transport {server.transport!r} is not supported")
    raw_account = auth_options.pop("account_label", None)
    account_label = server.account if raw_account is None else str(raw_account)
    auth: SynthOAuthProvider | None
    if server.auth == "none":
        auth = None
    else:
        if mode is Mode.HEADLESS and not has_tokens(home, server, account_label=account_label):
            suffix = f" --account {account_label}" if account_label else ""
            raise McpRefusal(
                Code.AUTH_REQUIRED,
                Stage.AUTH,
                f"not signed in to {server.id!r}; run `synth-code mcp login {server.id}{suffix}`",
            )
        auth = provider(home, server, mode, account_label=account_label, **auth_options)  # type: ignore[arg-type]
    timeout = httpx.Timeout(LIMITS.mcp_call_timeout_seconds, connect=LIMITS.mcp_connect_timeout_seconds)
    try:
        async with (
            httpx.AsyncClient(auth=auth, timeout=timeout, follow_redirects=False) as client,
            streamable_http_client(server.url, http_client=client) as (read, write, _),
            ClientSession(
                read,
                write,
                read_timeout_seconds=timedelta(seconds=read_timeout),
                message_handler=collector.handle_message,
            ) as session,
        ):
            with anyio.fail_after(init_timeout):
                init = await session.initialize()
            yield Connected(session, init.instructions or "", auth, collector)
    except McpRefusal:
        raise
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        refusal = translate(error, auth, Stage.CONNECT)
        raise refusal from None
