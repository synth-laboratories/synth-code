"""The owner grant a host session binds to notebook tools, and the refusals those tools return."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

__all__ = ("NotebookGrantBinding", "NotebookMCPError", "NotebookMCPErrorCode", "require_text")


class NotebookMCPErrorCode(StrEnum):
    UNGRANTED = "notebook_mcp_ungranted"
    REVOKED = "notebook_mcp_grant_revoked"
    DENIED = "notebook_mcp_denied"
    PAUSED = "notebook_mcp_agent_paused"
    STALE = "notebook_mcp_stale"
    INVALID = "notebook_mcp_invalid_input"
    LIMIT = "notebook_mcp_limit_exceeded"
    UNAVAILABLE = "notebook_mcp_target_unavailable"
    CONFLICT = "notebook_mcp_conflict"
    REWRITE = "notebook_mcp_rewrite_refused"


class NotebookMCPError(ValueError):
    """Typed fail-closed refusal raised by scoped notebook MCP tools."""

    def __init__(self, code: NotebookMCPErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class NotebookGrantBinding:
    """Owner-authorized notebook grant bound by the trusted host session."""

    project_root: Path
    owner: Path
    grant_id: str
    agent_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.project_root, Path) or not isinstance(self.owner, Path):
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "project_root and owner must be Paths")
        if not self.project_root.is_absolute() or not self.owner.is_absolute():
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "project_root and owner must be absolute")
        require_text(self.grant_id, "grant_id", maximum=256)
        require_text(self.agent_id, "agent_id", maximum=256)
        try:
            resolved_root = self.project_root.resolve(strict=True)
            resolved_owner = self.owner.resolve(strict=True)
        except OSError as exc:
            raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, "project or owner unavailable") from exc
        if resolved_root != self.project_root or resolved_owner != self.owner:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "project_root and owner must be canonical")
        if resolved_owner.is_relative_to(resolved_root) or resolved_root.is_relative_to(resolved_owner):
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "owner store overlaps project root")
        meta = resolved_owner.lstat()
        if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "owner store requires private 0700 dir")


def require_text(value: object, name: str, *, maximum: int = 16000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, f"invalid {name}")
    return value
