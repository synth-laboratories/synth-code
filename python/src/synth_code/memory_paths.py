"""Where memory lives: the home repo, its scopes, and the checked-in read path."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from .memory_errors import MemoryEntryInvalid, MemoryStage

if TYPE_CHECKING:
    from .client import Client

__all__ = [
    "CHECKED_IN_DIR",
    "CHECKED_IN_STORE",
    "HOME_ENV",
    "PROJECTS_DIR",
    "MemoryHome",
    "RepoKey",
    "Scope",
    "StoreName",
    "memory_home",
    "session_home",
]

# The Synth Code home override. A location, not a behaviour switch: tests and second
# installs point it at another directory; memory always lives at `<home>/memory`.
HOME_ENV = "SYNTH_CODE_HOME"
_DEFAULT_HOME = Path("~/.synth-code")
_MEMORY_DIR = "memory"
PROJECTS_DIR = "projects"
# Read-only, checked into the project repo by the team: `<repo>/.synth-code/tanha/`.
CHECKED_IN_DIR = Path(".synth-code") / "tanha"
CHECKED_IN_STORE = "tanha"
_REPO_KEY_DIGEST_CHARS = 12
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# Store names reserved by the layout itself.
_RESERVED_STORES = frozenset({PROJECTS_DIR, ".git"})


class Scope(StrEnum):
    """Where an entry was resolved from, lowest precedence first."""

    USER = "user"
    CHECKED_IN = "checked_in"
    PROJECT = "project"


@dataclass(frozen=True, slots=True)
class StoreName:
    """A store subfolder such as `tanha`, `pressure` or `research`; owned by one plugin."""

    value: str

    def __post_init__(self) -> None:
        if not _NAME.match(self.value) or self.value in _RESERVED_STORES:
            raise MemoryEntryInvalid(MemoryStage.RESOLVE, f"invalid store name {self.value!r}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class RepoKey:
    """Stable per-checkout key: `<basename>-<sha256(resolved path)[:12]>`."""

    value: str

    @classmethod
    def for_repo(cls, repo: Path) -> RepoKey:
        resolved = repo.expanduser().resolve()
        digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:_REPO_KEY_DIGEST_CHARS]
        base = re.sub(r"[^a-z0-9_-]+", "-", resolved.name.lower()).strip("-") or "repo"
        return cls(f"{base}-{digest}")


@dataclass(frozen=True, slots=True)
class MemoryHome:
    """The memory git repo root plus the optional project it is opened for."""

    root: Path
    repo: Path | None = None
    # The provider and model of each agent that a turn's reads reach. None: not known, so trusted least.
    routes: tuple[tuple[str, str], ...] | None = None

    @property
    def repo_key(self) -> RepoKey | None:
        return RepoKey.for_repo(self.repo) if self.repo is not None else None

    def store_dir(self, store: StoreName, scope: Scope) -> Path | None:
        """The directory a scope keeps `store` in; None when the scope does not apply."""
        match scope:
            case Scope.USER:
                return self.root / store.value
            case Scope.PROJECT:
                key = self.repo_key
                return None if key is None else self.root / PROJECTS_DIR / key.value / store.value
            case Scope.CHECKED_IN:
                if self.repo is None or store.value != CHECKED_IN_STORE:
                    return None
                return self.repo / CHECKED_IN_DIR

    def writable(self, scope: Scope) -> bool:
        return scope is not Scope.CHECKED_IN


def session_home(client: Client, repo: Path) -> MemoryHome:
    """The memory as the agents of CLIENT's session read it."""
    targets = client.send("snapshot").get("model_targets") or ()
    routes = tuple((str(row["provider"]), str(row["model"])) for row in targets if row.get("provider") and row.get("model"))
    return replace(memory_home(repo), routes=routes or None)


def memory_home(repo: Path | None = None) -> MemoryHome:
    base = os.environ.get(HOME_ENV)
    home = Path(base) if base else _DEFAULT_HOME
    return MemoryHome(home.expanduser() / _MEMORY_DIR, repo)
