"""Read one thread of a Codex app-server that already runs on this machine.

This side only reads. `Read` lists every request it can make, and none of them starts, resumes,
steers or answers anything. Codex sends `turn/started` and `turn/completed` to connections that
resumed the thread, and resuming can load a thread and brings its approval requests along. So a
message about the thread only means "look now", and the turn itself is always read with a request.

Shapes: `codex app-server generate-json-schema`, codex-cli 0.177.4.
"""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Final, Self

from ..codex_turn_notes import TurnMoment
from ..limits import LIMITS
from .loopback_socket import LoopbackSocket, LoopbackSocketError, Quiet, SocketFault
from .storage import canonical, decode

__all__ = ("BoundThread", "ChangedPath", "CodexFault", "CodexThread", "CodexUnavailable", "ItemsView", "Turn")


class CodexFault(StrEnum):
    """Why the turns of the bound thread cannot be read now. Each has its own words on screen."""

    AWAY = "codex_away"
    NOT_CODEX = "codex_port_in_use"
    TOKEN_REFUSED = "codex_token_refused"
    TOKEN_FILE = "codex_token_file_refused"
    SILENT = "codex_silent"
    TOO_LARGE = "codex_answer_too_large"
    UNREADABLE = "codex_answer_unreadable"
    TURNS_NOT_LISTED = "codex_turns_not_listed"
    THREAD_MISSING = "codex_thread_missing"
    THREAD_CLOSED = "codex_thread_closed"
    THREAD_FOREIGN = "codex_thread_foreign"


class CodexUnavailable(ConnectionError):
    """`stage` is the request that failed. What Codex wrote is never repeated: it is another program's text."""

    def __init__(self, fault: CodexFault, stage: str, upstream: int | None = None) -> None:
        self.fault = fault
        self.stage = stage
        self.upstream = upstream
        super().__init__(f"{fault.value}: codex app-server, {stage}" + (f", error {upstream}" if upstream else ""))


class _Refused(Exception):
    """Codex answered this request with an error."""

    def __init__(self, code: int) -> None:
        self.code = code
        super().__init__(code)


class Read(StrEnum):
    THREAD = "thread/read"
    TURNS = "thread/turns/list"
    ITEMS = "thread/items/list"


class ItemsView(StrEnum):
    NOT_LOADED = "notLoaded"
    SUMMARY = "summary"


class _Status(StrEnum):
    NOT_LOADED = "notLoaded"
    IDLE = "idle"
    ACTIVE = "active"
    SYSTEM_ERROR = "systemError"


_NEWS: Final = frozenset({
    "turn/started", "turn/completed", "thread/status/changed", "thread/closed", "thread/archived", "thread/deleted",
})
_SOCKET_FAULTS: Final[Mapping[SocketFault, CodexFault]] = {
    SocketFault.UNREACHABLE: CodexFault.AWAY, SocketFault.CLOSED: CodexFault.AWAY,
    SocketFault.TOKEN_REFUSED: CodexFault.TOKEN_REFUSED, SocketFault.NOT_WEBSOCKET: CodexFault.NOT_CODEX,
    SocketFault.BROKEN: CodexFault.UNREADABLE,
}
_TURN_MOMENTS: Final[Mapping[str, TurnMoment]] = {
    "inProgress": TurnMoment.STARTED, "completed": TurnMoment.COMPLETED,
    "failed": TurnMoment.FAILED, "interrupted": TurnMoment.INTERRUPTED,
}


@dataclass(frozen=True, slots=True)
class BoundThread:
    """What the person paired. All three must match before anything about a turn is believed."""

    thread: str
    session: str
    workspace: Path


@dataclass(frozen=True, slots=True)
class Turn:
    identity: str
    moment: TurnMoment
    started_at: int | None
    ended_at: int | None
    asked: str | None
    """What the person wrote, when the turn was read with its summary."""
    answered: str | None
    """The last message of the turn, when the turn was read with its summary."""

    def at(self, now: float) -> str:
        """The ISO time of this moment: Codex's own, else NOW, when it gives none."""
        stamp = self.started_at if self.moment is TurnMoment.STARTED else self.ended_at
        return datetime.fromtimestamp(int(now) if stamp is None else stamp, UTC).isoformat()


@dataclass(frozen=True, slots=True)
class ChangedPath:
    path: str
    removed: bool


def _release() -> str:
    """The Mac app gives itself the same name when it runs outside a bundle."""
    try:
        return version("synth-code")
    except PackageNotFoundError:
        return "unbundled"


def _unreadable(stage: str) -> CodexUnavailable:
    return CodexUnavailable(CodexFault.UNREADABLE, stage)


def _field(data: Mapping[str, Any], name: str, kind: type, stage: str) -> Any:
    value = data.get(name)
    if type(value) is not kind:
        raise _unreadable(stage)
    return value


def _identity(data: Mapping[str, Any], name: str, stage: str) -> str:
    value = _field(data, name, str, stage)
    if not value or not value.isprintable() or len(value.encode()) > LIMITS.codex_identity_bytes:
        raise _unreadable(stage)
    return value


def _seconds(data: Mapping[str, Any], name: str, stage: str) -> int | None:
    value = data.get(name)
    if value is None:
        return None
    if type(value) is not int:
        raise _unreadable(stage)
    try:
        datetime.fromtimestamp(value, UTC)
    except (OverflowError, ValueError, OSError) as error:
        raise _unreadable(stage) from error
    return value


def _rows(data: Mapping[str, Any], name: str, stage: str) -> Sequence[Mapping[str, Any]]:
    rows = _field(data, name, list, stage)
    if any(type(row) is not dict for row in rows):
        raise _unreadable(stage)
    return rows


def _said(items: Sequence[Mapping[str, Any]], stage: str) -> tuple[str | None, str | None]:
    """(the person's first text, the agent's last text) among the items of a turn."""
    asked = answered = None
    for item in items:
        kind = item.get("type")
        if kind == "userMessage" and asked is None:
            texts = [_field(part, "text", str, stage) for part in _rows(item, "content", stage)
                     if part.get("type") == "text"]
            asked = "\n".join(texts) or None
        elif kind == "agentMessage":
            answered = _field(item, "text", str, stage) or answered
    return asked, answered


def _turn(data: Mapping[str, Any]) -> Turn:
    stage = Read.TURNS.value
    moment = _TURN_MOMENTS.get(_field(data, "status", str, stage))
    if moment is None:
        raise _unreadable(stage)
    asked, answered = _said(_rows(data, "items", stage), stage)
    return Turn(_identity(data, "id", stage), moment, _seconds(data, "startedAt", stage),
                _seconds(data, "completedAt", stage), asked, answered)


class CodexThread:
    """One connection that reads one thread."""

    def __init__(self, wire: LoopbackSocket, bound: BoundThread) -> None:
        self._wire = wire
        self.bound = bound
        self._sequence = 0
        self._news = False

    @classmethod
    def open(cls, port: int, token: str | None, bound: BoundThread) -> CodexThread:
        try:
            wire = LoopbackSocket.connect(port, token)
        except LoopbackSocketError as error:
            raise CodexUnavailable(_SOCKET_FAULTS[error.fault], error.stage) from error
        self = cls(wire, bound)
        try:
            self._call("initialize", {"clientInfo": {
                "name": "synth_code_advisor", "title": "Synth Code", "version": _release()}})
            self._write({"method": "initialized"})
        except _Refused as error:
            wire.close()
            raise CodexUnavailable(CodexFault.NOT_CODEX, "initialize", error.code) from error
        except BaseException:
            wire.close()
            raise
        return self

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._wire.close()

    def newest_turn(self, view: ItemsView = ItemsView.NOT_LOADED) -> Turn | None:
        """The newest turn of the thread, after checking that it still is the paired thread and open.

        None: the thread has no turn yet.
        """
        self._verify()
        params = {"threadId": self.bound.thread, "limit": 1, "sortDirection": "desc", "itemsView": view.value}
        try:
            rows = _rows(self._call(Read.TURNS, params), "data", Read.TURNS.value)
        except _Refused as error:
            # The same thread was just read, so it is this request that Codex does not know.
            raise CodexUnavailable(CodexFault.TURNS_NOT_LISTED, Read.TURNS.value, error.code) from error
        return _turn(rows[0]) if rows else None

    def changed_paths(self, turn: str) -> tuple[tuple[ChangedPath, ...], bool]:
        """The files that TURN changed, oldest first, and whether that is all of them."""
        paths: list[ChangedPath] = []
        params: dict[str, object] = {"threadId": self.bound.thread, "turnId": turn,
                                     "limit": LIMITS.codex_turn_item_rows, "deferOutput": {}}
        stage = Read.ITEMS.value
        for _ in range(LIMITS.codex_turn_item_pages):
            page = self._call(Read.ITEMS, params)
            for entry in _rows(page, "data", stage):
                item = _field(entry, "item", dict, stage)
                if entry.get("turnId") == turn and item.get("type") == "fileChange" and item.get("status") == "completed":
                    paths.extend(_change(change) for change in _rows(item, "changes", stage))
            if page.get("nextCursor") is None:
                return tuple(paths), True
            params["cursor"] = _field(page, "nextCursor", str, stage)
        return tuple(paths), False

    def news(self, seconds: float) -> bool:
        """Wait at most SECONDS for a message about the thread. What it says is not used."""
        deadline = time.monotonic() + seconds
        while not self._news and (left := deadline - time.monotonic()) > 0:
            if isinstance(message := self._receive(left), str):
                self._heard(self._decode(message, "message"))
        heard, self._news = self._news, False
        return heard

    def _verify(self) -> None:
        stage = Read.THREAD.value
        try:
            reply = self._call(Read.THREAD, {"threadId": self.bound.thread, "includeTurns": False})
        except _Refused as error:
            raise CodexUnavailable(CodexFault.THREAD_MISSING, stage, error.code) from error
        thread = _field(reply, "thread", dict, stage)
        try:
            folder = Path(_field(thread, "cwd", str, stage)).resolve()
        except ValueError as error:
            raise _unreadable(stage) from error
        if (_field(thread, "id", str, stage) != self.bound.thread
                or _field(thread, "sessionId", str, stage) != self.bound.session
                or folder != self.bound.workspace):
            raise CodexUnavailable(CodexFault.THREAD_FOREIGN, stage)
        try:
            status = _Status(_field(_field(thread, "status", dict, stage), "type", str, stage))
        except ValueError as error:
            raise _unreadable(stage) from error
        if status is _Status.NOT_LOADED:
            raise CodexUnavailable(CodexFault.THREAD_CLOSED, stage)

    def _call(self, method: str, params: Mapping[str, object]) -> Mapping[str, Any]:
        self._sequence += 1
        identity = f"synth-code-{self._sequence}"
        self._write({"id": identity, "method": str(method), "params": params})
        deadline, too_large = time.monotonic() + LIMITS.codex_answer_seconds, False
        while (left := deadline - time.monotonic()) > 0:
            message = self._receive(left)
            if message is Quiet.TOO_LARGE:
                # It may be this answer or another message. Only the wait can tell.
                too_large = True
            if not isinstance(message, str):
                continue
            frame = self._decode(message, method)
            if frame.get("id") != identity or "method" in frame:
                self._heard(frame)
                continue
            if "error" in frame:
                refused = _field(_field(frame, "error", dict, method), "code", int, method)
                raise _Refused(refused)
            return _field(frame, "result", dict, method)
        raise CodexUnavailable(CodexFault.TOO_LARGE if too_large else CodexFault.SILENT, method)

    def _heard(self, frame: Mapping[str, Any]) -> None:
        """Another thread's messages, and requests that Codex sends to a client, are left alone."""
        params = frame.get("params")
        if ("id" not in frame and frame.get("method") in _NEWS and isinstance(params, dict)
                and params.get("threadId") == self.bound.thread):
            self._news = True

    @staticmethod
    def _decode(message: str, stage: str) -> Mapping[str, Any]:
        try:
            return decode(message)
        except ValueError as error:
            raise _unreadable(stage) from error

    def _receive(self, seconds: float) -> str | Quiet:
        try:
            return self._wire.receive(seconds)
        except LoopbackSocketError as error:
            raise CodexUnavailable(_SOCKET_FAULTS[error.fault], error.stage) from error

    def _write(self, frame: Mapping[str, object]) -> None:
        try:
            self._wire.send(canonical(frame).decode())
        except LoopbackSocketError as error:
            raise CodexUnavailable(_SOCKET_FAULTS[error.fault], error.stage) from error


def _change(data: Mapping[str, Any]) -> ChangedPath:
    stage = Read.ITEMS.value
    path, kind = _field(data, "path", str, stage), _field(data, "kind", dict, stage)
    if moved := kind.get("move_path"):
        return ChangedPath(_field({"move_path": moved}, "move_path", str, stage), False)
    return ChangedPath(path, kind.get("type") == "delete")
