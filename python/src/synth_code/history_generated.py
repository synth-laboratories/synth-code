"""Generated from schema/history-v2.json. Do not edit."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

SCHEMA_SHA256 = 'dbf64e431f909cad71fb1e904d2940349a23e8091e7ddbe99bb77fcd0273dc6d'
__all__ = ['Actor', 'BlobRef', 'Cause', 'DurableEvent', 'HistoryChange', 'HistorySchema', 'HistorySnapshot', 'InputPart', 'MessagePhase', 'Subject', 'TranscriptRow']

class Actor1(TypedDict):
    kind: Literal['owner']

class Actor2(TypedDict):
    kind: Literal['engine']

class Actor3(TypedDict):
    id: str
    kind: Literal['agent']

class Actor4(TypedDict):
    id: str
    kind: Literal['provider']

class Actor5(TypedDict):
    id: str
    kind: Literal['plugin']

Actor = Actor1 | Actor2 | Actor3 | Actor4 | Actor5

class BlobRef(TypedDict):
    bytes: int
    sha256: str

class Cause1(TypedDict):
    id: str
    kind: Literal['input']

class Cause2(TypedDict):
    id: str
    kind: Literal['turn']

class Cause3(TypedDict):
    id: str
    kind: Literal['tool']

class Cause4(TypedDict):
    id: str
    kind: Literal['effect']

class Cause5(TypedDict):
    id: str
    kind: Literal['node']

class Cause6(TypedDict):
    kind: Literal['system']
    reason: str

Cause = Cause1 | Cause2 | Cause3 | Cause4 | Cause5 | Cause6

class DurableEvent(TypedDict):
    actor: str
    actor_ref: Actor
    at: str
    cause: int
    cause_ref: Cause
    committed_at: str
    event_id: str
    history_change: NotRequired[HistoryChange | None]
    id: str
    kind: str
    kind_version: int
    links: NotRequired[list[Any] | None]
    operation: NotRequired[Any]
    payload: dict[str, Any]
    profile: NotRequired[str | None]
    run: str
    schema: HistorySchema
    seq: int
    source_schema: NotRequired[Any]
    subject: Subject
    turn: NotRequired[str | None]
    version: int

class HistoryChange(TypedDict):
    cursor: int
    display: bool
    upsert: NotRequired[TranscriptRow | None]

HistorySchema = Literal['synth-code.v2']

class InputPart1(TypedDict):
    text: str
    type: Literal['text']

class InputPart2(TypedDict):
    bytes: int
    sha256: str
    type: Literal['blob']

InputPart = InputPart1 | InputPart2

MessagePhase = Literal['commentary', 'final']

class Subject1(TypedDict):
    id: str
    kind: Literal['run']

class Subject2(TypedDict):
    id: str
    kind: Literal['input']

class Subject3(TypedDict):
    id: str
    kind: Literal['turn']

class Subject4(TypedDict):
    id: str
    kind: Literal['tool']

class Subject5(TypedDict):
    id: str
    kind: Literal['effect']

class Subject6(TypedDict):
    id: str
    kind: Literal['node']

class Subject7(TypedDict):
    id: str
    kind: Literal['provider']

class Subject8(TypedDict):
    id: str
    kind: Literal['viewer']

class Subject9(TypedDict):
    id: str
    kind: Literal['source']

class Subject10(TypedDict):
    id: str
    kind: Literal['message']

class Subject11(TypedDict):
    id: str
    kind: Literal['config']

class Subject12(TypedDict):
    id: str
    kind: Literal['approval']

class Subject13(TypedDict):
    id: str
    kind: Literal['artifact']

class Subject14(TypedDict):
    id: str
    kind: Literal['wake']

class Subject15(TypedDict):
    id: str
    kind: Literal['job']

class Subject16(TypedDict):
    id: str
    kind: Literal['machine']

Subject = Subject1 | Subject2 | Subject3 | Subject4 | Subject5 | Subject6 | Subject7 | Subject8 | Subject9 | Subject10 | Subject11 | Subject12 | Subject13 | Subject14 | Subject15 | Subject16

class TranscriptRow1(TypedDict):
    id: str
    kind: Literal['input']
    parts: list[InputPart]
    seq: int
    target: str

class TranscriptRow2(TypedDict):
    index: int
    kind: Literal['message']
    message_id: str
    phase: MessagePhase
    role: str
    seq: int
    stream_final: bool
    text: NotRequired[str | None]
    text_ref: NotRequired[BlobRef | None]
    turn: str

class TranscriptRow3(TypedDict):
    actions: list[Any]
    finish: NotRequired[Any]
    kind: Literal['tool']
    parent_tool_id: NotRequired[str | None]
    seq: int
    target: str
    tool_id: str
    tool_kind: str
    turn: str

class TranscriptRow4(TypedDict):
    item: str
    kind: Literal['reasoning']
    seq: int
    text: NotRequired[str | None]
    text_ref: NotRequired[BlobRef | None]
    turn: str

TranscriptRow = TranscriptRow1 | TranscriptRow2 | TranscriptRow3 | TranscriptRow4

class HistorySnapshot(TypedDict):
    active_turns: list[DurableEvent]
    approvals: list[DurableEvent]
    before: NotRequired[int | None]
    cursor: int
    open_tools: list[TranscriptRow]
    rows: list[DurableEvent]
    run: str
    schema: HistorySchema
    transcript: list[TranscriptRow]
