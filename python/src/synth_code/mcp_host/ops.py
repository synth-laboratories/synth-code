"""The four host-contract ops (MCP_PLAN.md §8): catalog, search, describe, call. Headless always."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import anyio
from pydantic import AnyUrl

from ..limits import LIMITS
from . import catalog as catalogs
from . import policy, resources, trust
from .auth import Mode, validate_account_label
from .bundled import caller_meta, for_caller
from .calls import call, check_arguments, check_live_digest, pinned_tool, shape, spill
from .events import McpEvent
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef, ToolClass, Workspace, always_show, load
from .script_run import run_script
from .sep3415 import (
    Sep3415Client,
    Sep3415Error,
    SubscriptionStore,
    ack_subscription,
    poll_subscription,
    subscribe_event,
    watch_subscription,
)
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
        trust.check(ctx.home, ctx.workspace.directory, server, ctx.workspace.grants[server_id])
    return server


def _connect_options(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    options = dict(ctx.auth_options)
    if "account" in request and request["account"] is not None:
        options["account_label"] = validate_account_label(request["account"])
    return options


def _attach_events(response: dict[str, Any], captured: list[McpEvent], dropped: int) -> dict[str, Any]:
    if not captured and dropped == 0:
        return response
    out = {**response, "events": [event.to_wire() for event in captured]}
    if dropped > 0:
        out["events_dropped"] = dropped
    return out


async def _fetch_catalog_with_events(
    ctx: Context,
    server: ServerDef,
    *,
    auth_options: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[McpEvent], int]:
    options = ctx.auth_options if auth_options is None else auth_options
    async with connect(ctx.home, server, ctx.mode, **options) as live:
        try:
            raw = await catalogs.list_tools(live.session)
        except McpRefusal:
            raise
        except Exception as error:  # noqa: BLE001
            raise translate(error, live.auth, Stage.CATALOG) from None
        result = catalogs.build(server, live.instructions, raw)
        captured = live.events.drain()
        dropped = live.events.dropped
    catalogs.pin(ctx.home, server, result)
    return result, captured, dropped


async def fetch_catalog(ctx: Context, server: ServerDef, *, auth_options: dict[str, Any] | None = None) -> dict[str, Any]:
    result, _, _ = await _fetch_catalog_with_events(ctx, server, auth_options=auth_options)
    return result


async def _full_catalog_with_events(
    ctx: Context, request: dict[str, Any]
) -> tuple[ServerDef, dict[str, Any], list[McpEvent], int]:
    """The pinned (or freshly fetched) catalog with full schemas, filtered to the granted tools."""
    server = _server(ctx, _field(request, "server", str))
    cached = None if request.get("refresh") is True else catalogs.pinned(ctx.home, server, None)
    if cached is not None:
        result, captured, dropped = cached, [], 0
    else:
        result, captured, dropped = await _fetch_catalog_with_events(
            ctx, server, auth_options=_connect_options(ctx, request)
        )
    tools = [t for t in result["tools"] if ctx.workspace.permits(server.id, t["name"])]
    return server, {**result, "tools": tools}, captured, dropped


async def full_catalog(ctx: Context, request: dict[str, Any]) -> tuple[ServerDef, dict[str, Any]]:
    """The pinned (or freshly fetched) catalog with full schemas, filtered to the granted tools."""
    server, filtered, _, _ = await _full_catalog_with_events(ctx, request)
    return server, filtered


async def op_catalog(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Slim by default (name, class, first description line). `schemas: true` asks for every schema;
    a response that would pass `mcp_host_stdout_bytes_max` spills the full catalog to a 0600 file."""
    schemas = request.get("schemas", False)
    if not isinstance(schemas, bool):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'schemas' must be bool")
    server, full, captured, dropped = await _full_catalog_with_events(ctx, request)
    slim = {**full, "tools": [catalogs.slim_tool(t) for t in full["tools"]]}
    if not schemas:
        return _attach_events(slim, captured, dropped)
    whole = {**full, "truncated": False, "spill_path": None}
    if catalogs.response_bytes(whole) <= LIMITS.mcp_host_stdout_bytes_max:
        return _attach_events(whole, captured, dropped)
    return _attach_events(
        {**slim, "truncated": True, "spill_path": spill(ctx.home, server, catalogs.canonical(full))},
        captured,
        dropped,
    )


def _default_servers(ctx: Context) -> list[str]:
    """No `servers` named: every server the workspace enables, the admin allows and the user trusts.
    An untrusted or admin-denied entry is skipped here; naming it explicitly refuses typed."""
    if ctx.workspace.grants is None or ctx.workspace.directory is None:
        return []
    kept: list[str] = []
    for s, granted in sorted(ctx.workspace.grants.items()):
        server = load(ctx.home, s)
        if policy.is_allowed(ctx.home, server) and trust.is_trusted(ctx.home, ctx.workspace.directory, server, granted):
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
    meta = caller_meta(server, ctx.workspace)
    write = entry["class"] == ToolClass.WRITE
    timeout = server.call_timeout_seconds or ctx.call_timeout
    issued = False
    shaped: dict[str, Any] | None = None
    try:
        async with connect(ctx.home, for_caller(ctx.home, server, ctx.workspace), ctx.mode, **options) as live:
            await check_live_digest(ctx.home, live.session, server, live.instructions, digest)
            issued = True
            try:
                result = await call(live.session, entry, arguments, timeout, meta)
            except McpRefusal:
                raise
            except BaseException as error:
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
                raise translate(error, live.auth, Stage.CALL, write=write) from None
            shaped = _attach_events(shape(ctx.home, server, entry, result), live.events.drain(), live.events.dropped)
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


async def op_events(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Listen for MCP server notifications on a live headless session (with optional resource subscriptions)."""
    server = _server(ctx, _field(request, "server", str))
    raw_wait = request.get("wait_seconds", LIMITS.mcp_events_wait_seconds_default)
    if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(raw_wait) or raw_wait < 0:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'wait_seconds' must be a non-negative number")
    wait_seconds = min(float(raw_wait), LIMITS.mcp_events_wait_seconds_max)

    raw_max = request.get("max_events", LIMITS.mcp_events_batch_default)
    if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'max_events' must be a positive int")
    max_events = min(raw_max, LIMITS.mcp_events_batch_max)

    raw_subs = request.get("subscribe_resources")
    subscribe_uris: list[AnyUrl] = []
    if raw_subs is not None:
        if not isinstance(raw_subs, list) or not all(isinstance(u, str) and u.strip() for u in raw_subs):
            raise McpRefusal(
                Code.ARGUMENTS_INVALID,
                Stage.REQUEST,
                "request field 'subscribe_resources' must be a list of non-empty URI strings",
            )
        for uri in raw_subs:
            try:
                subscribe_uris.append(AnyUrl(uri))
            except Exception as error:  # noqa: BLE001
                raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"invalid resource URI {uri!r}: {error}") from None

    async with connect(ctx.home, server, ctx.mode, **_connect_options(ctx, request)) as live:
        for uri in subscribe_uris:
            try:
                with anyio.fail_after(ctx.call_timeout):
                    await live.session.subscribe_resource(uri)
            except McpRefusal:
                raise
            except Exception as error:  # noqa: BLE001
                raise translate(error, live.auth, Stage.CALL) from None
        captured = await live.events.wait(wait_seconds=wait_seconds, max_events=max_events)
        dropped = live.events.dropped

    return {
        "ok": True,
        "server": server.id,
        "identity": server.identity,
        "events": [event.to_wire() for event in captured],
        "events_dropped": dropped,
    }


async def op_events_list(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """SEP-3415 `events/list`: list advertised event types and delivery modes on a server."""
    server = _server(ctx, _field(request, "server", str))
    client = Sep3415Client(
        ctx.home,
        server,
        mode=ctx.mode,
        auth_options=_connect_options(ctx, request),
        call_timeout=ctx.call_timeout,
    )
    try:
        descriptors = await client.list_events()
    except Sep3415Error as err:
        return {
            "ok": False,
            "server": server.id,
            "identity": server.identity,
            "error": err.to_dict(),
            "events": [],
        }
    return {
        "ok": True,
        "server": server.id,
        "identity": server.identity,
        "events": [desc.to_dict() for desc in descriptors],
    }


async def op_events_subscribe(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """SEP-3415: subscribe (or switch delivery mode `--push`/`--poll`) to an advertised event type."""
    server = _server(ctx, _field(request, "server", str))
    event_name = _field(request, "name", str).strip()
    if not event_name:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'name' must be a non-empty string")
    arguments = request.get("arguments")
    if arguments is not None and not isinstance(arguments, dict):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'arguments' must be a JSON object")
    preferred_mode = request.get("mode")
    if preferred_mode is not None and not isinstance(preferred_mode, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'mode' must be 'push' or 'poll'")
    bootstrap = request.get("bootstrap", True)
    if not isinstance(bootstrap, bool):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'bootstrap' must be bool")
    rec, desc = await subscribe_event(
        ctx.home,
        server,
        event_name=event_name,
        arguments=arguments or {},
        preferred_mode=preferred_mode,
        bootstrap=bootstrap,
        auth_options=_connect_options(ctx, request),
        call_timeout=ctx.call_timeout,
    )
    return {
        "ok": True,
        "server": server.id,
        "subscription": rec.public_summary(),
        "descriptor": desc.to_dict(),
    }


async def op_events_poll(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """SEP-3415 `events/poll`: force an immediate poll for one stored subscription."""
    sub_id = _field(request, "subscription_id", str).strip()
    store = SubscriptionStore(ctx.home)
    rec = store.get(sub_id)
    if rec is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown subscription {sub_id!r}")
    server = _server(ctx, rec.server)
    max_age_ms = request.get("max_age_ms")
    max_events = request.get("max_events")
    defer_commit = request.get("defer_commit", False)
    if not isinstance(defer_commit, bool):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'defer_commit' must be bool")
    outcome = await poll_subscription(
        ctx.home,
        server,
        sub_id,
        max_age_ms=int(max_age_ms) if isinstance(max_age_ms, int) else None,
        max_events=int(max_events) if isinstance(max_events, int) else None,
        defer_commit=defer_commit,
        auth_options=_connect_options(ctx, request),
        call_timeout=ctx.call_timeout,
    )
    return {
        "ok": True,
        "server": server.id,
        "subscription": outcome.subscription.public_summary(),
        "events": [ev.to_wire() for ev in outcome.events],
        "truncated": outcome.truncated,
        "has_more": outcome.has_more,
        "next_poll_ms": outcome.next_poll_ms,
        "pages_fetched": outcome.pages_fetched,
        "mode_switched_to": outcome.mode_switched_to,
        "terminated_error": outcome.terminated_error,
        "pending_commit": outcome.pending_commit,
    }


async def op_events_watch(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """SEP-3415 push/poll watch loop with automatic cursor reconnect and `-32026` failover."""
    sub_id = _field(request, "subscription_id", str).strip()
    store = SubscriptionStore(ctx.home)
    rec = store.get(sub_id)
    if rec is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown subscription {sub_id!r}")
    server = _server(ctx, rec.server)
    raw_duration = request.get("duration_seconds", LIMITS.mcp_events_wait_seconds_default)
    if isinstance(raw_duration, bool) or not isinstance(raw_duration, (int, float)) or not math.isfinite(raw_duration) or raw_duration < 0:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'duration_seconds' must be a non-negative number")
    duration = min(float(raw_duration), LIMITS.mcp_events_wait_seconds_max)
    raw_max = request.get("max_events")
    max_events: int | None = None
    if raw_max is not None:
        if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'max_events' must be a positive int")
        max_events = min(raw_max, LIMITS.mcp_events_batch_max)
    defer_commit = request.get("defer_commit", False)
    if not isinstance(defer_commit, bool):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'defer_commit' must be bool")
    outcome = await watch_subscription(
        ctx.home,
        server,
        sub_id,
        duration_seconds=duration,
        max_events=max_events,
        defer_commit=defer_commit,
        auth_options=_connect_options(ctx, request),
        call_timeout=ctx.call_timeout,
    )
    return {
        "ok": True,
        "server": server.id,
        "subscription": outcome.subscription.public_summary(),
        "events": [ev.to_wire() for ev in outcome.events],
        "reconnects": outcome.reconnects,
        "polls": outcome.polls,
        "heartbeats": outcome.heartbeats,
        "truncated_events": outcome.truncated_events,
        "mode_switches": outcome.mode_switches,
        "terminated_error": outcome.terminated_error,
        "pending_commit": outcome.pending_commit,
    }


async def op_events_ack(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Acknowledge durably journaled SEP-3415 events and commit the staged cursor."""
    sub_id = _field(request, "subscription_id", str).strip()
    raw_ids = request.get("event_ids")
    event_ids: list[str] | None = None
    if raw_ids is not None:
        if not isinstance(raw_ids, list) or not all(isinstance(item, str) for item in raw_ids):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'event_ids' must be a list of strings")
        event_ids = list(raw_ids)
    rec, acked = ack_subscription(ctx.home, sub_id, event_ids=event_ids)
    return {
        "ok": True,
        "server": rec.server,
        "subscription": rec.public_summary(),
        "acked": acked,
    }


async def op_events_subscriptions(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """List client-owned SEP-3415 subscriptions (optionally filtered by server)."""
    server_filter = request.get("server")
    if server_filter is not None and not isinstance(server_filter, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'server' must be a string")
    store = SubscriptionStore(ctx.home)
    return {
        "ok": True,
        "subscriptions": [rec.public_summary() for rec in store.list(server=server_filter)],
    }


async def op_events_unsubscribe(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Remove one client-owned SEP-3415 subscription by id, or all (`all: true` / `subscription_id: "all"`)."""
    store = SubscriptionStore(ctx.home)
    if request.get("all") is True or request.get("subscription_id") == "all":
        server_filter = request.get("server")
        removed = store.clear(server=server_filter if isinstance(server_filter, str) else None)
        return {"ok": True, "removed": removed, "all": True}
    sub_id = _field(request, "subscription_id", str).strip()
    removed_one = store.remove(sub_id)
    return {"ok": True, "subscription_id": sub_id, "removed": removed_one}


OPS = {
    "catalog": op_catalog,
    "search": op_search,
    "describe": op_describe,
    "call": op_call,
    "run": op_run,
    "events": op_events,
    "events_list": op_events_list,
    "events_subscribe": op_events_subscribe,
    "events_poll": op_events_poll,
    "events_watch": op_events_watch,
    "events_ack": op_events_ack,
    "events_subscriptions": op_events_subscriptions,
    "events_unsubscribe": op_events_unsubscribe,
    "resources": op_resources,
    "resource_read": op_resource_read,
    "prompts": op_prompts,
    "prompt_get": op_prompt_get,
}
