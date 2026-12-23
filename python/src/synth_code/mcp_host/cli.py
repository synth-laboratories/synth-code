"""`synth-code mcp add|list|login|logout|tools|remove|enable|disable`: per-user server setup.

Only `login` opens a browser. `enable`/`disable` edit the workspace's `[mcp.servers.<id>]` table and
this user's trust record for it (`trust.py`); the host serves a workspace server only with both.

`parsers` must import nothing from the `mcp` SDK: the CLI builds its parser on installs without the
[synth] extra, and `require_synth_extra("mcp")` refuses typed before `dispatch` runs.
"""

from __future__ import annotations

import json
import re
import sys
import webbrowser
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..cli_refusal import refusal_sentence
from ..edition import BUILD_EDITION, MCP_APPROVALS, McpApprovals
from ..terminal_output import print_text
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef, all_servers, curated, load, remove, save

MAX_ID_CHARS = 64


def parsers(sub) -> None:
    actions = sub.add_subparsers(dest="mcp_action", required=True)
    serve = actions.add_parser("serve", help="Expose the selected Synth Code session over MCP stdio")
    serve.add_argument(
        "--glyph-panel", action="append", default=[], metavar="PANEL_ID=SOCKET",
        help="Bind a selected Glyph Studio panel by ID and absolute control socket path (repeatable)",
    )
    approvals = actions.add_parser("approvals", help="Show or change whether MCP clients may approve what this run's agent asks for "
                                    f"(unless you choose: {MCP_APPROVALS[BUILD_EDITION]})")
    approvals.add_argument("choice", nargs="?", type=McpApprovals, choices=tuple(McpApprovals))
    add = actions.add_parser("add", help="Add a curated server (e.g. linear), a URL, or a stdio server")
    add.add_argument("catalog_id", nargs="?")
    add.add_argument("--url")
    add.add_argument("--stdio", nargs="+", dest="stdio_argv", help="Stdio server command and arguments")
    add.add_argument("--env", action="append", dest="env_map", default=[], help="Host env var name to map into stdio server")
    add.add_argument("--write", action="append", dest="writes", default=[], metavar="FOLDER",
                     help="Let this stdio server change files in FOLDER (repeatable)")
    add.add_argument("--no-sandbox", action="store_true", help="Disable OS sandbox for this stdio server (explicit user opt-out)")
    add.add_argument("--id", dest="server_id", help="Server id (default: derived from the URL host)")
    add.add_argument("--client-id")
    add.add_argument("--callback-port", type=int)
    add.add_argument("--account", help="Default named OAuth account label for this server")
    add.add_argument("--no-auth", action="store_true", help="Connect without OAuth (for public/unauthenticated HTTP MCP servers)")
    actions.add_parser("list", help="List servers and sign-in state")
    login_p = actions.add_parser("login", help="Interactive OAuth sign-in for an HTTP MCP server")
    login_p.add_argument("server_id")
    login_p.add_argument("--account", help="Named account label to sign in / update")
    logout_p = actions.add_parser("logout", help="Remove stored OAuth credentials")
    logout_p.add_argument("server_id")
    logout_p.add_argument("--account", help="Remove only this named account label")
    accounts_p = actions.add_parser("accounts", help="List or switch named OAuth accounts for a server")
    accounts_p.add_argument("server_id")
    accounts_p.add_argument("--use", dest="use_account", help="Switch active account to this label")
    for verb in ("tools", "remove"):
        actions.add_parser(verb).add_argument("server_id")
    events_p = actions.add_parser("events", help="Listen for MCP server notifications")
    events_p.add_argument("server_id")
    events_p.add_argument("--wait-seconds", type=float, default=None, help="Listen window in seconds")
    events_p.add_argument("--max-events", type=int, default=None, help="Maximum events to capture")
    events_p.add_argument(
        "--subscribe", action="append", dest="subscribe_resources", default=[], metavar="URI",
        help="Resource URI to subscribe to before listening (repeatable)",
    )
    ev_list_p = actions.add_parser("events-list", help="List SEP-3415 advertised event types and delivery modes")
    ev_list_p.add_argument("server_id")
    ev_sub_p = actions.add_parser("events-subscribe", help="Subscribe to a SEP-3415 event type (push or poll)")
    ev_sub_p.add_argument("server_id")
    ev_sub_p.add_argument("event_name")
    ev_sub_p.add_argument("--args", dest="event_args", default="{}", help="JSON object of subscription arguments")
    ev_mode = ev_sub_p.add_mutually_exclusive_group()
    ev_mode.add_argument("--push", action="store_true", help="Use push (events/stream) delivery")
    ev_mode.add_argument("--poll", action="store_true", help="Use poll (events/poll) delivery")
    ev_poll_p = actions.add_parser("events-poll", help="Force an immediate SEP-3415 poll for a subscription")
    ev_poll_p.add_argument("subscription_id")
    ev_poll_p.add_argument("--defer-commit", action="store_true", help="Stage events and cursor until explicitly acknowledged")
    ev_watch_p = actions.add_parser("events-watch", help="Watch a SEP-3415 subscription (push/poll with cursor reconnect)")
    ev_watch_p.add_argument("subscription_id")
    ev_watch_p.add_argument("--duration", type=float, default=15.0, help="Watch window in seconds")
    ev_watch_p.add_argument("--max-events", type=int, default=None, help="Stop after N delivered events")
    ev_watch_p.add_argument("--defer-commit", action="store_true", help="Stage events and cursor until explicitly acknowledged")
    ev_ack_p = actions.add_parser("events-ack", help="Acknowledge staged SEP-3415 events and commit cursor")
    ev_ack_p.add_argument("subscription_id")
    ev_ack_p.add_argument("--event-id", action="append", dest="event_ids", default=None, help="Acknowledged event_id (repeatable)")
    ev_subs_p = actions.add_parser("events-subs", help="List persisted SEP-3415 event subscriptions")
    ev_subs_p.add_argument("--server", dest="filter_server", default=None, help="Filter by server id")
    ev_unsub_p = actions.add_parser("events-unsubscribe", help="Remove one SEP-3415 subscription or 'all'")
    ev_unsub_p.add_argument("subscription_id")
    broker_p = actions.add_parser("broker", help="Run the optional long-lived Unix-socket MCP host broker")
    broker_p.add_argument("--socket", dest="broker_socket", type=Path, required=True, help="Private Unix socket path")
    broker_p.add_argument("--idle-seconds", type=float, default=None, help="Idle shutdown timeout in seconds")
    for verb, text in (("enable", "Enable and trust a server in this workspace"), ("disable", "Disable it and drop the trust")):
        action = actions.add_parser(verb, help=text)
        action.add_argument("server_id")
        action.add_argument("--workspace", dest="mcp_workspace", type=Path, default=None, help="Workspace directory (default: the current one)")


def login(
    home: Home,
    server: ServerDef,
    *,
    open_browser: Callable[[str], bool] = webbrowser.open,
    client_id_url: str | None = None,
    cimd_published: Callable[[str], bool] | None = None,
    account_label: str | None = None,
) -> dict[str, Any]:
    """Interactive sign-in, then fetch and pin the catalog with the new token.

    CIMD is offered only when our client-ID document is really published at its URL; before the
    release hosts it, sign-in falls back to DCR instead of failing at the authorization server.
    """
    import anyio

    from .auth import (
        CLIENT_ID_URL,
        Loopback,
        Mode,
        cimd_document_published,
        validate_account_label,
    )
    from .ops import Context, fetch_catalog

    if server.transport == "stdio":
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.AUTH, f"stdio server {server.id!r} does not use OAuth login")
    label = server.account if account_label is None else validate_account_label(account_label)
    client_id_url = client_id_url or CLIENT_ID_URL
    if not (cimd_published or cimd_document_published)(client_id_url):
        client_id_url = None
    loopback = Loopback.bind(server.callback_port)
    try:
        auth_opts: dict[str, Any] = {
            "loopback": loopback,
            "open_browser": open_browser,
            "client_id_url": client_id_url,
            "account_label": label,
        }
        ctx = Context(home, mode=Mode.INTERACTIVE, auth_options=auth_opts)
        catalog = anyio.run(fetch_catalog, ctx, server)
    finally:
        loopback.close()
    out: dict[str, Any] = {
        "ok": True, "server": server.id, "signed_in": True, "tools": len(catalog["tools"]), "digest": catalog["digest"],
    }
    if label is not None:
        out["account"] = label
    return out


def derived_id(url: str) -> str:
    """`https://mcp.linear.app/mcp` -> `linear`: the registrable name, else the whole host, sanitized."""
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "server").lower()
    labels = host.split(".")
    name = labels[-2] if len(labels) >= 2 and not host.replace(".", "").isdigit() else host
    return re.sub(r"[^a-z0-9_-]", "-", name)[:MAX_ID_CHARS]


def _add(home: Home, args: dict[str, Any]) -> dict[str, Any]:
    from . import policy

    stdio_argv = args.get("stdio_argv")
    if stdio_argv:
        server_id = args.get("server_id") or args.get("catalog_id")
        if not server_id:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "stdio server requires --id <server_id>")
        server = ServerDef(
            id=server_id,
            transport="stdio",
            argv=tuple(stdio_argv),
            env_map=tuple(args.get("env_map") or ()),
            sandbox=not bool(args.get("no_sandbox", False)),
            writes=tuple(str(Path(folder).expanduser().absolute()) for folder in args.get("writes") or ()),
        )
        next_step = f"synth-code mcp enable {server.id}"
    elif args.get("url"):
        server_id = args.get("server_id") or args.get("catalog_id") or derived_id(args["url"])
        auth_mode = "none" if args.get("no_auth") else "oauth"
        server = ServerDef(
            server_id,
            args["url"],
            client_id=args.get("client_id"),
            callback_port=args.get("callback_port"),
            account=args.get("account"),
            auth=auth_mode,
        )
        next_step = (
            f"synth-code mcp enable {server.id}"
            if auth_mode == "none"
            else f"synth-code mcp login {server.id} && synth-code mcp enable {server.id}"
        )
    else:
        if not args.get("catalog_id"):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "give a catalog id (linear), --url, or --stdio")
        entry = curated(args["catalog_id"])
        server = ServerDef(
            args.get("server_id") or entry.id, entry.url, catalog=entry.id, scopes=entry.scopes,
            client_id=args.get("client_id"), callback_port=args.get("callback_port"),
            account=args.get("account"),
        )
        next_step = f"synth-code mcp login {server.id} && synth-code mcp enable {server.id}"
    policy.check(home, server)
    path = save(home, server)
    return {"ok": True, "server": server.id, "identity": server.identity, "path": str(path), "next": next_step} | _reach(server)


def _reach(server: ServerDef) -> dict[str, object]:
    """What a local server may change, said where a person adds, lists and trusts it."""
    if server.transport != "stdio":
        return {}
    return {"may_change": ["its own temporary folder", *server.writes] if server.sandbox else ["everything you can"],
            "network": not server.sandbox}


def enablement(home: Home, server: ServerDef, action: str, directory: Path) -> dict[str, Any]:
    """`enable` writes the workspace table (if absent) and this user's trust; `disable` drops both."""
    from ..terminal_mcp import (
        WorkspaceGrants,  # its typed `McpRefused` codes pass through run_cli
    )
    from . import trust

    grants = WorkspaceGrants(directory)
    if action == "enable":
        changed = grants.enable(server.id)
        trusted = trust.grant(home, directory, server)
        return {"ok": True, "server": server.id, "workspace": str(directory), "enabled": changed, "trusted": trusted} | _reach(server)
    changed = grants.disable(server.id)
    return {"ok": True, "server": server.id, "workspace": str(directory), "disabled": changed,
            "untrusted": trust.revoke(home, directory, server.id)}


def dispatch(args: dict[str, Any], home: Home | None = None) -> dict[str, Any]:
    import anyio

    from .auth import FileTokenStorage, has_tokens
    from .ops import (
        Context,
        op_catalog,
        op_events,
        op_events_ack,
        op_events_list,
        op_events_poll,
        op_events_subscribe,
        op_events_subscriptions,
        op_events_unsubscribe,
        op_events_watch,
    )

    home = home or Home()
    action = args["mcp_action"]
    if action == "add":
        return _add(home, args)
    if action == "events-subs":
        return anyio.run(op_events_subscriptions, Context(home), {"server": args.get("filter_server")})
    if action == "events-unsubscribe":
        sub_id = args["subscription_id"]
        req_unsub = {"all": True} if sub_id == "all" else {"subscription_id": sub_id}
        return anyio.run(op_events_unsubscribe, Context(home), req_unsub)
    if action == "events-poll":
        req_p: dict[str, Any] = {"subscription_id": args["subscription_id"]}
        if args.get("defer_commit"):
            req_p["defer_commit"] = True
        return anyio.run(op_events_poll, Context(home), req_p)
    if action == "events-watch":
        req_w: dict[str, Any] = {
            "subscription_id": args["subscription_id"],
            "duration_seconds": args.get("duration", 15.0),
        }
        if args.get("max_events") is not None:
            req_w["max_events"] = args["max_events"]
        if args.get("defer_commit"):
            req_w["defer_commit"] = True
        return anyio.run(op_events_watch, Context(home), req_w)
    if action == "events-ack":
        req_a: dict[str, Any] = {"subscription_id": args["subscription_id"]}
        if args.get("event_ids") is not None:
            req_a["event_ids"] = list(args["event_ids"])
        return anyio.run(op_events_ack, Context(home), req_a)
    if action == "broker":
        import asyncio

        from .broker import serve_broker

        asyncio.run(serve_broker(args["broker_socket"], home=home, idle_timeout=args.get("idle_seconds")))
        return {"ok": True, "socket": str(args["broker_socket"]), "stopped": True}
    if action == "list":
        return {"ok": True, "servers": [
            {"id": s.id, "identity": s.identity, "transport": s.transport, "auth": s.auth, "catalog": s.catalog, "signed_in": s.auth == "none" or has_tokens(home, s)} | _reach(s)
            for s in all_servers(home)
        ]}
    server = load(home, args["server_id"])
    if action == "events-list":
        return anyio.run(op_events_list, Context(home), {"server": server.id})
    if action == "events-subscribe":
        raw_args = args.get("event_args") or "{}"
        try:
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except ValueError as err:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"--args must be valid JSON: {err}") from None
        if not isinstance(parsed_args, dict):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "--args must decode to a JSON object")
        mode = "push" if args.get("push") else "poll" if args.get("poll") else None
        return anyio.run(
            op_events_subscribe,
            Context(home),
            {"server": server.id, "name": args["event_name"], "arguments": parsed_args, "mode": mode},
        )
    if action in ("enable", "disable"):
        return enablement(home, server, action, args.get("mcp_workspace") or args.get("workspace") or Path.cwd())
    if action == "login":
        return login(home, server, account_label=args.get("account"))
    if action == "logout":
        return {"ok": True, "server": server.id, "removed": FileTokenStorage(home, server).clear(args.get("account"))}
    if action == "accounts":
        store = FileTokenStorage(home, server)
        if args.get("use_account"):
            selected = store.select_account(args["use_account"])
            return {"ok": True, "server": server.id, "active": selected}
        return {"ok": True, "server": server.id, "accounts": store.list_accounts()}
    if action == "tools":
        catalog = anyio.run(op_catalog, Context(home), {"server": server.id, "refresh": True})
        return {"ok": True, "server": server.id, "digest": catalog["digest"],
                "tools": [{"name": t["name"], "class": t["class"]} for t in catalog["tools"]]}
    if action == "events":
        req: dict[str, Any] = {"server": server.id}
        if args.get("wait_seconds") is not None:
            req["wait_seconds"] = args["wait_seconds"]
        if args.get("max_events") is not None:
            req["max_events"] = args["max_events"]
        if args.get("subscribe_resources"):
            req["subscribe_resources"] = list(args["subscribe_resources"])
        return anyio.run(op_events, Context(home), req)
    FileTokenStorage(home, server).clear()
    return {"ok": True, "server": server.id, "removed": remove(home, server.id)}


def _print_refusal(payload: Mapping[str, object]) -> None:
    """The typed refusal on a pipe; on a terminal its cause as a sentence."""
    if sys.stdout.isatty() and "--json" not in sys.argv[1:]:
        print_text(refusal_sentence({"code": payload["code"], "detail": payload["cause"]}), file=sys.stderr)
    else:
        print(json.dumps(payload))


def run_cli(args: dict[str, Any]) -> int:
    from ..terminal_mcp import McpRefused

    try:
        result = dispatch(args)
    except McpRefusal as refusal:
        _print_refusal(refusal.payload())
        return 1
    except McpRefused as refused:  # the workspace table edit refused typed
        _print_refusal({"ok": False, "code": refused.code, "stage": refused.stage, "cause": refused.cause, "retryable": False})
        return 1
    print(json.dumps(result, indent=2))
    return 0
