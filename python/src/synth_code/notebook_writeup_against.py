"""What a person pinned against a claim in the notebook (SUB-315).

A coding run files results in the research record. A person marks evidence Contrary or Failed on a
notebook block, and no record entry has to say so. A write-up is made from the record, so it asks
here for the rest. Evidence against a claim is then in the text, or left out with a reason.
"""

from __future__ import annotations

import textwrap
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum

from .limits import LIMITS
from .notebook_evidence import EvidencePin, EvidenceStore
from .notebook_project import NotebookProject
from .notebook_workspace import CodeFolder
from .notebook_writeup_record import RecordEntry

__all__ = ("SUPPORTING", "Against", "PinnedAgainst", "pinned_against", "said_by_record")

SUPPORTING = "supporting"


class Against(StrEnum):
    """The evidence relations that speak against or leave open a claim."""

    CONTRARY = "contrary"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


_LEAD = {
    Against.CONTRARY: "Evidence against",
    Against.FAILED: "Failed attempt on",
    Against.INCONCLUSIVE: "Inconclusive result on",
}


@dataclass(frozen=True, slots=True)
class PinnedAgainst:
    """The latest revision of one contrary or failed pin."""

    id: str
    block_id: str
    relation: Against
    claim: str
    outcome: str
    locator: str
    path: str
    sha256: str
    run_id: str
    trial_id: str | None
    withdrawn: bool
    # Whether its block still says what the evidence speaks against.
    claim_stands: bool
    # The runs and files of every pin on the same block: what the claim is about.
    subjects: frozenset[str]

    @property
    def lead(self) -> str:
        claim = textwrap.shorten(self.claim, LIMITS.notebook_writeup_quoted_claim_chars, placeholder=" …")
        return f"{_LEAD[self.relation]} “{claim}”:"

    def concerns(self, entries: Iterable[RecordEntry]) -> bool:
        """Whether the claim shares a run or a file with one of these entries."""
        return any(
            not self.subjects.isdisjoint({*item.runs, *(cite.artifact_ref for cite in item.entry.citations)})
            for item in entries
        )


def pinned_against(project: NotebookProject | CodeFolder) -> tuple[PinnedAgainst, ...]:
    latest = {pin.evidence_id: pin for pin in EvidenceStore(project).pins()}
    texts = {block.id: block.text for page in project.read().pages for block in page.blocks}
    subjects: dict[str, set[str]] = {}
    for pin in latest.values():
        subjects.setdefault(pin.block_id, set()).update(name for name in (pin.run_id, pin.source_path) if name)
    return tuple(
        _against(pin, texts, frozenset(subjects[pin.block_id]))
        for pin in latest.values() if pin.relation in tuple(Against)
    )


def _against(pin: EvidencePin, texts: dict[str, str], subjects: frozenset[str]) -> PinnedAgainst:
    return PinnedAgainst(
        pin.evidence_id, pin.block_id, Against(pin.relation), pin.claim, pin.outcome, pin.locator,
        pin.source_path, pin.source_digest, pin.run_id, pin.trial_id or None, pin.withdrawn,
        pin.claim in texts.get(pin.block_id, ""), subjects,
    )


def said_by_record(item: PinnedAgainst, entries: Collection[RecordEntry]) -> bool:
    """Whether one of these entries is this very evidence: the pin names it, or it says the same.

    An entry that only cites the same file can speak of something else, and saying a thing twice is
    better than not saying it.
    """
    return any(item.locator == entry.id or _plain(item.outcome) == _plain(entry.entry.claim) for entry in entries)


def _plain(text: str) -> str:
    return " ".join(text.split()).rstrip(".").casefold()
