"""Paged event fields, including persisted v2 attribution during journal cutover."""

from typing import Any, Literal, NotRequired, TypedDict


class Event(TypedDict):
    version: int
    run: str
    seq: int
    kind: str
    cause: int
    payload: dict[str, Any]
    event_id: NotRequired[str]
    at: NotRequired[str | None]
    actor: NotRequired[str | None]
    turn: NotRequired[str | None]
    profile: NotRequired[str | None]
    operation: NotRequired[str | None]
    schema: NotRequired[Literal["synth-code.v2"]]
    id: NotRequired[str]
    kind_version: NotRequired[int]
    committed_at: NotRequired[str]
    actor_ref: NotRequired[dict[str, str]]
    subject: NotRequired[dict[str, str]]
    cause_ref: NotRequired[dict[str, str]]


class Batch(TypedDict):
    version: int
    run: str
    after: int
    cursor: int
    head: int
    terminal: bool
    events: list[Event]
