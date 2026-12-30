"""Typed memory refusals (SYN-6247).

Every refusal carries a stable code, the service (`memory`), the stage that refused and
the cause. Callers branch on the class or on `code`, never on the message text.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "MemoryAccessDenied",
    "MemoryConflict",
    "MemoryEntryInvalid",
    "MemoryEntryNotFound",
    "MemoryEntryTooLarge",
    "MemoryGitFailed",
    "MemoryLocked",
    "MemoryRefusal",
    "MemoryStage",
    "MemoryWithheld",
]

SERVICE = "memory"


class MemoryStage(StrEnum):
    RESOLVE = "resolve"
    GUARD = "guard"
    DECODE = "decode"
    ENCODE = "encode"
    LOCK = "lock"
    COMMIT = "commit"
    READ = "read"
    INDEX = "index"


@dataclass(frozen=True, slots=True)
class _Detail:
    code: str
    stage: MemoryStage
    cause: str


class MemoryRefusal(Exception):
    """Base of every memory refusal; never raised directly."""

    code: str = "memory_refused"

    def __init__(self, stage: MemoryStage, cause: str) -> None:
        super().__init__(f"{SERVICE}.{stage}: {self.code}: {cause}")
        self.stage = stage
        self.cause = cause

    @property
    def service(self) -> str:
        return SERVICE

    def payload(self) -> dict[str, str]:
        return {"code": self.code, "service": SERVICE, "stage": str(self.stage), "cause": self.cause}


class MemoryAccessDenied(MemoryRefusal):
    """A plugin wrote outside its own store, or wrote to a read-only (checked-in) scope."""

    code = "memory_access_denied"


class MemoryConflict(MemoryRefusal):
    """Compare-and-swap failed: the entry changed since the commit the writer read."""

    code = "memory_conflict"

    def __init__(self, stage: MemoryStage, cause: str, *, expected: str | None, actual: str | None) -> None:
        super().__init__(stage, cause)
        self.expected = expected
        self.actual = actual


class MemoryEntryNotFound(MemoryRefusal):
    code = "memory_entry_not_found"


class MemoryEntryInvalid(MemoryRefusal):
    """The file or the requested entry does not satisfy the typed frontmatter contract."""

    code = "memory_entry_invalid"


class MemoryEntryTooLarge(MemoryRefusal):
    code = "memory_entry_too_large"


class MemoryLocked(MemoryRefusal):
    """Another writer held the memory lock past `memory_lock_wait_seconds`."""

    code = "memory_locked"


class MemoryGitFailed(MemoryRefusal):
    """A git command against the memory repo failed or timed out."""

    code = "memory_git_failed"


class MemoryWithheld(MemoryRefusal):
    """The entry comes from a project whose rule does not allow it here."""

    code = "memory_withheld"
