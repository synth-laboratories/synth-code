"""Pressure's typed feedback records and their mapping onto memory entries."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum

from synth_code.memory import Entry, EntryId, Scope

__all__ = ["FeedbackKind", "FeedbackScope", "PressureRecord", "RecordState", "STORE"]

STORE = "pressure"
_SLUG = re.compile(r"[^a-z0-9]+")


class FeedbackKind(StrEnum):
    MISTAKE = "mistake"
    LEARNING = "learning"
    DESIRE = "desire"
    PAPERCUT = "papercut"
    DECISION = "decision"


class FeedbackScope(StrEnum):
    """Where an agent writes feedback. Checked-in scope is Tanha's, never Pressure's."""

    PROJECT = "project"
    USER = "user"

    @property
    def memory_scope(self) -> Scope:
        return Scope.PROJECT if self is FeedbackScope.PROJECT else Scope.USER


class RecordState(StrEnum):
    CURRENT = "current"
    SUPERSEDED = "superseded"


def record_id(kind: FeedbackKind, title: str, body: str) -> EntryId:
    slug = _SLUG.sub("-", title.lower()).strip("-")[:48].strip("-") or "record"
    digest = hashlib.sha256(f"{kind}\0{title}\0{body}".encode()).hexdigest()[:8]
    return EntryId(f"{kind}-{slug}-{digest}")


@dataclass(frozen=True, slots=True)
class PressureRecord:
    kind: FeedbackKind
    title: str
    body: str
    tags: tuple[str, ...] = ()
    supersedes: EntryId | None = None

    def __post_init__(self) -> None:
        if self.supersedes is not None and self.kind is not FeedbackKind.DECISION:
            raise ValueError("only a decision can supersede another record")

    def entry(self) -> Entry:
        return Entry(
            id=record_id(self.kind, self.title, self.body),
            kind=self.kind.value,
            title=self.title,
            body=self.body,
            tags=self.tags,
            supersedes=self.supersedes,
        )

    @classmethod
    def from_entry(cls, entry: Entry) -> PressureRecord:
        return cls(FeedbackKind(entry.kind), entry.title, entry.body, entry.tags, entry.supersedes)
