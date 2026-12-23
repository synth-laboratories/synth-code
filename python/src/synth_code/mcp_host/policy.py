"""Admin allow/deny policy for MCP servers, keyed strictly by identity (MCP_PLAN.md §3.3, §5 P4).

Policy file: `<home>/admin_policy.toml` (optional; absent means no admin restriction).

Schema (closed; unknown keys or unreadable/malformed files fail closed):

    allow_identities = ["https://mcp.linear.app/mcp"]  # optional; when present, only listed identities pass ([] denies all)
    deny_identities = ["https://blocked.example/mcp"]  # optional; deny always wins over allow

Server identity is the URL (for `streamable_http`) or canonical `stdio:["cmd",...]` string (for
`stdio`), never the user's mutable server label.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef

__all__ = [
    "ADMIN_POLICY_FILE",
    "AdminPolicy",
    "check",
    "is_allowed",
    "load_policy",
]

ADMIN_POLICY_FILE: Final = "admin_policy.toml"
_ALLOWED_KEYS: Final = frozenset({"allow_identities", "deny_identities"})


@dataclass(frozen=True, slots=True)
class AdminPolicy:
    """Resolved admin allow/deny sets over server identities."""

    allow_identities: frozenset[str] | None = None
    deny_identities: frozenset[str] = frozenset()

    def denial_reason(self, identity: str) -> str | None:
        if identity in self.deny_identities:
            return f"server identity {identity!r} is denied by admin policy"
        if self.allow_identities is not None and identity not in self.allow_identities:
            return f"server identity {identity!r} is not listed in admin policy allow_identities"
        return None


_UNRESTRICTED: Final = AdminPolicy()


def _parse_identities(raw: dict[str, object], key: str, path: Path) -> frozenset[str] | None:
    if key not in raw:
        return None
    value = raw[key]
    if not isinstance(value, list) or not all(isinstance(item, str) and bool(item.strip()) for item in value):
        raise McpRefusal(
            Code.SERVER_DISABLED,
            Stage.GRANT,
            f"admin policy {path.name} field {key!r} must be a list of non-empty identity strings",
        )
    return frozenset(value)


def load_policy(home: Home) -> AdminPolicy:
    """Load `<home>/admin_policy.toml`. Absent -> unrestricted; present & invalid -> fail closed."""
    path = home.root / ADMIN_POLICY_FILE
    if not path.exists() and not path.is_symlink():
        return _UNRESTRICTED
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("must be a regular non-symlink file")
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise McpRefusal(
            Code.SERVER_DISABLED,
            Stage.GRANT,
            f"admin policy {path.name} is unreadable or invalid ({error}); failing closed",
        ) from None
    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        raise McpRefusal(
            Code.SERVER_DISABLED,
            Stage.GRANT,
            f"admin policy {path.name} contains unknown keys: {', '.join(unknown)}",
        )
    allow = _parse_identities(raw, "allow_identities", path)
    deny = _parse_identities(raw, "deny_identities", path) or frozenset()
    return AdminPolicy(allow_identities=allow, deny_identities=deny)


def check(home: Home, server: ServerDef) -> None:
    """Refuse with `mcp_server_disabled` if admin policy blocks `server.identity`."""
    policy = load_policy(home)
    reason = policy.denial_reason(server.identity)
    if reason is not None:
        raise McpRefusal(Code.SERVER_DISABLED, Stage.GRANT, reason)


def is_allowed(home: Home, server: ServerDef) -> bool:
    """Whether admin policy admits `server.identity` (malformed policy still raises fail-closed)."""
    return load_policy(home).denial_reason(server.identity) is None
