"""Who a block counts for when a reviewed change is accepted or taken back, and what old review records prove.

The agent is the one the review record names, never what a proposal says about its author.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeAlias

from .limits import LIMITS
from .notebook_authorship import (
    NOBODY,
    PERSON,
    AuthoredText,
    Authoring,
    Copy,
    Writer,
    WriterKind,
    after_edit,
    authored,
    with_authors,
    written_by,
)
from .notebook_authorship_store import AuthorshipStore, SourceKind
from .notebook_outline import OutlineError, block_metadata
from .notebook_project import Block, NotebookProject, Page
from .notebook_review_state import ReviewError, ReviewErrorCode
from .notebook_threads import ThreadError

__all__ = ("ReviewAuthors", "owner_authoring", "proven", "saved_records")

Record: TypeAlias = Mapping[str, Any]


def saved_records(owner: Path, project_id: str, block_id: str = "") -> Iterator[Record]:
    """The review records of a notebook, or only those that name BLOCK_ID.

    Read without the writer's lock: each record is replaced whole.
    """
    from . import notebook_review as review

    name = block_id.encode()
    try:
        with review._directory(owner) as directory, os.scandir(directory) as files:
            for count, entry in enumerate(files, start=1):
                if count > LIMITS.notebook_review_max_records:
                    return
                if not (entry.name.startswith("review-") and entry.name.endswith(".json")):
                    continue
                try:
                    raw, _ = review._read(directory, entry.name, maximum=LIMITS.notebook_review_max_record_bytes)
                    record = review._load(directory, entry.name) if name in raw else None
                except review.ReviewError:
                    continue  # A record that does not read proves nothing.
                if record is not None and record["project_id"] == project_id:
                    yield record
    except OSError:
        return


def _is_accepted(group: Mapping[str, Any], index: int) -> bool:
    state = (group.get("hunk_states") or {}).get(str(index))
    return (group["state"] if state is None else state["state"]) == "accepted"


@dataclass(frozen=True, slots=True)
class _Edit:
    record: Record
    group: Mapping[str, Any]
    index: int

    @property
    def value(self) -> Mapping[str, Any]:
        return self.group["edits"][self.index]

    @property
    def hunk(self) -> str:
        return f"{self.group['id']}:{self.index}"

    def write(self, store: AuthorshipStore, before: AuthoredText) -> tuple[AuthoredText, str | None]:
        """BEFORE with this change, and the reference its agent text has.

        A line the owner makes from an answer is measured against that answer: what the owner changed is theirs.
        Any other change without an agent's name is nobody's, also on a line that began as an answer.
        """
        proposal, after = self.record["id"], self.value["after"]["block"]
        if (agent := self.record["agent_id"]) is not None:
            reference = store.proposed(proposal, self.hunk, SourceKind.PROPOSAL, agent)
            return after_edit(before, after["text"], Writer(WriterKind.AGENT, reference)), reference
        kind, thread, turn = self._promoted_from() if self.value["before"]["block"] is None else ("", "", "")
        if kind != "thread" or (found := store.answer(thread, turn)) is None:
            return after_edit(before, after["text"], NOBODY), None
        answer, analyst = found
        reference = store.proposed(proposal, self.hunk, SourceKind.ANSWER, analyst)
        store.came_from(reference, conversation=thread, message=turn)
        return after_edit(written_by(answer, Writer(WriterKind.AGENT, reference)), after["text"], PERSON), reference

    def _promoted_from(self) -> tuple[str, str, str]:
        """The kind, thread and turn a new line names as its source."""
        try:
            promotion = block_metadata(Block(**self.value["after"]["block"])).get("promotion")
        except OutlineError as exc:
            raise ReviewError(ReviewErrorCode.INVALID, "damaged promotion of a new line") from exc
        if promotion is None:
            return "", "", ""
        source = promotion.get("source") if isinstance(promotion, dict) else None
        if not isinstance(source, str):
            raise ReviewError(ReviewErrorCode.INVALID, "damaged promotion of a new line")
        kind, _, place = source.partition(":")
        thread, _, turn = place.partition("#")
        return kind, thread, turn


def _edits_of(block_id: str, records: Iterable[Record]) -> Iterator[_Edit]:
    for record in records:
        for group in record["groups"]:
            for index, edit in enumerate(group["edits"]):
                if edit["kind"] != "file" and edit["after"]["block"]["id"] == block_id and _is_accepted(group, index):
                    yield _Edit(record, group, index)


def proven(store: AuthorshipStore, block: Block, records: Iterable[Record]) -> AuthoredText:
    """A line without a record, filled in where accepted reviews name one agent for exactly this text."""
    left = list(_edits_of(block.id, records))
    chain: list[_Edit] = []
    text = block.text
    while True:
        found = [edit for edit in left if edit.value["after"]["block"]["text"] == text]
        if len(found) != 1:
            break
        chain.append(found[0])
        left.remove(found[0])
        before = found[0].value["before"]["block"]
        text = "" if before is None else before["text"]
    said = written_by(text, NOBODY)
    for edit in reversed(chain):
        said, reference = edit.write(store, said)
        store.measured(reference, said.units_of(reference))
    return said


@contextmanager
def _as_review() -> Iterator[None]:
    """The owner store holds what taking a change back needs, so without it nothing is accepted."""
    try:
        yield
    except ThreadError as exc:
        raise ReviewError(ReviewErrorCode.STORAGE, f"record of writers unavailable: {exc.code}") from exc


@dataclass(frozen=True, slots=True)
class ReviewAuthors:
    """The writers of the blocks of one group of a proposal."""

    project: NotebookProject
    owner: Path
    proposal: Record
    group: Mapping[str, Any]
    records: Callable[[], Iterable[Record]]

    @property
    def _store(self) -> AuthorshipStore:
        return AuthorshipStore(self.project, self.owner)

    def _edit(self, edit: Mapping[str, Any]) -> _Edit:
        key = edit["kind"], edit["target"]
        index = next(i for i, item in enumerate(self.group["edits"]) if (item["kind"], item["target"]) == key)
        return _Edit(self.proposal, self.group, index)

    def _live(self, pages: Sequence[Page], edit: Mapping[str, Any]) -> Block | None:
        name = edit["after"]["block"]["id"]
        return next((block for page in pages for block in page.blocks if block.id == name), None)

    def accepted(self, pages: Sequence[Page], edit: Mapping[str, Any]) -> AuthoredText:
        """The line once the owner accepts EDIT. What it held is kept, so that taking it back brings it again."""
        block = self._live(pages, edit)
        with _as_review():
            before = written_by("", NOBODY) if block is None else authored(block)
            if block is not None and not before.is_recorded:
                before = proven(self._store, block, self.records())
            said, reference = self._edit(edit).write(self._store, before)
            if reference is not None:
                earlier = with_authors(Block("", before.text), before).metadata
                self._store.accepted(reference, units=said.units_of(reference), earlier=earlier)
        return said

    def taken_back(self, pages: Sequence[Page], edit: Mapping[str, Any]) -> AuthoredText | None:
        """The line without EDIT, as it was recorded when it was accepted."""
        was, live = edit["before"]["block"], self._live(pages, edit)
        if was is None:
            return None
        with _as_review():
            earlier = self._store.earlier(self.proposal["id"], self._edit(edit).hunk)
            if earlier is not None:
                before = authored(Block(was["id"], was["text"], metadata=earlier))
                said, _reference = self._edit(edit).write(self._store, before)
                if live is None or said == authored(live):
                    return before
        # The line was written again since, so what it was before does not say who wrote the words that are left.
        # A review made by 0.0.7 holds the line together with its record.
        if earlier is None and (held := authored(Block(**was))).is_recorded:
            return held
        return after_edit(written_by("", NOBODY) if live is None else authored(live), was["text"], NOBODY)


def owner_authoring(
    project: NotebookProject, owner: Path | None, *, copies: tuple[Copy, ...] = (), is_told: bool = False,
    pasted_text: str = "", is_store_away: bool = False,
) -> Authoring:
    """How a write of the owner's own editor counts. No path of an agent may make one.

    A store that did not answer is not asked again: each try can wait for a lock.
    """
    def filled(block: Block) -> AuthoredText:
        nonlocal is_store_away
        assert owner is not None
        if is_store_away:
            return written_by(block.text, NOBODY)
        store = AuthorshipStore(project, owner)
        try:
            return proven(store, block, saved_records(owner, project.read().project_id, block.id))
        except ThreadError:
            is_store_away = True
            return written_by(block.text, NOBODY)  # Not proven. The owner's words are saved all the same.

    return Authoring(PERSON, copies, is_told, pasted_text, None if owner is None else filled)
