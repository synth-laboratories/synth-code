"""Which entries of a research record contradict which (SUB-315).

A caller names them in the typed field ``contradicts``. The log keeps each as one tag, so a record
written before the field existed, and a Synth Code that does not know it, still read the same log.
"""

from __future__ import annotations

from collections.abc import Sequence

from .research_record import (
    EntryKind,
    RecordErrorCode,
    ResearchEntry,
    ResearchRecordError,
    ResearchRecordStore,
    req_slug,
)

__all__ = ("contradicted_by", "contradiction_tags")

_TAG = "contradicts:"


def contradicted_by(entry: ResearchEntry) -> tuple[str, ...]:
    """The entry IDs this entry disproves."""
    return tuple(tag.removeprefix(_TAG) for tag in entry.tags if tag.startswith(_TAG))


def contradiction_tags(
    store: ResearchRecordStore, project_id: str, tags: Sequence[str], contradicts: Sequence[str]
) -> tuple[str, ...]:
    """The tags to store. Each contradicted entry must be a claim of this project.

    A free tag that names one is held to the same rule. Entries are never deleted, so an entry that
    is found here is still there when the new one is appended.
    """
    named = tuple(req_slug(entry_id, "contradicts") for entry_id in contradicts)
    free = tuple(tag.strip().lower() for tag in tags if isinstance(tag, str))
    for entry_id in (*named, *(tag.removeprefix(_TAG) for tag in free if tag.startswith(_TAG))):
        entry = store.get_entry(entry_id)
        if entry is None or entry.project_id != project_id:
            raise ResearchRecordError(RecordErrorCode.ENTRY_NOT_FOUND, f"contradicts:{entry_id}")
        if entry.kind is EntryKind.WITHDRAWAL:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"contradicts_withdrawal:{entry_id}")
    return tuple(dict.fromkeys((*tags, *(_TAG + entry_id for entry_id in named))))
