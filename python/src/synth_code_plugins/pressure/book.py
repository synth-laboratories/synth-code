"""Record, list, supersede and retrieve Pressure feedback through the memory API."""

from __future__ import annotations

from dataclasses import dataclass

from synth_code.memory import (
    EntryId,
    ExpectAbsent,
    MemoryEntryInvalid,
    MemoryHome,
    ResolvedEntry,
    WriteReceipt,
    open_store,
)
from synth_code.memory.errors import MemoryStage
from synth_code.memory.journal import ReadSink

from .records import STORE, FeedbackKind, FeedbackScope, PressureRecord, RecordState

__all__ = ["Listed", "PressureBook"]


@dataclass(frozen=True, slots=True)
class Listed:
    resolved: ResolvedEntry
    record: PressureRecord
    state: RecordState
    superseded_by: EntryId | None

    def row(self) -> str:
        commit = "checked-in" if self.resolved.commit is None else str(self.resolved.commit)[:12]
        state = "" if self.state is RecordState.CURRENT else f" · superseded by {self.superseded_by}"
        return (
            f"- {STORE}/{self.resolved.entry.id} · {self.record.kind} · {self.record.title}"
            f" · {self.resolved.scope} @{commit}{state}"
        )


class PressureBook:
    """The `pressure` plugin's only writer. Reads that feed a turn go through `read`."""

    def __init__(self, home: MemoryHome, sink: ReadSink | None = None) -> None:
        self._store = open_store(home, STORE, owner=STORE, sink=sink)

    def record(self, record: PressureRecord, scope: FeedbackScope) -> WriteReceipt:
        return self._store.write(record.entry(), ExpectAbsent(), scope=scope.memory_scope)

    def supersede(self, old: EntryId, record: PressureRecord, scope: FeedbackScope) -> WriteReceipt:
        """Write a new decision that replaces `old`; `old` stays intact and readable."""
        previous = self._store.get(old)
        if previous is None or previous.entry.kind != FeedbackKind.DECISION:
            raise MemoryEntryInvalid(MemoryStage.ENCODE, f"{old} is not a recorded decision")
        if record.kind is not FeedbackKind.DECISION or record.supersedes != old:
            raise MemoryEntryInvalid(MemoryStage.ENCODE, "a superseding record must be a decision naming the old id")
        if old in self._superseded():
            raise MemoryEntryInvalid(MemoryStage.ENCODE, f"{old} is already superseded")
        return self.record(record, scope)

    def list(
        self,
        *,
        kind: FeedbackKind | None = None,
        state: RecordState | None = None,
    ) -> tuple[Listed, ...]:
        """Every winning record, for UI and listing. Not journaled."""
        resolved = self._store.list()
        replaced = self._superseded(resolved)
        rows = tuple(_listed(item, replaced) for item in resolved)
        return tuple(
            row
            for row in rows
            if (kind is None or row.record.kind is kind) and (state is None or row.state is state)
        )

    def readable(self) -> tuple[Listed, ...]:
        """The records of `list` that a turn in this project may show."""
        # A record that is replaced stays so when its successor may not be shown.
        replaced = self._superseded()
        return tuple(_listed(item, replaced) for item in self._store.readable())

    def read(self, entry_id: EntryId) -> PressureRecord:
        """Journaled read of one record for a model turn."""
        return PressureRecord.from_entry(self._store.read(entry_id).entry)

    def _superseded(self, resolved: tuple[ResolvedEntry, ...] | None = None) -> dict[EntryId, EntryId]:
        items = self._store.list() if resolved is None else resolved
        return {
            item.entry.supersedes: item.entry.id
            for item in items
            if item.entry.supersedes is not None
        }


def _listed(item: ResolvedEntry, replaced: dict[EntryId, EntryId]) -> Listed:
    successor = replaced.get(item.entry.id)
    state = RecordState.CURRENT if successor is None else RecordState.SUPERSEDED
    return Listed(item, PressureRecord.from_entry(item.entry), state, successor)
