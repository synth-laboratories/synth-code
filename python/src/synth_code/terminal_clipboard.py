"""Copy only owner-selected transcript rows or the latest complete final reply."""

from __future__ import annotations

import base64
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import TextIO, TypeAlias

from .fault_words import failed_line, why
from .history_wire import message_text
from .limits import LIMITS
from .row_provenance import copied_text, painted_text
from .side_quiet import is_quiet_side_message
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker, WorkerBusy

# Raw bytes one OSC 52 sequence may carry before terminals truncate it silently.
OSC52_BYTES_MAX = LIMITS.osc52_payload_bytes_max
PBCOPY_TIMEOUT_SECONDS = LIMITS.pbcopy_timeout_seconds


class ClipboardTooLarge(ValueError):
    """Typed refusal: the text exceeds what one OSC 52 copy can carry intact."""

    code = "clipboard_too_large"

    def __init__(self, label: str, size: int, limit: int = OSC52_BYTES_MAX):
        super().__init__(f"{label} not copied · {size} B exceeds the {limit} B terminal clipboard cap")
        self.size = size
        self.limit = limit

__all__ = [
    "OSC52_BYTES_MAX",
    "PBCOPY_TIMEOUT_SECONDS",
    "Clipboard",
    "ClipboardBackend",
    "ClipboardTooLarge",
    "ReplyUnreadable",
    "TranscriptSelection",
    "read_reply",
]


@dataclass(slots=True)
class TranscriptSelection:
    """A range within the current painted transcript page."""

    frame: tuple[int, int] | None = None
    anchor: int = 0
    end: int = 0
    rows: tuple[str, ...] = ()

    def clear(self) -> None:
        self.frame = None
        self.rows = ()

    def move(self, body: list, step: int, frame: tuple[int, int]) -> None:
        if not body:
            self.clear()
            return
        if self.frame != frame:
            self.frame = frame
            self.anchor = self.end = len(body) - 1 if step < 0 else 0
        else:
            self.end = min(len(body) - 1, max(0, self.end + step))
        self.rows = self._rows(body)

    def paint(self, body: list, frame: tuple[int, int]) -> None:
        if self.frame != frame or self.rows != self._rows(body):
            self.clear()
            return
        for index in self._indices():
            body[index] = ("selection", body[index][1])

    def text(self) -> str:
        """The selected rows as the logical text they show: no soft wraps, no gutter."""
        return copied_text(self.rows)

    def _indices(self) -> range:
        return range(min(self.anchor, self.end), max(self.anchor, self.end) + 1)

    def _rows(self, body: list) -> tuple[str, ...]:
        region = self._indices()
        return tuple(painted_text(text) for _, text in body[region.start : region.stop])


class ClipboardBackend(Enum):
    """How the active terminal receives a copy."""

    PBCOPY = "pbcopy"  # a subprocess: runs on the UI worker
    OSC52 = "osc52"  # an escape on the terminal's own stream: stays on the loop thread


def platform_backend() -> ClipboardBackend:
    return ClipboardBackend.PBCOPY if sys.platform == "darwin" else ClipboardBackend.OSC52


@dataclass(frozen=True, slots=True)
class ReplyUnreadable:
    """The latest final reply's text could not be resolved (bad reference, digest mismatch)."""

    cause: str


def read_reply(client, payload: dict) -> str | ReplyUnreadable:
    """Worker callable: resolve the reply text. A `ValueError` is a typed result, never a raise;
    transport `OSError`s stay on the future for `UiWorker` to classify."""
    try:
        return message_text(client, payload)
    except ValueError as error:
        return ReplyUnreadable(why(error) or "not readable")


def pbcopy(data: bytes) -> None:
    from .rex_protocol import scrub_osc7577_env

    subprocess.run(
        ["/usr/bin/pbcopy"],
        input=data,
        env=scrub_osc7577_env(),
        timeout=PBCOPY_TIMEOUT_SECONDS,
        check=True,
    )


class CopyStage(Enum):
    READ = "read"  # resolving the reply text through the daemon
    WRITE = "write"  # pbcopy running


@dataclass(frozen=True, slots=True)
class _InFlight:
    label: str
    stage: CopyStage
    job: UiJob


@dataclass(frozen=True, slots=True)
class Idle:
    """No copy is in flight."""


IDLE = Idle()
CopyState: TypeAlias = _InFlight | Idle


def latest_final_reply(timeline) -> dict | None:
    for event in reversed(timeline):
        if event["kind"] != "message.completed":
            continue
        change = event.get("history_change")
        payload = change["upsert"] if change and change["upsert"] is not None else event["payload"]
        if payload.get("phase") != "final" or payload.get("stream_final") is False:
            continue
        if not payload.get("text") and payload.get("text_ref") is None:
            continue
        if is_quiet_side_message(payload):
            continue  # SYN-6706: a side agent's quiet `ok` is never a reply to copy
        return payload
    return None


class Clipboard:
    """Owner copies: blob reads and pbcopy run on the UI worker; OSC 52 writes on the loop.

    `copy`/`copy_last_reply` return the status to show now; `drain` (once per frame) returns
    the final status when an in-flight copy settles, or `None`.
    """

    def __init__(
        self, worker: UiWorker, *, backend: ClipboardBackend | None = None,
        run_pbcopy: Callable[[bytes], None] = pbcopy, stdout: TextIO = sys.stdout,
    ):
        self._worker = worker
        self._backend = backend if backend is not None else platform_backend()
        self._run_pbcopy = run_pbcopy
        self._stdout = stdout
        self.state: CopyState = IDLE

    def copy(self, text: str, *, label: str) -> str:
        if isinstance(self.state, _InFlight):
            return f"{label} not copied · a copy is already in progress"
        return self._write(text, label)

    def copy_last_reply(self, timeline, client) -> str:
        if isinstance(self.state, _InFlight):
            return "Reply not copied · a copy is already in progress"
        payload = latest_final_reply(timeline)
        if payload is None:
            return "No completed reply"
        try:
            job = self._worker.submit(CallKind.DAEMON, read_reply, client, payload)
        except WorkerBusy as busy:
            return f"Reply not copied · {busy}"
        self.state = _InFlight("Reply", CopyStage.READ, job)
        return "Copying reply…"

    def drain(self) -> str | None:
        state = self.state
        if isinstance(state, Idle):
            return None
        outcome = state.job.outcome()
        if outcome is PENDING:
            return None
        self.state = IDLE
        if state.stage is CopyStage.WRITE:
            if isinstance(outcome, Done):
                return f"{state.label} copied"
            return f"Clipboard unavailable · {outcome}"
        if not isinstance(outcome, Done):
            return f"Reply unavailable · {outcome}"
        if isinstance(outcome.value, ReplyUnreadable):
            return f"Reply unavailable · {outcome.value.cause}"
        return self._write(outcome.value, state.label)

    def _write(self, text: str, label: str) -> str:
        data = text.encode("utf-8")
        if self._backend is ClipboardBackend.PBCOPY:
            try:
                job = self._worker.submit(CallKind.SUBPROCESS, self._run_pbcopy, data)
            except WorkerBusy as busy:
                return f"{label} not copied · {busy}"
            self.state = _InFlight(label, CopyStage.WRITE, job)
            return f"Copying {label.lower()}…"
        return osc52(data, label, self._stdout)


def osc52(data: bytes, label: str, stdout: TextIO) -> str:
    """Write one OSC 52 copy on the loop thread (the terminal stream is the loop's)."""
    if not stdout.isatty():
        return "Clipboard unavailable"
    if len(data) > OSC52_BYTES_MAX:
        return str(ClipboardTooLarge(label, len(data)))
    try:
        stdout.buffer.write(b"\x1b]52;c;" + base64.b64encode(data) + b"\x07")
        stdout.buffer.flush()
    except OSError as error:
        return failed_line("Clipboard unavailable", error)
    return "Clipboard requested"
