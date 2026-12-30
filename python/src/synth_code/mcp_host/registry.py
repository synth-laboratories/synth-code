"""Server definitions, the curated catalog, the read/write policy and workspace grants.

Layout (per user, MCP_PLAN.md §4.1):
- `~/.synth-code/mcp/servers/<id>.toml`: `id`, `url` (the identity), `transport`, `catalog`,
  `scopes`, optional `client_id` (pre-registered) and `callback_port` (fixed loopback port).
- `~/.synth-code/mcp/credentials/`: see `auth.py`.
- `~/.synth-code/mcp/state/`: catalog pins and result spills.

Workspace enablement and per-role grants live in `<workspace>/synth-code.toml` (README §schema):

    [mcp.servers.linear]
    roles = ["core"]                 # role classes that may use this server
    tools.allow = ["list_issues"]  # absent: every tool; [] none; otherwise exact names
    tools.deny = ["delete_comment"]  # deny always wins
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from ..limits import LIMITS
from ..project_file import ProjectFileRefused, read_text
from .refusal import Code, McpRefusal, Stage

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SERVER_FILE_MODE: Final = 0o600
DIR_MODE: Final = 0o700
RUN_CHARS_MAX: Final = 256


class ToolClass(StrEnum):
    READ = "read"
    WRITE = "write"


@dataclass(frozen=True, slots=True)
class Policy:
    """A vetted read/write table. A tool is a read only if listed as one here; unknown tools are writes."""

    read_prefixes: tuple[str, ...] = ()
    read_names: frozenset[str] = frozenset()
    write_prefixes: tuple[str, ...] = ()
    write_names: frozenset[str] = frozenset()

    def table_class(self, name: str) -> ToolClass:
        if name in self.write_names or name.startswith(self.write_prefixes or ("\0",)):
            return ToolClass.WRITE
        if name in self.read_names or name.startswith(self.read_prefixes or ("\0",)):
            return ToolClass.READ
        return ToolClass.WRITE


def classify(policy: Policy, name: str, annotations: dict[str, Any] | None) -> ToolClass:
    """Read only if our table says read AND the server's annotations don't say destructive.

    `readOnlyHint: false` alone demotes a vetted read, unless the server also says explicitly
    `destructiveHint: false` (Linear's `whoami` does): the spec treats that pair as a
    non-destructive call, and our own vetting already classed the tool as a read.
    """
    if policy.table_class(name) is not ToolClass.READ:
        return ToolClass.WRITE
    notes = annotations or {}
    if notes.get("destructiveHint") is True:
        return ToolClass.WRITE
    if notes.get("readOnlyHint") is False and notes.get("destructiveHint") is not False:
        return ToolClass.WRITE
    return ToolClass.READ


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    id: str
    title: str
    url: str
    scopes: str
    policy: Policy
    always_show: tuple[str, ...] = ()
    transport: str = "streamable_http"
    auth: str = "oauth"
    auth_token_env: str | None = None


SUPPORTED_TRANSPORTS: Final = frozenset({"streamable_http", "stdio"})
SUPPORTED_AUTH_MODES: Final = frozenset({"oauth", "none", "bearer_env"})


def valid_server_url(url: object) -> bool:
    if not isinstance(url, str) or not url.isprintable() or any(ch.isspace() for ch in url):
        return False
    try:
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return False
        if parsed.port == 0 or parsed.netloc.endswith(":") or "\\" in parsed.netloc:
            return False
    except ValueError:
        return False
    return parsed.scheme == "https" or (
        parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
    )


@dataclass(frozen=True, slots=True)
class OpenFiles:
    """The files directly in FOLDER that a sandboxed server may create, change and replace.

    NAMES are whole names. One `*` stands for any part of a name.
    """

    folder: Path
    names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ServerDef:
    id: str
    url: str = ""
    transport: str = "streamable_http"
    catalog: str | None = None
    scopes: str | None = None
    client_id: str | None = None
    callback_port: int | None = None
    argv: tuple[str, ...] = ()
    env_map: tuple[str, ...] = ()
    account: str | None = None
    sandbox: bool = True
    writes: tuple[str, ...] = ()  # folders a sandboxed server may change, besides its own temporary one
    files: OpenFiles | None = None  # only `bundled.for_caller` names these, for one call
    auth: str = "oauth"
    bundled: bool = False  # ships in this package (bundled.py)
    call_timeout_seconds: int | None = None  # a bundled server that needs longer than the usual limit
    auth_token_env: str | None = None

    @property
    def identity(self) -> str:
        if self.bundled:  # the interpreter path moves at every upgrade; the owner's trust should not
            return f"bundled:{self.id}"
        if self.transport == "stdio":
            return "stdio:" + json.dumps(list(self.argv), separators=(",", ":"), ensure_ascii=True)
        return self.url


@dataclass(frozen=True, slots=True)
class Grant:
    roles: tuple[str, ...]
    allow: frozenset[str] | None  # named absence: None = every tool; an empty set = none
    deny: frozenset[str]

    def permits(self, tool: str) -> bool:
        if tool in self.deny:
            return False
        return self.allow is None or tool in self.allow


@dataclass(frozen=True, slots=True)
class Workspace:
    """Named absence: `None` grants means no workspace was given (CLI use): every server, every tool."""

    grants: dict[str, Grant] | None = None
    role: str | None = None
    directory: Path | None = None  # the workspace the grants came from; trust is keyed by its realpath
    run: str | None = None  # the run Core named. None: no run asked (CLI use)
    turn: str | None = None  # the turn Core named, as its provider calls do

    def check_server(self, server_id: str) -> None:
        if self.grants is None:
            return
        grant = self.grants.get(server_id)
        if grant is None:
            raise McpRefusal(Code.SERVER_DISABLED, Stage.GRANT, f"server {server_id!r} is not enabled in this workspace")
        if self.role is not None and self.role not in grant.roles:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"role {self.role!r} has no grant on {server_id!r}")

    def permits(self, server_id: str, tool: str) -> bool:
        if self.grants is None:
            return True
        grant = self.grants.get(server_id)
        return grant is not None and (self.role is None or self.role in grant.roles) and grant.permits(tool)

    def check_tool(self, server_id: str, tool: str) -> None:
        self.check_server(server_id)
        if not self.permits(server_id, tool):
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"tool {tool!r} on {server_id!r} is not granted")


def default_mcp_home() -> Path:
    """Resolve the default MCP host root, honoring `SYNTH_CODE_HOME` when set."""
    explicit = os.environ.get("SYNTH_CODE_HOME")
    if explicit and explicit.strip():
        return Path(explicit).expanduser() / "mcp"
    return Path.home() / ".synth-code" / "mcp"


@dataclass(frozen=True, slots=True)
class Home:
    root: Path = field(default_factory=default_mcp_home)

    @property
    def servers(self) -> Path:
        return self.root / "servers"

    @property
    def credentials(self) -> Path:
        return self.root / "credentials"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def admin_policy(self) -> Path:
        return self.root / "admin_policy.toml"

    def private_dir(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
        if path.is_symlink():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.REGISTRY, "refusing symlink private directory")
        os.chmod(path, DIR_MODE)
        return path


def _policy(raw: dict[str, Any]) -> Policy:
    return Policy(
        read_prefixes=tuple(raw.get("read_prefixes", ())),
        read_names=frozenset(raw.get("read_names", ())),
        write_prefixes=tuple(raw.get("write_prefixes", ())),
        write_names=frozenset(raw.get("write_names", ())),
    )


def _catalog_names() -> str:
    names = (entry.name for entry in resources.files(__package__).joinpath("catalog").iterdir())
    return ", ".join(sorted(name.removesuffix(".toml") for name in names if name.endswith(".toml")))


def curated(catalog_id: str) -> CatalogEntry:
    if not _ID.match(catalog_id):
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"invalid catalog id {catalog_id!r}")
    source = resources.files(__package__).joinpath("catalog", f"{catalog_id}.toml")
    if not source.is_file():
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"no catalog server is named {catalog_id!r} · {_catalog_names()}")
    raw = tomllib.loads(source.read_text(encoding="utf-8"))
    transport = raw.get("transport", "streamable_http")
    if transport not in SUPPORTED_TRANSPORTS:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.REGISTRY, f"catalog {catalog_id!r} has unsupported transport {transport!r}")
    auth = raw.get("auth", "none" if transport == "stdio" else "oauth")
    if auth not in SUPPORTED_AUTH_MODES:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"catalog {catalog_id!r} has unsupported auth {auth!r}")
    return CatalogEntry(
        raw["id"], raw["title"], raw["url"], raw["scopes"], _policy(raw.get("policy", {})),
        tuple(raw.get("always_show", ())),
        transport=transport,
        auth=auth,
        auth_token_env=raw.get("auth_token_env"),
    )


def always_show(server: ServerDef) -> tuple[str, ...]:
    """The curated always-shown tools; a server without a curated entry has none."""
    return curated(server.catalog).always_show if server.catalog else ()


NO_POLICY: Final = Policy()


def policy_for(server: ServerDef) -> Policy:
    """A server without a curated table starts with every tool as a write."""
    return curated(server.catalog).policy if server.catalog else NO_POLICY


def check_auth_binding(server: ServerDef) -> None:
    """Only the curated Hillclimb endpoint can use its dedicated environment binding."""
    if server.auth == "bearer_env":
        if (
            server.catalog == "hillclimb"
            and server.transport == "streamable_http"
            and server.url == curated("hillclimb").url
            and server.auth_token_env == "HILLCLIMB_MCP_TOKEN"
            and server.account is None
        ):
            return
    elif server.auth_token_env is None:
        return
    raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, "invalid server authentication binding")


def _check_id(server_id: str) -> None:
    if not _ID.match(server_id):
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"invalid server id {server_id!r}")


def load(home: Home, server_id: str) -> ServerDef:
    from . import bundled
    from .stdio_sandbox import validate_argv, validate_env_map, validate_writes

    _check_id(server_id)
    if bundled.is_bundled(server_id):
        return bundled.definition(home, server_id)
    path = home.servers / f"{server_id}.toml"
    if not path.is_file():
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"no server {server_id!r}; run `synth-code mcp add`")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    transport = raw.get("transport", "streamable_http")
    if transport not in SUPPORTED_TRANSPORTS:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.REGISTRY, f"unsupported transport {transport!r}")
    sandbox = raw.get("sandbox", True)
    if type(sandbox) is not bool:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"server {server_id!r} field 'sandbox' must be bool")
    account = raw.get("account")
    if account is not None and (not isinstance(account, str) or not account.strip()):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"server {server_id!r} field 'account' must be a non-empty string")
    auth = raw.get("auth", "oauth")
    if not isinstance(auth, str) or auth not in SUPPORTED_AUTH_MODES:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"server {server_id!r} has unsupported auth mode")
    if transport == "stdio":
        raw_argv = raw.get("argv")
        if not isinstance(raw_argv, list):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"stdio server {server_id!r} requires list 'argv'")
        argv = validate_argv(tuple(raw_argv))
        raw_env = raw.get("env_map", [])
        if not isinstance(raw_env, list):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"stdio server {server_id!r} field 'env_map' must be a list")
        env_map = validate_env_map(tuple(raw_env))
        raw_writes = raw.get("writes", [])
        if not isinstance(raw_writes, list):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"stdio server {server_id!r} field 'writes' must be a list")
        writes = validate_writes(tuple(raw_writes))
        url = ""
    else:
        url = raw.get("url", "")
        if not valid_server_url(url):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"server {server_id!r} requires HTTPS or loopback HTTP")
        argv = ()
        env_map = ()
        writes = ()
    server = ServerDef(
        id=server_id,
        url=url,
        transport=transport,
        catalog=raw.get("catalog"),
        scopes=raw.get("scopes"),
        client_id=raw.get("client_id"),
        callback_port=raw.get("callback_port"),
        argv=argv,
        env_map=env_map,
        account=account,
        sandbox=sandbox,
        writes=writes,
        auth=auth,
        auth_token_env=raw.get("auth_token_env"),
    )
    check_auth_binding(server)
    return server


def all_servers(home: Home) -> list[ServerDef]:
    if not home.servers.is_dir():
        return []
    return [load(home, p.stem) for p in sorted(home.servers.glob("*.toml"))]


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (tuple, list)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")
    return '"' + escaped + '"'


def save(home: Home, server: ServerDef) -> Path:
    from . import bundled
    from .stdio_sandbox import validate_argv, validate_env_map, validate_writes

    _check_id(server.id)
    if bundled.is_bundled(server.id):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"server id {server.id!r} ships with Synth Code; choose another")
    if server.transport not in SUPPORTED_TRANSPORTS:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.REGISTRY, f"unsupported transport {server.transport!r}")
    if server.auth not in SUPPORTED_AUTH_MODES:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"unsupported auth mode {server.auth!r}")
    check_auth_binding(server)
    if server.transport == "stdio":
        argv = validate_argv(server.argv)
        env_map = validate_env_map(server.env_map)
        writes = validate_writes(server.writes)
        fields: dict[str, object] = {
            "transport": server.transport,
            "argv": argv,
            "env_map": env_map if env_map else None,
            "catalog": server.catalog,
            "sandbox": server.sandbox if not server.sandbox else None,
            "writes": writes if writes else None,
        }
    else:
        if not valid_server_url(server.url):
            raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, "server URL must be https (or loopback http)")
        fields = {
            "url": server.url,
            "transport": server.transport,
            "catalog": server.catalog,
            "scopes": server.scopes,
            "client_id": server.client_id,
            "callback_port": server.callback_port,
            "account": server.account,
            "auth": server.auth if server.auth != "oauth" else None,
            "auth_token_env": server.auth_token_env,
        }
    home.private_dir(home.servers)
    body = "".join(f"{k} = {_toml_value(v)}\n" for k, v in fields.items() if v is not None)
    path = home.servers / f"{server.id}.toml"
    tmp = home.servers / f".{server.id}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, SERVER_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(body)
        _invalidate_latest(home, server.id)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return path


def remove(home: Home, server_id: str) -> bool:
    _check_id(server_id)
    path = home.servers / f"{server_id}.toml"
    if not path.exists():
        return False
    _invalidate_latest(home, server_id)
    path.unlink()
    return True


def _invalidate_latest(home: Home, server_id: str) -> None:
    # Registry edits apply only to user servers, whose latest pin is version-independent.
    (home.state / "catalogs" / server_id / "latest.json").unlink(missing_ok=True)


def workspace(
    directory: Path | None, role: str | None, run: str | None = None, turn: str | None = None
) -> Workspace:
    if run is not None and not (0 < len(run) <= RUN_CHARS_MAX and run.isprintable()):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "--run must be a run ID")
    if directory is None:
        return Workspace(None, role, run=run, turn=turn)
    if role is None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "--workspace needs --role: grants are per role")
    try:
        text = read_text(directory, "synth-code.toml", limit=LIMITS.context_config_bytes)
    except ProjectFileRefused as error:
        raise McpRefusal(Code.WORKSPACE_CONFIG_REFUSED, Stage.REGISTRY, str(error)) from error
    raw = {} if text is None else tomllib.loads(text)
    servers = raw.get("mcp", {}).get("servers", {})
    if len(servers) > LIMITS.mcp_servers_enabled_max:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, "workspace enables more than mcp_servers_enabled_max servers")
    grants: dict[str, Grant] = {}
    for server_id, entry in servers.items():
        tools = entry.get("tools", {})
        grants[server_id] = Grant(
            roles=tuple(entry.get("roles", ())),
            allow=None if "allow" not in tools else frozenset(tools["allow"]),
            deny=frozenset(tools.get("deny", ())),
        )
    return Workspace(grants, role, directory, run, turn)
