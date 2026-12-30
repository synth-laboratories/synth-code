"""Follow the GEPA experiment receipts and AR run directory sources.

A follower keeps a ``FollowCursor``: per watched file its inode, byte offset and
mtime, plus the last event ``seq`` seen in the AR ``events.jsonl``. Each poll
compares the files against the cursor and names why it re-projects:

* ``unchanged`` – nothing moved; no projection, no publish (a heartbeat instead).
* ``replaced`` – a JSON document (plan, checkpoint or receipts) was rewritten.
* ``appended`` – a log grew in place; the new event lines continue the sequence.
* ``seq_gap`` – the appended events skip sequence numbers.
* ``truncated`` – a log is shorter than its offset.
* ``rotated`` – a log was replaced (new inode) or removed.

Every reason other than ``unchanged`` re-folds the whole run (the fold is bounded
by the readers), so a gap or a rewritten file is refreshed, never skipped. The
cursor travels inside the published fact, so a reattached follower resumes from
the gateway's latest fact: an unchanged run is not republished and the views keep
their selection.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from synth_code.limits import LIMITS

from synth_code_plugins._sdk.contracts import Health

from .ar_run import ArInputCode, ArInputError, read_run
from .experiments import board_from_receipts, read_receipts
from .glyph_state import publish_fact

__all__ = [
    "CURSOR_SCHEMA",
    "SOURCES",
    "CursorCode",
    "CursorError",
    "FileMark",
    "FollowCursor",
    "Refresh",
    "follow",
    "observe",
    "project",
    "with_cursor",
]

SOURCES = frozenset({"hillclimb-experiments", "hillclimb-ar"})
_TERMINAL = frozenset({"completed", "failed", "cancelled"})
_POLL_SECONDS = 1.0
_AR_FILES = (
    "events.jsonl",
    "temper_transitions.jsonl",
    "temper_checkpoint.json",
    "receipt.json",
    "resolved_plan.json",
    "preregistration.json",
)
# The final event precedes the runner's receipt rename. Bound the wait when a writer disappears.
_RECEIPT_POLLS_MAX = 3
_EVENTS = "events.jsonl"
_FILES_MAX = len(_AR_FILES)


class Refresh(StrEnum):
    INITIAL = "initial"
    UNCHANGED = "unchanged"
    APPENDED = "appended"
    REPLACED = "replaced"
    SEQ_GAP = "seq_gap"
    TRUNCATED = "truncated"
    ROTATED = "rotated"


# The run schemas sit at the gateway's schema node budget, so the cursor's wire
# property is an object whose shape ``FollowCursor.from_json`` checks strictly.
CURSOR_SCHEMA = {"type": "object"}


class CursorCode(StrEnum):
    MALFORMED = "hillclimb_follow_cursor_malformed"


class CursorError(ValueError):
    def __init__(self, code: CursorCode, cause: str) -> None:
        super().__init__(f"{code.value}: hillclimb follow cursor: {cause}")
        self.code = code
        self.cause = cause


def with_cursor(schema: dict) -> dict:
    """``schema`` with the optional follow ``cursor`` property."""
    return {**schema, "properties": {**schema["properties"], "cursor": CURSOR_SCHEMA}}


def _count(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise CursorError(CursorCode.MALFORMED, f"{field} is not a non-negative integer")
    return value


@dataclass(frozen=True, slots=True)
class FileMark:
    name: str
    inode: int
    offset: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class FollowCursor:
    files: tuple[FileMark, ...]
    seq: int | None = None

    def mark(self, name: str) -> FileMark | None:
        return next((mark for mark in self.files if mark.name == name), None)

    def to_json(self, refresh: Refresh) -> dict:
        wire: dict = {
            "files": [
                {"name": m.name, "inode": m.inode, "offset": m.offset, "mtime_ns": m.mtime_ns}
                for m in self.files
            ],
            "refresh": refresh.value,
        }
        if self.seq is not None:
            wire["seq"] = self.seq
        return wire

    @classmethod
    def from_json(cls, wire: object) -> FollowCursor | None:
        """A cursor from a published fact; ``None`` when the fact carries none."""
        if wire is None:
            return None
        if not isinstance(wire, dict) or not isinstance(wire.get("files"), list):
            raise CursorError(CursorCode.MALFORMED, "expected an object with a files list")
        if wire.get("refresh") not in {reason.value for reason in Refresh}:
            raise CursorError(CursorCode.MALFORMED, f"unknown refresh {wire.get('refresh')!r}")
        files = []
        for index, row in enumerate(wire["files"][:_FILES_MAX + 1]):
            name = row.get("name") if isinstance(row, dict) else None
            if not isinstance(name, str) or not 0 < len(name) <= 255:
                raise CursorError(CursorCode.MALFORMED, f"files[{index}] has no file name")
            files.append(FileMark(
                row["name"],
                *(_count(row.get(key), f"files[{index}].{key}") for key in ("inode", "offset", "mtime_ns")),
            ))
        if len(files) > _FILES_MAX:
            raise CursorError(CursorCode.MALFORMED, f"more than {_FILES_MAX} files")
        seq = wire.get("seq")
        return cls(tuple(files), None if seq is None else _count(seq, "seq"))


def _watched(source_id: str, path: Path) -> tuple[Path, ...]:
    if source_id == "hillclimb-experiments":
        return (path,)
    return tuple(path / name for name in _AR_FILES)


def _seqs(content: bytes) -> list[int]:
    seqs = []
    for line in content.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # torn trailing line; it is re-read once complete
        if isinstance(row, dict) and type(row.get("seq")) is int:
            seqs.append(row["seq"])
    return seqs


def _read(path: Path, start: int, end: int) -> bytes:
    with path.open("rb") as stream:
        stream.seek(start)
        return stream.read(max(0, end - start))


def _complete(content: bytes) -> int:
    """Bytes up to and including the last newline: a torn line is read again next poll."""
    return content.rfind(b"\n") + 1


def _is_log(name: str) -> bool:
    return name.endswith(".jsonl")


def observe(source_id: str, path: Path, cursor: FollowCursor | None) -> tuple[FollowCursor, Refresh]:
    """Compare the watched files against ``cursor``; return the next cursor and why it moved.

    Rotation and truncation are judged on the append-only ``.jsonl`` logs; JSON
    documents are atomically replaced by their writer (a new inode each write), so
    any change to one is ``replaced``. The most severe reason of the poll wins.
    """
    if cursor is None:
        marks, seq = _marks(source_id, path)
        return FollowCursor(marks, seq), Refresh.INITIAL
    reasons = [Refresh.UNCHANGED]
    seq = cursor.seq
    reread_events = False
    marks: list[FileMark] = []
    for file in _watched(source_id, path):
        before = cursor.mark(file.name)
        log = _is_log(file.name)
        try:
            info = file.stat()
        except FileNotFoundError:
            if before is not None:
                reasons.append(Refresh.ROTATED if log else Refresh.REPLACED)
                reread_events |= file.name == _EVENTS
            continue
        offset = info.st_size
        if before is None:
            reasons.append(Refresh.APPENDED if log else Refresh.REPLACED)
            reread_events |= file.name == _EVENTS
        elif (before.inode, before.offset, before.mtime_ns) == (info.st_ino, info.st_size, info.st_mtime_ns):
            pass
        elif not log:
            reasons.append(Refresh.REPLACED)
        elif before.inode != info.st_ino:
            reasons.append(Refresh.ROTATED)
            reread_events |= file.name == _EVENTS
        elif info.st_size < before.offset:
            reasons.append(Refresh.TRUNCATED)
            reread_events |= file.name == _EVENTS
        elif file.name == _EVENTS:
            tail = _read(file, before.offset, info.st_size)
            offset = before.offset + _complete(tail)
            appended = _seqs(tail[: _complete(tail)])
            gap = bool(appended) and seq is not None and appended[0] > seq + 1
            reasons.append(Refresh.SEQ_GAP if gap else Refresh.APPENDED)
            seq = max([*appended, *(() if seq is None else (seq,))], default=None)
        else:
            reasons.append(Refresh.APPENDED)
        marks.append(FileMark(file.name, info.st_ino, offset, info.st_mtime_ns))
    refresh = max(reasons, key=_SEVERITY.__getitem__)
    if reread_events:
        return FollowCursor(*_marks(source_id, path)), refresh
    return FollowCursor(tuple(marks), seq), refresh


_SEVERITY = {
    Refresh.UNCHANGED: 0,
    Refresh.REPLACED: 1,
    Refresh.APPENDED: 2,
    Refresh.SEQ_GAP: 3,
    Refresh.TRUNCATED: 4,
    Refresh.ROTATED: 5,
    Refresh.INITIAL: 6,
}


def _marks(source_id: str, path: Path) -> tuple[tuple[FileMark, ...], int | None]:
    """Fresh marks for every watched file; the events log is read whole for its last seq."""
    marks = []
    seq = None
    for file in _watched(source_id, path):
        try:
            info = file.stat()
        except FileNotFoundError:
            continue
        offset = info.st_size
        if file.name == _EVENTS and source_id == "hillclimb-ar":
            content = _read(file, 0, info.st_size)
            offset = _complete(content)
            seq = max(_seqs(content[:offset]), default=None)
        marks.append(FileMark(file.name, info.st_ino, offset, info.st_mtime_ns))
    return tuple(marks), seq



def project(source_id: str, path: Path) -> dict:
    if source_id == "hillclimb-experiments":
        return board_from_receipts(*read_receipts(path))
    return read_run(path)


def _fold(payload: dict | None) -> dict | None:
    return None if payload is None else {k: v for k, v in payload.items() if k != "cursor"}


def _latest(source) -> dict | None:
    snapshot = source.gateway.send("source.snapshot", source=source.identity)
    payload = snapshot.get("facts", {}).get("state", {}).get("fact", {}).get("payload")
    return payload if isinstance(payload, dict) and "run" in payload else None


def follow(
    source,
    endpoint: str | None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    if not endpoint:
        raise ValueError(f"{source.spec.id} requires a run directory or receipts file endpoint")
    path = Path(endpoint).resolve(strict=True)
    # Reattach: resume from the cursor in the gateway's latest fact for this source.
    previous = _latest(source)
    cursor = FollowCursor.from_json(previous.get("cursor")) if previous is not None else None
    if cursor is None:
        previous = None
    bound = False
    receipt_polls = 0
    heard = clock()
    while True:
        cursor, refresh = observe(source.spec.id, path, cursor)
        # Revalidate the local artifacts on reattachment, even for a pre-evidence cursor.
        revalidate = not bound and source.spec.id == "hillclimb-ar"
        if refresh is Refresh.UNCHANGED and previous is not None and not revalidate:
            payload = previous
        else:
            payload = project(source.spec.id, path) | {"cursor": cursor.to_json(refresh)}
        if not bound:
            source.bind_job(payload["run"], {"run": payload["run"]})
            source.health(Health.CONNECTED)
            bound = True
            if _fold(payload) == _fold(previous):
                source.update(previous)  # restore the live frame; the fact is unchanged
        if previous is not None and previous["run"] != payload["run"]:
            raise ArInputError(
                ArInputCode.RUN_IDENTITY_CHANGED, f"{previous['run']} -> {payload['run']}"
            )
        if _fold(payload) != _fold(previous):
            publish_fact(source, payload)
            source.update(payload)
            previous = payload
            heard = clock()
        elif clock() - heard >= LIMITS.source_heartbeat_seconds:
            # An unchanged run sends no frame; the heartbeat keeps the daemon from
            # declaring a live producer silent.
            source.health(Health.CONNECTED)
            heard = clock()
        awaiting_receipt = (
            source.spec.id == "hillclimb-ar"
            and payload["status"] == "completed"
            and payload.get("result_evidence") == "pending"
            and cursor.mark("receipt.json") is None
        )
        if awaiting_receipt and receipt_polls < _RECEIPT_POLLS_MAX:
            receipt_polls += 1
        elif payload["status"] in _TERMINAL:
            return
        sleep(_POLL_SECONDS)
