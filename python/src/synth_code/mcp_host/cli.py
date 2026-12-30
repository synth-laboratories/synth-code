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
from ..edition import BUILD_EDITION, MCP_APPROVALS, Feature, McpApprovals, feature_available
from ..redact import redact as synth_redact
from ..terminal_output import print_text
from .bundled import INDEX, MAY_CHANGE, shipped
from .refusal import Code, McpRefusal, Stage, redact, redact_tree
from .registry import Home, ServerDef, all_servers, curated, load, remove, save

MAX_ID_CHARS = 64


def parsers(sub) -> None:
    actions = sub.add_subparsers(dest="mcp_action", required=True)
    results = actions.add_parser("results", help="Read a page of connected tool results from the journal")
    results.add_argument("--limit", type=int, default=40, help="Results per page (1–40)")
    results.add_argument("--before", help="Return older calls using the previous page's next_before")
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
    listing = actions.add_parser("list", help="List servers, their sign-in state, and which are on in this workspace")
    listing.add_argument("--workspace", dest="mcp_workspace", type=Path, default=None, help="Workspace directory (default: the current one)")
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
    if feature_available(Feature.SIDE_AGENTS_MCP):
        app = actions.add_parser("app-open", help="Open one granted ui:// resource in the paired desktop")
        app.add_argument("--socket", dest="broker_socket", type=Path, required=True)
        app.add_argument("--applications-dir", type=Path, required=True)
        app.add_argument("--workspace", dest="mcp_workspace", type=Path, required=True)
        app.add_argument("--role", required=True)
        app.add_argument("--run")
        app.add_argument("--turn")
        app.add_argument("--server", required=True)
        app.add_argument("--profile-id", required=True)
        app.add_argument("--account-label")
        app.add_argument("--uri", required=True)
    disc_p = actions.add_parser("discover", help="Negotiate 2026-07-28 Server Card and server/discover (with 2025-11-25 fallback)")
    disc_p.add_argument("server_id")
    disc_p.add_argument("--account", help="Named account label")
    task_p = actions.add_parser("task", help="Inspect, update, or cancel 2026-07-28 MCP tasks (refuses legacy tasks/result)")
    task_actions = task_p.add_subparsers(dest="task_action", required=True)
    t_get = task_actions.add_parser("get", help="Fetch a task snapshot via tasks/get")
    t_get.add_argument("server_id")
    t_get.add_argument("task_id")
    t_get.add_argument("--attempt", type=int, default=None)
    t_get.add_argument("--generation", type=int, default=None)
    t_get.add_argument("--account", default=None)
    t_upd = task_actions.add_parser("update", help="Send a fenced tasks/update request")
    t_upd.add_argument("server_id")
    t_upd.add_argument("task_id")
    t_upd.add_argument("--attempt", type=int, required=True)
    t_upd.add_argument("--generation", type=int, required=True)
    t_upd.add_argument("--idempotency-key", required=True)
    t_upd.add_argument("--update-json", required=True, help="JSON object payload for tasks/update")
    t_upd.add_argument("--account", default=None)
    t_can = task_actions.add_parser("cancel", help="Send a fenced tasks/cancel request")
    t_can.add_argument("server_id")
    t_can.add_argument("task_id")
    t_can.add_argument("--attempt", type=int, required=True)
    t_can.add_argument("--generation", type=int, required=True)
    t_can.add_argument("--idempotency-key", required=True)
    t_can.add_argument("--reason", required=True)
    t_can.add_argument("--account", default=None)
    t_res = task_actions.add_parser("result", help="Legacy tasks/result (refused fail-closed in MCP 2026-07-28)")
    t_res.add_argument("server_id")
    t_res.add_argument("task_id")
    chq_p = actions.add_parser("chq", help="Dry-run CHQ contribution preview and human-gated public_chq promotion")
    chq_parsers(chq_p)
    for verb, text in (("enable", "Enable and trust a server in this workspace"), ("disable", "Disable it and drop the trust")):
        action = actions.add_parser(verb, help=text)
        action.add_argument("server_id")
        action.add_argument("--workspace", dest="mcp_workspace", type=Path, default=None, help="Workspace directory (default: the current one)")


def chq_parsers(sub) -> None:
    """Subparsers for `synth-code chq ...` and `synth-code mcp chq ...` (imports zero `mcp` SDK modules)."""
    actions = sub.add_subparsers(dest="chq_action", required=True)
    prop = actions.add_parser("propose", help="Build a dry-run redacted CHQ contribution preview and MRTR payload")
    prop.add_argument("--input", dest="chq_input", type=Path, required=True, help="Path to JSON proposal payload")
    prop.add_argument("--request-state", default=None, help="Optional MRTR requestState token")
    prom = actions.add_parser("promote", help="Promote a CHQ preview to public_chq with an explicit human Decision")
    prom.add_argument("--preview", dest="chq_preview", type=Path, required=True, help="Path to preview JSON from `chq propose`")
    prom.add_argument("--decision-id", required=True, help="Durable human decision ID (dec_<ULID>)")
    prom.add_argument("--decided-by", required=True, help="Human decider identifier")
    prom.add_argument("--decided-by-kind", default="human", help="Decider kind (must be 'human' for public_chq)")
    prom.add_argument("--verdict", default="publish", help="Decision verdict (must be 'publish')")
    prom.add_argument("--rationale", required=True, help="Human publication rationale")
    prom.add_argument(
        "--explicit-visibility-promotion",
        action="store_true",
        default=False,
        help="Explicitly authorize promotion to public_chq",
    )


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
    if server.auth != "oauth":
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.AUTH, f"server {server.id!r} does not use OAuth login")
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
            args.get("server_id") or entry.id, entry.url, transport=entry.transport, catalog=entry.id,
            scopes=entry.scopes or None, client_id=args.get("client_id"), callback_port=args.get("callback_port"),
            account=args.get("account"), auth=entry.auth, auth_token_env=entry.auth_token_env,
        )
        next_step = (
            f"synth-code mcp enable {server.id}"
            if entry.auth != "oauth"
            else f"synth-code mcp login {server.id} && synth-code mcp enable {server.id}"
        )
    policy.check(home, server)
    path = save(home, server)
    return {"ok": True, "server": server.id, "identity": server.identity, "path": str(path), "next": next_step} | _reach(server)


def _reach(server: ServerDef) -> dict[str, object]:
    """What a local server may change, said where a person adds, lists and trusts it."""
    if server.transport != "stdio":
        return {}
    if server.bundled:
        return {"may_change": list(MAY_CHANGE[server.id]), "network": not server.sandbox}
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


def _listed(home: Home, directory: Path) -> dict[str, Any]:
    """Every server this person can use, and whether DIRECTORY has it on: enabled there, and trusted by this user."""
    from ..terminal_mcp import WorkspaceGrants
    from . import trust
    from .auth import has_tokens

    enabled = WorkspaceGrants(directory).enabled()
    servers = []
    for s in (*all_servers(home), *shipped(home)):
        # The Index server reads the Synth sign-in, which this list does not open, so it does not say "signed in".
        sign_in = ({"auth": "synth"} if s.bundled and s.id == INDEX
                   else {"auth": s.auth, "signed_in": s.auth == "none" or has_tokens(home, s)})
        servers.append({
            "id": s.id, "identity": s.identity, "transport": s.transport, "catalog": s.catalog, **sign_in,
            "bundled": s.bundled, "on": s.id in enabled and trust.is_trusted(home, directory, s), **_reach(s),
        })
    return {"ok": True, "workspace": str(directory), "servers": servers}


def _directory(args: Mapping[str, Any]) -> Path:
    return args.get("mcp_workspace") or args.get("workspace") or Path.cwd()


def _load_json_file(path: Path, label: str) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"{label} could not be parsed as JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"{label} must decode to a JSON object")
    return raw


def dispatch_chq(args: dict[str, Any], home: Home | None = None) -> dict[str, Any]:
    import anyio

    from .ops import Context, op_chq_promote, op_chq_propose

    resolved_home = home or Home()
    action = args["chq_action"]
    if action == "propose":
        payload = _load_json_file(Path(args["chq_input"]), "--input")
        if args.get("request_state") is not None:
            payload["request_state"] = args["request_state"]
        return anyio.run(op_chq_propose, Context(resolved_home), payload)
    if action == "promote":
        loaded = _load_json_file(Path(args["chq_preview"]), "--preview")
        preview_obj = loaded.get("preview") if isinstance(loaded.get("preview"), dict) else loaded
        req = {
            "preview": preview_obj,
            "explicit_visibility_promotion": bool(args.get("explicit_visibility_promotion", False)),
            "decision": {
                "decision_id": args["decision_id"],
                "verdict": args.get("verdict", "publish"),
                "decided_by_kind": args.get("decided_by_kind", "human"),
                "decided_by_id": args["decided_by"],
                "approved_preview_digest_sha256": str(preview_obj.get("preview_digest_sha256") or ""),
                "approved_bundle_digest_sha256": str(preview_obj.get("bundle_digest_sha256") or ""),
                "rationale": args["rationale"],
            },
        }
        return anyio.run(op_chq_promote, Context(resolved_home), req)
    raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown chq action {action!r}")


def run_chq_cli(args: dict[str, Any], home: Home | None = None) -> int:
    try:
        result = dispatch_chq(args, home=home)
    except McpRefusal as refusal:
        _print_refusal(refusal.payload())
        return 1
    print(json.dumps(redact_tree(result), indent=2))
    return 0


def dispatch(args: dict[str, Any], home: Home | None = None) -> dict[str, Any]:
    import anyio

    from .auth import FileTokenStorage
    from .ops import (
        Context,
        op_catalog,
        op_discover,
        op_events,
        op_events_ack,
        op_events_list,
        op_events_poll,
        op_events_subscribe,
        op_events_subscriptions,
        op_events_unsubscribe,
        op_events_watch,
        op_task_cancel,
        op_task_get,
        op_task_result,
        op_task_update,
    )

    home = home or Home()
    action = args["mcp_action"]
    if action == "app-open":
        from .app_session import run_desktop_session

        return run_desktop_session(args)
    if action == "chq":
        return dispatch_chq(args, home=home)
    if action == "task":
        t_action = args["task_action"]
        server = load(home, args["server_id"])
        req_t: dict[str, Any] = {"server": server.id, "task_id": args["task_id"]}
        if args.get("account") is not None:
            req_t["account"] = args["account"]
        if t_action == "get":
            if args.get("attempt") is not None:
                req_t["expected_attempt"] = args["attempt"]
            if args.get("generation") is not None:
                req_t["expected_generation"] = args["generation"]
            return anyio.run(op_task_get, Context(home), req_t)
        if t_action == "update":
            try:
                upd = json.loads(args["update_json"])
            except ValueError as err:
                raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"--update-json invalid JSON: {err}") from None
            if not isinstance(upd, dict):
                raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "--update-json must be a JSON object")
            req_t.update(
                attempt=args["attempt"],
                generation=args["generation"],
                idempotency_key=args["idempotency_key"],
                update=upd,
            )
            return anyio.run(op_task_update, Context(home), req_t)
        if t_action == "cancel":
            req_t.update(
                attempt=args["attempt"],
                generation=args["generation"],
                idempotency_key=args["idempotency_key"],
                reason=args["reason"],
            )
            return anyio.run(op_task_cancel, Context(home), req_t)
        if t_action == "result":
            return anyio.run(op_task_result, Context(home), req_t)
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"unknown task action {t_action!r}")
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
        return _listed(home, _directory(args))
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
        return enablement(home, server, action, _directory(args))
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
    if action == "discover":
        req_d: dict[str, Any] = {"server": server.id, "refresh": True}
        if args.get("account") is not None:
            req_d["account"] = args["account"]
        return anyio.run(op_discover, Context(home), req_d)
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


def _redact_output(text: str) -> str:
    return synth_redact(redact(text))[0]


def _print_refusal(payload: Mapping[str, object]) -> None:
    """The typed refusal on a pipe; on a terminal its cause as a sentence."""
    safe_cause = _redact_output(str(payload.get("cause", "")))
    safe_payload = dict(payload)
    safe_payload["cause"] = safe_cause
    if sys.stdout.isatty() and "--json" not in sys.argv[1:]:
        print_text(refusal_sentence({"code": safe_payload["code"], "detail": safe_cause}), file=sys.stderr)
    else:
        print(json.dumps(redact_tree(safe_payload)))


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
    except Exception as error:
        if isinstance(error, MemoryError):
            raise
        cause = _redact_output(f"{type(error).__name__}: {error}")[:512]
        _print_refusal(McpRefusal(Code.TRANSPORT_FAILED, Stage.CALL, cause).payload())
        return 1
    print(json.dumps(redact_tree(result), indent=2))
    return 0
