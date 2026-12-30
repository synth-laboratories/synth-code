"""Live `2026-07-28` MCP runtime transport & task host wiring helpers.

Connects `modern_client.py` (Server Card, `server/discover`, `McpTasksClient`) and `mrtr.py`
to the live `mcp_host` session/call/ops/broker loop while preserving `2025-11-25` backward
compatibility. Live MCP Apps (`ui://`) and CHQ helpers live in `live_apps_chq.py`.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

import anyio
import httpx

from ..limits import LIMITS
from . import policy as admin_policy
from .auth import FileTokenStorage, Mode, SynthOAuthProvider, environment_headers, has_tokens
from .events import EventCollector
from .modern_client import (
    MCP_PROTOCOL_VERSION_20260728,
    DiscoverResult,
    McpTasksClient,
    ServerCard,
    negotiate_discover,
    parse_server_card,
    server_card_url,
)
from .mrtr import MrtrContinuation
from .refusal import Code, McpRefusal, Stage, register_secret
from .registry import Home, ServerDef

if TYPE_CHECKING:
    from .ops import Context

__all__ = (
    "MAX_MRTR_ROUNDS",
    "ModernHttpSession",
    "build_tasks_client",
    "discover_to_catalog",
    "probe_server_card",
    "run_task_cancel",
    "run_task_get",
    "run_task_result",
    "run_task_update",
    "sync_jsonrpc_post",
)

MAX_MRTR_ROUNDS: Final = 4
_METHOD_NOT_FOUND_CODE: Final = -32601
_INVALID_PARAMS_CODE: Final = -32602


def _same_origin(left: str, right: str) -> bool:
    a, b = urlsplit(left), urlsplit(right)
    return a.scheme == b.scheme and a.netloc.lower() == b.netloc.lower()


async def probe_server_card(
    server: ServerDef,
    *,
    timeout_seconds: float = 5.0,
) -> ServerCard | None:
    """Probe SEP-2127 `/.well-known/mcp/server-card.json`.

    Returns `None` only when the server answers 404/405 (legacy `2025-11-25` server without
    a Server Card). Malformed 200 cards or cross-origin endpoint redirections fail closed.
    """
    if server.transport != "streamable_http":
        return None
    card_url = server_card_url(server.url)
    timeout = httpx.Timeout(min(timeout_seconds, 10.0), connect=min(timeout_seconds, 5.0))
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            response = await client.get(card_url, headers={"Accept": "application/json"})
    except httpx.TimeoutException as exc:
        raise McpRefusal(Code.TIMEOUT, Stage.CONNECT, f"server card request timed out for {card_url}") from exc
    except httpx.HTTPError as exc:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CONNECT, f"server card fetch failed: {exc}") from exc
    if response.status_code in (404, 405):
        return None
    if response.status_code != 200:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card response is not valid JSON") from exc
    if isinstance(payload, dict) and "cacheControl" not in payload and "cache-control" in response.headers:
        payload = {**payload, "cacheControl": response.headers["cache-control"]}
    card = parse_server_card(payload)
    if not _same_origin(card.mcp_endpoint, server.url):
        raise McpRefusal(
            Code.AUTH_FAILED,
            Stage.CONNECT,
            "server card mcp endpoint origin does not match registered server URL",
        )
    return card


def _map_jsonrpc_error(error: Mapping[str, Any], *, stage: Stage, write: bool = False) -> McpRefusal:
    code = error.get("code")
    message = str(error.get("message") or "MCP server returned JSON-RPC error")
    data = error.get("data") if isinstance(error.get("data"), Mapping) else {}
    reason = str(data.get("code") or "")
    if code == _METHOD_NOT_FOUND_CODE:
        return McpRefusal(Code.TOOL_UNKNOWN, stage, message, retryable=False)
    if reason in {"tampered_request_state", "invalid_request_state", "request_state_mismatch", "digest_mismatch"}:
        return McpRefusal(Code.CATALOG_DRIFT, stage, f"{reason}: {message}", retryable=False)
    if reason in {"spend_cap_exceeded", "permission_denied", "visibility_denied", "policy_refused"}:
        return McpRefusal(Code.TOOL_NOT_GRANTED, stage, f"{reason}: {message}", retryable=False)
    if code == _INVALID_PARAMS_CODE:
        return McpRefusal(Code.ARGUMENTS_INVALID, stage, message, retryable=False)
    return McpRefusal(Code.TRANSPORT_FAILED, stage, f"JSON-RPC {code}: {message}", retryable=False)


def _check_http_status(response: httpx.Response, *, stage: Stage, write: bool = False) -> None:
    if response.status_code == 401:
        raise McpRefusal(Code.AUTH_REQUIRED, Stage.AUTH, "server returned HTTP 401 Unauthorized", retryable=False)
    if response.status_code == 403:
        raise McpRefusal(Code.SCOPE_INSUFFICIENT, Stage.AUTH, "server returned HTTP 403 Forbidden", retryable=False)
    if response.status_code in (502, 503, 504) and write:
        raise McpRefusal(
            Code.CALL_IN_DOUBT,
            stage,
            f"write returned HTTP {response.status_code}; outcome unknown, not retried",
            retryable=False,
        )
    if response.status_code >= 400:
        raise McpRefusal(Code.TRANSPORT_FAILED, stage, f"MCP HTTP {response.status_code}", retryable=False)


class ModernHttpSession:
    """Stateless `2026-07-28` Streamable HTTP JSON-RPC transport bound to an authenticated `httpx.AsyncClient`."""

    def __init__(
        self,
        server: ServerDef,
        client: httpx.AsyncClient,
        server_card: ServerCard,
        auth: SynthOAuthProvider | None,
        events: EventCollector,
    ) -> None:
        self.server = server
        self._client = client
        self.server_card = server_card
        self.auth = auth
        self.events = events
        self._next_id = 1

    def _alloc_id(self) -> int:
        req_id = self._next_id
        self._next_id += 1
        return req_id

    async def jsonrpc(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        stage: Stage = Stage.CALL,
        timeout: float | None = None,
        write: bool = False,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        req_id = self._alloc_id()
        envelope: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": dict(params or {}),
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Mcp-Protocol-Version": MCP_PROTOCOL_VERSION_20260728,
            "Mcp-Method": method,
        }
        call_timeout = self.server.call_timeout_seconds or LIMITS.mcp_call_timeout_seconds
        effective_timeout = call_timeout if timeout is None else timeout
        with anyio.fail_after(effective_timeout):
            response = await self._client.post(
                self.server.url,
                json=envelope,
                headers=headers,
                timeout=effective_timeout,
            )
        _check_http_status(response, stage=stage, write=write)
        try:
            body = response.json()
        except ValueError as exc:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "MCP JSON-RPC reply is not valid JSON") from exc
        if not isinstance(body, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "MCP JSON-RPC reply must be an object")
        if "error" in body and body["error"] is not None:
            if not isinstance(body["error"], Mapping):
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "malformed JSON-RPC error object")
            raise _map_jsonrpc_error(body["error"], stage=stage, write=write)
        result = body.get("result")
        if not isinstance(result, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"JSON-RPC {method!r} missing object result")
        return dict(result), response.headers

    async def discover(self, *, timeout: float | None = None) -> DiscoverResult:
        try:
            result, headers = await self.jsonrpc(
                "server/discover",
                {"protocolVersion": MCP_PROTOCOL_VERSION_20260728},
                stage=Stage.CATALOG,
                timeout=timeout,
            )
        except McpRefusal as exc:
            # Some strict 2026-07-28 servers (e.g. Paradigm) read Mcp-Protocol-Version from the HTTP
            # header and require empty params `{}` on server/discover. Retry once with `{}`.
            if exc.code is not Code.ARGUMENTS_INVALID or "protocolVersion" not in exc.cause:
                raise
            result, headers = await self.jsonrpc(
                "server/discover",
                {},
                stage=Stage.CATALOG,
                timeout=timeout,
            )
        return negotiate_discover(
            self.server,
            result,
            cache_control_header=headers.get("cache-control"),
        )

    @property
    def supports_openresearch(self) -> bool:
        return self.server_card.openresearch is not None

    async def call_tool_raw(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float,
        meta: dict[str, Any] | None = None,
        continuation: MrtrContinuation | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name, "arguments": arguments}
        if meta:
            params["_meta"] = meta
        if continuation is not None:
            wire = continuation.to_wire()
            params["requestState"] = wire["requestState"]
            params["operationDigestSha256"] = wire["operationDigestSha256"]
            params["revision"] = wire["revision"]
            params["inputResponses"] = wire["inputResponses"]
        result, _ = await self.jsonrpc("tools/call", params, stage=Stage.CALL, timeout=timeout, write=write)
        sc = result.get("structuredContent")
        if isinstance(sc, Mapping):
            nested_flow = sc.get("openresearch_flow")
            if isinstance(nested_flow, Mapping):
                from ..mcp_openresearch_flow import parse_openresearch_flow_envelope

                parse_openresearch_flow_envelope(nested_flow)
            elif sc.get("schema_version") == "synth.flow.v1":
                from ..mcp_openresearch_flow import parse_openresearch_flow_envelope

                parse_openresearch_flow_envelope(sc)
        elif result.get("schema_version") == "synth.flow.v1":
            from ..mcp_openresearch_flow import parse_openresearch_flow_envelope

            parse_openresearch_flow_envelope(result)
        return result

    async def read_resource_raw(self, uri: str, *, timeout: float) -> dict[str, Any]:
        result, _ = await self.jsonrpc("resources/read", {"uri": uri}, stage=Stage.CALL, timeout=timeout)
        return result


def discover_to_catalog(
    discover: DiscoverResult,
    *,
    server_card: ServerCard | None = None,
    account_label: str | None = None,
) -> dict[str, Any]:
    """Convert a validated `DiscoverResult` into the canonical pinned catalog payload."""
    out: dict[str, Any] = {
        "ok": True,
        "server": discover.server_id,
        "identity": discover.identity,
        "digest": discover.digest,
        "instructions": discover.instructions,
        "tools": [dict(tool) for tool in discover.tools],
        "protocol_version": discover.protocol_version,
        "cache_scope": discover.cache_scope,
        "capabilities": dict(discover.capabilities),
        "extensions": list(discover.extensions),
    }
    if account_label is not None and discover.cache_scope == "private":
        out["account_label"] = account_label
    if server_card is not None:
        out["server_card"] = server_card.to_wire()
    return out


def _resolve_bearer_header(
    home: Home,
    server: ServerDef,
    *,
    mode: Mode,
    account_label: str | None = None,
) -> dict[str, str]:
    if server.auth == "bearer_env":
        return environment_headers(server, account_label)
    if server.auth == "none":
        return {}
    label = server.account if account_label is None else account_label
    if mode is Mode.HEADLESS and not has_tokens(home, server, account_label=label):
        suffix = f" --account {label}" if label else ""
        raise McpRefusal(
            Code.AUTH_REQUIRED,
            Stage.AUTH,
            f"not signed in to {server.id!r}; run `synth-code mcp login {server.id}{suffix}`",
        )
    storage = FileTokenStorage(home, server, account_label=label)
    account = storage.account()
    token = account.get("tokens", {}).get("access_token") if isinstance(account, Mapping) else None
    if not isinstance(token, str) or not token.strip():
        raise McpRefusal(Code.AUTH_REQUIRED, Stage.AUTH, f"missing access token for {server.id!r}")
    register_secret(token)
    return {"Authorization": f"Bearer {token}"}


def sync_jsonrpc_post(
    home: Home,
    server: ServerDef,
    method: str,
    params: dict[str, Any],
    *,
    mode: Mode = Mode.HEADLESS,
    account_label: str | None = None,
    timeout_seconds: float = LIMITS.mcp_call_timeout_seconds,
    stage: Stage = Stage.CALL,
    write: bool = False,
) -> dict[str, Any]:
    """Execute one synchronous `2026-07-28` JSON-RPC POST against a `streamable_http` MCP server."""
    admin_policy.check(home, server)
    if server.transport != "streamable_http":
        raise McpRefusal(
            Code.TRANSPORT_FAILED,
            Stage.CONNECT,
            f"{method!r} requires streamable_http server (got {server.transport!r})",
        )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Mcp-Protocol-Version": MCP_PROTOCOL_VERSION_20260728,
        "Mcp-Method": method,
        **_resolve_bearer_header(home, server, mode=mode, account_label=account_label),
    }
    envelope = {"jsonrpc": "2.0", "id": secrets.token_hex(6), "method": method, "params": params}
    timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, LIMITS.mcp_connect_timeout_seconds))
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        response = client.post(server.url, json=envelope, headers=headers)
    _check_http_status(response, stage=stage, write=write)
    try:
        body = response.json()
    except ValueError as exc:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"invalid JSON reply for {method!r}") from exc
    if not isinstance(body, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"non-object JSON reply for {method!r}")
    if "error" in body and body["error"] is not None:
        if not isinstance(body["error"], Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "malformed JSON-RPC error object")
        raise _map_jsonrpc_error(body["error"], stage=stage, write=write)
    result = body.get("result")
    if not isinstance(result, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"missing object result for {method!r}")
    return dict(result)


def build_tasks_client(
    ctx: Context,
    server: ServerDef,
    *,
    account_label: str | None = None,
    timeout_seconds: float | None = None,
) -> McpTasksClient:
    """Create a live `McpTasksClient` wired to `server.url` over Streamable HTTP."""
    effective_timeout = server.call_timeout_seconds or ctx.call_timeout if timeout_seconds is None else timeout_seconds

    def _rpc(method: str, params: dict[str, Any]) -> Mapping[str, Any]:
        is_write = method in {"tasks/update", "tasks/cancel"}
        return sync_jsonrpc_post(
            ctx.home,
            server,
            method,
            params,
            mode=ctx.mode,
            account_label=account_label,
            timeout_seconds=effective_timeout,
            stage=Stage.CALL,
            write=is_write,
        )

    return McpTasksClient(server, _rpc)


async def run_task_get(
    ctx: Context,
    server: ServerDef,
    request: Mapping[str, Any],
    *,
    account_label: str | None = None,
) -> dict[str, Any]:
    task_id = request.get("task_id")
    if not isinstance(task_id, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'task_id' must be str")
    client = build_tasks_client(ctx, server, account_label=account_label)
    snap = await anyio.to_thread.run_sync(
        lambda: client.get_task(
            task_id,
            expected_attempt=request.get("expected_attempt"),
            expected_generation=request.get("expected_generation"),
        )
    )
    return {
        "ok": True,
        "server": server.id,
        "task_id": snap.task_id,
        "execution_status": snap.execution_status,
        "cleanup_status": snap.cleanup_status,
        "attempt": snap.attempt,
        "generation": snap.generation,
        "in_doubt": snap.in_doubt,
        "cost": snap.cost.to_wire(),
        "retained_until_utc": snap.retained_until_utc,
        "reconciliation_owner": snap.reconciliation_owner,
        "object_ref": snap.object_ref,
        "result": snap.result_payload,
    }


async def run_task_update(
    ctx: Context,
    server: ServerDef,
    request: Mapping[str, Any],
    *,
    account_label: str | None = None,
) -> dict[str, Any]:
    if ctx.workspace.role == "sideagent":
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "side agents cannot mutate tasks via tasks/update")
    task_id = request.get("task_id")
    attempt = request.get("attempt")
    generation = request.get("generation")
    idempotency_key = request.get("idempotency_key")
    update = request.get("update")
    if (
        not isinstance(task_id, str)
        or type(attempt) is not int
        or type(generation) is not int
        or not isinstance(idempotency_key, str)
        or not isinstance(update, Mapping)
    ):
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.REQUEST,
            "task_update requires task_id(str), attempt(int), generation(int), idempotency_key(str), update(object)",
        )
    client = build_tasks_client(ctx, server, account_label=account_label)
    rec = await anyio.to_thread.run_sync(
        lambda: client.update_task(
            task_id,
            attempt=attempt,
            generation=generation,
            update=update,
            idempotency_key=idempotency_key,
        )
    )
    return {
        "ok": True,
        "server": server.id,
        "task_id": rec.task_id,
        "accepted": rec.accepted,
        "attempt": rec.attempt,
        "generation": rec.generation,
        "execution_status": rec.execution_status,
        "in_doubt": rec.in_doubt,
        "reconciliation_owner": rec.reconciliation_owner,
    }


async def run_task_cancel(
    ctx: Context,
    server: ServerDef,
    request: Mapping[str, Any],
    *,
    account_label: str | None = None,
) -> dict[str, Any]:
    if ctx.workspace.role == "sideagent":
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "side agents cannot cancel tasks via tasks/cancel")
    task_id = request.get("task_id")
    attempt = request.get("attempt")
    generation = request.get("generation")
    idempotency_key = request.get("idempotency_key")
    reason = request.get("reason")
    if (
        not isinstance(task_id, str)
        or type(attempt) is not int
        or type(generation) is not int
        or not isinstance(idempotency_key, str)
        or not isinstance(reason, str)
    ):
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.REQUEST,
            "task_cancel requires task_id(str), attempt(int), generation(int), idempotency_key(str), reason(str)",
        )
    client = build_tasks_client(ctx, server, account_label=account_label)
    rec = await anyio.to_thread.run_sync(
        lambda: client.cancel_task(
            task_id,
            attempt=attempt,
            generation=generation,
            idempotency_key=idempotency_key,
            reason=reason,
        )
    )
    return {
        "ok": True,
        "server": server.id,
        "task_id": rec.task_id,
        "termination_intent_recorded": rec.termination_intent_recorded,
        "execution_status": rec.execution_status,
        "cleanup_status": rec.cleanup_status,
        "attempt": rec.attempt,
        "generation": rec.generation,
        "in_doubt": rec.in_doubt,
        "reconciliation_owner": rec.reconciliation_owner,
    }


async def run_task_result(
    ctx: Context,
    server: ServerDef,
    request: Mapping[str, Any],
    *,
    account_label: str | None = None,
) -> dict[str, Any]:
    task_id = request.get("task_id")
    if not isinstance(task_id, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'task_id' must be str")
    client = build_tasks_client(ctx, server, account_label=account_label)
    client.call_raw("tasks/result", {"taskId": task_id})
    raise AssertionError("McpTasksClient.call_raw('tasks/result') must refuse")
