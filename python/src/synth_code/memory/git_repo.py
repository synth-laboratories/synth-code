"""The memory folder as a git repo: one commit per write, under a dedicated identity.

Git runs with the global and system config disabled, so the user's identity, hooks,
signing and aliases never apply. Writers serialise on an flock'd `.git/memory.lock`.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..limits import LIMITS
from .errors import MemoryGitFailed, MemoryLocked, MemoryStage

__all__ = ["AUTHOR_EMAIL", "AUTHOR_NAME", "CommitId", "MemoryRepo"]

AUTHOR_NAME = "Synth Code Memory"
AUTHOR_EMAIL = "memory@synth-code.local"
_LOCK_FILE = "memory.lock"
_LOCK_POLL_SECONDS = 0.05
_GIT_PATH_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT")


@dataclass(frozen=True, slots=True)
class CommitId:
    value: str

    def __str__(self) -> str:
        return self.value


def _git_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _GIT_PATH_ENV if key in os.environ}
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
        "GIT_COMMITTER_NAME": AUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL,
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


@dataclass(frozen=True, slots=True)
class MemoryRepo:
    root: Path

    def _git(self, *args: str, stage: MemoryStage) -> str:
        try:
            done = subprocess.run(
                ["git", "-C", str(self.root), "-c", "core.hooksPath=/dev/null",
                 "-c", "commit.gpgsign=false", *args],
                capture_output=True, text=True, env=_git_env(),
                timeout=LIMITS.memory_git_timeout_seconds, check=False,
            )
        except subprocess.TimeoutExpired:
            raise MemoryGitFailed(stage, f"git {args[0]} timed out") from None
        if done.returncode != 0:
            raise MemoryGitFailed(stage, f"git {args[0]} exited {done.returncode}: {done.stderr.strip()}")
        return done.stdout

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
        done = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            capture_output=True, text=True, env=_git_env(),
            timeout=LIMITS.memory_git_timeout_seconds, check=False,
        )
        out = done.stdout.strip()
        return CommitId(out) if done.returncode == 0 and out else None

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
