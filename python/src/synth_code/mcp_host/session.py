"""One streamable-HTTP `ClientSession` per op, through the pinned SDK, with typed failures."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

import anyio
import httpx
from mcp import ClientSession
from mcp.client.auth.exceptions import OAuthFlowError
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from ..limits import LIMITS
from .auth import Mode, SynthOAuthProvider, has_tokens, provider
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef


@dataclass(slots=True)
class Connected:
    session: ClientSession
    instructions: str
    auth: SynthOAuthProvider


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


@asynccontextmanager
async def connect(home: Home, server: ServerDef, mode: Mode, **auth_options: object) -> AsyncIterator[Connected]:
    if server.transport != "streamable_http":
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"transport {server.transport!r} is not supported in v1")
    if mode is Mode.HEADLESS and not has_tokens(home, server):
        raise McpRefusal(Code.AUTH_REQUIRED, Stage.AUTH, f"not signed in to {server.id!r}; run `synth-code mcp login {server.id}`")
    auth = provider(home, server, mode, **auth_options)  # type: ignore[arg-type]
    timeout = httpx.Timeout(LIMITS.mcp_call_timeout_seconds, connect=LIMITS.mcp_connect_timeout_seconds)
    init_timeout = LIMITS.mcp_connect_timeout_seconds if mode is Mode.HEADLESS else LIMITS.mcp_auth_timeout_seconds
    read_timeout = LIMITS.mcp_call_timeout_seconds if mode is Mode.HEADLESS else LIMITS.mcp_auth_timeout_seconds
    try:
        async with (
            httpx.AsyncClient(auth=auth, timeout=timeout, follow_redirects=False) as client,
            streamable_http_client(server.url, http_client=client) as (read, write, _),
            ClientSession(read, write, read_timeout_seconds=timedelta(seconds=read_timeout)) as session,
        ):
            with anyio.fail_after(init_timeout):
                init = await session.initialize()
            yield Connected(session, init.instructions or "", auth)
    except McpRefusal:
        raise
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        refusal = translate(error, auth, Stage.CONNECT)
        raise refusal from None
