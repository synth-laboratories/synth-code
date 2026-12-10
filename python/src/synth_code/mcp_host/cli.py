"""`synth-code mcp add|list|login|logout|tools|remove|enable|disable`: per-user server setup.

Only `login` opens a browser. `enable`/`disable` edit the workspace's `[mcp.servers.<id>]` table and
this user's trust record for it (`trust.py`); the host serves a workspace server only with both.

`parsers` must import nothing from the `mcp` SDK: the CLI builds its parser on installs without the
[synth] extra, and `require_synth_extra("mcp")` refuses typed before `dispatch` runs.
"""

from __future__ import annotations

import json
import re
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any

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
    add = actions.add_parser("add", help="Add a curated server (e.g. linear), a URL, or a stdio server")
    add.add_argument("catalog_id", nargs="?")
    add.add_argument("--url")
    add.add_argument("--stdio", nargs="+", dest="stdio_argv", help="Stdio server command and arguments")
    add.add_argument("--env", action="append", dest="env_map", default=[], help="Host env var name to map into stdio server")
    add.add_argument("--no-sandbox", action="store_true", help="Disable OS sandbox for this stdio server (explicit user opt-out)")
    add.add_argument("--id", dest="server_id", help="Server id (default: derived from the URL host)")
    add.add_argument("--client-id")
    add.add_argument("--callback-port", type=int)
    add.add_argument("--account", help="Default named OAuth account label for this server")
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
        )
        next_step = f"synth-code mcp enable {server.id}"
    elif args.get("url"):
        server_id = args.get("server_id") or args.get("catalog_id") or derived_id(args["url"])
        server = ServerDef(
            server_id,
            args["url"],
            client_id=args.get("client_id"),
            callback_port=args.get("callback_port"),
            account=args.get("account"),
        )
        next_step = f"synth-code mcp login {server.id} && synth-code mcp enable {server.id}"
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
    return {"ok": True, "server": server.id, "identity": server.identity, "path": str(path), "next": next_step}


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
        return {"ok": True, "server": server.id, "workspace": str(directory), "enabled": changed, "trusted": trusted}
    changed = grants.disable(server.id)
    return {"ok": True, "server": server.id, "workspace": str(directory), "disabled": changed,
            "untrusted": trust.revoke(home, directory, server.id)}


def dispatch(args: dict[str, Any], home: Home | None = None) -> dict[str, Any]:
    import anyio

    from .auth import FileTokenStorage, has_tokens
    from .ops import Context, op_catalog

    home = home or Home()
    action = args["mcp_action"]
    if action == "add":
        return _add(home, args)
    if action == "broker":
        import asyncio

        from .broker import serve_broker

        asyncio.run(serve_broker(args["broker_socket"], home=home, idle_timeout=args.get("idle_seconds")))
        return {"ok": True, "socket": str(args["broker_socket"]), "stopped": True}
    if action == "list":
        return {"ok": True, "servers": [
            {"id": s.id, "identity": s.identity, "transport": s.transport, "catalog": s.catalog, "signed_in": has_tokens(home, s)}
            for s in all_servers(home)
        ]}
    server = load(home, args["server_id"])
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
    FileTokenStorage(home, server).clear()
    return {"ok": True, "server": server.id, "removed": remove(home, server.id)}


def run_cli(args: dict[str, Any]) -> int:
    from ..terminal_mcp import McpRefused

    try:
        result = dispatch(args)
    except McpRefusal as refusal:
        print(json.dumps(refusal.payload()))
        return 1
    except McpRefused as refused:  # the workspace table edit refused typed
        print(json.dumps({"ok": False, "code": refused.code, "stage": refused.stage, "cause": refused.cause, "retryable": False}))
        return 1
    print(json.dumps(result, indent=2))
    return 0
