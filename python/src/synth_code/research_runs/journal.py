"""The record of a run. The session's runtime keeps it; this package keeps no second copy."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from synth_code.client import Client, Rejected

from .errors import ResearchCode, ResearchRefused, Stage
from .fields import canonical

__all__ = ("Entry", "EntryKind", "MemoryJournal", "RunJournal", "RuntimeJournal", "run_name")

DIALECT = "synth.research-run"
SCHEMA_REF = "synth.research-run.v1"
VIEW = "research-run"
_PLUGIN = "core"
_MAX_ENTRY_BYTES = 32 * 1024
_PAGE = 100
_RUN = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")


class EntryKind(StrEnum):
    OPENED = "opened"
    CALL_INTENDED = "call.intended"
    CALL_SETTLED = "call.settled"
    CALL_IN_DOUBT = "call.in-doubt"
    SPEND_DENIED = "spend.denied"
    SCORED = "scored"
    DECIDED = "decided"
    CONTROL = "control"


@dataclass(frozen=True, slots=True)
class Entry:
    seq: int
    at: str
    id: str
    kind: EntryKind
    body: Mapping[str, object]


class RunJournal(Protocol):
    @property
    def session(self) -> str: ...

    @property
    def run(self) -> str: ...

    def entries(self) -> tuple[Entry, ...]:
        """Every entry in order, or none when the run does not exist."""

    def append(self, identity: str, kind: EntryKind, body: Mapping[str, object]) -> None:
        """Keep one entry. The same id with the same body is one entry; with another body it is refused."""


def run_name(text: str) -> str:
    if _RUN.fullmatch(text) is None:
        raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.DECODE, "a run name is 1 to 48 of a-z, 0-9 and -")
    return text


class RuntimeJournal:
    """Runs are sources of the session's journal, so its order, its clock and its refusals apply."""

    def __init__(self, client: Client, run: str) -> None:
        self._client, self.run, self.session = client, run_name(run), client.run
        self._source = f"research-{run}"
        self._cause: int | None = None
        self._cursor = 0
        self._seen: list[Entry] = []

    def entries(self) -> tuple[Entry, ...]:
        while True:
            try:
                page = self._client.send(
                    "source.events", source=self._source, view_id=VIEW, after=self._cursor, limit=_PAGE
                )["events"]
            except Rejected as error:
                if (error.refusal or {}).get("code") == "unknown_source":
                    return ()
                raise
            for event in page:
                self._cursor = event["seq"]
                if event["kind"] == "source.registered":
                    self._cause = event["seq"]
                elif event["kind"] == "source.fact" and event["payload"]["dialect"] == DIALECT:
                    self._seen.append(self._entry(event))
            if len(page) < _PAGE:
                return tuple(self._seen)

    @staticmethod
    def _entry(event: Mapping[str, object]) -> Entry:
        fact = event["payload"]
        kind = next((item for item in EntryKind if item.value == fact["kind"]), None)
        if kind is None or not isinstance(fact["payload"], Mapping):
            raise ResearchRefused(ResearchCode.JOURNAL_CORRUPT, Stage.JOURNAL, f"entry {event['seq']} is not a run entry")
        return Entry(event["seq"], f"{event['at'][:19]}Z", fact["id"], kind, fact["payload"])

    def append(self, identity: str, kind: EntryKind, body: Mapping[str, object]) -> None:
        if self._cause is None:
            self._cause = self._client.send(
                "source.register", source=self._source, plugin=_PLUGIN, dialect=DIALECT, dialect_version=1,
                schema_ref=SCHEMA_REF, transport="push", bounds={"max_payload_bytes": _MAX_ENTRY_BYTES}, streams={},
                views=[VIEW], facts={item.value: {"type": "object"} for item in EntryKind},
            )["seq"]
        try:
            self._client.send("source.fact", source=self._source, dialect=DIALECT, dialect_version=1, id=identity,
                              kind=kind.value, cause=self._cause, payload=dict(body))
        except Rejected as error:
            if (error.refusal or {}).get("failed_check") == "source_fact_operation_immutable":
                raise ResearchRefused(ResearchCode.JOURNAL_CONFLICT, Stage.JOURNAL,
                                      f"{identity} is already recorded with another content") from error
            raise


class MemoryJournal:
    """The runtime's rules without a runtime: a replay that nobody needs to keep, such as a package check."""

    def __init__(self, run: str, session: str, clock: Callable[[int], str]) -> None:
        self.run, self.session, self._clock = run_name(run), session, clock
        self._rows: dict[str, Entry] = {}

    def entries(self) -> tuple[Entry, ...]:
        return tuple(self._rows.values())

    def append(self, identity: str, kind: EntryKind, body: Mapping[str, object]) -> None:
        kept = json.loads(canonical(body))
        held = self._rows.get(identity)
        if held is None:
            seq = len(self._rows) + 1
            self._rows[identity] = Entry(seq, self._clock(seq), identity, kind, kept)
        elif (held.kind, held.body) != (kind, kept):
            raise ResearchRefused(ResearchCode.JOURNAL_CONFLICT, Stage.JOURNAL,
                                  f"{identity} is already recorded with another content")
