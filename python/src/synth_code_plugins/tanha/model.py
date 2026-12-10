"""Tanha entries over the core memory ``Entry``.

The core front matter is a closed key set, so Tanha carries its own fields as reserved
tags: ``version.<n>`` and ``status.adopted`` / ``status.superseded``. The family
(standard, contract, taste) is the store sub-folder and the core ``kind``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from synth_code.memory import Entry, EntryId, ResolvedEntry, Scope

from .errors import TanhaRefusal, TanhaRefusalCode, TanhaStage

__all__ = ["Family", "Revision", "Status", "TanhaEntry", "decode", "encode"]

STORE = "tanha"
_VERSION = "version."
_STATUS = "status."


class Family(StrEnum):
    """The store sub-folder and core kind: ``memory/tanha/<folder>/<id>.md``."""

    STANDARD = "standard"
    CONTRACT = "contract"
    TASTE = "taste"

    @property
    def folder(self) -> str:
        return {Family.STANDARD: "standards", Family.CONTRACT: "contracts", Family.TASTE: "taste"}[self]


class Status(StrEnum):
    ADOPTED = "adopted"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"


@dataclass(frozen=True, slots=True)
class Committed:
    """A revision in the memory git repo."""

    commit: str


@dataclass(frozen=True, slots=True)
class CheckedIn:
    """A checked-in entry: versioned by the project repo, not the memory repo."""


Revision = Committed | CheckedIn


@dataclass(frozen=True, slots=True)
class TanhaEntry:
    id: EntryId
    family: Family
    title: str
    body: str
    version: int
    status: Status
    supersedes: EntryId | None = None

    def __post_init__(self) -> None:
        if self.version < 1:
            raise TanhaRefusal(TanhaRefusalCode.ENTRY_INVALID, TanhaStage.DECODE, "version must be >= 1")


@dataclass(frozen=True, slots=True)
class Resolved:
    """A winning Tanha entry with the scope it came from and its revision."""

    entry: TanhaEntry
    scope: Scope
    revision: Revision


def encode(entry: TanhaEntry) -> Entry:
    tags = (f"{_VERSION}{entry.version}", f"{_STATUS}{entry.status.value}")
    return Entry(entry.id, entry.family.value, entry.title, entry.body, tags, entry.supersedes)


def decode(resolved: ResolvedEntry) -> Resolved:
    raw = resolved.entry
    try:
        family = Family(raw.kind)
    except ValueError:
        raise TanhaRefusal(TanhaRefusalCode.ENTRY_INVALID, TanhaStage.DECODE,
                           f"{raw.id}: unknown family {raw.kind!r}") from None
    versions = [t.removeprefix(_VERSION) for t in raw.tags if t.startswith(_VERSION)]
    statuses = [t.removeprefix(_STATUS) for t in raw.tags if t.startswith(_STATUS)]
    if len(versions) != 1 or not versions[0].isdigit() or len(statuses) != 1:
        raise TanhaRefusal(TanhaRefusalCode.ENTRY_INVALID, TanhaStage.DECODE,
                           f"{raw.id}: needs exactly one version.<n> and one status.<s> tag")
    try:
        status = Status(statuses[0])
    except ValueError:
        raise TanhaRefusal(TanhaRefusalCode.ENTRY_INVALID, TanhaStage.DECODE,
                           f"{raw.id}: unknown status {statuses[0]!r}") from None
    entry = TanhaEntry(raw.id, family, raw.title, raw.body, int(versions[0]), status, raw.supersedes)
    revision: Revision = CheckedIn() if resolved.commit is None else Committed(str(resolved.commit))
    return Resolved(entry, resolved.scope, revision)
