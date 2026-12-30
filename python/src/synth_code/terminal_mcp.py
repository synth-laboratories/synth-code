"""`/mcp` in the owner terminal: configured MCP servers and their actions (SYN-6466).

MCP_PLAN.md §4.5: `/mcp` opens a picker of the servers the user added (`synth-code mcp add`),
each with its sign-in state, its pinned tool count and whether this workspace enables it. The
actions are `login` (curses suspended, the way `/login` runs Synth sign-in), `tools` (the
pinned catalog with each tool's read/write class), `enable`/`disable` for this workspace and
`logout`.

Everything here is local: listing reads the host's server files, token store and latest catalog
pin, and `enable`/`disable` edit the workspace's `synth-code.toml` `[mcp.servers.<id>]` table that
the host enforces (`mcp_host.registry.workspace`) and this user's trust record for it
(`mcp_host.trust`). A table committed in the repo does not turn a server on by itself: the host
also needs the trust record, so the picker shows such a row as "enabled in repo · not trusted" and
`enable` there writes the trust. Only `login` reaches the network, through the
host, with the terminal suspended. The host (`synth_code.mcp_host`) is imported lazily, so this
module loads where the `mcp` SDK is absent and refuses typed instead.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any, Protocol

from .limits import LIMITS
from .project_file import ProjectFileRefused, read_text

__all__ = [
    "ACTIONS",
    "DEFAULT_ROLES",
    "WORKSPACE_CONFIG",
    "AuthState",
    "Host",
    "McpAction",
    "McpPicker",
    "McpRefused",
    "ModuleHost",
    "NotPinned",
    "ServerRow",
    "WorkspaceGrants",
    "login",
    "picker_lines",
    "rows",
    "run",
]

WORKSPACE_CONFIG = "synth-code.toml"
# The role class a TUI enable grants: core. Other roles are granted by editing the table.
DEFAULT_ROLES = ("core",)
# The host's server-id rule (mcp_host.registry._ID): ids are safe as bare TOML keys.
_SERVER_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_TABLE_HEADER = re.compile(r"\s*\[")


class McpAction(StrEnum):
    LOGIN = "login"
    TOOLS = "tools"
    ENABLE = "enable"
    DISABLE = "disable"
    LOGOUT = "logout"


ACTIONS: tuple[McpAction, ...] = tuple(McpAction)


class AuthState(StrEnum):
    SIGNED_IN = "signed in"
    SIGNED_OUT = "signed out"
    SYNTH = "your Synth sign-in"  # /account says whether there is one


class NotPinned(Enum):
    """No catalog has been pinned for the server yet (it was never signed in and listed)."""

    NOT_PINNED = "not pinned"


@dataclass(frozen=True, slots=True)
class ServerRow:
    id: str
    identity: str
    auth: AuthState
    tools: int | NotPinned
    enabled: bool
    trusted: bool = False  # this user trusted the server in this workspace (mcp_host.trust)


class McpRefused(ValueError):
    """A typed `/mcp` refusal. A `ValueError`, so the terminal shows it as the status line."""

    def __init__(self, code: str, stage: str, cause: str) -> None:
        self.code, self.stage, self.cause = code, stage, cause
        super().__init__(cause)


class Host(Protocol):
    """The host operations `/mcp` needs. Answers follow the `synth-code mcp` CLI's JSON."""

    def servers(self) -> list[dict[str, Any]]: ...
    def login(self, server_id: str) -> dict[str, Any]: ...
    def logout(self, server_id: str) -> dict[str, Any]: ...
    def tools(self, server_id: str) -> dict[str, Any]: ...
    def trusted(self, server_id: str, workspace: Path) -> bool: ...
    def trust(self, server_id: str, workspace: Path) -> bool: ...
    def untrust(self, server_id: str, workspace: Path) -> bool: ...


class ModuleHost:
    """The installed `synth_code.mcp_host`, called in process. Imported on first use."""

    def _cli(self):
        try:
            from .mcp_host import cli
        except ModuleNotFoundError as error:
            raise McpRefused("mcp_host_unavailable", "import", f"MCP host is not installed: {error.name}") from error
        return cli

    def _dispatch(self, action: McpAction | str, server_id: str | None = None) -> dict[str, Any]:
        cli = self._cli()
        from .mcp_host.refusal import McpRefusal

        try:
            return cli.dispatch({"mcp_action": str(action), "server_id": server_id})
        except McpRefusal as refusal:
            raise _mapped(refusal) from refusal

    def servers(self) -> list[dict[str, Any]]:
        listed = self._dispatch("list")["servers"]
        from .mcp_host import (  # importable: _dispatch imported the host
            catalog,
            registry,
        )

        home = registry.Home()
        for entry in listed:
            pin = catalog.pinned(home, registry.load(home, entry["id"]), None)
            entry["tools"] = len(pin["tools"]) if pin is not None else None
        return listed

    def login(self, server_id: str) -> dict[str, Any]:
        return self._dispatch(McpAction.LOGIN, server_id)

    def logout(self, server_id: str) -> dict[str, Any]:
        return self._dispatch(McpAction.LOGOUT, server_id)

    def tools(self, server_id: str) -> dict[str, Any]:
        """The latest pinned catalog: no network. A server never listed has no pin."""
        self._cli()
        from .mcp_host import catalog, registry
        from .mcp_host.refusal import McpRefusal

        home = registry.Home()
        try:
            server = registry.load(home, server_id)
        except McpRefusal as refusal:
            raise _mapped(refusal) from refusal
        pin = catalog.pinned(home, server, None)
        if pin is None:
            raise McpRefused("mcp_catalog_not_pinned", "catalog", f"{server_id} has no pinned catalog; run /mcp login {server_id}")
        return {"server": server_id, "tools": [{"name": t["name"], "class": t["class"]} for t in pin["tools"]]}


    def _trust_call(self, step: Callable[..., Any], server_id: str, workspace: Path) -> Any:
        self._cli()
        from .mcp_host import registry
        from .mcp_host.refusal import McpRefusal

        home = registry.Home()
        try:
            return step(home, workspace, registry.load(home, server_id))
        except McpRefusal as refusal:
            raise _mapped(refusal) from refusal

    def trusted(self, server_id: str, workspace: Path) -> bool:
        from .mcp_host import trust  # importable: _trust_call imports the host first

        return self._trust_call(lambda home, ws, server: trust.is_trusted(home, ws, server), server_id, workspace)

    def trust(self, server_id: str, workspace: Path) -> bool:
        self._cli()
        from .mcp_host import trust

        return self._trust_call(trust.grant, server_id, workspace)

    def untrust(self, server_id: str, workspace: Path) -> bool:
        self._cli()
        from .mcp_host import registry, trust
        from .mcp_host.refusal import McpRefusal

        try:  # by id only: the server may never have been added, or was removed
            return trust.revoke(registry.Home(), workspace, server_id)
        except McpRefusal as refusal:
            raise _mapped(refusal) from refusal


def _mapped(refusal) -> McpRefused:
    """The host's typed refusal (`mcp_host.refusal.McpRefusal`) as a `/mcp` refusal."""
    payload = refusal.payload()
    return McpRefused(str(payload["code"]), str(payload["stage"]), str(payload["cause"]))


def _server_id(value: str) -> str:
    if not _SERVER_ID.fullmatch(value):
        raise McpRefused("mcp_server_id_invalid", "request", f"{value!r} is not a server id")
    return value


def _only_removes(server_id: str, before: str, after: str) -> bool:
    """Whether `after` is `before` less one server's table, with every other setting as it was."""
    try:
        left, right = tomllib.loads(before), tomllib.loads(after)
    except tomllib.TOMLDecodeError:
        return False
    del left["mcp"]["servers"][server_id]
    for raw in (left, right):
        # The table's own header also creates `mcp` and `mcp.servers` when no other server does.
        if raw.get("mcp", {}).get("servers") == {}:
            del raw["mcp"]["servers"]
        if raw.get("mcp") == {}:
            del raw["mcp"]
    return left == right


@dataclass(frozen=True, slots=True)
class WorkspaceGrants:
    """The workspace's `[mcp.servers.<id>]` tables, which the host enforces per run.

    Edits are textual and leave every other line of the file as it was. A server enabled some
    other way (an inline table, dotted keys) is not ours to rewrite: disabling it refuses.
    """

    workspace: Path

    @property
    def path(self) -> Path:
        return self.workspace / WORKSPACE_CONFIG

    def _text(self) -> str:
        try:
            return read_text(self.workspace, WORKSPACE_CONFIG, limit=LIMITS.context_config_bytes) or ""
        except ProjectFileRefused as error:
            raise McpRefused("mcp_workspace_config_refused", "workspace", str(error)) from error

    def _servers(self, text: str) -> Mapping[str, Any]:
        try:
            raw = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise McpRefused("mcp_workspace_config_invalid", "workspace", f"{self.path}: {error}") from error
        servers = raw.get("mcp", {}).get("servers", {})
        if not isinstance(servers, Mapping):
            raise McpRefused("mcp_workspace_config_invalid", "workspace", f"{self.path}: mcp.servers is not a table")
        return servers

    def enabled(self) -> frozenset[str]:
        return frozenset(self._servers(self._text()))

    def _write(self, text: str) -> None:
        self._servers(text)  # never write a file the host could not read back
        tmp = self.path.with_name(f".{self.path.name}.mcp.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.path)

    def addition(self, server_id: str, roles: tuple[str, ...] = DEFAULT_ROLES) -> str:
        """The exact text `enable` would append; empty when the server is already enabled."""
        server_id = _server_id(server_id)
        text = self._text()
        if server_id in self._servers(text):
            return ""
        separator = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        listed = ", ".join(f'"{role}"' for role in roles)
        return f"{separator}[mcp.servers.{server_id}]\nroles = [{listed}]\n"

    def enable(self, server_id: str, roles: tuple[str, ...] = DEFAULT_ROLES) -> bool:
        """Grant `roles` the server in this workspace; False when it was already enabled."""
        added = self.addition(server_id, roles)
        if not added:
            return False
        self._write(self._text() + added)
        return True

    def withdraw(self, server_id: str, added: str) -> bool:
        """Undo one `enable`, to the byte. A table edited since is dropped as `disable` drops it."""
        server_id = _server_id(server_id)
        text = self._text()
        if server_id not in self._servers(text):
            return False
        before, found, after = text.partition(added)
        if not found or not _only_removes(server_id, text, before + after):
            return self.disable(server_id)
        self._write(before + after)
        return True

    def disable(self, server_id: str) -> bool:
        """Remove the server's tables from this workspace; False when it was not enabled."""
        server_id = _server_id(server_id)
        text = self._text()
        if server_id not in self._servers(text):
            return False
        own = re.compile(rf"\s*\[mcp\.servers\.{re.escape(server_id)}(\.[^\]]*)?\]\s*(#.*)?")
        kept, skipping = [], False
        for line in text.splitlines(keepends=True):
            if _TABLE_HEADER.match(line):  # any header, `[[array]]` included, ends a table
                skipping = bool(own.fullmatch(line.rstrip("\n")))
            if not skipping:
                kept.append(line)
        result = "".join(kept)
        if server_id in self._servers(result):
            raise McpRefused(
                "mcp_workspace_config_unmanaged", "workspace",
                f"{self.path} enables {server_id} outside a [mcp.servers.{server_id}] table; edit it by hand",
            )
        self._write(result)
        return True


def rows(host: Host, grants: WorkspaceGrants) -> list[ServerRow]:
    enabled = grants.enabled()
    listed = host.servers()
    trusted = {e["id"] for e in listed if e["id"] in enabled and host.trusted(e["id"], grants.workspace)}
    return [
        ServerRow(
            id=entry["id"],
            identity=entry["identity"],
            auth={None: AuthState.SYNTH, True: AuthState.SIGNED_IN, False: AuthState.SIGNED_OUT}[entry.get("signed_in")],
            tools=NotPinned.NOT_PINNED if entry.get("tools") is None else int(entry["tools"]),
            enabled=entry["id"] in enabled,
            trusted=entry["id"] in trusted,
        )
        for entry in listed
    ]


@dataclass(slots=True)
class McpPicker:
    """The `/mcp` picker mode: the servers as last read, a selected row and a selected action."""

    servers: list[ServerRow]
    index: int = 0
    action: int = 0
    approvals: str = ""  # `mcp_answers` in words: what connected programs may answer in this run

    def move(self, delta: int) -> None:
        if self.servers:
            self.index = (self.index + delta) % len(self.servers)

    def show(self, servers: list[ServerRow]) -> None:
        """Another client may have changed the servers: the same server stays selected."""
        chosen = self.servers[self.index].id if self.servers else None
        self.servers = servers
        self.index = next((at for at, row in enumerate(servers) if row.id == chosen), 0)

    def turn(self, delta: int) -> None:
        self.action = (self.action + delta) % len(ACTIONS)

    def choice(self) -> str | None:
        """The command Enter fills the draft with; None with no servers."""
        if not self.servers:
            return None
        return f"/mcp {ACTIONS[self.action]} {self.servers[self.index].id}"


def _tools_label(tools: int | NotPinned) -> str:
    return "tools not pinned" if isinstance(tools, NotPinned) else f"{tools} tools"


def server_access(row: ServerRow) -> str:
    """Registry sign-in, repository configuration and local trust are independent."""
    if not row.enabled:
        return "off here"
    return "enabled here" if row.trusted else "enabled in repo · not trusted"


def server_line(row: ServerRow) -> str:
    return f"{row.id} · {row.auth} · {_tools_label(row.tools)} · {server_access(row)}"


def picker_lines(picker: McpPicker) -> list[str]:
    approvals = picker.approvals.splitlines()
    if not picker.servers:
        return ["MCP · no servers", "  Add one with: synth-code mcp add linear", *approvals, "Esc close"]
    lines = ["MCP servers"]
    for index, row in enumerate(picker.servers):
        marker = "›" if index == picker.index else " "
        lines.append(f"{marker} {server_line(row)}")
        if index == picker.index:
            lines.append(f"      {row.identity}")
    lines += approvals
    lines.append("  ".join(f"[{a}]" if i == picker.action else str(a) for i, a in enumerate(ACTIONS)))
    lines.append(f"↑↓ server · ←→ action · Enter {picker.choice()} · Esc close")
    return lines


def _suspended(step: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run an interactive host step with curses suspended, as `/login` does."""
    from .lent_terminal import lent_terminal

    with lent_terminal():
        return step()


def _tools_text(answer: Mapping[str, Any]) -> str:
    tools = answer["tools"]
    width = max((len(tool["name"]) for tool in tools), default=0)
    body = [f"  {tool['name']:<{width}}  {tool['class']}" for tool in tools]
    return "\n".join([f"MCP · {answer['server']} · {len(tools)} tools (read runs without a card; write asks)", *body])


def run(
    action: str,
    server_id: str,
    host: Host,
    grants: WorkspaceGrants,
    *,
    suspend: Callable[[Callable[[], dict[str, Any]]], dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Run one `/mcp ACTION ID`. Returns (is_overlay, text)."""
    try:
        verb = McpAction(action)
    except ValueError:
        raise McpRefused("mcp_usage", "request", "Usage: /mcp [login|tools|enable|disable|logout ID]") from None
    server_id = _server_id(server_id)
    if verb is McpAction.TOOLS:
        return True, _tools_text(host.tools(server_id))
    if verb is McpAction.ENABLE:
        known = {entry["id"] for entry in host.servers()}
        if server_id not in known:
            raise McpRefused("mcp_server_unknown", "registry", f"no server {server_id!r}; run `synth-code mcp add`")
        changed = grants.enable(server_id)
        # Already in the repo's table is the "enabled in repo · not trusted" case: trust it regardless.
        trusted = host.trust(server_id, grants.workspace)
        state = "enabled" if changed else ("trusted" if trusted else "already enabled")
        return False, f"MCP · {server_id} · {state} in this workspace"
    if verb is McpAction.DISABLE:
        changed = grants.disable(server_id)
        host.untrust(server_id, grants.workspace)
        return False, f"MCP · {server_id} · {'disabled' if changed else 'already off'} in this workspace"
    if verb is McpAction.LOGOUT:
        answer = host.logout(server_id)
        return False, f"MCP · {server_id} · {'signed out' if answer.get('removed') else 'was not signed in'}"
    return False, login(server_id, host, suspend=suspend)


def login(
    server_id: str,
    host: Host,
    *,
    suspend: Callable[[Callable[[], dict[str, Any]]], dict[str, Any]] | None = None,
) -> str:
    """Interactive sign-in with the terminal suspended; also `/login mcp ID`."""
    server_id = _server_id(server_id)
    suspend = suspend or _suspended
    try:
        answer = suspend(lambda: host.login(server_id))
    except KeyboardInterrupt:
        return f"MCP · {server_id} · sign-in canceled"
    return f"MCP · {server_id} · signed in · {answer['tools']} tools"
