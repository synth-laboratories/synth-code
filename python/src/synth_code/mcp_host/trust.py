"""Per-user trust in workspace MCP enablement (`~/.synth-code/mcp/trust.json`).

A repo's committed `synth-code.toml` can name `[mcp.servers.<id>]`, but that alone must not turn
a server on: reads run without a card (MCP_PLAN.md §7.1), so a cloned repo could otherwise point
the agent at the user's signed-in servers. The host serves a server for a workspace only when the
workspace enables it AND this user recorded trust for (workspace realpath, server id, identity),
which `/mcp enable` and `synth-code mcp enable` write. A changed server URL is a new identity and
needs trust again. The record also holds the roles and tools the workspace granted at that moment:
a later edit that grants more asks again, one that grants less does not. A missing or unreadable
file trusts nothing, and neither does a version 1 file, whose records name no roles or tools.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .refusal import Code, McpRefusal, Stage
from .registry import Grant, Home, ServerDef
from .registry import workspace as read_workspace

TRUST_FILE: Final = "trust.json"
TRUST_FILE_MODE: Final = 0o600
TRUST_VERSION: Final = 2
_VERSION_WITHOUT_GRANTS: Final = 1
# A workspace that does not enable the server grants nothing on it.
NOTHING: Final = Grant(roles=(), allow=frozenset(), deny=frozenset())


@dataclass(frozen=True, slots=True)
class Record:
    workspace: str  # realpath
    server: str
    identity: str
    granted: Grant

    def payload(self) -> dict[str, object]:
        allow = self.granted.allow
        return {
            "workspace": self.workspace, "server": self.server, "identity": self.identity,
            "roles": sorted(self.granted.roles), "allow": None if allow is None else sorted(allow),
            "deny": sorted(self.granted.deny),
        }

    @classmethod
    def read(cls, raw: dict) -> Record:
        allow = raw["allow"]
        granted = Grant(roles=_names(raw["roles"]), allow=None if allow is None else frozenset(_names(allow)),
                        deny=frozenset(_names(raw["deny"])))
        return cls(str(raw["workspace"]), str(raw["server"]), str(raw["identity"]), granted)


def _names(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(name, str) for name in raw):
        raise ValueError("a grant must be a list of names")
    return tuple(sorted(raw))


def widens(granted: Grant, trusted: Grant) -> bool:
    """Whether GRANTED opens a role or a tool that TRUSTED did not."""
    if not granted.roles or granted.allow is not None and not granted.allow - granted.deny:
        return False  # nothing is open
    if not set(granted.roles) <= set(trusted.roles):
        return True
    if granted.allow is None:
        return trusted.allow is not None or not trusted.deny <= granted.deny
    return not all(trusted.permits(tool) for tool in granted.allow - granted.deny)


def _path(home: Home) -> Path:
    return home.root / TRUST_FILE


def _workspace(directory: Path) -> str:
    return os.path.realpath(directory)


def records(home: Home, *, repair: bool = False) -> frozenset[Record]:
    """Every trust record. Refuses typed (never a traceback) when the file is not ours to read.

    `repair` (the enable/disable writers only) moves an unreadable file aside to
    `trust.json.unreadable-<hex>` and starts empty, so `mcp enable` is the remedy the refusal names.
    """
    path = _path(home)
    if not path.is_file():
        return frozenset()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("version") == _VERSION_WITHOUT_GRANTS:
            return frozenset()
        if raw.get("version") != TRUST_VERSION:
            raise ValueError(f"version {raw.get('version')!r}")
        return frozenset(map(Record.read, raw["records"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        if repair:
            os.replace(path, path.with_name(f"{TRUST_FILE}.unreadable-{secrets.token_hex(4)}"))
            return frozenset()
        raise McpRefusal(Code.WORKSPACE_UNTRUSTED, Stage.GRANT, f"{path} is unreadable ({error}); re-run `synth-code mcp enable`") from None


def _write(home: Home, kept: frozenset[Record]) -> None:
    home.private_dir(home.root)
    path = _path(home)
    body = json.dumps(
        {"version": TRUST_VERSION, "records": [r.payload() for r in sorted(kept, key=lambda r: (r.workspace, r.server))]},
        indent=2,
    )
    tmp = path.with_name(f".{TRUST_FILE}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, TRUST_FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(body + "\n")
    os.replace(tmp, path)


def workspace_grant(directory: Path, server_id: str) -> Grant:
    """What the workspace's `synth-code.toml` grants on SERVER_ID now, for every role."""
    grants = read_workspace(directory, "core").grants
    return NOTHING if grants is None else grants.get(server_id, NOTHING)


def _record(home: Home, directory: Path, server: ServerDef) -> Record | None:
    named = (_workspace(directory), server.id, server.identity)
    return next((r for r in records(home) if (r.workspace, r.server, r.identity) == named), None)


def is_trusted(home: Home, directory: Path, server: ServerDef, granted: Grant | None = None) -> bool:
    """Whether trust covers GRANTED, or what the workspace file grants now when None."""
    record = _record(home, directory, server)
    if record is None:
        return False
    return not widens(workspace_grant(directory, server.id) if granted is None else granted, record.granted)


def grant(home: Home, directory: Path, server: ServerDef) -> bool:
    """Trust `server` in this workspace, at its identity and with the roles and tools granted now.

    Call it after the workspace enables the server. False when exactly this was already trusted.
    """
    record = Record(_workspace(directory), server.id, server.identity, workspace_grant(directory, server.id))
    current = records(home, repair=True)
    if record in current:
        return False
    stale = {r for r in current if (r.workspace, r.server) == (record.workspace, record.server)}
    _write(home, (current - stale) | {record})
    return True


def revoke(home: Home, directory: Path, server_id: str) -> bool:
    """Drop this workspace's record for `server_id`; needs only the id (the server may be gone)."""
    workspace = _workspace(directory)
    current = records(home, repair=True)
    kept = frozenset(r for r in current if (r.workspace, r.server) != (workspace, server_id))
    if kept == current:
        return False
    _write(home, kept)
    return True


def check(home: Home, directory: Path | None, server: ServerDef, granted: Grant) -> None:
    """The host's guard: a workspace-enabled server is served only while trust covers GRANTED."""
    record = None if directory is None else _record(home, directory, server)
    if record is not None and not widens(granted, record.granted):
        return
    where = "this workspace" if directory is None else _workspace(directory)
    cause = "you have not trusted it" if record is None else "it now grants more roles or tools than you trusted"
    raise McpRefusal(
        Code.WORKSPACE_UNTRUSTED, Stage.GRANT,
        f"{where} enables {server.id!r} in synth-code.toml but {cause}; "
        f"run `/mcp enable {server.id}` or `synth-code mcp enable {server.id}` there",
    )
