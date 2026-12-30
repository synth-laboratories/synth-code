"""Agent tools: record and retrieve Pressure feedback, scoped to project or user.

Pressure is agent-writable (roadmap §3.3), so `record` and `supersede` need no approval
beyond the pack being enabled. Every retrieval goes through the journaled read path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

from synth_code.memory import EntryId, MemoryEntryInvalid, MemoryHome, WriteReceipt
from synth_code.memory.errors import MemoryStage
from synth_code.memory.journal import ReadSink

from .book import PressureBook
from .records import FeedbackKind, FeedbackScope, PressureRecord, RecordState

__all__ = ["RECORD_TOOL", "RETRIEVE_TOOL", "RecordArgs", "RetrieveArgs", "call_record", "call_retrieve"]

RECORD_TOOL = "pressure_record"
RETRIEVE_TOOL = "pressure_retrieve"
_KEYS = frozenset({"kind", "title", "body", "scope", "tags", "supersedes"})


class ReceiptWire(TypedDict):
    id: str
    scope: str
    path: str
    commit: str
    redacted: list[str]


class RecordWire(TypedDict):
    id: str
    kind: str
    title: str
    body: str
    scope: str
    commit: str | None
    state: str
    superseded_by: str | None


@dataclass(frozen=True, slots=True)
class RecordArgs:
    record: PressureRecord
    scope: FeedbackScope

    @classmethod
    def decode(cls, raw: dict[str, object]) -> RecordArgs:
        if not raw.keys() <= _KEYS or not {"kind", "title", "body", "scope"} <= raw.keys():
            raise _invalid("pressure_record takes kind, title, body, scope and optional tags, supersedes")
        kind, title, body, scope = raw["kind"], raw["title"], raw["body"], raw["scope"]
        tags, supersedes = raw.get("tags", []), raw.get("supersedes")
        if not all(isinstance(value, str) for value in (kind, title, body, scope)):
            raise _invalid("kind, title, body and scope must be strings")
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise _invalid("tags must be a list of strings")
        if supersedes is not None and not isinstance(supersedes, str):
            raise _invalid("supersedes must be a record id")
        assert isinstance(kind, str) and isinstance(scope, str)
        assert isinstance(title, str) and isinstance(body, str)
        try:
            parsed_kind, parsed_scope = FeedbackKind(kind), FeedbackScope(scope)
            record = PressureRecord(
                parsed_kind, title, body, tuple(tags),
                None if supersedes is None else EntryId(supersedes),
            )
        except ValueError as error:
            raise _invalid(str(error)) from error
        return cls(record, parsed_scope)


@dataclass(frozen=True, slots=True)
class RetrieveArgs:
    kind: FeedbackKind | None
    state: RecordState | None

    @classmethod
    def decode(cls, raw: dict[str, object]) -> RetrieveArgs:
        if not raw.keys() <= {"kind", "state"}:
            raise _invalid("pressure_retrieve takes optional kind and state")
        kind, state = raw.get("kind"), raw.get("state")
        try:
            return cls(
                None if kind is None else FeedbackKind(str(kind)),
                None if state is None else RecordState(str(state)),
            )
        except ValueError as error:
            raise _invalid(str(error)) from error


def call_record(home: MemoryHome, raw: dict[str, object]) -> ReceiptWire:
    args = RecordArgs.decode(raw)
    book = PressureBook(home)
    if args.record.supersedes is None:
        receipt = book.record(args.record, args.scope)
    else:
        receipt = book.supersede(args.record.supersedes, args.record, args.scope)
    return _receipt(receipt)


def call_retrieve(home: MemoryHome, sink: ReadSink, raw: dict[str, object]) -> list[RecordWire]:
    """Matching records, each read through `sink` so the turn journals path and commit."""
    args = RetrieveArgs.decode(raw)
    book = PressureBook(home, sink)
    out: list[RecordWire] = []
    rows = book.readable()
    named = {row.resolved.entry.id for row in rows}
    for row in rows:
        if args.kind not in (None, row.record.kind) or args.state not in (None, row.state):
            continue
        record = book.read(row.resolved.entry.id)
        out.append(RecordWire(
            id=str(row.resolved.entry.id), kind=record.kind.value, title=record.title,
            body=record.body, scope=row.resolved.scope.value,
            commit=None if row.resolved.commit is None else str(row.resolved.commit),
            state=row.state.value,
            superseded_by=None if row.superseded_by is None else (
                str(row.superseded_by) if row.superseded_by in named else "an entry of a stricter project"),
        ))
    return out


def _receipt(receipt: WriteReceipt) -> ReceiptWire:
    return ReceiptWire(
        id=str(receipt.id), scope=receipt.scope.value, path=str(receipt.path),
        commit=str(receipt.commit), redacted=[kind.value for kind in receipt.redacted],
    )


def _invalid(cause: str) -> MemoryEntryInvalid:
    return MemoryEntryInvalid(MemoryStage.DECODE, cause)
