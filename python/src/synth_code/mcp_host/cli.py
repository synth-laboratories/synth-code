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
    add = actions.add_parser("add", help="Add a curated server (e.g. linear) or a URL")
    add.add_argument("catalog_id", nargs="?")
    add.add_argument("--url")
    add.add_argument("--id", dest="server_id", help="Server id (default: derived from the URL host)")
    add.add_argument("--client-id")
    add.add_argument("--callback-port", type=int)
    actions.add_parser("list", help="List servers and sign-in state")
    for verb in ("login", "logout", "tools", "remove"):
        actions.add_parser(verb).add_argument("server_id")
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
) -> dict[str, Any]:
    """Interactive sign-in, then fetch and pin the catalog with the new token.

    CIMD is offered only when our client-ID document is really published at its URL; before the
    release hosts it, sign-in falls back to DCR instead of failing at the authorization server.
    """
    import anyio

    from .auth import CLIENT_ID_URL, Loopback, Mode, cimd_document_published
    from .ops import Context, fetch_catalog

    client_id_url = client_id_url or CLIENT_ID_URL
    if not (cimd_published or cimd_document_published)(client_id_url):
        client_id_url = None
    loopback = Loopback.bind(server.callback_port)
    try:
        ctx = Context(home, mode=Mode.INTERACTIVE, auth_options={"loopback": loopback, "open_browser": open_browser, "client_id_url": client_id_url})
        catalog = anyio.run(fetch_catalog, ctx, server)
    finally:
        loopback.close()
    return {"ok": True, "server": server.id, "signed_in": True, "tools": len(catalog["tools"]), "digest": catalog["digest"]}


def derived_id(url: str) -> str:
    """`https://mcp.linear.app/mcp` -> `linear`: the registrable name, else the whole host, sanitized."""
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "server").lower()
    labels = host.split(".")
    name = labels[-2] if len(labels) >= 2 and not host.replace(".", "").isdigit() else host
    return re.sub(r"[^a-z0-9_-]", "-", name)[:MAX_ID_CHARS]


def _add(home: Home, args: dict[str, Any]) -> dict[str, Any]:
    if args.get("url"):
        server_id = args.get("server_id") or args.get("catalog_id") or derived_id(args["url"])
        server = ServerDef(server_id, args["url"], client_id=args.get("client_id"), callback_port=args.get("callback_port"))
    else:
        if not args.get("catalog_id"):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "give a catalog id (linear) or --url")
        entry = curated(args["catalog_id"])
        server = ServerDef(
            args.get("server_id") or entry.id, entry.url, catalog=entry.id, scopes=entry.scopes,
            client_id=args.get("client_id"), callback_port=args.get("callback_port"),
        )
    path = save(home, server)
    return {"ok": True, "server": server.id, "identity": server.identity, "path": str(path), "next": f"synth-code mcp login {server.id}"}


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
    if action == "list":
        return {"ok": True, "servers": [
            {"id": s.id, "identity": s.identity, "catalog": s.catalog, "signed_in": has_tokens(home, s)}
            for s in all_servers(home)
        ]}
    server = load(home, args["server_id"])
    if action in ("enable", "disable"):
        return enablement(home, server, action, args.get("mcp_workspace") or args.get("workspace") or Path.cwd())
    if action == "login":
        return login(home, server)
    if action == "logout":
        return {"ok": True, "server": server.id, "removed": FileTokenStorage(home, server).clear()}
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
