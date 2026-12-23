"""Whether a claim's evidence still stands, and which of its numbers the evidence holds (SUB-315).

Every reason that keeps a claim out of a write-up has its own name, because "the file changed" and
"the file is private" ask different things of the researcher.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .notebook_evidence_source import EvidenceError, EvidenceSources, SourceChanging, SourceMissing
from .notebook_writeup_numbers import Bound, Fact, Reading, Unread, bind, read_facts, single_row
from .notebook_writeup_record import private_path
from .research_record import RecordCitation

__all__ = ("CitedFile", "CitedFiles", "HoldReason", "Source", "hold_numbers", "hold_words", "number_problem")

_REMOTE = ("hc://", "glyph://")


class HoldReason(StrEnum):
    """Why a claim is not in the draft."""

    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"
    CONTRADICTED = "contradicted"
    PRIVATE_SOURCE = "private_source"
    UNTESTED = "untested"
    NO_EVIDENCE = "no_evidence"
    EVIDENCE_NOT_PINNED = "evidence_not_pinned"
    EVIDENCE_NOT_LOCAL = "evidence_not_local"
    EVIDENCE_MISSING = "evidence_missing"
    EVIDENCE_CHANGED = "evidence_changed"
    EVIDENCE_UNREADABLE = "evidence_unreadable"
    EVIDENCE_NOT_TEXT = "evidence_not_text"
    EVIDENCE_MALFORMED = "evidence_malformed"
    EVIDENCE_FORMAT_UNKNOWN = "evidence_format_unknown"
    EVIDENCE_TOO_LARGE = "evidence_too_large"
    EVIDENCE_PARTLY_READ = "evidence_partly_read"
    DOCUMENT_CHANGED = "document_changed"
    NUMBER_NOT_IN_EVIDENCE = "number_not_in_evidence"
    PROOF_OPEN = "proof_open"
    CLAIM_CHANGED = "claim_changed"
    OTHER_SUBJECT = "other_subject"
    NOT_ON_PAGE = "not_on_page"


_WORDS = {
    HoldReason.DOCUMENT_CHANGED: "walk-through changed",
    HoldReason.EVIDENCE_NOT_LOCAL: "evidence not on this Mac",
    HoldReason.EVIDENCE_UNREADABLE: "evidence not readable",
    HoldReason.EVIDENCE_NOT_TEXT: "evidence not UTF-8 text",
    HoldReason.EVIDENCE_TOO_LARGE: "evidence too large to read",
    HoldReason.EVIDENCE_PARTLY_READ: "evidence only partly read",
    HoldReason.PROOF_OPEN: "proof still open",
    HoldReason.CLAIM_CHANGED: "claim changed since",
    HoldReason.OTHER_SUBJECT: "another subject",
    HoldReason.NOT_ON_PAGE: "not on this page",
}


def hold_words(reason: HoldReason) -> str:
    """The reason as every client and the paper print it."""
    return _WORDS.get(reason, str(reason).replace("_", " "))


@dataclass(frozen=True, slots=True)
class Source:
    """One file, at the digest the record pinned, that a sentence rests on."""

    path: str
    sha256: str
    run_id: str
    trial_id: str | None = None


@dataclass(frozen=True, slots=True)
class CitedFile:
    """A source that stands with its facts, or the reason it does not count.

    ``unread`` says that the file stands at its digest and that some of its numbers were not read. A
    sentence without a number may still cite it.
    """

    source: Source | None
    facts: tuple[Fact, ...]
    problem: HoldReason | None
    ref: str
    unread: HoldReason | None = None

    @property
    def numbers_missing(self) -> HoldReason | None:
        """Why a number that was not found in this file may still be in it."""
        return self.problem or self.unread


def _reason(reading: Reading) -> HoldReason | None:
    return None if reading.unread is None else HoldReason(reading.unread.value)


class CitedFiles:
    """Read each cited file once, at the digest its record names."""

    def __init__(self, root: Path) -> None:
        self._sources = EvidenceSources(root)
        self._facts: dict[tuple[str, str], Reading | HoldReason] = {}

    def _read(self, path: str, sha256: str) -> Reading | HoldReason:
        if (path, sha256) not in self._facts:
            try:
                file = self._sources.measure(path)
            except SourceMissing:
                self._facts[path, sha256] = HoldReason.EVIDENCE_MISSING
            except SourceChanging:
                self._facts[path, sha256] = HoldReason.EVIDENCE_CHANGED
            except EvidenceError:
                self._facts[path, sha256] = HoldReason.EVIDENCE_UNREADABLE
            else:
                self._facts[path, sha256] = (
                    HoldReason.EVIDENCE_CHANGED if file.digest != sha256
                    # A file too large to parse still proves its digest.
                    else Reading((), Unread.TOO_LARGE) if file.data is None
                    else read_facts(path, file.data)
                )
        return self._facts[path, sha256]

    def summary(self, path: str, sha256: str) -> tuple[tuple[Fact, ...], HoldReason | None]:
        """What the whole file says, without its single rows, and what kept the reader from the rest."""
        found = self._read(path, sha256)
        if isinstance(found, HoldReason):
            return (), found
        return tuple(fact for fact in found.facts if not single_row(fact)), _reason(found)

    def cited(self, citation: RecordCitation) -> CitedFile:
        ref = citation.artifact_ref
        if ref.startswith(_REMOTE):
            return CitedFile(None, (), HoldReason.EVIDENCE_NOT_LOCAL, ref)
        if private_path(ref):
            return CitedFile(None, (), HoldReason.PRIVATE_SOURCE, ref)
        if citation.artifact_sha256 is None:
            return CitedFile(None, (), HoldReason.EVIDENCE_NOT_PINNED, ref)
        return self.pinned(Source(ref, citation.artifact_sha256, citation.run_id, citation.trial_id))

    def pinned(self, source: Source) -> CitedFile:
        """One file at one digest, whoever named it."""
        if private_path(source.path):
            return CitedFile(None, (), HoldReason.PRIVATE_SOURCE, source.path)
        found = self._read(source.path, source.sha256)
        if isinstance(found, HoldReason):
            return CitedFile(None, (), found, source.path)
        return CitedFile(source, found.facts, None, source.path, _reason(found))

    def all(self, citations: Iterable[RecordCitation]) -> tuple[CitedFile, ...]:
        return tuple(self.cited(citation) for citation in dict.fromkeys(citations))


def number_problem(files: Iterable[CitedFile]) -> tuple[HoldReason, str] | None:
    """The first file that was not read whole. A number not found is no proof of absence beside it."""
    return next(((file.numbers_missing, file.ref) for file in files if file.numbers_missing is not None), None)


def hold_numbers(text: str, facts: Sequence[Fact]) -> tuple[tuple[Bound, ...], str | None]:
    """The bound numbers of a text, and the numbers no cited file holds."""
    bound = bind(text, facts)
    unbound = [item.number.text for item in bound if item.fact is None]
    return bound, ", ".join(unbound) if unbound else None
