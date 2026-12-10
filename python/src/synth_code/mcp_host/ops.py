"""The four host-contract ops (MCP_PLAN.md §8): catalog, search, describe, call. Headless always."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..limits import LIMITS
from . import catalog as catalogs
from . import policy, resources, trust
from .auth import Mode, validate_account_label
from .calls import call, check_arguments, check_live_digest, pinned_tool, shape, spill
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef, ToolClass, Workspace, always_show, load
from .script_run import run_script
from .session import connect, translate


@dataclass(slots=True)
class Context:
    home: Home = field(default_factory=Home)
    workspace: Workspace = field(default_factory=Workspace)
    mode: Mode = Mode.HEADLESS
    auth_options: dict[str, Any] = field(default_factory=dict)
    call_timeout: float = LIMITS.mcp_call_timeout_seconds
    run_timeout: float = LIMITS.mcp_run_timeout_seconds  # lane:mcprun


def _field(request: dict[str, Any], name: str, kind: type) -> Any:
    value = request.get(name)
    if not isinstance(value, kind):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"request field {name!r} must be {kind.__name__}")
    return value


def _server(ctx: Context, server_id: str) -> ServerDef:
    server = load(ctx.home, server_id)
    policy.check(ctx.home, server)
    ctx.workspace.check_server(server_id)
    if ctx.workspace.grants is not None:
        trust.check(ctx.home, ctx.workspace.directory, server)
    return server


def _connect_options(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    options = dict(ctx.auth_options)
    if "account" in request and request["account"] is not None:
        options["account_label"] = validate_account_label(request["account"])
    return options


async def fetch_catalog(ctx: Context, server: ServerDef, *, auth_options: dict[str, Any] | None = None) -> dict[str, Any]:
    options = ctx.auth_options if auth_options is None else auth_options
    async with connect(ctx.home, server, ctx.mode, **options) as live:
        try:
            raw = await catalogs.list_tools(live.session)
        except McpRefusal:
            raise
        except Exception as error:  # noqa: BLE001
            raise translate(error, live.auth, Stage.CATALOG) from None
        result = catalogs.build(server, live.instructions, raw)
    catalogs.pin(ctx.home, server, result)
    return result


async def full_catalog(ctx: Context, request: dict[str, Any]) -> tuple[ServerDef, dict[str, Any]]:
    """The pinned (or freshly fetched) catalog with full schemas, filtered to the granted tools."""
    server = _server(ctx, _field(request, "server", str))
    cached = None if request.get("refresh") is True else catalogs.pinned(ctx.home, server, None)
    result = cached if cached is not None else await fetch_catalog(ctx, server, auth_options=_connect_options(ctx, request))
    tools = [t for t in result["tools"] if ctx.workspace.permits(server.id, t["name"])]
    return server, {**result, "tools": tools}


async def op_catalog(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Slim by default (name, class, first description line). `schemas: true` asks for every schema;
    a response that would pass `mcp_host_stdout_bytes_max` spills the full catalog to a 0600 file."""
    schemas = request.get("schemas", False)
    if not isinstance(schemas, bool):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'schemas' must be bool")
    server, full = await full_catalog(ctx, request)
    slim = {**full, "tools": [catalogs.slim_tool(t) for t in full["tools"]]}
    if not schemas:
        return slim
    whole = {**full, "truncated": False, "spill_path": None}
    if catalogs.response_bytes(whole) <= LIMITS.mcp_host_stdout_bytes_max:
        return whole
    return {**slim, "truncated": True, "spill_path": spill(ctx.home, server, catalogs.canonical(full))}


def _default_servers(ctx: Context) -> list[str]:
    """No `servers` named: every server the workspace enables, the admin allows and the user trusts.
    An untrusted or admin-denied entry is skipped here; naming it explicitly refuses typed."""
    if ctx.workspace.grants is None or ctx.workspace.directory is None:
        return []
    kept: list[str] = []
    for s in sorted(ctx.workspace.grants):
        server = load(ctx.home, s)
        if policy.is_allowed(ctx.home, server) and trust.is_trusted(ctx.home, ctx.workspace.directory, server):
            kept.append(s)
    return kept


async def op_search(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    query = _field(request, "query", str)
    servers = request.get("servers") or _default_servers(ctx)
    if not isinstance(servers, list) or not all(isinstance(s, str) for s in servers):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'servers' must be a list of ids")
    limit = request.get("limit", LIMITS.mcp_search_results_max)
    if not isinstance(limit, int) or limit < 1:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'limit' must be a positive int")
    found = [(await full_catalog(ctx, {"server": s}))[1] for s in servers]
    limit = min(limit, LIMITS.mcp_search_results_max)
    if query.strip():
        hits = catalogs.search(found, query, limit, ctx.workspace.permits)
    else:  # the empty query: the curated always-shown tools, for the runtime's server line
        always = {s: always_show(load(ctx.home, s)) for s in servers}
        hits = catalogs.shown(found, always, ctx.workspace.permits)[:limit]
    return {"ok": True, "hits": hits, "instructions": {c["server"]: c["instructions"] for c in found}}


async def op_describe(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    server = _server(ctx, _field(request, "server", str))
    tool = _field(request, "tool", str)
    entry = pinned_tool(ctx.home, server, _field(request, "digest", str), tool)
    ctx.workspace.check_tool(server.id, tool)
    return {"ok": True, "tool": entry}


async def op_call(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    server = _server(ctx, _field(request, "server", str))
    tool = _field(request, "tool", str)
    digest = _field(request, "digest", str)
    claimed = _field(request, "class", str)
    entry = pinned_tool(ctx.home, server, digest, tool)
    ctx.workspace.check_tool(server.id, tool)
    if claimed not in (ToolClass.READ, ToolClass.WRITE):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'class' must be read or write")
    if ctx.workspace.role == "sideagent" and (claimed == ToolClass.WRITE or entry["class"] != ToolClass.READ):
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"side agents have read-only MCP access; {tool!r} refused")
    if claimed == ToolClass.READ and entry["class"] != ToolClass.READ:
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"{tool!r} is a write; it needs an approved effect")
    arguments = check_arguments(entry, request.get("arguments"))
    options = _connect_options(ctx, request)
    write = entry["class"] == ToolClass.WRITE
    issued = False
    shaped: dict[str, Any] | None = None
    try:
        async with connect(ctx.home, server, ctx.mode, **options) as live:
            await check_live_digest(live.session, server, live.instructions, digest)
            issued = True
            try:
                result = await call(live.session, entry, arguments, ctx.call_timeout)
            except McpRefusal:
                raise
            except BaseException as error:
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
                raise translate(error, live.auth, Stage.CALL, write=write) from None
            shaped = shape(ctx.home, server, entry, result)
    except McpRefusal as refusal:
        if shaped is not None:
            return shaped  # only teardown failed; the result stands
        if write and issued and refusal.retryable:
            # Once a write is sent, nothing may leave as retryable: the runtime would run it twice.
            raise McpRefusal(Code.CALL_IN_DOUBT, Stage.CALL, f"write sent, then {refusal.code}: {refusal.cause}") from None
        raise
    return shaped

async def op_run(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """P5 read-only code mode (lane:mcprun): run the model's script against the server's read tools."""
    server = _server(ctx, _field(request, "server", str))
    return await run_script(ctx, server, _field(request, "digest", str), _field(request, "script", str),
                            lambda: _server(ctx, server.id))


async def op_resources(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Phase 4: list MCP resources with bounded pagination."""
    server = _server(ctx, _field(request, "server", str))
    async with connect(ctx.home, server, ctx.mode, **_connect_options(ctx, request)) as live:
        try:
            items = await resources.list_resources(live.session, ctx.call_timeout)
        except McpRefusal:
            raise
        except Exception as error:  # noqa: BLE001
            raise translate(error, live.auth, Stage.CATALOG) from None
    return {"ok": True, "server": server.id, "identity": server.identity, "resources": items}


async def op_resource_read(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Phase 4: read one MCP resource URI with bounded size and 0600 spill."""
    server = _server(ctx, _field(request, "server", str))
    uri = _field(request, "uri", str)
    async with connect(ctx.home, server, ctx.mode, **_connect_options(ctx, request)) as live:
        try:
            return await resources.read_resource(ctx.home, server, live.session, uri, ctx.call_timeout)
        except McpRefusal:
            raise
        except Exception as error:  # noqa: BLE001
            raise translate(error, live.auth, Stage.CALL) from None


async def op_prompts(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Phase 4: list MCP prompts with bounded pagination."""
    server = _server(ctx, _field(request, "server", str))
    async with connect(ctx.home, server, ctx.mode, **_connect_options(ctx, request)) as live:
        try:
            items = await resources.list_prompts(live.session, ctx.call_timeout)
        except McpRefusal:
            raise
        except Exception as error:  # noqa: BLE001
            raise translate(error, live.auth, Stage.CATALOG) from None
    return {"ok": True, "server": server.id, "identity": server.identity, "prompts": items}


async def op_prompt_get(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Phase 4: resolve one MCP prompt with bounded size and 0600 spill."""
    server = _server(ctx, _field(request, "server", str))
    name = _field(request, "name", str)
    arguments = request.get("arguments")
    async with connect(ctx.home, server, ctx.mode, **_connect_options(ctx, request)) as live:
        try:
            return await resources.get_prompt(ctx.home, server, live.session, name, arguments, ctx.call_timeout)
        except McpRefusal:
            raise
        except Exception as error:  # noqa: BLE001
            raise translate(error, live.auth, Stage.CALL) from None


OPS = {
    "catalog": op_catalog,
    "search": op_search,
    "describe": op_describe,
    "call": op_call,
    "run": op_run,
    "resources": op_resources,
    "resource_read": op_resource_read,
    "prompts": op_prompts,
    "prompt_get": op_prompt_get,
}
