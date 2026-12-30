"""Answer a question from approved sources, or say that they do not state it."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from functools import partial
from typing import Any

from core import Workspace, check, identifier
from index_labels import describe
from index_limits import CLOSEST_MAX, LOOKS_MAX
from index_reader import RULES, Reading, ReplyError, Step, read
from index_search import Found, Look, select
from index_store import Kind, Refusal, prepare, read_original, reconcile
from index_text import terms
import model_step

__all__ = ["Reader", "answer", "reader_of", "set_reader"]


class Outcome(StrEnum):
    """`no_match` means no passage shares enough words, so nothing was read."""

    ANSWERED = "answered"
    NO_ANSWER = "no_answer"
    NO_MATCH = "no_match"


@dataclass(frozen=True, slots=True)
class Reader:
    """The model an owner allows to read passages from approved sources."""

    provider: str
    model: str
    effort: str

    def __post_init__(self) -> None:
        check(self.provider in model_step.PROVIDERS, Refusal.INVALID_READER)
        check(self.effort in model_step.EFFORTS, Refusal.INVALID_READER)
        identifier(self.model)

    def step(self) -> Step:
        return partial(model_step.step, asdict(self), instructions=RULES)


def reader_of(w: Workspace) -> Reader | None:
    rows = w.rows("SELECT provider, model, effort FROM index_reader")
    return Reader(**rows[0]) if rows else None


def set_reader(w: Workspace, a: dict[str, Any]) -> dict[str, str] | None:
    """Show the reader, replace it, or turn it off with `{"off": true}`."""
    if a == {"off": True}:
        w.db.execute("DELETE FROM index_reader")
    elif a:
        named = {"provider", "model"}
        check(named <= set(a) <= named | {"effort"}, Refusal.INVALID_READER)
        reader = Reader(a["provider"], a["model"], a.get("effort", "low"))
        w.db.execute("DELETE FROM index_reader")
        w.db.execute(
            "INSERT INTO index_reader VALUES(?,?,?)",
            (reader.provider, reader.model, reader.effort),
        )
    current = reader_of(w)
    return asdict(current) if current else None


@contextmanager
def transaction(w: Workspace) -> Generator[None]:
    w.db.execute("BEGIN IMMEDIATE")
    try:
        yield
        w.db.commit()
    except BaseException:
        w.db.rollback()
        raise


def cite(w: Workspace, found: Found, start: int, end: int) -> dict[str, Any]:
    """Cite the document's current text; an edit or withdrawal while reading is refused."""
    original = read_original(w, found.ref)
    check(original.sha == found.sha, Refusal.CHANGED)
    offset = found.offset + start
    text = original.data.decode("utf8")[offset : found.offset + end]
    return {
        "ref": found.ref,
        "sha": found.sha,
        "offset": offset,
        "length": len(text),
        "line": found.line + found.passage.text.count("\n", 0, start),
        "quote": text,
    } | describe(w, found.ref, offset, offset + len(text))


def closest(w: Workspace, passages: Sequence[Found]) -> list[dict[str, Any]]:
    """The first documents read, so a person can check a null answer."""
    first = {found.ref: found for found in reversed(passages)}
    ordered = sorted(first.values(), key=passages.index)[:CLOSEST_MAX]
    return [
        {
            "ref": found.ref,
            "sha": found.sha,
            "offset": found.offset,
            "line": found.line,
            "heading": found.passage.heading,
        }
        | describe(w, found.ref, found.offset, found.offset + len(found.passage.text))
        for found in ordered
    ]


def result(
    w: Workspace, looks: Sequence[Look], readings: Sequence[Reading], unread: int
) -> dict[str, Any]:
    last = readings[-1]
    read_last = looks[-1].passages
    evidence = [cite(w, read_last[quote.passage], quote.start, quote.end) for quote in last.quotes]
    return {
        "outcome": Outcome.NO_ANSWER if last.answer is None else Outcome.ANSWERED,
        "answer": last.answer,
        "evidence": evidence,
        "asks": last.asks,
        "closest": closest(w, looks[0].passages) if last.answer is None else [],
        "passages_read": sum(len(look.passages) for look in looks),
        "passages_unread": unread,
        "also_looked_for": readings[0].look_for if len(readings) > 1 else (),
        "usage": [counts for reading in readings for counts in reading.usage],
    }


NOTHING_READ = {
    "outcome": Outcome.NO_MATCH,
    "answer": None,
    "evidence": [],
    "asks": None,
    "closest": [],
    "passages_read": 0,
    "passages_unread": 0,
    "also_looked_for": [],
    "usage": [],
}


def answer(w: Workspace, question: str, words: list[str], kind: Kind | None) -> dict[str, Any]:
    """Read the likeliest passages, look once more at others, then cite.

    A search can match more passages than two looks read. `passages_unread` counts
    them, because a null answer says nothing about those.

    No transaction is open while the model reads. The index can change between
    looks, so every citation is checked against the current source at the end.
    """
    with transaction(w):
        prepare(w)
        reader = reader_of(w)
        if reader is None:
            raise ValueError(Refusal.NO_READER)
        reconcile(w)
        look = select(w, words, kind)
        generation = w.generation("index")
    looks: list[Look] = []
    readings: list[Reading] = []
    while look.passages:
        looks.append(look)
        try:
            reading = read(question, [found.passage for found in look.passages], reader.step())
        except ReplyError as error:
            raise ValueError(Refusal.UNVERIFIED_ANSWER) from error
        readings.append(reading)
        others = terms(" ".join(reading.look_for))
        more = others or look.unread
        if reading.answer is not None or not more or len(looks) == LOOKS_MAX:
            break
        already = [found for look in looks for found in look.passages]
        with transaction(w):
            look = select(w, words, kind, others=others, already=already)
    if not readings:
        return NOTHING_READ
    with transaction(w):
        check(w.generation("index") == generation, "plugin_disabled")
        return result(w, looks, readings, look.unread)
