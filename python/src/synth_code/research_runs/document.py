"""`synth.evidence-view.v1`: the one evidence document that every surface draws.

Its words, numbers and states are fixed here. A surface chooses only layout, colour and how
much of the document fits: it computes nothing.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum

from ..word_enum import WordEnum
from .definition import STEPS_VIEW
from .errors import ResearchCode, ResearchRefused, Stage
from .fields import NAME, Fields, load_json

__all__ = (
    "MAX_DOCUMENT_BYTES",
    "MISSING",
    "SCHEMA",
    "STATE_LABEL",
    "Binding",
    "Column",
    "Dropped",
    "EvidenceDocument",
    "EvidenceState",
    "Missing",
    "Pill",
    "Reading",
    "Row",
    "aged",
    "decode_document",
    "decode_document_bytes",
    "instant",
    "row_heading",
    "stale",
    "stamp",
    "with_selected",
)

SCHEMA = "synth.evidence-view.v1"
MAX_DOCUMENT_BYTES = 256 * 1024
MISSING = "—"
_MAX_COLUMNS, _MAX_ROWS, _TEXT = 8, 256, 400
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_ROW = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")


class EvidenceState(StrEnum):
    WAITING = "waiting"
    LIVE = "live"
    STALLED = "stalled"
    PARTIAL = "partial"
    FINAL = "final"
    FAILED = "failed"


STATE_LABEL: Mapping[EvidenceState, str] = {
    EvidenceState.WAITING: "Waiting", EvidenceState.LIVE: "Running", EvidenceState.STALLED: "Stale",
    EvidenceState.PARTIAL: "Partial", EvidenceState.FINAL: "Finished", EvidenceState.FAILED: "Failed",
}


class Missing(WordEnum):
    """Why there is no number. A missing number is never shown as zero."""

    NOT_STARTED = "not started"
    RUNNING = "running"
    IN_DOUBT = "result unknown"
    NOT_APPROVED = "spend not approved"
    CANCELLED = "cancelled"
    TRIAL_FAILED = "trial failed"
    NOT_MEASURED = "not measured"


def row_heading(view: str) -> str:
    """What the rows of VIEW are, over their names."""
    return "Step" if view == STEPS_VIEW else "Seed"


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def instant(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Column:
    key: str
    label: str
    unit: str

    def wire(self) -> dict[str, object]:
        return {"key": self.key, "label": self.label, "unit": self.unit}


@dataclass(frozen=True, slots=True)
class Reading:
    text: str
    spoken: str
    value: float | None = None
    missing: Missing | None = None

    def wire(self) -> dict[str, object]:
        return {"text": self.text, "spoken": self.spoken, "value": self.value,
                "missing": None if self.missing is None else self.missing.value}


@dataclass(frozen=True, slots=True)
class Row:
    id: str
    label: str
    readings: tuple[Reading, ...]
    spoken: str

    def wire(self) -> dict[str, object]:
        return {"id": self.id, "label": self.label, "spoken": self.spoken,
                "readings": [reading.wire() for reading in self.readings]}


@dataclass(frozen=True, slots=True)
class Binding:
    """What the evidence is about. A client shows a document only in the session it names."""

    session: str
    run: str
    comparison: str
    baseline: str
    candidate: str
    evaluator: str

    def wire(self) -> dict[str, object]:
        return {"session": self.session, "run": self.run, "comparison": self.comparison,
                "baseline": self.baseline, "candidate": self.candidate, "evaluator": self.evaluator}


@dataclass(frozen=True, slots=True)
class Dropped:
    count: int
    reason: str

    @property
    def words(self) -> str:
        return f"{self.count} dropped: {self.reason}"

    def wire(self) -> dict[str, object]:
        return {"count": self.count, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class Pill:
    label: str
    text: str
    spoken: str
    opens: str

    def wire(self) -> dict[str, object]:
        return {"label": self.label, "text": self.text, "spoken": self.spoken, "opens": self.opens}


@dataclass(frozen=True, slots=True)
class EvidenceDocument:
    view: str
    title: str
    binding: Binding
    state: EvidenceState
    cursor: int
    measured_at: str | None
    current_until: str | None
    origin: str
    columns: tuple[Column, ...]
    rows: tuple[Row, ...]
    summary: str
    spoken: str
    selected: str | None
    dropped: Dropped | None
    failure: str | None
    pill: Pill

    @property
    def id(self) -> str:
        """One panel per id: a second document with the same id replaces the first."""
        return f"{self.binding.session}/{self.binding.run}/{self.view}"

    @property
    def state_label(self) -> str:
        return STATE_LABEL[self.state]

    @property
    def current(self) -> bool:
        return self.state is EvidenceState.LIVE

    def wire(self) -> dict[str, object]:
        return {
            "schema": SCHEMA, "id": self.id, "view": self.view, "title": self.title, "binding": self.binding.wire(),
            "state": self.state.value, "state_label": self.state_label, "current": self.current,
            "stale_label": STATE_LABEL[EvidenceState.STALLED], "cursor": self.cursor,
            "measured_at": self.measured_at, "current_until": self.current_until, "origin": self.origin,
            "columns": [column.wire() for column in self.columns], "rows": [row.wire() for row in self.rows],
            "summary": self.summary, "spoken": self.spoken, "selected": self.selected,
            "dropped": None if self.dropped is None else self.dropped.wire(), "failure": self.failure,
            "pill": self.pill.wire(),
        }

    def __post_init__(self) -> None:
        if problem := _problem(self):
            raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.VIEW, f"{self.view}: {problem}")


def _problem(found: EvidenceDocument) -> str | None:
    ids = [row.id for row in found.rows]
    if len(ids) != len(set(ids)):
        return "two rows have one id"
    if any(len(row.readings) != len(found.columns) for row in found.rows):
        return "a row does not have one reading for each column"
    if any((reading.value is None) == (reading.missing is None) for row in found.rows for reading in row.readings):
        return "a reading needs either a number or the reason it is missing"
    if found.selected is not None and found.selected not in ids:
        return "the selected row is not in the view"
    if (found.failure is None) == (found.state is EvidenceState.FAILED):
        return "a failed view names its failure, and no other view does"
    if (found.current_until is None) == found.current:
        return "a running view says until when it is current, and no other view does"
    if found.measured_at is None and found.state not in (EvidenceState.WAITING, EvidenceState.FAILED):
        return "a view with measurements says when they were made"
    if found.dropped is not None and found.state is EvidenceState.FINAL:
        return "a view that lost data is not final"
    return None


def stale(found: EvidenceDocument) -> EvidenceDocument:
    """The same measurements, no longer called current. A view that is not running stays as it is."""
    if not found.current:
        return found
    label = STATE_LABEL[EvidenceState.STALLED]
    return replace(
        found, state=EvidenceState.STALLED, current_until=None,
        spoken=found.spoken.replace(f". {found.state_label}. ", f". {label}. ", 1),
        pill=replace(found.pill, label=label, spoken=f"{found.title}, {label.lower()}: {found.pill.text}"),
    )


def aged(found: EvidenceDocument, now: datetime) -> EvidenceDocument:
    """A running view whose time is over is stale. Every client asks this one function."""
    return found if found.current_until is None or now < instant(found.current_until) else stale(found)


def with_selected(found: EvidenceDocument, row: str | None) -> EvidenceDocument:
    if row is not None and row not in {item.id for item in found.rows}:
        raise ResearchRefused(ResearchCode.ROW_MISSING, Stage.VIEW, f"{found.view} has no row {row}")
    return replace(found, selected=row)


def _column(raw: object, where: str) -> Column:
    fields = Fields(raw, where)
    found = Column(fields.match("key", NAME, "a column name"), fields.text("label"), fields.text("unit"))
    fields.done()
    return found


def _reading(raw: object, where: str) -> Reading:
    fields = Fields(raw, where)
    found = Reading(fields.text("text"), fields.text("spoken", most=_TEXT), fields.optional("value", fields.number),
                    fields.optional("missing", lambda name: fields.choice(name, Missing)))
    fields.done()
    return found


def _row(raw: object, where: str) -> Row:
    fields = Fields(raw, where)
    found = Row(fields.match("id", _ROW, "a row id"), fields.text("label"),
                fields.rows("readings", _reading, low=0, high=_MAX_COLUMNS), fields.text("spoken", most=4 * _TEXT))
    fields.done()
    return found


def _binding(fields: Fields) -> Binding:
    found = Binding(fields.match("session", _RUN, "a session id"), fields.match("run", _RUN, "a run id"),
                    fields.digest("comparison"), fields.digest("baseline"), fields.digest("candidate"),
                    fields.digest("evaluator"))
    fields.done()
    return found


def _dropped(fields: Fields) -> Dropped:
    found = Dropped(fields.whole("count", 1, 2**31), fields.text("reason"))
    fields.done()
    return found


def _pill(fields: Fields) -> Pill:
    found = Pill(fields.text("label"), fields.text("text"), fields.text("spoken", most=_TEXT),
                 fields.text("opens", most=256))
    fields.done()
    return found


def decode_document(raw: object) -> EvidenceDocument:
    fields = Fields(raw, "view")
    if fields.value("schema") != SCHEMA:
        raise ResearchRefused(ResearchCode.VERSION_UNKNOWN, Stage.DECODE, f"view.schema is not {SCHEMA}")

    def moment(name: str) -> str:
        return fields.match(name, _INSTANT, "a UTC time")

    found = EvidenceDocument(
        view=fields.name("view"), title=fields.text("title"), binding=_binding(fields.table("binding")),
        state=fields.choice("state", EvidenceState), cursor=fields.whole("cursor", 0, 2**53),
        measured_at=fields.optional("measured_at", moment), current_until=fields.optional("current_until", moment),
        origin=fields.text("origin"), columns=fields.rows("columns", _column, low=1, high=_MAX_COLUMNS),
        rows=fields.rows("rows", _row, low=0, high=_MAX_ROWS), summary=fields.text("summary", most=_TEXT),
        spoken=fields.text("spoken", most=4 * _TEXT),
        selected=fields.optional("selected", lambda name: fields.match(name, _ROW, "a row id")),
        dropped=fields.optional("dropped", lambda name: _dropped(fields.table(name))),
        failure=fields.optional("failure", lambda name: fields.text(name, most=_TEXT)), pill=_pill(fields.table("pill")),
    )
    # Written out for clients that do not run this code. They must agree with the rest.
    stated = {name: fields.value(name) for name in ("id", "state_label", "current", "stale_label")}
    fields.done()
    wire = found.wire()
    if wrong := sorted(name for name, value in stated.items() if value != wire[name]):
        raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.DECODE, f"view.{wrong[0]} does not match the view")
    return found


def decode_document_bytes(raw: bytes) -> EvidenceDocument:
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ResearchRefused(ResearchCode.FILE_TOO_LARGE, Stage.DECODE, f"view is over {MAX_DOCUMENT_BYTES} bytes")
    return decode_document(load_json(raw, "view"))
