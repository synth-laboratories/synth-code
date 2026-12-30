"""Rank passages by the words they share with a question."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import islice
import math
from typing import Any

from core import Workspace
from index_limits import (
    CANDIDATES_MAX,
    MERGE_RANK,
    READ_PASSAGES_MAX,
    READ_PER_DOCUMENT_MAX,
    RESULTS_MAX,
)
from index_reader import Readable
from index_store import Kind

__all__ = ["Found", "Hit", "Look", "rank", "select"]

TITLE_WEIGHT, HEADING_WEIGHT, BODY_WEIGHT = 3.0, 2.0, 1.0
# These match the hosted engine (index-core/src/lexical/scoring.rs).
COVERAGE_BONUS = 0.75
COVERAGE_MIN = 0.30
# In fewer documents, how rare a word is says nothing, so every word counts the same.
RARITY_DOCUMENTS_MIN = 8


# The reference, digest and offset of a passage. Row ids are used again after an edit.
Place = tuple[str, str, int]


@dataclass(frozen=True, slots=True)
class Hit:
    """The best passage of one document, and the question words that document lacks.

    A `weak` document shares less than COVERAGE_MIN of the question. It can still hold
    the answer in other words.
    """

    ref: str
    sha: str
    offset: int
    line: int
    heading: str
    excerpt: str
    missing: tuple[str, ...]
    weak: bool


@dataclass(frozen=True, slots=True)
class Found:
    """One whole passage and where it starts in its document."""

    ref: str
    sha: str
    offset: int
    line: int
    passage: Readable

    @property
    def place(self) -> Place:
        return self.ref, self.sha, self.offset

    @property
    def words(self) -> str:
        """The text without its line breaks, equal for copies of one passage."""
        return " ".join(self.passage.text.split())


@dataclass(frozen=True, slots=True)
class Look:
    """Passages to read, and how many more match the search but were in no look."""

    passages: tuple[Found, ...]
    unread: int


@dataclass(frozen=True, slots=True)
class Word:
    text: str
    passages: frozenset[int]
    weight: float


def phrase(word: str) -> str:
    return '"' + word.replace('"', "") + '"'


def look_up(w: Workspace, texts: list[str]) -> list[Word]:
    """Find the passages with each word. Rare words weigh more, as in BM25."""
    total = w.rows("SELECT count(*) AS n FROM index_passages")[0]["n"]
    documents = w.rows("SELECT count(*) AS n FROM index_docs WHERE skipped IS NULL")[0]["n"]
    words = []
    for text in texts:
        rows = w.db.execute(
            "SELECT rowid FROM index_text WHERE index_text MATCH ?", (phrase(text),)
        )
        found = frozenset(row[0] for row in rows)
        rarity = math.log(1 + (total - len(found) + 0.5) / (len(found) + 0.5))
        words.append(Word(text, found, rarity if documents >= RARITY_DOCUMENTS_MIN else 1.0))
    return words


def candidates(w: Workspace, query: str, kind: Kind | None) -> list[dict[str, Any]]:
    return w.rows(
        """SELECT p.id, p.ref, p.start, p.line, p.heading, d.sha,
                  -bm25(index_text,?,?,?) AS score
           FROM index_text JOIN index_passages p ON p.id=index_text.rowid
           JOIN index_docs d ON d.ref=p.ref
           WHERE index_text MATCH ? AND (? IS NULL OR p.ref LIKE ? || ':%')
           ORDER BY score DESC, p.id LIMIT ?""",
        (TITLE_WEIGHT, HEADING_WEIGHT, BODY_WEIGHT, query, kind, kind, CANDIDATES_MAX),
    )


def matches(w: Workspace, query: str, kind: Kind | None) -> set[Place]:
    """Every passage with a word of the query, also those outside the ranked candidates."""
    rows = w.db.execute(
        """SELECT p.ref, d.sha, p.start
           FROM index_text JOIN index_passages p ON p.id=index_text.rowid
           JOIN index_docs d ON d.ref=p.ref
           WHERE index_text MATCH ? AND (? IS NULL OR p.ref LIKE ? || ':%')""",
        (query, kind, kind),
    )
    return {(ref, sha, start) for ref, sha, start in rows}


def coverage(found: list[dict[str, Any]], words: list[Word]) -> dict[str, float]:
    """The weighted share of the question that each document's candidates contain."""
    ids: dict[str, set[int]] = {}
    for row in found:
        ids.setdefault(row["ref"], set()).add(row["id"])
    full = sum(word.weight for word in words)
    return {
        ref: sum(word.weight for word in words if not own.isdisjoint(word.passages)) / full
        for ref, own in ids.items()
    }


def missing(w: Workspace, ref: str, words: list[Word]) -> tuple[str, ...]:
    """Check every passage: a word can sit outside the ranked candidates."""
    own = {row["id"] for row in w.rows("SELECT id FROM index_passages WHERE ref=?", (ref,))}
    return tuple(word.text for word in words if own.isdisjoint(word.passages))


def excerpt(w: Workspace, query: str, passage: int) -> str:
    row = w.db.execute(
        """SELECT snippet(index_text,2,'[',']','…',32) FROM index_text
           WHERE index_text MATCH ? AND rowid=?""",
        (query, passage),
    ).fetchone()
    return row[0]


def scored(w: Workspace, query: str, words: list[Word], kind: Kind | None) -> list[dict[str, Any]]:
    """Return passages, best first. Those of `weak` documents come after all others."""
    found = candidates(w, query, kind)
    covered = coverage(found, words)
    rows = [row | {"weak": covered[row["ref"]] < COVERAGE_MIN} for row in found]
    return sorted(
        rows,
        key=lambda row: (
            row["weak"],
            -row["score"] * (1 + COVERAGE_BONUS * covered[row["ref"]]),
            row["ref"],
        ),
    )


def at_most_per_document(rows: Iterable[dict[str, Any]], most: int) -> Iterator[dict[str, Any]]:
    taken: Counter[str] = Counter()
    for row in rows:
        taken[row["ref"]] += 1
        if taken[row["ref"]] <= most:
            yield row


def merged(lists: Iterable[Iterable[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Join ranked lists into one. A passage gains from each list, most from the top."""
    points: Counter[int] = Counter()
    rows = {}
    for ranked in lists:
        for place, row in enumerate(ranked, 1):
            points[row["id"]] += 1 / (MERGE_RANK + place)
            rows[row["id"]] = row
    return sorted(rows.values(), key=lambda row: (-points[row["id"]], row["id"]))


def whole(w: Workspace, row: dict[str, Any]) -> Found:
    text = w.db.execute(
        "SELECT title, heading, body FROM index_text WHERE rowid=?", (row["id"],)
    ).fetchone()
    return Found(row["ref"], row["sha"], row["start"], row["line"], Readable(*text))


def spread(passages: Iterable[Found], already: Iterable[Found]) -> list[Found]:
    """Put the best few of each document first, so that one long document hides no other.

    Reports are often copied between files, and a copy tells the reader nothing new, so
    copies come last. They are still read when there is room, because two runs can also
    have equal results.
    """
    texts = {found.words for found in already}
    taken: Counter[str] = Counter()
    first, rest, copies = [], [], []
    for found in passages:
        if found.words in texts:
            copies.append(found)
            continue
        texts.add(found.words)
        taken[found.ref] += 1
        (first if taken[found.ref] <= READ_PER_DOCUMENT_MAX else rest).append(found)
    return first + rest + copies


def rank(w: Workspace, texts: list[str], kind: Kind | None) -> list[Hit]:
    """Return the best passage of each document."""
    words = look_up(w, texts)
    query = " OR ".join(map(phrase, texts))
    best = at_most_per_document(scored(w, query, words, kind), 1)
    return [
        Hit(
            ref=row["ref"],
            sha=row["sha"],
            offset=row["start"],
            line=row["line"],
            heading=row["heading"],
            excerpt=excerpt(w, query, row["id"]),
            missing=missing(w, row["ref"], words),
            weak=row["weak"],
        )
        for row in islice(best, RESULTS_MAX)
    ]


def select(
    w: Workspace,
    question: list[str],
    kind: Kind | None,
    *,
    others: Sequence[str] = (),
    already: Sequence[Found] = (),
) -> Look:
    """Return whole passages to read, none of them `already` read.

    One shared word is enough here, because the reader decides what is an answer. Each of
    the `others` is searched alone: in one search with the question, the passages that only
    share its words would still come first.
    """
    read = {found.place for found in already}

    def unread(texts: list[str]) -> list[dict[str, Any]]:
        rows = scored(w, " OR ".join(map(phrase, texts)), look_up(w, texts), kind)
        return [row for row in rows if (row["ref"], row["sha"], row["start"]) not in read]

    ranked = merged([unread(question), *(unread([word]) for word in others)])
    chosen = tuple(spread([whole(w, row) for row in ranked], already)[:READ_PASSAGES_MAX])
    found = matches(w, " OR ".join(map(phrase, [*question, *others])), kind)
    return Look(chosen, len(found - read - {passage.place for passage in chosen}))
