"""A draft as a notebook page, and what a later record changes in it (SUB-315).

Each block keeps the text the draft gave it. A block whose text differs was edited by a person,
and an update never replaces it. The page also keeps every sentence it was offered, so a sentence
the researcher deleted does not come back.
"""

from __future__ import annotations

import difflib
import json
from collections.abc import Collection, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from .limits import LIMITS
from .notebook_evidence import EvidencePin, EvidenceStore
from .notebook_limited import cut_text
from .notebook_outline import block_metadata
from .notebook_project import Block, NotebookProject, Page, ProjectSnapshot, new_id
from .notebook_workspace import CodeFolder
from .notebook_writeup_against import SUPPORTING
from .notebook_writeup_draft import Draft, HeldBack, ProofLine, Section, Sentence
from .notebook_writeup_evidence import HoldReason
from .notebook_writeup_measure import Measure
from .notebook_writeup_numbers import numbers_in
from .notebook_writeup_record import WriteupError, WriteupErrorCode

__all__ = (
    "NO_NUMBER", "Change", "ChangeKind", "Mark", "changes", "create_page", "marks", "missing_against",
    "page_draft_question", "pin_sources", "update_page", "writeup_page", "writeup_pages",
)

SCHEMA = "synth.writeup.v1"
_KEY = "writeup"
NO_NUMBER = "cited by the entry"


@dataclass(frozen=True, slots=True)
class Mark:
    """What the draft gave one block. ``sentence_id`` is empty on a section heading."""

    block: Block
    sentence_id: str
    section: str
    text: str
    basis: str
    offered: tuple[str, ...] = ()
    question_id: str | None = None
    measure: Measure | None = None
    proof: ProofLine | None = None

    @property
    def edited(self) -> bool:
        return bool(self.sentence_id) and self.block.text != self.text

    @property
    def standing_measure(self) -> Measure | None:
        """The table row of this sentence. A sentence whose numbers a person changed has none."""
        if self.edited and [n.value for n in numbers_in(self.block.text)] != [n.value for n in numbers_in(self.text)]:
            return None
        return self.measure


class ChangeKind(StrEnum):
    CURRENT = "current"
    CHANGED = "changed"
    EVIDENCE_CHANGED = "evidence_changed"
    LEFT_OUT = "left_out"
    GONE = "gone"
    ADDED = "added"


@dataclass(frozen=True, slots=True)
class Change:
    kind: ChangeKind
    sentence_id: str
    block_id: str | None
    edited: bool
    page_text: str
    draft_text: str
    new_text: str
    difference: tuple[tuple[str, str], ...]
    held: HeldBack | None = None


def _mark_metadata(block: Block, **value: object) -> Block:
    data = {**block_metadata(block), _KEY: {"schema": SCHEMA, **value}}
    return replace(block, metadata=json.dumps(data, sort_keys=True, separators=(",", ":")))


def marks(page: Page) -> tuple[Mark, ...]:
    """The blocks of a page that a write-up made. Blocks the researcher added are not among them."""
    found = []
    for block in page.blocks:
        value = block_metadata(block).get(_KEY)
        if not isinstance(value, dict) or value.get("schema") != SCHEMA:
            continue
        found.append(Mark(
            block, str(value.get("id", "")), str(value.get("section", "")), str(value.get("text", "")),
            str(value.get("basis", "")), tuple(str(item) for item in value.get("offered", ())),
            value.get("question") if isinstance(value.get("question"), str) else None,
            None if value.get("measure") is None else Measure.from_wire(value["measure"]),
            None if value.get("proof") is None else ProofLine.from_wire(value["proof"]),
        ))
    return tuple(found)


def writeup_pages(snapshot: ProjectSnapshot) -> tuple[Page, ...]:
    return tuple(page for page in snapshot.pages if marks(page))


def writeup_page(snapshot: ProjectSnapshot, page_id: str) -> Page:
    page = next((page for page in writeup_pages(snapshot) if page.id == page_id), None)
    if page is None:
        raise WriteupError(WriteupErrorCode.PAGE_MISSING, "open", "no write-up has this page identity")
    return page


def page_draft_question(page: Page) -> str | None:
    return next((mark.question_id for mark in marks(page) if mark.offered), None)


def _sentence_block(sentence: Sentence, parent_id: str, block: Block | None = None) -> Block:
    text = sentence.text if block is None else block.text
    base = block or Block(new_id(), text, (), json.dumps({"parent_id": parent_id}))
    shown = {} if sentence.measure is None else {"measure": sentence.measure.wire()}
    if sentence.proof is not None:
        shown["proof"] = asdict(sentence.proof)
    return _mark_metadata(
        replace(base, text=text), id=sentence.id, section=str(sentence.section), text=sentence.text,
        basis=sentence.basis, **shown,
    )


def _heading(section: Section, offered: Sequence[str], question_id: str | None) -> Block:
    value: dict[str, object] = {"section": str(section)}
    if section is Section.QUESTION:
        value |= {"offered": list(offered), "question": question_id}
    return _mark_metadata(Block(new_id(), str(section)), **value)


def create_page(project: NotebookProject | CodeFolder, draft: Draft, revision: str) -> Page:
    """Save the draft as one new page. No existing page changes."""
    snapshot = project.read()
    offered = [sentence.id for sentence in draft.sentences]
    blocks: list[Block] = []
    for section in Section:
        sentences = draft.section(section)
        if not sentences and section is not Section.QUESTION:
            continue
        heading = _heading(section, offered, draft.question_id)
        blocks += [heading, *(_sentence_block(sentence, heading.id) for sentence in sentences)]
    page = Page(new_id(), draft.title, tuple(blocks))
    project.save(revision, title=snapshot.title, pages=(*snapshot.pages, page))
    return page


def pin_sources(project: NotebookProject | CodeFolder, page: Page, draft: Draft) -> tuple[EvidencePin, ...]:
    """Pin each cited file to its block at the digest the record names. Repeating it adds nothing."""
    store = EvidenceStore(project)
    by_sentence = {mark.sentence_id: mark for mark in marks(page) if mark.sentence_id}
    latest = {
        (pin.block_id, pin.source_path): pin for pin in store.pins()
        # A person's contrary pin on this block is never revised into support for it.
        if not pin.withdrawn and pin.relation == SUPPORTING
    }
    for sentence in draft.sentences:
        mark = by_sentence.get(sentence.id)
        # A block that a person reworded, or that waits for an update, keeps the evidence it had.
        if mark is None or mark.block.text != sentence.text:
            continue
        for source in sentence.sources:
            before = latest.get((mark.block.id, source.path))
            if before is not None and before.source_digest == source.sha256 and before.claim == sentence.text:
                continue
            places = [f"{item.number.text}: {item.place}" for item in sentence.numbers
                      if item.fact is not None and item.fact.path in (source.path, "")]
            store.promote(
                mark.block.id, source_path=source.path, locator=cut_text("; ".join(places), LIMITS.notebook_writeup_locator_chars) or NO_NUMBER,
                author="research record", method="read from the research record", outcome=sentence.entry_ids[0],
                kind="experiment", run_id=source.run_id, trial_id=source.trial_id or "",
                expected_source_digest=source.sha256,
                evidence_id=None if before is None else before.evidence_id,
                expected_revision=None if before is None else before.revision,
            )
    ids = {mark.block.id for mark in marks(page)}
    current: dict[str, EvidencePin] = {pin.evidence_id: pin for pin in store.pins()}
    return tuple(pin for pin in current.values() if pin.block_id in ids and not pin.withdrawn)


def difference(before: str, after: str) -> tuple[tuple[str, str], ...]:
    """Word by word: ``same``, ``removed`` and ``added`` runs in reading order."""
    old, new = before.split(), after.split()
    runs: list[tuple[str, str]] = []
    for tag, a, b, c, d in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            runs.append(("same", " ".join(old[a:b])))
            continue
        if a < b:
            runs.append(("removed", " ".join(old[a:b])))
        if c < d:
            runs.append(("added", " ".join(new[c:d])))
    return tuple(runs)


def changes(page: Page, draft: Draft) -> tuple[Change, ...]:
    """Compare the page with a draft composed now. Reading order, then the new sentences."""
    now = {sentence.id: sentence for sentence in draft.sentences}
    held = {item.id: item for item in draft.held}
    found, offered = [], set()
    for mark in marks(page):
        offered.update(mark.offered)
        if not mark.sentence_id:
            continue
        offered.add(mark.sentence_id)
        sentence, left_out = now.get(mark.sentence_id), held.get(mark.sentence_id)
        if sentence is not None and sentence.basis == mark.basis:
            kind = ChangeKind.CURRENT
        elif sentence is not None:
            kind = ChangeKind.EVIDENCE_CHANGED if sentence.text == mark.text else ChangeKind.CHANGED
        else:
            kind = ChangeKind.GONE if left_out is None else ChangeKind.LEFT_OUT
        new_text = "" if sentence is None else sentence.text
        found.append(Change(
            kind, mark.sentence_id, mark.block.id, mark.edited, mark.block.text, mark.text, new_text,
            () if kind is ChangeKind.CURRENT else difference(mark.text, new_text), left_out,
        ))
    found += [
        Change(ChangeKind.ADDED, sentence.id, None, False, "", "", sentence.text, (("added", sentence.text),))
        for sentence in draft.sentences if sentence.id not in offered
    ]
    return tuple(found)


def missing_against(page: Page, draft: Draft, *, offered: bool = False) -> tuple[HeldBack, ...]:
    """Contrary evidence that stands today and is not on this page, or only what was taken off it."""
    present = {mark.sentence_id for mark in marks(page)}
    before = {sentence_id for mark in marks(page) for sentence_id in mark.offered}
    return tuple(
        HeldBack(
            sentence.id, sentence.entry_ids[0], sentence.text, sentence.text, HoldReason.NOT_ON_PAGE, "", False,
            sentence.notebook_block,
        )
        for sentence in draft.sentences
        if sentence.notebook_block is not None and sentence.id not in present
        and (not offered or sentence.id in before)
    )


def _chosen(found: Iterable[Change], accept: Collection[str], keep: Collection[str]) -> dict[str, Change]:
    by_id = {change.sentence_id: change for change in found}
    if not accept and not keep or set(accept) & set(keep) or not {*accept, *keep} <= by_id.keys():
        raise WriteupError(WriteupErrorCode.REQUEST_INVALID, "update", "choose listed sentences, each one way")
    for sentence_id in accept:
        change = by_id[sentence_id]
        if change.edited:
            raise WriteupError(
                WriteupErrorCode.SENTENCE_EDITED, "update", "the researcher changed this sentence; keep it or edit it"
            )
    if any(by_id[sentence_id].kind is ChangeKind.CURRENT for sentence_id in (*accept, *keep)):
        raise WriteupError(WriteupErrorCode.SENTENCE_CURRENT, "update", "a chosen sentence has no change")
    return by_id


def update_page(
    project: NotebookProject | CodeFolder, page_id: str, draft: Draft, revision: str,
    accept: Collection[str], keep: Collection[str],
) -> Page:
    """Take the new text of ``accept``; keep the page's own words of ``keep`` on the new evidence.

    A kept sentence that has lost its evidence stays marked: keeping words does not restore support.
    """
    snapshot = project.read()
    page = writeup_page(snapshot, page_id)
    _chosen(changes(page, draft), accept, keep)
    now = {sentence.id: sentence for sentence in draft.sentences}
    if any(sentence_id not in now for sentence_id in keep):
        raise WriteupError(WriteupErrorCode.REQUEST_INVALID, "update", "a kept sentence has no standing evidence")
    by_block = {mark.block.id: mark for mark in marks(page)}
    blocks: list[Block] = []
    headings: dict[str, str] = {}
    for block in page.blocks:
        mark = by_block.get(block.id)
        if mark is None:
            blocks.append(block)
            continue
        if not mark.sentence_id:
            headings[mark.section] = block.id
            if mark.offered:
                offered = dict.fromkeys((*mark.offered, *accept))
                block = _mark_metadata(
                    block, section=mark.section, offered=list(offered), question=mark.question_id
                )
        elif mark.sentence_id in accept:
            if mark.sentence_id not in now:
                continue
            block = _sentence_block(now[mark.sentence_id], "", replace(block, text=now[mark.sentence_id].text))
        elif mark.sentence_id in keep:
            block = _sentence_block(now[mark.sentence_id], "", block)
        blocks.append(block)
    placed = {mark.sentence_id for mark in by_block.values()}
    for sentence_id in accept:
        if sentence_id not in placed:
            _insert(blocks, headings, now[sentence_id])
    updated = replace(page, blocks=tuple(blocks))
    pages = tuple(updated if item.id == page.id else item for item in snapshot.pages)
    project.save(revision, title=snapshot.title, pages=pages)
    return updated


def _insert(blocks: list[Block], headings: dict[str, str], sentence: Sentence) -> None:
    section = str(sentence.section)
    if section not in headings:
        heading = _heading(sentence.section, (), None)
        if sentence.section is Section.QUESTION:
            blocks.insert(0, heading)
        else:
            blocks.append(heading)
        headings[section] = heading.id
    parent = headings[section]
    last = max(i for i, block in enumerate(blocks)
               if block.id == parent or block_metadata(block).get("parent_id") == parent)
    blocks.insert(last + 1, _sentence_block(sentence, parent))
