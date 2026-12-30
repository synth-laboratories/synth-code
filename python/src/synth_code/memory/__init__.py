"""Memory v0.1 core (SYN-6247): a git-backed folder of typed Markdown entries.

See docs/engine-v2/MEMORY_V01_API.md for the contract.
"""

from __future__ import annotations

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
    "session_home",
]

_ENTRY_NAMES = frozenset({"Entry", "EntryId"})
_ERROR_NAMES = frozenset({
    "MemoryAccessDenied",
    "MemoryConflict",
    "MemoryEntryInvalid",
    "MemoryEntryNotFound",
    "MemoryEntryTooLarge",
    "MemoryGitFailed",
    "MemoryLocked",
    "MemoryRefusal",
})
_JOURNAL_NAMES = frozenset({
    "MEMORY_READ_KIND",
    "MEMORY_READ_OP",
    "MemoryRead",
    "MemoryReadRefused",
    "ReadLog",
    "journal_reads",
})
_PATH_NAMES = frozenset({"MemoryHome", "Scope", "memory_home", "session_home"})
_STORE_NAMES = frozenset({
    "ExpectAbsent",
    "ExpectCommit",
    "MemoryStore",
    "ResolvedEntry",
    "WriteReceipt",
    "open_store",
})


def __getattr__(name: str):
    if name in _ENTRY_NAMES:
        from . import entry

        value = getattr(entry, name)
    elif name in _ERROR_NAMES:
        from . import errors

        value = getattr(errors, name)
    elif name in _JOURNAL_NAMES:
        from . import journal

        value = getattr(journal, name)
    elif name in _PATH_NAMES:
        from . import paths

        value = getattr(paths, name)
    elif name in _STORE_NAMES:
        from . import store

        value = getattr(store, name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
