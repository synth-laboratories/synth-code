"""Authorship between the store and the Mac app: what a page shows, what a line's details say, what the app copies in.

All of it is for the owner's app on this Mac. Nothing here may answer an agent, a handoff or an export.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

from .limits import LIMITS
from .notebook_authorship import (
    NOBODY,
    PERSON,
    AuthoredText,
    Copy,
    Writer,
    WriterKind,
    authored,
    units,
    written_by,
)
from .notebook_authorship_review import proven, saved_records
from .notebook_authorship_store import AuthorshipStore, CopiedWords, Source
from .notebook_project import Block, NotebookProject, Page, ProjectError, ProjectSnapshot
from .notebook_threads import ThreadError

__all__ = (
    "AcceptedText", "CopiedError", "Told", "TypedError", "accepted_text", "line_wire", "page_authors", "read_told",
)

_NAME_MAX = LIMITS.notebook_connection_name_chars


class CopiedError(ValueError):
    """The app described copied words in a way that does not fit the text."""


class TypedError(ValueError):
    """The app described typed words in a way that does not fit the text."""


class LineAuthor(StrEnum):
    HUMAN = "human"
    AGENT = "agent"
    NOT_RECORDED = "not_recorded"
    MIXED = "mixed"


class CopiedFrom(StrEnum):
    CONVERSATION = "conversation"
    NOTEBOOK = "notebook"
    # A file that was opened or dropped, or anything the app cannot name.
    ELSEWHERE = "elsewhere"


def _runs_wire(said: AuthoredText) -> list[dict[str, object]]:
    return [
        {"length": run.length, "by": str(run.writer.kind)}
        | ({} if run.writer.reference is None else {"reference": run.writer.reference})
        for run in said.runs
    ]


@lru_cache(maxsize=LIMITS.notebook_project_checked_metadata)
def line_wire(block: Block) -> Mapping[str, object]:
    """Who a line counts for as stored. A line that says nothing is not recorded, and a person's has no runs."""
    said = authored(block)
    kinds = {run.writer.kind for run in said.runs} or {WriterKind.NOT_RECORDED}
    author = LineAuthor(str(kinds.pop())) if len(kinds) == 1 else LineAuthor.MIXED
    match author:
        case LineAuthor.NOT_RECORDED:
            return {}
        case LineAuthor.HUMAN:
            return {"author": str(author)}
        case LineAuthor.AGENT | LineAuthor.MIXED:
            return {"author": str(author), "authors": _runs_wire(said)}


def _source_wire(source: Source) -> dict[str, object]:
    accepted = None if source.accepted is None else datetime.fromtimestamp(source.accepted, UTC).isoformat()
    return {**asdict(source), "kind": str(source.kind), "accepted": accepted}


def _references(texts: Sequence[AuthoredText]) -> set[str]:
    return {run.writer.reference for said in texts for run in said.runs if run.writer.reference is not None}


def page_authors(project: NotebookProject, owner: Path, page: Page) -> dict[str, object]:
    """The sources of a page's agent text, and the lines whose writers only old review records prove.

    It reads the notebook and does not write it. Such a line gets its record with its next change.
    """
    store = AuthorshipStore(project, owner)
    named: dict[str, list[Mapping[str, object]]] = {}
    if any(block.text and not authored(block).is_recorded for block in page.blocks):
        for record in saved_records(owner, project.read().project_id):
            for name in {edit["after"]["block"]["id"] for group in record["groups"] for edit in group["edits"]
                         if edit["kind"] != "file"}:
                named.setdefault(name, []).append(record)
    texts, lines = [], []
    for block in page.blocks:
        said = authored(block)
        if not said.is_recorded and block.id in named:
            said = proven(store, block, named[block.id])
            if said.is_recorded:
                lines.append({"blockID": block.id, "authors": _runs_wire(said)})
        texts.append(said)
    return {"lines": lines, "sources": [_source_wire(source) for source in store.sources(_references(texts))]}


@dataclass(frozen=True, slots=True)
class AcceptedText:
    """Agent text of one line that the owner accepted. LEFT of ACCEPTED units are still as the agent wrote them."""

    page_id: str
    block_id: str
    source: Source
    ranges: tuple[tuple[int, int], ...]
    left: int

    @property
    def is_unedited(self) -> bool:
        """Accepted and never edited since. LEFT counts the whole notebook, so a split or a move is no edit."""
        return self.source.accepted is not None and self.source.units > 0 and self.left >= self.source.units


def accepted_text(project: NotebookProject, owner: Path, snapshot: ProjectSnapshot) -> tuple[AcceptedText, ...]:
    """Every range of agent text in the notebook, with what the owner's store knows of it, in page order."""
    found: list[tuple[str, str, str, tuple[tuple[int, int], ...]]] = []
    left: dict[str, int] = {}
    for page in snapshot.pages:
        for block in page.blocks:
            ranges: dict[str, list[tuple[int, int]]] = {}
            at = 0
            for run in authored(block).runs:
                if (name := run.writer.reference) is not None:
                    ranges.setdefault(name, []).append((at, run.length))
                    left[name] = left.get(name, 0) + run.length
                at += run.length
            found += [(page.id, block.id, name, tuple(places)) for name, places in ranges.items()]
    sources = {source.reference: source for source in AuthorshipStore(project, owner).sources(left)}
    return tuple(
        AcceptedText(page_id, block_id, sources[name], ranges, left[name])
        for page_id, block_id, name, ranges in found if name in sources
    )


def _whole(value: Mapping[str, object], name: str, minimum: int) -> int:
    number = value.get(name)
    if type(number) is not int or number < minimum:
        raise CopiedError(name)
    return number


def _name(value: Mapping[str, object], name: str) -> str:
    text = value.get(name)
    if not isinstance(text, str) or not text.strip() or len(text) > _NAME_MAX:
        raise CopiedError(name)
    try:
        text.encode()
    except UnicodeEncodeError as error:
        raise CopiedError(name) from error  # Half a sign, which the store does not take.
    return text


def _object(value: object, fields: set[str], optional: frozenset[str] = frozenset()) -> Mapping[str, object]:
    if not isinstance(value, dict) or not fields <= value.keys() <= fields | optional:
        raise CopiedError("fields")
    return value


@dataclass(frozen=True, slots=True)
class Told:
    """The parts of a text that the app names, in order, and whether the owner's store was asked and did not answer."""

    parts: tuple[Copy, ...]
    is_store_away: bool


def _typed(raw: str, text: str) -> list[Copy]:
    """The ranges of TEXT the app says were typed. It has no most: a line keeps a bounded record whatever it is told."""
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise TypedError("json") from error
    if not isinstance(items, list):
        raise TypedError("list")
    encoded, at, found = text.encode("utf-16-le", "surrogatepass"), 0, []
    for item in items:
        if not isinstance(item, list) or len(item) != 2 or any(type(number) is not int for number in item):
            raise TypedError("pair")
        start, length = item
        if start < at or length < 1 or start + length > len(encoded) // 2:
            raise TypedError("range")
        at = start + length
        words = encoded[start * 2 : at * 2].decode("utf-16-le", "surrogatepass")
        found.append(Copy(start, length, written_by(words, PERSON)))
    return found


def read_told(
    copied: str | None, typed: str | None, text: str, project: NotebookProject, owner: Path | None
) -> Told:
    """Each part of TEXT that the app names, in order: what was typed is a person's, what was copied has its writers.

    Nothing is written before all of it is read.
    """
    by_hand = [] if typed is None else _typed(typed, text)
    copies = [] if copied is None else _copies(copied, text, project)
    places = sorted((part.start, part.start + part.length) for part in (*by_hand, *(copy for copy, _ in copies)))
    if any(end > start for (_, end), (start, _) in pairwise(places)):
        raise TypedError("overlap")
    talks = [talk for _, talk in copies if talk is not None]
    references: Iterator[str | None] = iter([None] * len(talks))
    is_store_away = False
    if owner is not None:
        # Without the store the words are saved all the same, and the copied ones are the agent's without a source.
        try:
            references = iter(AuthorshipStore(project, owner).copied(talks))
        except ThreadError:
            is_store_away = True
    found = [
        copy if talk is None
        else replace(copy, said=written_by(copy.said.text, Writer(WriterKind.AGENT, next(references))))
        for copy, talk in copies
    ]
    return Told(tuple(sorted((*by_hand, *found), key=lambda part: part.start)), is_store_away)


def _copies(raw: str, text: str, project: NotebookProject) -> list[tuple[Copy, CopiedWords | None]]:
    """What the app says was copied into TEXT. Words of a conversation come with what the store is to know of them.

    Writers of a line of this notebook are read from it, not believed.
    """
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise CopiedError("json") from error
    if not isinstance(items, list) or not 1 <= len(items) <= LIMITS.notebook_authorship_max_copies:
        raise CopiedError("list")
    encoded, at, found = text.encode("utf-16-le", "surrogatepass"), 0, []
    pages: dict[str, dict[str, Block]] = {}
    for item in items:
        row = _object(item, {"start", "length", "from"}, frozenset({"text"}))
        start, length = _whole(row, "start", at), _whole(row, "length", 1)
        at = start + length
        if at > len(encoded) // 2:
            raise CopiedError("range")
        words = row.get("text", encoded[start * 2 : at * 2].decode("utf-16-le", "surrogatepass"))
        if not isinstance(words, str) or not words:
            raise CopiedError("text")
        said, talk = _copied(row["from"], words, project, pages)
        found.append((Copy(start, length, said), talk))
    return found


def _copied(
    value: object, words: str, project: NotebookProject, pages: dict[str, dict[str, Block]]
) -> tuple[AuthoredText, CopiedWords | None]:
    kind = value.get("kind") if isinstance(value, dict) else None
    if kind == CopiedFrom.CONVERSATION:
        place = _object(value, {"kind", "conversation", "message", "agent"})
        talk = CopiedWords(_name(place, "agent"), _name(place, "conversation"), _name(place, "message"), units(words))
        return written_by(words, Writer(WriterKind.AGENT)), talk
    if kind == CopiedFrom.NOTEBOOK:
        place = _object(value, {"kind", "project", "revision", "block", "start", "length"})
        start, length = _whole(place, "start", 0), _whole(place, "length", 1)
        return _from_line(project, place, start, length, words, pages), None
    if kind == CopiedFrom.ELSEWHERE:
        _object(value, {"kind"})
        return written_by(words, NOBODY), None
    raise CopiedError("kind")


def _from_line(
    project: NotebookProject, place: Mapping[str, object], start: int, length: int, words: str,
    pages: dict[str, dict[str, Block]],
) -> AuthoredText:
    """The words as the named revision has them. Another notebook or a revision that is gone proves nothing."""
    revision = _name(place, "revision")
    if place["project"] != project.read().project_id:
        return written_by(words, NOBODY)
    if revision not in pages:
        try:
            pages[revision] = {b.id: b for page in project.revision(revision).pages for b in page.blocks}
        except ProjectError:
            pages[revision] = {}
    block = pages[revision].get(_name(place, "block"))
    if block is None:
        return written_by(words, NOBODY)
    said = authored(block)
    raw = block.text.encode("utf-16-le", "surrogatepass")[start * 2 : (start + length) * 2]
    held = raw.decode("utf-16-le", "surrogatepass")
    if held != words:
        return written_by(words, NOBODY)
    return AuthoredText(held, said.between(start, start + length))
