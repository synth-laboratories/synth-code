"""The memory folder as a git repo: one commit per write, under a dedicated identity.

Git runs through :class:`..project_git.OwnRepository`, so the user's identity, hooks, signing and
aliases never apply. Writers serialise on an flock'd `.git/memory.lock`.
"""

from __future__ import annotations

import fcntl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..limits import LIMITS
from ..project_git import GitRefused, OwnRepository
from .errors import MemoryGitFailed, MemoryLocked, MemoryStage

__all__ = ["AUTHOR_EMAIL", "AUTHOR_NAME", "CommitId", "MemoryRepo"]

AUTHOR_NAME = "Synth Code Memory"
AUTHOR_EMAIL = "memory@synth-code.local"
_LOCK_FILE = "memory.lock"
_LOCK_POLL_SECONDS = 0.05
# `rev-parse --verify --quiet` exits 1 when HEAD names a branch without a commit.
_UNBORN = 1


@dataclass(frozen=True, slots=True)
class CommitId:
    value: str

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class MemoryRepo:
    root: Path

    def _run(self, *args: str) -> str:
        repository = OwnRepository(self.root, AUTHOR_NAME, AUTHOR_EMAIL)
        return repository.run(*args, seconds=LIMITS.memory_git_timeout_seconds).decode("utf-8", errors="replace")

    def _git(self, *args: str, stage: MemoryStage) -> str:
        try:
            return self._run(*args)
        except GitRefused as refused:
            raise MemoryGitFailed(stage, str(refused)) from refused

    def ensure(self) -> None:
        if (self.root / ".git").is_dir():
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self._git("init", "--quiet", "--initial-branch=main", stage=MemoryStage.COMMIT)

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.ensure()
        deadline = time.monotonic() + LIMITS.memory_lock_wait_seconds
        with open(self.root / ".git" / _LOCK_FILE, "a") as handle:
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise MemoryLocked(MemoryStage.LOCK, "another writer holds the memory lock") from None
                    time.sleep(_LOCK_POLL_SECONDS)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def head(self) -> CommitId | None:
        """HEAD, or None in a repo with no commits yet (an unborn branch is not a failure)."""
        if not (self.root / ".git").is_dir():
            return None
        try:
            out = self._run("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        except GitRefused as refused:
            if refused.status == _UNBORN:
                return None
            raise MemoryGitFailed(MemoryStage.READ, str(refused)) from refused
        return CommitId(out.strip())

    def last_commit(self, path: Path) -> CommitId | None:
        """The last commit that touched `path`; None when it was never committed."""
        if not (self.root / ".git").is_dir():
            return None
        if self.head() is None:
            return None
        out = self._git("log", "-1", "--format=%H", "--", str(path.relative_to(self.root)),
                        stage=MemoryStage.READ).strip()
        return CommitId(out) if out else None

    def commit(self, paths: tuple[Path, ...], message: str) -> CommitId:
        """Stage `paths` and commit them; the caller holds `locked()`."""
        rel = [str(path.relative_to(self.root)) for path in paths]
        self._git("add", "--", *rel, stage=MemoryStage.COMMIT)
        if not self._git("status", "--porcelain", "--", *rel, stage=MemoryStage.COMMIT).strip():
            head = self.head()
            if head is None:
                raise MemoryGitFailed(MemoryStage.COMMIT, "nothing to commit in an empty memory repo")
            return head
        self._git("commit", "--quiet", "-m", message, "--", *rel, stage=MemoryStage.COMMIT)
        return CommitId(self._git("rev-parse", "HEAD", stage=MemoryStage.COMMIT).strip())
