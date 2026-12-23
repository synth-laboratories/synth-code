"""Convert a public v0.01 runtime store to the standalone, read-only transcript.

Public v0.01 (`synth-code` at 8b2265d, `crates/runtime/src/store.rs`) keeps one
private store directory:

* ``journal.sqlite`` (WAL, ``user_version=1``) with
  ``streams(id TEXT PRIMARY KEY, head INTEGER)`` and
  ``events(stream, sequence, body, digest)``. ``body`` is a serialized Temper
  ``PersistenceEnvelope`` and ``digest`` is the SHA-256 hex of ``body``.
* ``artifacts/<sha256>``: immutable content-addressed payloads. Assistant replies
  live here (``model_finish.display_ref``), not in the journal.
* ``owner.lock``: the runtime's exclusive flock. This reader never opens it.

The reader never opens the user's files for writing. It copies the database and
its WAL into a private temporary directory and reads the copy, so SQLite cannot
create ``-shm`` files or checkpoint inside the user's store. Integrity checks
mirror public ``SqliteStore::read_events``. Records this reader does not know are
shown as typed :class:`UnsupportedRecord` entries, never dropped.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TextIO

from .fault_words import failed_line
from .legacy_history import publish_archive, write_entry, write_header
from .limits import LIMITS

__all__ = [
    "ArtifactProblem",
    "RecordKind",
    "RefusalCode",
    "UnsupportedReason",
    "UnsupportedRecord",
    "V001Conversion",
    "V001Refusal",
    "convert_v001",
]

JOURNAL_STREAM = "local:Runtime:main"
EVENT_TYPE = "synth_code.event.v1"
_MAX_EVENT_BYTES = LIMITS.v001_history_event_bytes_max
_MAX_EVENTS = LIMITS.v001_history_events_max
_MAX_ARTIFACT_BYTES = LIMITS.v001_history_artifact_bytes_max
_EVENT_COLUMNS = ("stream", "sequence", "body", "digest")
_STREAM_COLUMNS = ("id", "head")


class RecordKind(StrEnum):
    """Every leaf record the public v0.01 runtime writes (domain.rs, turn.rs)."""

    RECOVERED = "recovered"
    CONFIGURE_PERMISSIONS = "configure_permissions"
    CONFIGURE_INFERENCE = "configure_inference"
    START = "start"
    ADMIT = "admit"
    ADMIT_EDIT = "admit_edit"
    ADMIT_SHELL = "admit_shell"
    AGENT_START = "agent.start"
    AGENT_MODEL_BEGIN = "agent.model_begin"
    AGENT_MODEL_FINISH = "agent.model_finish"
    AGENT_TOOL_RESULT = "agent.tool_result"
    AGENT_FINISH = "agent.finish"
    APPROVE = "approve"
    CANCEL = "cancel"
    RECONCILE = "reconcile"
    DISPATCH = "dispatch"
    SETTLE = "settle"
    MARK_UNKNOWN = "mark_unknown"


class RefusalCode(StrEnum):
    STORE_MISSING = "store_missing"
    NOT_V001_STORE = "not_v001_store"
    UNSUPPORTED_SCHEMA = "unsupported_schema"
    CORRUPT_DATABASE = "corrupt_database"
    INTEGRITY_FAILURE = "integrity_failure"
    OUTPUT_EXISTS = "output_exists"
    OUTPUT_INSIDE_STORE = "output_inside_store"
    OUTPUT_PARENT_MISSING = "output_parent_missing"


class UnsupportedReason(StrEnum):
    UNKNOWN_STREAM = "unknown_stream"
    UNKNOWN_EVENT_TYPE = "unknown_event_type"
    UNKNOWN_EVENT = "unknown_event"
    UNKNOWN_COMMAND = "unknown_command"
    UNKNOWN_TURN_COMMAND = "unknown_turn_command"


class ArtifactProblem(StrEnum):
    INVALID_REFERENCE = "invalid_reference"
    MISSING = "missing"
    INVALID_FILE = "invalid_file"
    INTEGRITY_FAILURE = "integrity_failure"
    NOT_TEXT = "not_text"


class V001Refusal(Exception):
    """The store cannot be converted. No output file is left behind."""

    def __init__(self, code: RefusalCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class UnsupportedRecord:
    stream: str
    sequence: int
    reason: UnsupportedReason
    label: str


@dataclass(frozen=True, slots=True)
class V001Conversion:
    rows: int
    unreadable: int
    unsupported: tuple[UnsupportedRecord, ...]
    kinds: Mapping[RecordKind, int] = field(default_factory=dict)


class _Malformed(ValueError):
    """A known record whose fields do not match the public schema."""


class _ArtifactUnreadable(Exception):
    def __init__(self, problem: ArtifactProblem, reference: str) -> None:
        super().__init__(f"{problem.value}: {reference}")
        self.problem = problem


def _text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _Malformed(f"invalid text field {key}")
    return value


def _optional_text(data: Mapping[str, object], key: str) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise _Malformed(f"invalid optional text field {key}")
    return value


def _integer(data: Mapping[str, object], key: str) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise _Malformed(f"invalid integer field {key}")
    return value


def _flag(data: Mapping[str, object], key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise _Malformed(f"invalid boolean field {key}")
    return value


def _mapping(value: object, key: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _Malformed(f"invalid object field {key}")
    return value


class _Artifacts:
    def __init__(self, root: Path) -> None:
        self._root = root

    def text(self, reference: str) -> str:
        if len(reference) != 64 or any(c not in "0123456789abcdef" for c in reference):
            raise _ArtifactUnreadable(ArtifactProblem.INVALID_REFERENCE, reference)
        try:
            descriptor = os.open(self._root / reference, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError as error:
            raise _ArtifactUnreadable(ArtifactProblem.MISSING, reference) from error
        except OSError as error:
            raise _ArtifactUnreadable(ArtifactProblem.INVALID_FILE, reference) from error
        with os.fdopen(descriptor, "rb") as file:
            status = os.fstat(file.fileno())
            if not os.path.isfile(self._root / reference) or status.st_size > _MAX_ARTIFACT_BYTES:
                raise _ArtifactUnreadable(ArtifactProblem.INVALID_FILE, reference)
            data = file.read(_MAX_ARTIFACT_BYTES + 1)
        if hashlib.sha256(data).hexdigest() != reference:
            raise _ArtifactUnreadable(ArtifactProblem.INTEGRITY_FAILURE, reference)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise _ArtifactUnreadable(ArtifactProblem.NOT_TEXT, reference) from error


_Entries = Iterator[tuple[str, str]]
_Renderer = Callable[[Mapping[str, object], _Artifacts], _Entries]


def _recovered(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    yield "Runtime recovered", f"epoch {_integer(data, 'epoch')}"


def _configure_permissions(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    _text(data, "session")
    yield "Permissions", _text(data, "mode")


def _configure_inference(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    selection = _mapping(data.get("selection"), "selection")
    provider, model, effort = (_text(selection, key) for key in ("provider", "model", "effort"))
    yield "Model", f"{provider} / {model} · effort {effort}"


def _start(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    yield f"Session {_text(data, 'session')}", _text(data, "workspace")


def _admit(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    _text(data, "operation")
    yield "Request", _text(data, "text")


def _admit_edit(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    request = _mapping(data.get("request"), "request")
    yield "Edit requested", f"{_text(request, 'path')}\n{_text(request, 'content')}"


def _admit_shell(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    request = _mapping(data.get("request"), "request")
    yield "Command requested", _text(request, "command")


def _agent_start(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    _text(data, "session")
    yield "User", _text(data, "prompt")


def _bookkeeping(*fields: str) -> _Renderer:
    """Known records that carry no transcript text; their fields are still checked."""

    def render(data: Mapping[str, object], _: _Artifacts) -> _Entries:
        for key in fields:
            _text(data, key)
        yield from ()

    return render


def _agent_model_finish(data: Mapping[str, object], artifacts: _Artifacts) -> _Entries:
    _text(data, "message_ref")
    model = _optional_text(data, "provider_model")
    yield (f"Assistant · {model}" if model else "Assistant"), artifacts.text(_text(data, "display_ref"))


def _agent_finish(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    phase = _text(data, "phase")
    error = _optional_text(data, "error")
    yield "Turn finished", phase if error is None else f"{phase}: {error}"


def _approve(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    verdict = "allowed" if _flag(data, "allow") else "denied"
    yield "Approval", f"{verdict} {_text(data, 'operation')}"


def _cancel(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    yield "Canceled", _text(data, "operation")


def _reconcile(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    yield "Reconciled", _text(data, "observation")


def _settle(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    _text(data, "operation")
    status = "succeeded" if _flag(data, "success") else "failed"
    outcome = _mapping(data.get("outcome"), "outcome")
    yield f"Operation {status}", json.dumps(outcome, indent=1, sort_keys=True, ensure_ascii=False)


def _mark_unknown(data: Mapping[str, object], _: _Artifacts) -> _Entries:
    yield "Outcome unknown", _text(data, "reason")


_RENDER: Mapping[RecordKind, _Renderer] = {
    RecordKind.RECOVERED: _recovered,
    RecordKind.CONFIGURE_PERMISSIONS: _configure_permissions,
    RecordKind.CONFIGURE_INFERENCE: _configure_inference,
    RecordKind.START: _start,
    RecordKind.ADMIT: _admit,
    RecordKind.ADMIT_EDIT: _admit_edit,
    RecordKind.ADMIT_SHELL: _admit_shell,
    RecordKind.AGENT_START: _agent_start,
    RecordKind.AGENT_MODEL_BEGIN: _bookkeeping("turn", "attempt", "request_ref"),
    RecordKind.AGENT_MODEL_FINISH: _agent_model_finish,
    RecordKind.AGENT_TOOL_RESULT: _bookkeeping("turn", "message_ref"),
    RecordKind.AGENT_FINISH: _agent_finish,
    RecordKind.APPROVE: _approve,
    RecordKind.CANCEL: _cancel,
    RecordKind.RECONCILE: _reconcile,
    RecordKind.DISPATCH: _bookkeeping("operation"),
    RecordKind.SETTLE: _settle,
    RecordKind.MARK_UNKNOWN: _mark_unknown,
}
if set(_RENDER) != set(RecordKind):  # pragma: no cover - import-time exhaustiveness guard
    raise RuntimeError(f"v0.01 record kinds without a renderer: {sorted(set(RecordKind) - set(_RENDER))}")

_COMMANDS = {kind.value: kind for kind in RecordKind if "." not in kind.value and kind != RecordKind.RECOVERED}
_TURN_COMMANDS = {kind.value.removeprefix("agent."): kind for kind in RecordKind if kind.value.startswith("agent.")}


@dataclass(frozen=True, slots=True)
class _Known:
    kind: RecordKind
    data: Mapping[str, object]


def _classify(stream: str, sequence: int, envelope: Mapping[str, object]) -> _Known | UnsupportedRecord:
    def unsupported(reason: UnsupportedReason, label: object) -> UnsupportedRecord:
        return UnsupportedRecord(stream, sequence, reason, str(label))

    if stream != JOURNAL_STREAM:
        return unsupported(UnsupportedReason.UNKNOWN_STREAM, stream)
    event_type = envelope.get("event_type")
    if event_type != EVENT_TYPE:
        return unsupported(UnsupportedReason.UNKNOWN_EVENT_TYPE, event_type)
    event = _mapping(envelope.get("payload"), "payload")
    tag = event.get("type")
    if tag == RecordKind.RECOVERED.value:
        return _Known(RecordKind.RECOVERED, event)
    if tag != "accepted":
        return unsupported(UnsupportedReason.UNKNOWN_EVENT, tag)
    mutation = _mapping(event.get("mutation"), "mutation")
    command = _mapping(mutation.get("command"), "command")
    command_tag = command.get("type")
    if command_tag == "agent":
        request = _mapping(command.get("request"), "request")
        turn_tag = request.get("type")
        if not isinstance(turn_tag, str) or turn_tag not in _TURN_COMMANDS:
            return unsupported(UnsupportedReason.UNKNOWN_TURN_COMMAND, f"agent.{turn_tag}")
        return _Known(_TURN_COMMANDS[turn_tag], request)
    if not isinstance(command_tag, str) or command_tag not in _COMMANDS:
        return unsupported(UnsupportedReason.UNKNOWN_COMMAND, command_tag)
    return _Known(_COMMANDS[command_tag], command)


@dataclass(frozen=True, slots=True)
class _Row:
    stream: str
    sequence: int
    envelope: Mapping[str, object]


def _columns(db: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})"))


def _verified_rows(db: sqlite3.Connection) -> tuple[_Row, ...]:
    """Mirror public `SqliteStore::read_events` for every stream in the store."""
    (version,) = db.execute("PRAGMA user_version").fetchone()
    events, streams = _columns(db, "events"), _columns(db, "streams")
    if events != _EVENT_COLUMNS or streams != _STREAM_COLUMNS:
        hint = "; a beta v1 journal converts with convert-v1-history" if "run" in events else ""
        raise V001Refusal(RefusalCode.NOT_V001_STORE, f"events{events} streams{streams}{hint}")
    if version != 1:
        raise V001Refusal(RefusalCode.UNSUPPORTED_SCHEMA, f"user_version={version}")
    heads = {stream: head for stream, head in db.execute("SELECT id, head FROM streams")}
    rows: list[_Row] = []
    counts: Counter[str] = Counter()
    for stream, sequence, body, digest in db.execute(
        "SELECT stream, sequence, body, digest FROM events ORDER BY stream, sequence"
    ):
        counts[stream] += 1
        position = counts[stream]
        if (
            not isinstance(body, str)
            or sequence != position
            or position > _MAX_EVENTS
            or len(body.encode()) > _MAX_EVENT_BYTES
            or hashlib.sha256(body.encode()).hexdigest() != digest
        ):
            raise V001Refusal(RefusalCode.INTEGRITY_FAILURE, f"{stream} at sequence {sequence}")
        try:
            envelope = _mapping(json.loads(body), "envelope")
        except ValueError as error:
            raise V001Refusal(RefusalCode.INTEGRITY_FAILURE, f"{stream} at sequence {sequence}: {error}") from error
        if envelope.get("sequence_nr") != sequence:
            raise V001Refusal(RefusalCode.INTEGRITY_FAILURE, f"envelope sequence mismatch at {stream}:{sequence}")
        rows.append(_Row(stream, sequence, envelope))
    for stream in heads.keys() | counts.keys():
        if heads.get(stream) != counts[stream]:
            raise V001Refusal(RefusalCode.INTEGRITY_FAILURE, f"head mismatch for {stream}")
    return tuple(rows)


def _render(rows: tuple[_Row, ...], artifacts: _Artifacts, title: str, output: TextIO) -> V001Conversion:
    write_header(output, title)
    written = unreadable = 0
    unsupported: list[UnsupportedRecord] = []
    kinds: Counter[RecordKind] = Counter()
    for row in rows:
        position = f"{row.stream}:{row.sequence}"
        try:
            known = _classify(row.stream, row.sequence, row.envelope)
            if isinstance(known, UnsupportedRecord):
                unsupported.append(known)
                entries: tuple[tuple[str, str], ...] = (
                    (failed_line("Unsupported record", known.reason.value), f"{known.label} at {position}"),
                )
            else:
                entries = tuple(_RENDER[known.kind](known.data, artifacts))
                kinds[known.kind] += 1
        except _Malformed as error:
            entries = (("Unreadable event", f"{position}: {error}"),)
            unreadable += 1
        except _ArtifactUnreadable as error:
            entries = (("Unreadable artifact", f"{position}: {error}"),)
            unreadable += 1
        for speaker, body in entries:
            write_entry(output, position, speaker, body)
            written += 1
    return V001Conversion(written, unreadable, tuple(unsupported), dict(kinds))


def _snapshot(journal: Path, workspace: Path) -> Path:
    """Copy the database and its WAL so SQLite never touches the user's store."""
    copy = workspace / "journal.sqlite"
    shutil.copyfile(journal, copy)
    wal = journal.with_name(journal.name + "-wal")
    if wal.is_file():
        shutil.copyfile(wal, workspace / "journal.sqlite-wal")
    return copy


def convert_v001(store: Path, destination: Path) -> V001Conversion:
    """Publish an owner-readable HTML transcript of a public v0.01 store."""
    journal = store / "journal.sqlite"
    if not store.is_dir() or not journal.is_file() or journal.is_symlink():
        raise V001Refusal(RefusalCode.STORE_MISSING, str(store))
    if os.path.lexists(destination):
        raise V001Refusal(RefusalCode.OUTPUT_EXISTS, str(destination))
    if not destination.parent.is_dir():
        raise V001Refusal(RefusalCode.OUTPUT_PARENT_MISSING, str(destination.parent))
    if destination.parent.resolve().is_relative_to(store.resolve()):
        raise V001Refusal(RefusalCode.OUTPUT_INSIDE_STORE, str(destination))
    with tempfile.TemporaryDirectory(prefix="v001-snapshot-") as workspace:
        copy = _snapshot(journal, Path(workspace))
        try:
            with closing(sqlite3.connect(copy)) as db:
                db.execute("PRAGMA query_only=1")
                db.execute("BEGIN")
                rows = _verified_rows(db)
        except sqlite3.DatabaseError as error:
            raise V001Refusal(RefusalCode.CORRUPT_DATABASE, str(error)) from error
    artifacts = _Artifacts(store / "artifacts")
    try:
        return publish_archive(destination, lambda output: _render(rows, artifacts, store.name, output))
    except FileExistsError as error:
        raise V001Refusal(RefusalCode.OUTPUT_EXISTS, str(destination)) from error
