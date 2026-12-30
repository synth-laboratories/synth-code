"""One Local Index result as a person reads it: where it is, what it says, and what they can do with it.

Every display draws this one record. The words of a file that changed are never shown again as if they still
stood there: the result keeps its place and says what happened to the file. The query is the owner's own, so no
other caller can open or read this panel.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, assert_never

from ..evidence_refs import EvidenceRef
from ..limits import LIMITS
from ..number_text import number_column
from ..transcript_wrap import wrap_text
from . import catalog, evidence

if TYPE_CHECKING:
    from .state import Session
    from .storage import Local

__all__ = ["KEYS", "MOVES", "Act", "Excerpt", "Line", "Part", "Standing", "file_of", "hits_in", "keys_line", "lines", "move",
           "page", "pager", "read"]

# The mark that every list of the terminal gives its selected row. A line without the searched words has none.
_HIT, _PLAIN = "› ", "  "


class Standing(StrEnum):
    """What became of the file since the result was found in it."""

    CURRENT = "current"
    CHANGED = "changed"
    INDEX_CHANGED = "index_changed"  # the person set the index up again
    REPLACED = "replaced"  # another file has the name; the index was approved for the old one
    MISSING = "missing"
    OFF = "off"
    UNREADABLE = "unreadable"


_STATE: Final[Mapping[Standing, str]] = {
    Standing.CHANGED: "Stale · File changed", Standing.INDEX_CHANGED: "Stale · Index changed",
    Standing.REPLACED: "Unavailable · File replaced", Standing.MISSING: "Unavailable · File not found",
    Standing.OFF: "Unavailable · Local Index off", Standing.UNREADABLE: "Unavailable · File cannot be read",
}
_REFUSED: Final[Mapping[str, Standing]] = {
    "source_changed": Standing.CHANGED, "source_moved": Standing.CHANGED, "record_missing": Standing.CHANGED,
    "reference_out_of_scope": Standing.INDEX_CHANGED, "source_missing": Standing.MISSING,
    "index_disabled": Standing.OFF, "index_revoked": Standing.OFF, "outside_project": Standing.OFF,
}


class Act(StrEnum):
    NEXT = "next"
    PREVIOUS = "previous"
    SEARCH_AGAIN = "search_again"
    OPEN_FILE = "open_file"
    ADD = "add_to_message"


MOVES: Final = (Act.NEXT, Act.PREVIOUS, Act.SEARCH_AGAIN)
KEYS: Final[Mapping[Act, tuple[str, str]]] = {
    Act.NEXT: ("n", "next"), Act.PREVIOUS: ("p", "previous"), Act.SEARCH_AGAIN: ("s", "search again"),
    Act.OPEN_FILE: ("o", "open file"), Act.ADD: ("Enter", "add to message"),
}



def keys_line(acts: Iterable[Act]) -> str:
    """`n next · Enter add to message`: the keys of a display that takes them, in the order of the record."""
    return " · ".join(" ".join(KEYS[act]) for act in acts)


class Part(StrEnum):
    TITLE = "title"
    SOURCE = "source"
    STATE = "state"
    NAME = "name"
    TEXT = "text"
    HIT = "hit"
    SCORE = "score"
    GAP = "gap"


@dataclass(frozen=True, slots=True)
class Line:
    part: Part
    text: str


@dataclass(frozen=True, slots=True)
class Excerpt:
    query: str
    standing: Standing
    path: str = ""
    line: int | None = None  # a ledger row has no line
    place: int | None = None
    total: int = 0
    name: str = ""
    detail: str = ""
    text: str = ""
    score: str = ""
    record: str = ""  # the run a ledger row belongs to

    @property
    def source(self) -> str:
        return self.path if self.line is None else f"{self.path} · line {self.line}"

    @property
    def status(self) -> str:
        match self.standing:
            case Standing.CURRENT:
                return "selected"
            case Standing.CHANGED | Standing.INDEX_CHANGED:
                return "stale"
            case Standing.REPLACED | Standing.MISSING | Standing.OFF | Standing.UNREADABLE:
                return "unavailable"
            case _:
                assert_never(self.standing)

    def actions(self, *, pinned: bool) -> tuple[Act, ...]:
        if self.status == "stale":
            return () if pinned else (Act.SEARCH_AGAIN,)
        if self.standing is not Standing.CURRENT:
            return ()
        several = not pinned and self.place is not None and self.total > 1
        return (*((Act.NEXT, Act.PREVIOUS) if several else ()), *((Act.OPEN_FILE,) if self.line is not None else ()),
                Act.ADD)

    def draft(self) -> str:
        """What goes into the message: the source as a person would write it, then the words."""
        where = f"{self.path}:{self.line}" if self.line is not None else f"{self.path} {self.record}".strip()
        words = self.text or self.score
        return f"{where} · {self.name}" + (f"\n> {words}" if words else "")

    def wire(self) -> dict[str, Any]:
        return {"query": self.query, "standing": self.standing.value, "path": self.path, "line": self.line,
                "place": self.place, "total": self.total, "name": self.name, "detail": self.detail,
                "text": self.text, "score": self.score, "record": self.record}

    @classmethod
    def of(cls, body: Mapping[str, Any]) -> Excerpt:
        return cls(**{**body, "standing": Standing(body["standing"])})


def _score(record: Mapping[str, Any]) -> str:
    """`Improved · 0.42 → 0.55 · +0.13`. A row that nobody measured says nothing."""
    change = record.get("delta_score")
    if change is None:
        return ""
    words = {"improved": "Improved", "regression": "Regression", "unchanged": "Unchanged"}[record["outcome"]]
    before, after = record.get("baseline_score"), record.get("reward")
    parts = [words]
    if before is not None and after is not None:
        parts.append(" → ".join(text.strip() for text in number_column([before, after])))
    if change:
        parts.append(number_column([change], signed=True)[0].strip())
    return " · ".join(parts)


def _words(value: object) -> str:
    return str(value or "").replace("_", " ").strip().capitalize()


def read(local: Local, search: Mapping[str, Any]) -> Excerpt:
    """The result SEARCH selected, as the file stands now."""
    from synth_code_plugins.hillclimb.local_index import IndexRefused

    ref, query = search["ref"], str(search["query"])
    grant = local.get("index")
    path = str(grant.get("path") or "")
    citation = ref.get("citation")
    line = None if citation is None else int(EvidenceRef.parse(citation).locator)
    index = catalog.index(local)
    try:
        record = index.open(ref)["record"]
        hits = [hit["ref"] for hit in index.search(query, limit=search["limit"])]
    except IndexRefused as refused:
        standing = _REFUSED.get(refused.code, Standing.UNREADABLE)
        if standing is Standing.CHANGED and not _searchable(index, query):
            standing = Standing.REPLACED
        return Excerpt(query, standing, path, line)
    except (OSError, ValueError):
        return Excerpt(query, Standing.UNREADABLE, path, line)
    place = hits.index(ref) + 1 if ref in hits else None
    ledger = ref["source"] == "ledger"
    name = record.get("title") or record.get("subtask_label") or record.get("task_id") or record.get("suite") or "Record"
    detail = " · ".join(filter(None, (record.get("suite"), record.get("mode")) if ledger else
                               (_words(record.get("category")), _words(record.get("verdict")))))
    return Excerpt(query, Standing.CURRENT, path, line, place, len(hits), name, detail, record.get("text") or "",
                   _score(record) if ledger else "", ref["item"] if ledger else "")


def _searchable(index, query: str) -> bool:
    """False when the approved file is gone from its name, so that no search can answer."""
    from synth_code_plugins.hillclimb.local_index import IndexRefused

    try:
        index.search(query, limit=1)
    except IndexRefused:
        return False
    return True


def hits_in(text: str, query: str) -> tuple[tuple[int, int], ...]:
    """Where the searched words are in TEXT, whatever their case."""
    terms = sorted(set(query.split()), key=len, reverse=True)
    return tuple(found.span() for found in re.finditer("|".join(map(re.escape, terms)), text, re.IGNORECASE)) if terms else ()


def lines(excerpt: Excerpt, width: int) -> tuple[Line, ...]:
    """The excerpt in WIDTH cells. The place of the result stays, whatever became of the file."""
    several = f" · {excerpt.place} of {excerpt.total}" if excerpt.place is not None and excerpt.total > 1 else ""
    drawn = [Line(Part.TITLE, f"Local Index · {excerpt.query}{several}")]
    if excerpt.path:
        drawn.append(Line(Part.SOURCE, excerpt.source))
    if excerpt.standing is not Standing.CURRENT:
        return (*drawn, Line(Part.GAP, ""), Line(Part.STATE, _STATE[excerpt.standing]))
    drawn.append(Line(Part.GAP, ""))
    named = " · ".join(filter(None, (excerpt.name, excerpt.detail)))
    drawn.extend(_marked(wrap_text(named, max(1, width - 2)), excerpt.query, Part.NAME))
    if excerpt.score:
        drawn.append(Line(Part.SCORE, _PLAIN + excerpt.score))
    if excerpt.text:
        drawn.extend(_marked(wrap_text(excerpt.text, max(1, width - 2)), excerpt.query, Part.TEXT))
    return tuple(drawn)


def _marked(rows: Iterable[str], query: str, plain: Part) -> list[Line]:
    return [Line(Part.HIT, _HIT + row) if hits_in(row, query) else Line(plain, _PLAIN + row) for row in rows]


def move(session: Session, search: Mapping[str, Any], act: Act, epoch: str) -> None:
    """Select another result of the same search. The owner's own results list follows, as it does for `/angel hit`."""
    query, limit = search["query"], search["limit"]
    hits = [hit["ref"] for hit in catalog.index(session.local).search(query, limit=limit)]
    if not hits:
        raise ValueError("record_missing")
    match act:
        case Act.NEXT | Act.PREVIOUS:
            if search["ref"] not in hits:
                raise ValueError("result_changed")
            chosen = hits[(hits.index(search["ref"]) + (1 if act is Act.NEXT else -1)) % len(hits)]
        case Act.SEARCH_AGAIN:
            # The same record if the file still has it, wherever it stands now.
            same = (search["ref"]["producer"], search["ref"]["item"])
            chosen = next((ref for ref in hits if (ref["producer"], ref["item"]) == same), hits[0])
        case Act.OPEN_FILE | Act.ADD:
            raise ValueError("invalid_action")
        case _:
            assert_never(act)
    evidence.show(session, chosen, query=query, limit=limit, expected=epoch)


def file_of(local: Local, excerpt: Excerpt) -> tuple[Path, int]:
    """The file and its line, only while the words that are shown still stand in it."""
    if Act.OPEN_FILE not in excerpt.actions(pinned=False) or excerpt.line is None:
        raise ValueError("action_unavailable")
    root = local.workspace.resolve(strict=True)
    path = (root / excerpt.path).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("source_inaccessible")
    return path, excerpt.line


def page(path: Path, line: int) -> dict[str, Any]:
    """The lines around LINE for a display with no program of its own to read a file: text only, and a bounded part."""
    first = max(1, line - LIMITS.excerpt_page_lines // 2)
    with path.open("rb") as file:
        raw = list(islice(file, first - 1, first + LIMITS.excerpt_page_lines))
    more = len(raw) > LIMITS.excerpt_page_lines
    raw = raw[:LIMITS.excerpt_page_lines]
    if len(raw) <= line - first:
        raise ValueError("result_changed")  # the file became shorter since
    cut = LIMITS.excerpt_page_line_chars
    texts = [row.decode("utf-8", "replace").rstrip("\r\n") for row in raw]
    return {"line": line, "first": first, "whole": first == 1 and not more,
            "lines": ["".join(c if c.isprintable() else " " for c in text[:cut]) + ("…" if len(text) > cut else "")
                      for text in texts]}


def pager(path: Path, line: int) -> tuple[list[str], dict[str, str]]:
    """The program that shows the file in a terminal. A result's file is a record: this one cannot start another program,
    and its control characters are shown and not sent to the terminal, whatever the person's own LESS says."""
    return ["less", "-+r", "-+R", "-N", "-~", f"+{line}", "--", path.name], {"LESSSECURE": "1"}
