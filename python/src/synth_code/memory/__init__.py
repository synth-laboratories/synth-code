"""Memory v0.1 core (SYN-6247): a git-backed folder of typed Markdown entries.

See docs/engine-v2/MEMORY_V01_API.md for the contract.
"""

from __future__ import annotations

from .entry import Entry, EntryId
from .errors import (
    MemoryAccessDenied,
    MemoryConflict,
    MemoryEntryInvalid,
    MemoryEntryNotFound,
    MemoryEntryTooLarge,
    MemoryGitFailed,
    MemoryLocked,
    MemoryRefusal,
)
from .journal import (
    MEMORY_READ_KIND,
    MEMORY_READ_OP,
    MemoryRead,
    MemoryReadRefused,
    ReadLog,
    journal_reads,
)
from .paths import MemoryHome, Scope, memory_home
from .store import (
    ExpectAbsent,
    ExpectCommit,
    MemoryStore,
    ResolvedEntry,
    WriteReceipt,
    open_store,
)

__all__ = [
    "MEMORY_READ_KIND",
    "MEMORY_READ_OP",
    "Entry",
    "EntryId",
    "ExpectAbsent",
    "ExpectCommit",
    "MemoryAccessDenied",
    "MemoryConflict",
    "MemoryEntryInvalid",
    "MemoryEntryNotFound",
    "MemoryEntryTooLarge",
    "MemoryGitFailed",
    "MemoryHome",
    "MemoryLocked",
    "MemoryRead",
    "MemoryReadRefused",
    "MemoryRefusal",
    "MemoryStore",
    "ReadLog",
    "ResolvedEntry",
    "Scope",
    "WriteReceipt",
    "journal_reads",
    "memory_home",
    "open_store",
]
