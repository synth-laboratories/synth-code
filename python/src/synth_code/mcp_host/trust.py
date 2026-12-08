"""Per-user trust in workspace MCP enablement (`~/.synth-code/mcp/trust.json`).

A repo's committed `synth-code.toml` can name `[mcp.servers.<id>]`, but that alone must not turn
a server on: reads run without a card (MCP_PLAN.md §7.1), so a cloned repo could otherwise point
the agent at the user's signed-in servers. The host serves a server for a workspace only when the
workspace enables it AND this user recorded trust for (workspace realpath, server id, identity),
which `/mcp enable` and `synth-code mcp enable` write. A changed server URL is a new identity and
needs trust again. A missing or unreadable file trusts nothing.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef

TRUST_FILE: Final = "trust.json"
TRUST_FILE_MODE: Final = 0o600
TRUST_VERSION: Final = 1


@dataclass(frozen=True, slots=True, order=True)
class Record:
    workspace: str  # realpath
    server: str
    identity: str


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
        if raw.get("version") != TRUST_VERSION:
            raise ValueError(f"version {raw.get('version')!r}")
        return frozenset(Record(str(r["workspace"]), str(r["server"]), str(r["identity"])) for r in raw["records"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        if repair:
            os.replace(path, path.with_name(f"{TRUST_FILE}.unreadable-{secrets.token_hex(4)}"))
            return frozenset()
        raise McpRefusal(Code.WORKSPACE_UNTRUSTED, Stage.GRANT, f"{path} is unreadable ({error}); re-run `synth-code mcp enable`") from None


def _write(home: Home, kept: frozenset[Record]) -> None:
    home.private_dir(home.root)
    path = _path(home)
    body = json.dumps(
        {"version": TRUST_VERSION, "records": [{"workspace": r.workspace, "server": r.server, "identity": r.identity} for r in sorted(kept)]},
        indent=2,
    )
    tmp = path.with_name(f".{TRUST_FILE}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, TRUST_FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(body + "\n")
    os.replace(tmp, path)


def is_trusted(home: Home, directory: Path, server: ServerDef) -> bool:
    return Record(_workspace(directory), server.id, server.identity) in records(home)


def grant(home: Home, directory: Path, server: ServerDef) -> bool:
    """Trust `server` (at its current identity) in this workspace; False when already trusted."""
    record = Record(_workspace(directory), server.id, server.identity)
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


def check(home: Home, directory: Path | None, server: ServerDef) -> None:
    """The host's guard: a workspace-enabled server is served only with a matching trust record."""
    if directory is None or not is_trusted(home, directory, server):
        where = "this workspace" if directory is None else _workspace(directory)
        raise McpRefusal(
            Code.WORKSPACE_UNTRUSTED, Stage.GRANT,
            f"{where} enables {server.id!r} in synth-code.toml but you have not trusted it; "
            f"run `/mcp enable {server.id}` or `synth-code mcp enable {server.id}` there",
        )
