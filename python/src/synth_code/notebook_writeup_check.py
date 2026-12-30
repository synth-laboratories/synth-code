"""What would embarrass the researcher once the write-up is out (SUB-315).

Each finding names its sentence, so the researcher can go to it. A check that could not run is a
finding too: silence always means "looked and found nothing".
"""

from __future__ import annotations

import os
import pwd
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from .notebook_evidence import EvidencePin, EvidenceStatus, EvidenceStore
from .notebook_handoff_export import _MACHINE, _SECRET
from .notebook_project import Block, NotebookProject, Page
from .notebook_threads import ThreadError
from .notebook_workspace import CodeFolder
from .notebook_workspace_git import _open_git_repo, _read_git
from .notebook_writeup_draft import HeldBack
from .notebook_writeup_evidence import CitedFiles, HoldReason, hold_numbers, number_problem
from .notebook_writeup_numbers import Bound, FactKind
from .notebook_writeup_page import Change, ChangeKind, Mark, marks
from .notebook_writeup_record import private_path
from .project_git import GitRead
from .research_record import RecordCitation

__all__ = ("Finding", "FindingCode", "check_page", "owner_names")

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_HOME = re.compile(r"(?<!\w)~/\S+")
_SENTENCE = re.compile(r"[^.!?]+(?:[.!?]+(?=\s|$)|[.!?](?=\S)[^.!?]*)*[.!?]*")
_LICENCES = ("LICENSE", "LICENCE", "COPYING")


class FindingCode(StrEnum):
    PRIVATE_NAME = "private_name"
    LOCAL_PATH = "local_path"
    SECRET = "secret"
    PRIVATE_SOURCE = "private_source"
    SOURCE_UNPUBLISHED = "source_unpublished"
    PUBLICATION_UNKNOWN = "publication_unknown"
    LICENCE_MISSING = "licence_missing"
    EVIDENCE_NOT_CURRENT = "evidence_not_current"
    EVIDENCE_NOT_READ = "evidence_not_read"
    NUMBER_NOT_IN_EVIDENCE = "number_not_in_evidence"
    NUMBER_NOT_NAMED = "number_meaning_not_checked"
    SENTENCE_OUT_OF_DATE = "sentence_out_of_date"
    CONTRARY_NOT_ON_PAGE = "contrary_not_on_page"


@dataclass(frozen=True, slots=True)
class Finding:
    """``sentence`` is empty only when the finding is about the whole write-up."""

    code: FindingCode
    block_id: str | None
    sentence: str
    detail: str


def owner_names() -> tuple[str, ...]:
    """The account name and the full name of the person who runs this Mac."""
    account = pwd.getpwuid(os.getuid())
    full = account.pw_gecos.partition(",")[0]
    return tuple(name for name in (account.pw_name, full) if len(name) >= 3)


def _sentences(text: str) -> tuple[str, ...]:
    return tuple(found.strip() for found in _SENTENCE.findall(text) if found.strip())


def _in_text(block: Block, names: Collection[str]) -> Iterable[Finding]:
    for sentence in _sentences(block.text):
        data = sentence.encode()
        if _SECRET.search(data):
            # The key itself is not repeated in the finding.
            yield Finding(FindingCode.SECRET, block.id, "", "a key or password")
            continue
        found = [name for name in names if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", sentence, re.IGNORECASE)]
        for name in (*found, *_EMAIL.findall(sentence)):
            yield Finding(FindingCode.PRIVATE_NAME, block.id, sentence, name)
        if _MACHINE.search(data) or _HOME.search(sentence):
            yield Finding(FindingCode.LOCAL_PATH, block.id, sentence, "a path on this computer")


def _tracked(root: Path, owner: Path, paths: Sequence[str]) -> frozenset[str] | None:
    """The cited files that a commit holds unchanged, or None when Git cannot say."""
    try:
        with _open_git_repo(root, owner) as repository:
            if repository is None:
                return None
            listed = _read_git(repository, GitRead.COMMITTED_PATHS, "--", *paths)
            changed = _read_git(repository, GitRead.CHANGED_PATHS, "--", *paths)
    except ThreadError:
        return None
    if any(reply.status or reply.truncated for reply in (listed, changed)):
        return None
    return frozenset(listed.output.decode().split("\0")) - frozenset(changed.output.decode().split("\0"))


def _in_sources(
    project: NotebookProject | CodeFolder, owner: Path, blocks: dict[str, Block], pins: Sequence[EvidencePin]
) -> Iterable[Finding]:
    paths = sorted({pin.source_path for pin in pins})
    tracked = _tracked(project.root, owner, paths) if paths else frozenset()
    if tracked is None:
        yield Finding(FindingCode.PUBLICATION_UNKNOWN, None, "", "no readable Git commit for the cited files")
    store = EvidenceStore(project)
    for pin in pins:
        sentence = " ".join(blocks[pin.block_id].text.split())
        if private_path(pin.source_path):
            yield Finding(FindingCode.PRIVATE_SOURCE, pin.block_id, sentence, pin.source_path)
        elif tracked is not None and pin.source_path not in tracked:
            yield Finding(FindingCode.SOURCE_UNPUBLISHED, pin.block_id, sentence, pin.source_path)
        # A reworded sentence makes a pin stale by design; its numbers are checked below.
        if (status := store.status(pin)) is not EvidenceStatus.CURRENT and pin.claim == blocks[pin.block_id].text:
            yield Finding(FindingCode.EVIDENCE_NOT_CURRENT, pin.block_id, sentence, f"{pin.source_path}: {status}")


def _sign_mismatch(item: Bound) -> bool:
    """True when a nonzero number in text has the opposite sign of its bound evidence fact."""
    return (
        item.fact is not None
        and item.fact.value != 0.0
        and item.number.value != 0.0
        and (item.fact.value < 0) != (item.number.value < 0)
    )


def _in_numbers(root: Path, present: Sequence[Mark], pins: Sequence[EvidencePin]) -> Iterable[Finding]:
    """A number the researcher typed needs a source as much as one the draft wrote."""
    files = CitedFiles(root)
    for mark in present:
        own = [pin for pin in pins if pin.block_id == mark.block.id]
        cited = files.all(
            RecordCitation(pin.run_id or "none", pin.source_path, artifact_sha256=pin.source_digest) for pin in own
        )
        facts = [fact for file in cited for fact in file.facts]
        generated, _ = hold_numbers(mark.text, facts)
        known = {item.number.value for item in generated}
        numbers, _ = hold_numbers(mark.block.text, facts)
        missing = [
            item.number.text for item in numbers
            if item.number.value not in known
            and (item.fact is None or item.fact.kind is FactKind.DIFFERENCE or _sign_mismatch(item))
        ]
        if missing:
            # A file that changed is found as such above, and its new text was read.
            unread = number_problem(file for file in cited if file.problem is not HoldReason.EVIDENCE_CHANGED)
            detail = ", ".join(missing)
            yield Finding(
                FindingCode.NUMBER_NOT_IN_EVIDENCE if unread is None else FindingCode.EVIDENCE_NOT_READ,
                mark.block.id, " ".join(mark.block.text.split()),
                detail if unread is None else f"{unread[1]}: {unread[0]} ({detail})",
            )
        for item in numbers:
            if item.fact is not None and not item.checked:
                yield Finding(
                    FindingCode.NUMBER_NOT_NAMED, mark.block.id, " ".join(mark.block.text.split()),
                    f"{item.number.text}: {item.fact.where}",
                )


def _licence(root: Path) -> bool:
    return any(
        entry.is_file(follow_symlinks=False) and entry.name.upper().partition(".")[0] in _LICENCES
        for entry in os.scandir(root)
    )


def check_page(
    project: NotebookProject | CodeFolder, owner: Path, page: Page, pins: Sequence[EvidencePin],
    found: Sequence[Change], missing: Sequence[HeldBack], *, names: Sequence[str], rights: str,
    printed: Sequence[str],
) -> tuple[Finding, ...]:
    """Every reason not to share this page yet, in reading order.

    ``missing`` is the contrary evidence the page does not show, and ``printed`` the lines the paper
    adds about what it leaves out.
    """
    blocks = {block.id: block for block in page.blocks}
    marked = marks(page)
    findings: list[Finding] = []
    for text in (page.title, *printed):
        findings += [replace(finding, block_id=None) for finding in _in_text(Block("title", text), names)]
    findings += [Finding(FindingCode.CONTRARY_NOT_ON_PAGE, None, item.text, "") for item in missing]
    for block in page.blocks:
        findings += _in_text(block, names)
    findings += _in_sources(project, owner, blocks, pins)
    known = {mark.block.id for mark in marked}
    unmarked = [Mark(block, "", "", "", "") for block in page.blocks if block.id not in known]
    findings += _in_numbers(project.root, [*(mark for mark in marked if mark.sentence_id), *unmarked], pins)
    findings += [
        Finding(FindingCode.SENTENCE_OUT_OF_DATE, change.block_id, " ".join(change.page_text.split()), str(change.kind))
        for change in found if change.kind not in (ChangeKind.CURRENT, ChangeKind.ADDED)
    ]
    if not rights.strip() and not _licence(project.root):
        findings.append(Finding(FindingCode.LICENCE_MISSING, None, "", "no licence file and no licence chosen"))
    late = {item.block_id for item in findings if item.code is FindingCode.SENTENCE_OUT_OF_DATE}
    # The later draft already says that the evidence moved. One cause is one finding.
    findings = [
        item for item in findings if item.code is not FindingCode.EVIDENCE_NOT_CURRENT or item.block_id not in late
    ]
    order = {block.id: index for index, block in enumerate(page.blocks)}
    return tuple(sorted(dict.fromkeys(findings), key=lambda item: order.get(item.block_id or "", -1)))
