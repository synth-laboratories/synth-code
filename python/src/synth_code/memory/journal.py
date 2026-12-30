"""Journaled memory reads: which entry, at which path and commit, influenced a turn."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypedDict

from ..client import Rejected

if TYPE_CHECKING:
    from .store import ResolvedEntry

__all__ = [
    "MEMORY_READ_KIND",
    "MEMORY_READ_OP",
    "MemoryRead",
    "MemoryReadPayload",
    "MemoryReadRefused",
    "ReadLog",
    "ReadSink",
    "journal_reads",
]

# Journal kind for a memory read that fed a turn. Classified in renderer_events.IGNORED_KINDS.
MEMORY_READ_KIND = "memory.read.recorded"
# The daemon op that journals one read (src/memory_read_op.rs).
MEMORY_READ_OP = "memory.read.record"


class MemoryReadPayload(TypedDict):
    store: str
    id: str
    scope: str
    path: str
    # Empty string only for checked-in entries, which are versioned by the project repo.
    commit: str
    sha256: str


@dataclass(frozen=True, slots=True)
class MemoryRead:
    store: str
    id: str
    scope: str
    path: str
    commit: str | None
    # sha256 of the entry file's bytes as read.
    sha256: str

    @classmethod
    def of(cls, resolved: ResolvedEntry) -> MemoryRead:
        return cls(resolved.store.value, resolved.entry.id.value, str(resolved.scope),
                   str(resolved.path), None if resolved.commit is None else str(resolved.commit),
                   hashlib.sha256(Path(resolved.path).read_bytes()).hexdigest())

    @classmethod
    def from_payload(cls, payload: MemoryReadPayload) -> MemoryRead:
        """Rebuild a read a uv-env backend returned; an empty commit is a checked-in entry."""
        return cls(payload["store"], payload["id"], payload["scope"], payload["path"],
                   payload["commit"] or None, payload["sha256"])

    def payload(self) -> MemoryReadPayload:
        return {"store": self.store, "id": self.id, "scope": self.scope,
                "path": self.path, "commit": self.commit or "", "sha256": self.sha256}


class ReadSink(Protocol):
    def record(self, read: MemoryRead) -> None: ...

    def withhold(self, entries: int, origin_unreadable: tuple[str, ...] = ()) -> None:
        """ENTRIES of stricter projects were left out. ORIGIN_UNREADABLE names those whose record cannot be read."""


@dataclass(slots=True)
class ReadLog:
    """In-process sink; the session drains it into `memory.read.recorded` journal facts."""

    reads: list[MemoryRead] = field(default_factory=list)
    withheld: int = 0
    origin_unreadable: tuple[str, ...] = ()

    def record(self, read: MemoryRead) -> None:
        self.reads.append(read)

    def withhold(self, entries: int, origin_unreadable: tuple[str, ...] = ()) -> None:
        self.withheld += entries
        self.origin_unreadable += origin_unreadable

    def drain(self) -> tuple[MemoryRead, ...]:
        out, self.reads = tuple(self.reads), []
        return out


class MemoryReadRefused(Exception):
    """The daemon refused a `memory.read.record` (`invalid_memory_read`, `unknown_run`, ...)."""

    def __init__(self, read: MemoryRead, code: str, cause: Rejected) -> None:
        super().__init__(f"memory.journal: {code}: {read.store}/{read.id}")
        self.read = read
        self.code = code
        self.__cause__ = cause


def journal_reads(client, reads: tuple[MemoryRead, ...], *, plugin: str, turn: str | None = None) -> tuple[int, ...]:
    """Journal each read in `client.run` as `memory.read.recorded`; returns the fact seqs.

    `client` is the session's `synth_code.client.Client` (the pack host's, never a backend's:
    uv-env backends run with a scrubbed environment and hand their reads back to the host).
    """
    seqs: list[int] = []
    for read in reads:
        try:
            receipt = client.send(
                MEMORY_READ_OP, plugin=plugin, store=read.store, id=read.id, scope=read.scope,
                path=read.path, commit=read.commit or None, sha256=read.sha256, turn=turn,
            )
        except Rejected as error:
            refusal = error.refusal
            code = refusal.get("code") if isinstance(refusal, dict) else None
            raise MemoryReadRefused(read, code if isinstance(code, str) else "memory_read_refused", error) from error
        seqs.append(int(receipt["seq"]))
    return tuple(seqs)
