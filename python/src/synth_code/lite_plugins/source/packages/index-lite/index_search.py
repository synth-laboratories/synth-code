"""Rank passages by the words they share with a question."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Set
from dataclasses import dataclass
from itertools import islice
import math
from typing import Any

from core import Workspace
from index_limits import (
    CANDIDATES_MAX,
    READ_PASSAGES_MAX,
    READ_PER_DOCUMENT_MAX,
    RESULTS_MAX,
)
from index_reader import Readable
from index_store import Kind

__all__ = ["Found", "Hit", "rank", "select"]

TITLE_WEIGHT, HEADING_WEIGHT, BODY_WEIGHT = 3.0, 2.0, 1.0
# These match the hosted engine (index-core/src/lexical/scoring.rs).
COVERAGE_BONUS = 0.75
COVERAGE_MIN = 0.30
# In fewer documents, how rare a word is says nothing, so every word counts the same.
RARITY_DOCUMENTS_MIN = 8


@dataclass(frozen=True, slots=True)
class Hit:
    """The best passage of one document, and the question words that document lacks."""

    ref: str
    sha: str
    offset: int
    line: int
    heading: str
    excerpt: str
    missing: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Found:
    """One whole passage and where it starts in its document."""

    id: int
    ref: str
    sha: str
    offset: int
    line: int
    passage: Readable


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


def scored(
    w: Workspace, query: str, words: list[Word], kind: Kind | None, *, coverage_min: float
) -> list[dict[str, Any]]:
    """Return passages, best first, from documents that share enough of the question."""
    found = candidates(w, query, kind)
    covered = coverage(found, words)
    kept = [row for row in found if covered[row["ref"]] >= coverage_min]
    return sorted(
        kept,
        key=lambda row: (-row["score"] * (1 + COVERAGE_BONUS * covered[row["ref"]]), row["ref"]),
    )


def at_most_per_document(rows: Iterable[dict[str, Any]], most: int) -> Iterator[dict[str, Any]]:
    taken: Counter[str] = Counter()
    for row in rows:
        taken[row["ref"]] += 1
        if taken[row["ref"]] <= most:
            yield row


def rank(w: Workspace, texts: list[str], kind: Kind | None) -> list[Hit]:
    """Return the best passage of each document."""
    words = look_up(w, texts)
    query = " OR ".join(map(phrase, texts))
    best = at_most_per_document(scored(w, query, words, kind, coverage_min=COVERAGE_MIN), 1)
    return [
        Hit(
            ref=row["ref"],
            sha=row["sha"],
            offset=row["start"],
            line=row["line"],
            heading=row["heading"],
            excerpt=excerpt(w, query, row["id"]),
            missing=missing(w, row["ref"], words),
        )
        for row in islice(best, RESULTS_MAX)
    ]


def select(
    w: Workspace, texts: list[str], kind: Kind | None, *, already: Set[int] = frozenset()
) -> list[Found]:
    """Return whole passages to read, several from one document, none of them `already` read.

    One shared word is enough here, because the reader decides what is an answer.
    """
    query = " OR ".join(map(phrase, texts))
    rows = scored(w, query, look_up(w, texts), kind, coverage_min=0.0)
    unread = (row for row in rows if row["id"] not in already)
    chosen = islice(at_most_per_document(unread, READ_PER_DOCUMENT_MAX), READ_PASSAGES_MAX)
    return [
        Found(
            id=row["id"],
            ref=row["ref"],
            sha=row["sha"],
            offset=row["start"],
            line=row["line"],
            passage=Readable(
                *w.db.execute(
                    "SELECT title, heading, body FROM index_text WHERE rowid=?", (row["id"],)
                ).fetchone()
            ),
        )
        for row in chosen
    ]
