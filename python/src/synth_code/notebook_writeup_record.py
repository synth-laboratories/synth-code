"""The research record a write-up is made from (SUB-315).

A record belongs to the folder a coding run works in, so every client finds it with
``default_record_dir`` of that folder. A record that is absent, a place that is not known and a
record that cannot be read are three answers, never one.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from .credential_files import credential_file
from .limits import LIMITS
from .memory_paths import HOME_ENV, RepoKey
from .research_record import (
    ArtifactIntegrityStatus,
    CitationCheckItem,
    EntryKind,
    EvidenceStatus,
    RecordLifecycleStatus,
    ResearchEntry,
    ResearchRecordError,
    ResearchRecordStore,
    default_record_dir,
)
from .result_walkthrough import CompiledWalkthrough, read_walkthrough

__all__ = ("Record", "RecordEntry", "WriteupError", "WriteupErrorCode", "private_path", "read_record")

# Tags the walk-through compiler adds to every entry, which relate no two entries.
_COMPILER_TAGS = frozenset({"walkthrough", *(f"status-{status}" for status in EvidenceStatus)})
_VERIFIED_AT_ONCE = LIMITS.notebook_writeup_verified_at_once
_PRIVATE_TAG = "private"
_PRIVATE_FOLDERS = frozenset({"private", "secrets", "credentials"})


class WriteupErrorCode(StrEnum):
    RECORD_ABSENT = "writeup_record_absent"
    RECORD_HOME_UNKNOWN = "writeup_record_home_unknown"
    RECORD_UNREADABLE = "writeup_record_unreadable"
    REQUEST_INVALID = "writeup_request_invalid"
    QUESTION_REQUIRED = "writeup_question_required"
    QUESTION_MISSING = "writeup_question_missing"
    NOTHING_TO_WRITE = "writeup_nothing_supported"
    PAGE_MISSING = "writeup_page_missing"
    REVIEW_CHANGED = "writeup_review_changed"
    SENTENCE_EDITED = "writeup_sentence_edited"
    SENTENCE_CURRENT = "writeup_sentence_current"
    EVIDENCE_NOT_PINNED = "writeup_evidence_not_pinned"
    FILE_EDITED = "writeup_file_edited"
    FILE_UNSAFE = "writeup_file_unsafe"
    NOT_READY = "writeup_not_ready"
    AUTHOR_MISSING = "writeup_author_missing"


class WriteupError(ValueError):
    """A refused write-up step: code, stage and cause."""

    def __init__(self, code: WriteupErrorCode, stage: str, cause: str) -> None:
        self.code, self.stage, self.cause = code, stage, cause
        super().__init__(f"{code}: {stage}: {cause}")


def private_path(path: str) -> bool:
    parts = [part.lower() for part in PurePosixPath(path).parts]
    return (
        credential_file(path) is not None
        or any(part.startswith(".") for part in parts)
        or bool(_PRIVATE_FOLDERS.intersection(parts[:-1]))
    )


@dataclass(frozen=True, slots=True)
class RecordEntry:
    """One entry with what the record itself says about it today."""

    entry: ResearchEntry
    check: CitationCheckItem
    walkthrough: CompiledWalkthrough | None

    @property
    def id(self) -> str:
        return self.entry.entry_id

    @property
    def lifecycle(self) -> RecordLifecycleStatus:
        assert self.check.lifecycle_status is not None  # The entry was read from this record.
        return self.check.lifecycle_status

    @property
    def tagged_private(self) -> bool:
        return _PRIVATE_TAG in self.entry.tags

    @property
    def private(self) -> bool:
        """Marked private, or resting on a file that is."""
        return self.tagged_private or any(private_path(cite.artifact_ref) for cite in self.entry.citations)

    @property
    def runs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(cite.run_id for cite in self.entry.citations))

    @property
    def subjects(self) -> frozenset[tuple[str, str]]:
        """What relates two entries: a run, an entity or a tag they share."""
        return frozenset({
            *(("run", run) for run in self.runs),
            *(("entity", name) for name in self.entry.entities),
            *(("tag", tag) for tag in self.entry.tags if tag not in _COMPILER_TAGS),
        })


@dataclass(frozen=True, slots=True)
class Record:
    """Every entry of one folder's record, oldest first, read at one revision."""

    revision: int
    digest: str
    entries: tuple[RecordEntry, ...]

    def questions(self) -> tuple[RecordEntry, ...]:
        return tuple(
            item for item in self.entries
            if item.entry.kind is EntryKind.HYPOTHESIS and item.lifecycle is RecordLifecycleStatus.ACTIVE
        )

    def related(self, question: RecordEntry | None) -> tuple[RecordEntry, ...]:
        """The entries of one line of research. Without a question, that is the whole record."""
        others = tuple(
            item for item in self.entries
            if item.entry.kind is not EntryKind.WITHDRAWAL and (question is None or item.id != question.id)
        )
        if question is None:
            return others
        return tuple(item for item in others if item.subjects & question.subjects)


def _record_dir(root: Path, owner: Path) -> Path:
    # The Mac app starts its helper with the private owner folder as HOME. There the default place
    # is not the terminal's, and an empty folder would read as "no record".
    if not os.environ.get(HOME_ENV) and Path.home() == owner:
        raise WriteupError(
            WriteupErrorCode.RECORD_HOME_UNKNOWN, "locate", f"{HOME_ENV} was not passed to the notebook"
        )
    return default_record_dir(root)


def _checks(store: ResearchRecordStore, ids: Sequence[str], root: Path) -> Mapping[str, CitationCheckItem]:
    found: dict[str, CitationCheckItem] = {}
    for start in range(0, len(ids), _VERIFIED_AT_ONCE):
        report = store.verify_citations(ids[start:start + _VERIFIED_AT_ONCE], artifact_root=root)
        found.update({item.entry_id: item for item in report.items})
    return found


def _document_is_whole(entry: ResearchEntry, check: CitationCheckItem) -> bool:
    """A lost or altered walk-through holds back its own entry and leaves the rest readable."""
    return any(
        item.artifact_ref == entry.walkthrough_document_ref and item.status is ArtifactIntegrityStatus.VERIFIED
        for item in check.artifact_integrity.artifacts
    )


def read_record(root: Path, owner: Path) -> Record:
    """Read the folder's record with the state of every cited file. Nothing is written."""
    place = _record_dir(root, owner)
    if not place.exists() and not place.is_symlink():
        raise WriteupError(WriteupErrorCode.RECORD_ABSENT, "locate", "this folder has no research record")
    store = ResearchRecordStore(place)
    project_id = RepoKey.for_repo(root).value
    try:
        summary = store.summarize(project_id=project_id)
        listed = store.list_entries(project_id=project_id)
        checks = _checks(store, [entry.entry_id for entry in listed], root)
        entries = tuple(
            RecordEntry(
                entry, checks[entry.entry_id],
                read_walkthrough(store, entry_id=entry.entry_id, project_id=project_id).walkthrough
                if _document_is_whole(entry, checks[entry.entry_id]) else None,
            )
            for entry in listed
        )
    except ResearchRecordError as exc:
        raise WriteupError(WriteupErrorCode.RECORD_UNREADABLE, "read", str(exc.code)) from exc
    if not entries:
        raise WriteupError(WriteupErrorCode.RECORD_ABSENT, "read", "the research record has no entries")
    return Record(summary.record_revision, summary.log_sha256, entries)
