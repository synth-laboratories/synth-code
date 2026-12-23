"""Owner-selected Lean project: custody of the folder, and its settings entry."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .notebook_lean_project import LeanProjectError, LeanProjectRefusal, open_project
from .notebook_lean_toolchain import LeanToolchainError
from .notebook_runtime import (
    RuntimeConfigError,
    RuntimeRefusal,
    RuntimeSource,
    _existing_dir,
    _normalize_forbidden,
    load_toolchain_config,
)

__all__ = (
    "LeanProjectState",
    "LeanProjectStatus",
    "describe_lean_project",
    "validate_lean_project",
)


class LeanProjectState(StrEnum):
    NOT_CONFIGURED = "Not configured"
    INVALID = "Invalid path"
    NOT_BUILT = "Not built"
    AVAILABLE = "Available"


@dataclass(frozen=True, slots=True)
class LeanProjectStatus:
    state: LeanProjectState
    configured_path: str | None = None
    lean_toolchain: str | None = None
    error: str | None = None

    def to_json_dict(self) -> dict[str, str | None]:
        configured = self.configured_path is not None
        return {
            "status": str(self.state),
            "source": str(RuntimeSource.OWNER_CONFIG if configured else RuntimeSource.MISSING),
            "path": self.configured_path,
            "configured_path": self.configured_path,
            "lean_toolchain": self.lean_toolchain,
            "error": self.error,
        }


def validate_lean_project(path: Path, *, forbidden_roots: Iterable[Path] = ()) -> Path:
    """Check custody of the selected folder without reading its build."""
    resolved = _existing_dir(
        path,
        RuntimeRefusal.INVALID_TOOLCHAIN,
        "Lean project",
        _normalize_forbidden(forbidden_roots),
    )
    info = resolved.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o002:
        raise RuntimeConfigError(
            RuntimeRefusal.UNSAFE_DIRECTORY,
            "Lean project must belong to the user and not be world-writable",
        )
    return resolved


def describe_lean_project(
    owner: Path, *, forbidden_roots: Iterable[Path] = ()
) -> LeanProjectStatus:
    """Passive settings entry. Neither Lean nor Lake runs."""
    selected = load_toolchain_config(owner).lean_project
    if selected is None:
        return LeanProjectStatus(LeanProjectState.NOT_CONFIGURED)
    try:
        path = validate_lean_project(Path(selected), forbidden_roots=(owner, *forbidden_roots))
        project = open_project(path)
    except (RuntimeConfigError, LeanProjectError, LeanToolchainError) as exc:
        unbuilt = exc.code is LeanProjectRefusal.NOT_BUILT
        state = LeanProjectState.NOT_BUILT if unbuilt else LeanProjectState.INVALID
        return LeanProjectStatus(state, selected, error=str(exc.code))
    return LeanProjectStatus(LeanProjectState.AVAILABLE, selected, project.pin)
