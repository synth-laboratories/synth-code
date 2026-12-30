"""Keep the local search index equal to its approved sources."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from core import Workspace, check, digest, encode
from index_files import ApprovedFile, Skip, Skipped, approved_files, is_granted
from index_limits import CHECKPOINT_BYTES, FILE_BYTES_MAX, TRACES_MAX
from index_text import Lines, passages, title_of, whole_lines
import model_step

__all__ = [
    "Kind",
    "Original",
    "Refusal",
    "found_lines",
    "prepare",
    "read_original",
    "reconcile",
    "report",
]

# Part of every stamp, so changing how documents are split indexes them again.
SPLIT = "p2"


class Kind(StrEnum):
    """Where a document comes from; the first part of its reference."""

    FILE = "file"
    FORGE = "forge"
    RHODES = "rhodes"


class Refusal(StrEnum):
    """Why a request or a stored hit cannot be served."""

    CHANGED = "changed"
    INACCESSIBLE = "inaccessible"
    INVALID_OFFSET = "invalid_offset"
    INVALID_QUERY = "invalid_query"
    INVALID_READER = "invalid_reader"
    INVALID_SOURCE = "invalid_source"
    MISSING = "missing"
    MOVED = "moved"
    NO_READER = "no_reader"
    UNVERIFIED_ANSWER = "unverified_answer"
    WITHDRAWN = "withdrawn"
    WITHDRAWN_OR_MISSING = "withdrawn_or_missing"


@dataclass(frozen=True, slots=True)
class Record:
    """One local Forge revision or Rhodes trace as searchable text."""

    ref: str
    title: str
    body: str
    sha: str
    # What the program shows for a trace. Its JSON has none of these words, so they are indexed too.
    heading: str = ""
    summary: str | None = None

    @property
    def stamp(self) -> str:
        return f"{SPLIT}:{self.sha}:{self.heading}"

    @classmethod
    def forge(cls, row: dict[str, Any]) -> Record:
        ref = f"{Kind.FORGE}:{row['id']}@{row['revision']}"
        return cls(ref, row["title"], row["title"] + "\n" + row["body"], row["digest"])

    @classmethod
    def rhodes(cls, row: dict[str, Any], answered_by: str) -> Record:
        # The reference counts steps from 0 and is stored in findings. People see rollouts from 1.
        body = encode(row)
        ref = f"{Kind.RHODES}:{row['trial']}@{row['step']}"
        rollout = f"Rollout {row['step'] + 1} · {'Passed' if row['matched'] else 'Missed'}"
        return cls(
            ref,
            row["trial"],
            body,
            digest(body.encode()),
            heading=f"{rollout} · {answered_by}",
            summary=f"{rollout} · {row['elapsed_ms']} ms · {answered_by}",
        )


@dataclass(frozen=True, slots=True)
class Original:
    """The current bytes behind a reference, the digest that names them and a trace's one line."""

    data: bytes
    sha: str
    summary: str | None = None


def prepare(w: Workspace) -> None:
    w.db.execute("CREATE TABLE IF NOT EXISTS sources(path TEXT PRIMARY KEY)")
    w.db.execute(
        """CREATE TABLE IF NOT EXISTS index_reader(
           provider TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL)"""
    )
    w.db.execute("DROP TABLE IF EXISTS docs")  # The whole-file index before 0.0.7.
    w.db.execute(
        """CREATE TABLE IF NOT EXISTS index_docs(
           ref TEXT PRIMARY KEY, sha TEXT, stamp TEXT NOT NULL, skipped TEXT,
           CHECK((sha IS NULL) != (skipped IS NULL)))"""
    )
    w.db.execute(
        """CREATE TABLE IF NOT EXISTS index_passages(
           id INTEGER PRIMARY KEY, ref TEXT NOT NULL, start INTEGER NOT NULL,
           line INTEGER NOT NULL, heading TEXT NOT NULL)"""
    )
    w.db.execute("CREATE INDEX IF NOT EXISTS index_passages_ref ON index_passages(ref)")
    w.db.execute(
        """CREATE VIRTUAL TABLE IF NOT EXISTS index_text USING fts5(
           title, heading, body, tokenize='porter unicode61 remove_diacritics 2')"""
    )


def has_table(w: Workspace, name: str) -> bool:
    return bool(w.rows("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))


def is_available(w: Workspace, kind: Kind) -> bool:
    """Whether the plugin that owns these records is enabled and has made any."""
    table = {Kind.FORGE: "records", Kind.RHODES: "traces"}[kind]
    return w.generation(kind) is not None and has_table(w, table)


def answered_by(w: Workspace, trial: str | None = None) -> dict[str, str]:
    """The model of one trial or of all, as it is shown. A stand-in is always named beside it."""
    trials = w.rows(
        "SELECT id, model, json_extract(spec, ?) AS stand_in FROM trials WHERE ? IS NULL OR id=?",
        (f"$.{model_step.STAND_IN}", trial, trial),
    )
    return {t["id"]: t["model"] + (" · Stand-in" if t["stand_in"] else "") for t in trials}


def records(w: Workspace, skipped: Skipped) -> Iterator[Record]:
    if is_available(w, Kind.FORGE):
        yield from map(Record.forge, w.rows("SELECT * FROM records"))
    if is_available(w, Kind.RHODES):
        older = w.rows("SELECT count(*) AS n FROM traces")[0]["n"] - TRACES_MAX
        if older > 0:
            skipped.add(Skip.OLDER_TRACE, Kind.RHODES, count=older)
        newest = w.rows("SELECT * FROM traces ORDER BY rowid DESC LIMIT ?", (TRACES_MAX,))
        models = answered_by(w)
        yield from (Record.rhodes(row, models[row["trial"]]) for row in newest)


def forget(w: Workspace, ref: str) -> None:
    for row in w.rows("SELECT id FROM index_passages WHERE ref=?", (ref,)):
        w.db.execute("DELETE FROM index_text WHERE rowid=?", (row["id"],))
    w.db.execute("DELETE FROM index_passages WHERE ref=?", (ref,))
    w.db.execute("DELETE FROM index_docs WHERE ref=?", (ref,))


def store(w: Workspace, record: Record, stamp: str) -> None:
    forget(w, record.ref)
    w.db.execute("INSERT INTO index_docs VALUES(?,?,?,NULL)", (record.ref, record.sha, stamp))
    for passage in passages(record.body):
        heading = record.heading or passage.heading
        added = w.db.execute(
            "INSERT INTO index_passages(ref,start,line,heading) VALUES(?,?,?,?)",
            (record.ref, passage.start, passage.line, heading),
        )
        w.db.execute(
            "INSERT INTO index_text(rowid,title,heading,body) VALUES(?,?,?,?)",
            (added.lastrowid, record.title, heading, passage.text),
        )


def store_file(w: Workspace, file: ApprovedFile, ref: str, stamp: str) -> Skip | None:
    """Index one file, or record why its bytes are not searchable."""
    try:
        data = file.path.read_bytes()
        body = data.decode("utf8")
    except UnicodeDecodeError:
        reason = Skip.NOT_UTF8
    except OSError:
        reason = Skip.UNREADABLE
    else:
        store(w, Record(ref, title_of(file.name, body), body, digest(data)), stamp)
        return None
    forget(w, ref)
    w.db.execute("INSERT INTO index_docs VALUES(?,NULL,?,?)", (ref, stamp, reason))
    return reason


def reconcile(w: Workspace, *, checkpoint: int = CHECKPOINT_BYTES) -> Skipped:
    """Index what changed, drop what was withdrawn, and report what was left out."""
    skipped = Skipped()
    known = {row["ref"]: row for row in w.rows("SELECT * FROM index_docs")}
    unsaved = 0
    for file in approved_files(w, skipped):
        ref, stamp = f"{Kind.FILE}:{file.name}", f"{SPLIT}:{file.stamp}"
        prior = known.pop(ref, None)
        if prior is not None and prior["stamp"] == stamp:
            reason = Skip(prior["skipped"]) if prior["skipped"] is not None else None
        else:
            reason = store_file(w, file, ref, stamp)
            unsaved += file.size
        if reason is not None:
            skipped.add(reason, file.name)
        if unsaved >= checkpoint:
            w.db.commit()
            w.db.execute("BEGIN IMMEDIATE")
            unsaved = 0
    for record in records(w, skipped):
        prior = known.pop(record.ref, None)
        if prior is None or prior["stamp"] != record.stamp:
            store(w, record, record.stamp)
    for ref in known:
        forget(w, ref)
    return skipped


def report(w: Workspace, skipped: Skipped) -> dict[str, Any]:
    documents = w.rows("SELECT count(*) AS n FROM index_docs WHERE skipped IS NULL")
    stored = w.rows("SELECT count(*) AS n FROM index_passages")
    return {
        "documents": documents[0]["n"],
        "passages": stored[0]["n"],
        "skipped": dict(sorted(skipped.counts.items())),
        "skipped_examples": skipped.examples,
    }


def found_lines(w: Workspace, ref: str, sha: str, offset: int) -> Lines | None:
    """The lines of the passage at `offset`, as they were in version `sha`.

    None once a search has indexed a newer version, because no text of an older one is kept.
    """
    rows = w.rows(
        """SELECT p.start, t.body FROM index_passages p JOIN index_text t ON t.rowid=p.id
           JOIN index_docs d ON d.ref=p.ref WHERE p.ref=? AND d.sha=? ORDER BY p.start""",
        (ref, sha),
    )
    found = next((row for row in reversed(rows) if row["start"] <= offset), None)
    if found is None:
        return None
    body = "".join(row["body"] for row in rows)
    return whole_lines(body, found["start"], found["start"] + len(found["body"]))


def read_file(w: Workspace, name: str) -> Original:
    path = w.source(name)
    check(is_granted(w, path), Refusal.WITHDRAWN)
    check(path.exists(), Refusal.MISSING)
    check(path.is_file(), Refusal.INACCESSIBLE)
    try:
        # Only files within the limit are ever indexed. One more byte is enough to
        # give a file that outgrew it another digest, so `open` reports a change.
        with path.open("rb") as source:
            data = source.read(FILE_BYTES_MAX + 1)
    except OSError as error:
        raise ValueError(Refusal.INACCESSIBLE) from error
    return Original(data, digest(data))


def read_record(w: Workspace, kind: Kind, key: str) -> Original:
    check(is_available(w, kind), Refusal.WITHDRAWN_OR_MISSING)
    name, _, number = key.rpartition("@")
    if kind is Kind.FORGE:
        found = w.rows("SELECT * FROM records WHERE id=? AND revision=?", (name, number))
        check(found, Refusal.WITHDRAWN_OR_MISSING)
        record = Record.forge(found[0])
    else:
        found = w.rows("SELECT * FROM traces WHERE trial=? AND step=?", (name, number))
        check(found, Refusal.WITHDRAWN_OR_MISSING)
        record = Record.rhodes(found[0], answered_by(w, name)[name])
    return Original(record.body.encode(), record.sha, record.summary)


def read_original(w: Workspace, ref: str) -> Original:
    """Read a reference from its source, not from the index."""
    kind, _, key = ref.partition(":")
    check(kind in set(Kind), Refusal.WITHDRAWN_OR_MISSING)
    return read_file(w, key) if kind == Kind.FILE else read_record(w, Kind(kind), key)
