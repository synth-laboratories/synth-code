"""The names of indexed documents: the one on screen, and what `/index open WORDS` means.

The index stores `file:PATH`, `forge:ID@REVISION` and `rhodes:TRIAL@STEP`, where a step counts from
0. A person sees and types `PATH`, `ID@vREVISION` and `TRIAL · Rollout N`, where N counts from 1. A
stored reference still opens the document it always named.

A person types what the search printed: a name, its hash, both, or the row number. The answer is a
reference with the full hash to open, so "Changed" and "Withdrawn" are said by the index about a
document it really held. Any other words name nothing in the index.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from .limits import LIMITS

__all__ = ["NotIndexed", "Several", "SourceKind", "Target", "held", "resolve", "shown_name"]

HASH = re.compile(r"[0-9a-f]{6,64}")
ROW = re.compile(r"[0-9]{1,3}")
DIVIDER = "·"  # Between the parts of a printed result.
NUMBERED = re.compile(r"(?P<name>[A-Za-z0-9_.-]+)@(?P<number>[0-9]{1,9})")
TYPED_REVISION = re.compile(r"(?P<name>[A-Za-z0-9_.-]+)@v(?P<number>[0-9]{1,9})")
TYPED_ROLLOUT = re.compile(r"(?P<name>[A-Za-z0-9_.-]+) rollout (?P<number>[1-9][0-9]{0,8})", re.IGNORECASE)


class SourceKind(StrEnum):
    """The first part of a stored reference."""

    FILE = "file"
    FORGE = "forge"
    RHODES = "rhodes"


class Document(Protocol):
    @property
    def ref(self) -> str: ...

    @property
    def sha(self) -> str: ...


@dataclass(frozen=True, slots=True)
class Target:
    """One document at one version."""

    ref: str
    sha: str


@dataclass(frozen=True, slots=True)
class Several:
    """Documents that all fit what was typed."""

    refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NotIndexed:
    """Neither the last search nor the index has it."""


def shown_name(ref: str) -> str:
    """The name on screen of the document REF names."""
    kind, _, rest = ref.partition(":")
    if kind == SourceKind.FILE:
        return rest
    numbered = NUMBERED.fullmatch(rest)
    if numbered and kind == SourceKind.FORGE:
        return f"{numbered['name']}@v{numbered['number']}"
    if numbered and kind == SourceKind.RHODES:
        return f"{numbered['name']} {DIVIDER} Rollout {int(numbered['number']) + 1}"
    return ref


def _refs(name: str) -> tuple[str, ...]:
    """Every reference that NAME, as printed or as stored, can stand for."""
    refs = [name, f"{SourceKind.FILE}:{name}"]
    if revision := TYPED_REVISION.fullmatch(name):
        refs.append(f"{SourceKind.FORGE}:{revision['name']}@{revision['number']}")
    if rollout := TYPED_ROLLOUT.fullmatch(name):
        refs.append(f"{SourceKind.RHODES}:{rollout['name']}@{int(rollout['number']) - 1}")
    return tuple(refs)


def held(database: Path, *, name: str | None = None, start: str = "") -> tuple[Target, ...]:
    """Documents the index holds with this NAME and a hash that begins with START. Reads only."""
    refs = () if name is None else _refs(name)
    where = f"ref IN ({', '.join('?' * len(refs))}) AND" if refs else ""
    # START is hex, so the pattern has no other wildcard.
    query = f"SELECT ref, sha FROM index_docs WHERE {where} sha LIKE ? ORDER BY ref LIMIT {LIMITS.local_index_results}"
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
            return tuple(Target(str(ref), str(sha)) for ref, sha in db.execute(query, (*refs, f"{start}%")))
    except sqlite3.OperationalError:
        return ()  # An index that was never filled has no file, or no documents table.


def _one(found: Sequence[Document]) -> Target | Several | None:
    if len(found) > 1:
        return Several(tuple(document.ref for document in found))
    return Target(found[0].ref, found[0].sha) if found else None


def resolve(words: Sequence[str], hits: Sequence[Document], database: Path) -> Target | Several | NotIndexed:
    """The document WORDS name. HITS are the last search's results, in the order it printed them."""
    typed = [word for word in words if word != DIVIDER]
    if not typed:
        return NotIndexed()
    *before, last = typed
    if not before and ROW.fullmatch(last):
        row = int(last)
        return _one(hits[row - 1 : row] if row else ()) or NotIndexed()
    if not before and HASH.fullmatch(last):
        shown = [hit for hit in hits if hit.sha.startswith(last)]
        return _one(shown) or _one(held(database, start=last)) or NotIndexed()
    # A name can hold spaces, and its last word can look like a hash.
    readings = [(" ".join(before), last)] if before and HASH.fullmatch(last) else []
    for name, start in (*readings, (" ".join(typed), "")):
        refs = _refs(name)
        shown = [hit for hit in hits if hit.ref in refs and hit.sha.startswith(start)]
        if found := _one(shown) or _one(held(database, name=name, start=start)):
            return found
    return NotIndexed()
