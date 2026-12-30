"""The host-contract ops (MCP_PLAN.md §8): catalog, search, describe, check, call. Headless always."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
from pydantic import AnyUrl

from ..limits import LIMITS
from . import catalog as catalogs
from . import policy, resources, trust
from .auth import Mode, validate_account_label
from .bundled import admit_notebook_read, caller_meta, check_index_arguments, for_caller
from .calls import (
    call_with_mrtr,
    check_arguments,
    check_live_digest,
    parse_mrtr_continuation,
    pinned_tool,
    spill,
)
from .events import McpEvent
from .index_payer import PAYER_URI, IndexPayer, UnknownPayer, read_json, to_wire
from .live_20260728 import (
    discover_to_catalog,
    run_task_cancel,
    run_task_get,
    run_task_result,
    run_task_update,
)
from .live_apps_chq import (
    close_app_surface,
    open_app_surface,
    refresh_app_surface,
    run_app_rpc,
    run_chq_promote,
    run_chq_propose,
)
from .mcp_apps import AppProfileContext, McpAppBridge
from .modern_client import CACHE_SCOPE_PRIVATE, CACHE_SCOPE_PUBLIC, DeterministicToolCache
from .mrtr import DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS, MrtrDecision, MrtrPrompt
from .outgoing import check_read_text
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
    tool_cache: DeterministicToolCache = field(default_factory=DeterministicToolCache)
    app_bridges: dict[str, McpAppBridge] = field(default_factory=dict)
    profile_loader: Callable[[str], AppProfileContext] | None = None
    mrtr_decision: Callable[[MrtrPrompt], MrtrDecision] | None = None
    tranche_cap_usd_micros: int = DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS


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
    account_label = options.get("account_label", server.account)
    async with connect(ctx.home, server, ctx.mode, **options) as live:
        if live.discover_result is not None:
            ctx.tool_cache.put(live.discover_result, account_label=account_label)
            result = discover_to_catalog(
                live.discover_result,
                server_card=live.server_card,
                account_label=account_label,
            )
        else:
            if live.session is None:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "missing active MCP session")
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
    options = _connect_options(ctx, request)
    account_label = options.get("account_label", server.account)
    cached: dict[str, Any] | None = None
    if request.get("refresh") is not True:
        in_mem = (
            ctx.tool_cache.get(server.identity, cache_scope=CACHE_SCOPE_PRIVATE, account_label=account_label)
            or ctx.tool_cache.get(server.identity, cache_scope=CACHE_SCOPE_PUBLIC)
        )
        if in_mem is not None and in_mem.server_id == server.id:
            cached = discover_to_catalog(in_mem, account_label=account_label)
        else:
            disk = catalogs.pinned(ctx.home, server, None)
            if disk is not None and not (
                disk.get("cache_scope") == CACHE_SCOPE_PRIVATE
                and disk.get("account_label") != account_label
            ):
                cached = disk
    if cached is not None:
        result, captured, dropped = cached, [], 0
    else:
        result, captured, dropped = await _fetch_catalog_with_events(
            ctx, server, auth_options=options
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
    # No curated entry authorizes remote instructions in the runtime prompt.
    return {"ok": True, "hits": hits, "instructions": {}}


async def op_describe(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    server = _server(ctx, _field(request, "server", str))
    tool = _field(request, "tool", str)
    entry = pinned_tool(ctx.home, server, _field(request, "digest", str), tool)
    ctx.workspace.check_tool(server.id, tool)
    return {"ok": True, "tool": entry}


async def op_check(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Whether the bundled Index server takes these arguments, and who pays, for Core to know before it shows a card.

    `ok` is not an approval: the call itself still needs one, and is checked again.
    """
    server = _server(ctx, _field(request, "server", str))
    tool = _field(request, "tool", str)
    pinned_tool(ctx.home, server, _field(request, "digest", str), tool)
    ctx.workspace.check_tool(server.id, tool)
    if not check_index_arguments(ctx.home, ctx.workspace, server, tool, _field(request, "arguments", dict)):
        return {"ok": True}
    return {"ok": True, "payer": to_wire(await index_payer(ctx, server))}


async def index_payer(ctx: Context, server: ServerDef) -> IndexPayer:
    """Ask the server that will make the call. When it cannot say, the card says so and the owner still decides."""
    try:
        async with connect(ctx.home, server, ctx.mode) as live:
            with anyio.fail_after(LIMITS.account_http_timeout_seconds):
                reply = await live.session.read_resource(AnyUrl(PAYER_URI))
            return read_json(reply.contents[0].text)
    except McpRefusal as refusal:
        return UnknownPayer(refusal.cause)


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
    check_read_text(server, tool, claimed, arguments)
    options = _connect_options(ctx, request)
    admit_notebook_read(ctx.home, server, ctx.workspace)
    meta = caller_meta(server, ctx.workspace, request.get("payer"))
    expected_op_digest = request.get("expected_operation_digest")
    if expected_op_digest is not None and not isinstance(expected_op_digest, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "expected_operation_digest must be a string")
    expected_rev = request.get("expected_revision")
    if expected_rev is not None and not isinstance(expected_rev, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "expected_revision must be a string")
    raw_cont = request.get("mrtr_continuation")
    initial_cont = None
    if raw_cont is not None:
        if not isinstance(raw_cont, dict):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "mrtr_continuation must be an object")
        initial_cont = parse_mrtr_continuation(entry["name"], raw_cont)
    write = entry["class"] == ToolClass.WRITE
    timeout = server.call_timeout_seconds or ctx.call_timeout
    issued = False
    shaped: dict[str, Any] | None = None
    try:
        async with connect(ctx.home, for_caller(ctx.home, server, ctx.workspace, tool), ctx.mode, **options) as live:
            await check_live_digest(
                ctx.home,
                live.session,
                server,
                live.instructions,
                digest,
                discover_result=live.discover_result,
            )
            issued = True
            try:
                result_payload = await call_with_mrtr(
                    live,
                    ctx.home,
                    ctx.workspace,
                    server,
                    entry,
                    arguments,
                    timeout,
                    meta,
                    write=write,
                    decision_fn=ctx.mrtr_decision,
                    tranche_cap_usd_micros=ctx.tranche_cap_usd_micros,
                    expected_operation_digest=expected_op_digest,
                    expected_revision=expected_rev,
                    initial_continuation=initial_cont,
                )
            except McpRefusal:
                raise
            except BaseException as error:
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
                raise translate(error, live.auth, Stage.CALL, write=write) from None
            shaped = _attach_events(result_payload, live.events.drain(), live.events.dropped)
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
    check_read_text(server, "resource_read", ToolClass.READ, {"uri": uri})
    admit_notebook_read(ctx.home, server, ctx.workspace)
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
    check_read_text(server, "prompt_get", ToolClass.READ, {"name": name, "arguments": arguments})
    admit_notebook_read(ctx.home, server, ctx.workspace)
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


def _require_subscription_writer(ctx: Context) -> None:
    if ctx.workspace.role == "sideagent":
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "side agents have read-only MCP access")


async def op_events_ack(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Acknowledge durably journaled SEP-3415 events and commit the staged cursor."""
    _require_subscription_writer(ctx)
    sub_id = _field(request, "subscription_id", str).strip()
    raw_ids = request.get("event_ids")
    event_ids: list[str] | None = None
    if raw_ids is not None:
        if not isinstance(raw_ids, list) or not all(isinstance(item, str) for item in raw_ids):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'event_ids' must be a list of strings")
        event_ids = list(raw_ids)
    rec, acked = ack_subscription(
        ctx.home, sub_id, event_ids=event_ids, authorize=lambda server: _server(ctx, server)
    )
    return {
        "ok": True,
        "server": rec.server,
        "subscription": rec.public_summary(),
        "acked": acked,
    }


def _subscription_filter(request: dict[str, Any]) -> str | None:
    server_filter = request.get("server")
    if server_filter is not None and not isinstance(server_filter, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'server' must be a string")
    return server_filter


def _subscription_visible(ctx: Context, server: str) -> bool:
    try:
        _server(ctx, server)
    except McpRefusal:
        return False
    return True


async def op_events_subscriptions(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """List only subscriptions whose server the current workspace and role can access."""
    server_filter = _subscription_filter(request)
    if server_filter is not None:
        _server(ctx, server_filter)
    records = SubscriptionStore(ctx.home).list(server=server_filter)
    return {
        "ok": True,
        "subscriptions": [rec.public_summary() for rec in records if _subscription_visible(ctx, rec.server)],
    }


async def op_events_unsubscribe(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Remove a subscription or clear a named server. Only the owner CLI can clear all servers."""
    _require_subscription_writer(ctx)
    store = SubscriptionStore(ctx.home)
    if request.get("all") is True or request.get("subscription_id") == "all":
        server_filter = _subscription_filter(request)
        if ctx.workspace.grants is not None and not (server_filter and server_filter.strip()):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "workspace bulk removal requires a server")
        if server_filter is not None:
            _server(ctx, server_filter)
        removed = store.clear(
            server=server_filter, visible=lambda server: _subscription_visible(ctx, server)
        )
        return {"ok": True, "removed": removed, "all": True}
    sub_id = _field(request, "subscription_id", str).strip()
    removed_one = store.remove(sub_id, authorize=lambda server: _server(ctx, server))
    return {"ok": True, "subscription_id": sub_id, "removed": removed_one}


async def op_discover(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """`2026-07-28` Server Card + `server/discover` (gracefully falls back to `catalog` on `2025-11-25`)."""
    refresh = request.get("refresh", True)
    if type(refresh) is not bool:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request field 'refresh' must be bool")
    _, full, captured, dropped = await _full_catalog_with_events(ctx, {**request, "refresh": refresh})
    return _attach_events(full, captured, dropped)


async def op_task_get(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """`2026-07-28` `tasks/get` via `McpTasksClient` with `(attempt, generation)` fences."""
    server = _server(ctx, _field(request, "server", str))
    return await run_task_get(ctx, server, request, account_label=_connect_options(ctx, request).get("account_label"))


async def op_task_update(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """`2026-07-28` `tasks/update` via `McpTasksClient` (returns `in_doubt=True` on timeout)."""
    server = _server(ctx, _field(request, "server", str))
    return await run_task_update(ctx, server, request, account_label=_connect_options(ctx, request).get("account_label"))


async def op_task_cancel(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """`2026-07-28` `tasks/cancel` via `McpTasksClient` (returns `in_doubt=True` on timeout)."""
    server = _server(ctx, _field(request, "server", str))
    return await run_task_cancel(ctx, server, request, account_label=_connect_options(ctx, request).get("account_label"))


async def op_task_result(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Explicitly refuse superseded `tasks/result` through `McpTasksClient.call_raw`."""
    server = _server(ctx, _field(request, "server", str))
    return await run_task_result(ctx, server, request, account_label=_connect_options(ctx, request).get("account_label"))


async def op_app_open(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Open a `ui://` MCP App surface with nonce CSP and per-profile visibility check."""
    server = _server(ctx, _field(request, "server", str))
    return await open_app_surface(ctx, server, request, account_label=_connect_options(ctx, request).get("account_label"))


async def op_app_close(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Drop in-memory state even when server consent has been withdrawn."""
    return close_app_surface(
        ctx, _field(request, "server", str), _field(request, "session_id", str),
        account_label=_connect_options(ctx, request).get("account_label"),
    )


async def op_app_refresh(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Refresh a `ui://` MCP App surface, re-checking per-profile visibility grants."""
    server = _server(ctx, _field(request, "server", str))
    return await refresh_app_surface(ctx, server, request, account_label=_connect_options(ctx, request).get("account_label"))


async def op_app_rpc(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Forward a sandboxed WebView JSON-RPC 2.0 frame (`ui/refresh`, `ui/background_tool/call`, `wake=false`)."""
    server = _server(ctx, _field(request, "server", str))
    return await run_app_rpc(ctx, server, request, account_label=_connect_options(ctx, request).get("account_label"))


async def op_chq_propose(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Build a dry-run redacted CHQ `ContributionPreview` + MRTR confirmation payload."""
    _ = ctx
    return run_chq_propose(request)


async def op_chq_promote(ctx: Context, request: dict[str, Any]) -> dict[str, Any]:
    """Promote a CHQ contribution preview to `public_chq` under human Decision + MRTR gate."""
    return run_chq_promote(ctx, request)


OPS = {
    "catalog": op_catalog,
    "discover": op_discover,
    "search": op_search,
    "describe": op_describe,
    "check": op_check,
    "call": op_call,
    "run": op_run,
    "task_get": op_task_get,
    "task_update": op_task_update,
    "task_cancel": op_task_cancel,
    "task_result": op_task_result,
    "app_open": op_app_open,
    "app_close": op_app_close,
    "app_refresh": op_app_refresh,
    "app_rpc": op_app_rpc,
    "chq_propose": op_chq_propose,
    "chq_promote": op_chq_promote,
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
