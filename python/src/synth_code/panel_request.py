"""Run-scoped requests for the owner terminal."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import logging
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile

from .client import Client
from .limits import LIMITS
from .versioning import HOST_RELEASE

TOOL = "open_side_agent_panel"
HIDE_MONITOR = "hide_monitor"
STATE_ENV = "SYNTH_CODE_PANEL_STATE"
_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
_FRAME_LIMIT = LIMITS.panel_request_frame_bytes_max
_DRAFT_SCHEMA = "synth-code.message-draft.v1"
# How long a terminal that is attached may take to pick a message up.
_TAKEN_SECONDS = 2.0


class PanelUnavailable(ValueError):
    """The attachment can read history, but cannot host a private view signal."""


def _paths(state, run):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", run):
        raise ValueError("Invalid panel request run")
    if state.is_symlink() or not state.is_dir() or state.stat().st_mode & 0o077:
        raise PanelUnavailable("Panel requests require a private state directory")
    directory = state / "panel-requests"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise PanelUnavailable("Panel requests require a private signal directory")
    return tuple(
        directory / f"{run}.{suffix}" for suffix in ("guard", "lease", "pending")
    )


@contextmanager
def _guard(path):
    with os.fdopen(
        os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb"
    ) as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def _consume(path):
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def _signal(path):
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENXIO):
            return
        raise
    with os.fdopen(descriptor, "wb", buffering=0) as signal:
        if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            raise PanelUnavailable("Panel wakeup must be a FIFO")
        try:
            signal.write(b"w")
        except (BlockingIOError, BrokenPipeError):
            pass  # A full FIFO is already readable, or the terminal detached.


@dataclass(frozen=True, slots=True)
class PanelRequests:
    take: Callable[[], bool]
    wake_fd: int | None = None
    take_draft: Callable[[], str | None] = lambda: None

    def __call__(self) -> bool:
        return self.take()


@contextmanager
def panel_requests(client):
    """Yield the request reader and its selectable owner wakeup descriptor."""
    if client.viewer is not None:
        yield PanelRequests(lambda: False)
        return
    try:
        guard, lease, pending = _paths(client.state, client.run)
        descriptor = os.open(lease, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except (PanelUnavailable, PermissionError):
        yield PanelRequests(lambda: False)
        return
    with os.fdopen(descriptor, "rb") as attachment:
        with _guard(guard):
            try:
                fcntl.flock(attachment, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                active = False
            else:
                _consume(pending)
                _consume(guard.with_suffix(".draft"))
                wake_path = guard.with_suffix(".wake")
                try:
                    os.mkfifo(wake_path, 0o600)
                except FileExistsError:
                    pass
                wake_fd = os.open(wake_path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
                if not stat.S_ISFIFO(os.fstat(wake_fd).st_mode):
                    os.close(wake_fd)
                    raise PanelUnavailable("Panel wakeup must be a FIFO")
                active = True
        if not active:
            yield PanelRequests(lambda: False)
            return

        def poll():
            with _guard(guard):
                if not active:
                    return False
                try:
                    while os.read(wake_fd, 256):
                        pass
                except BlockingIOError:
                    pass
                return _consume(pending)

        def take_draft():
            with _guard(guard):
                return _read_draft(guard.with_suffix(".draft")) if active else None

        try:
            yield PanelRequests(poll, wake_fd, take_draft)
        finally:
            with _guard(guard):
                active = False
                _consume(pending)
                _consume(guard.with_suffix(".draft"))
                os.close(wake_fd)
                fcntl.flock(attachment, fcntl.LOCK_UN)


def _attached(lease: Path) -> bool:
    """An owner terminal holds the lease of this run."""
    try:
        descriptor = os.open(lease, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    with os.fdopen(descriptor, "rb") as attachment:
        try:
            fcntl.flock(attachment, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def _read_draft(path: Path) -> str | None:
    """The one message that waits, taken off the disk. A damaged one is dropped: it never becomes text or keys."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:  # a link is never followed
        _consume(path)
        return None
    with os.fdopen(descriptor, "rb") as saved:
        regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
        raw = saved.read(_FRAME_LIMIT + 1) if regular else b""
    _consume(path)
    try:
        body = json.loads(raw) if len(raw) <= _FRAME_LIMIT else None
    except ValueError:
        return None
    if (not isinstance(body, dict) or body.keys() != {"schema", "text"} or body["schema"] != _DRAFT_SCHEMA
            or type(body["text"]) is not str or not body["text"] or _plain(body["text"]) != body["text"]):
        return None
    return body["text"]


def _plain(text: str) -> str:
    """Words and line ends. A script or a file wrote this text, so no control character of it reaches a terminal."""
    from .view import is_composer_text  # `view` reads this module's names when it starts

    return "".join(char for char in text if char == "\n" or is_composer_text(char))


class Handed(StrEnum):
    ADDED = "added"
    NO_TERMINAL = "no_terminal"
    TOO_LONG = "too_long"
    NOT_TAKEN = "not_taken"


def hand_draft(state: Path, run: str, text: str, *, clock=time.monotonic, sleep=time.sleep) -> Handed:
    """Put TEXT in the message box of the owner's open terminal, and say whether it got there. Only the person sends it."""
    guard, lease, _ = _paths(state, run)
    path, body = guard.with_suffix(".draft"), json.dumps({"schema": _DRAFT_SCHEMA, "text": _plain(text)}).encode()
    if len(body) > _FRAME_LIMIT:
        return Handed.TOO_LONG
    with _guard(guard):
        if not _attached(lease):
            return Handed.NO_TERMINAL
        if path.exists():
            return Handed.NOT_TAKEN
        with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
            pending.write(body)
        Path(pending.name).replace(path)
        _signal(guard.with_suffix(".wake"))
    end = clock() + _TAKEN_SECONDS
    while path.exists():
        if clock() >= end:
            with _guard(guard):
                # The terminal can take it at the last moment. Then it is there.
                return Handed.NOT_TAKEN if _consume(path) else Handed.ADDED
        sleep(0.02)
    return Handed.ADDED


def request_panel(state: Path, run: str) -> bool:
    """Queue one open request for an already attached owner terminal."""
    guard, lease, pending = _paths(state, run)
    with _guard(guard):
        if not _attached(lease):
            return False
        # The empty signal appears atomically. Repeated opens coalesce.
        try:
            descriptor = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        _signal(guard.with_suffix(".wake"))
        return True


def hide_completed_monitor(state, run):
    """Hide the settled monitor in the owner view at its recorded cursor."""
    guard, _, _ = _paths(state, run)
    marker = guard.with_suffix(".monitor-hidden")
    with _guard(guard), Client(state, run) as client:
        snapshot = client.send("snapshot")
        event = snapshot["workflow_event"]
        if event is None or event["payload"]["status"] is None:
            return "No monitor is pinned.", False
        if snapshot["workflow_settled"] is not True:
            return "The monitor is still active.", True
        with NamedTemporaryFile(mode="w", dir=marker.parent, delete=False) as pending:
            temporary = Path(pending.name)
            try:
                pending.write(str(event["seq"]))
                pending.close()
                temporary.replace(marker)
            finally:
                temporary.unlink(missing_ok=True)
        _signal(guard.with_suffix(".wake"))
    return "Monitor hidden.", False


class HillclimbMonitorStrip:
    """Read committed watches for the mounted sources of this local owner session."""

    def __init__(self):
        self.key = None
        self.row = None
        self.read_error = None
        self.retry_after = 0.0
        self.fire_cursor = 0
        self.fire_sources = ()
        self.fired = None

    def update(self, client, cursor, mounts):
        sources = tuple(sorted({mount.source_id for mount in mounts}))
        if client.viewer is not None or not sources:
            return None
        key = (cursor, sources)
        if self.key == key and (self.read_error is None or time.monotonic() < self.retry_after):
            return self.row
        journal = client.state / "journal.sqlite"
        if not journal.is_file():
            return None
        try:
            with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                rows = db.execute(
                    """SELECT DISTINCT json_extract(spec,'$.condition.type'),
                              json_extract(spec,'$.condition.disposition')
                       FROM monitors_v1 WHERE run=? AND approval='approved'
                       AND json_extract(spec,'$.source.type')='hillclimb'
                       AND json_extract(spec,'$.source.run') IN (SELECT value FROM json_each(?))
                       AND json_extract(spec,'$.condition.type') IN ('finished','failed','outcome')""",
                    (client.run, json.dumps(sources)),
                )
                conditions = {
                    disposition if condition == "outcome" else condition
                    for condition, disposition in rows
                }
                after = self.fire_cursor if sources == self.fire_sources and cursor >= self.fire_cursor else 0
                fired = db.execute(
                    """SELECT seq,
                              json_extract(payload,'$.trigger.monitor.monitor.condition.type'),
                              COALESCE(
                                  json_extract(payload,'$.trigger.monitor.snapshot.disposition_label'),
                                  json_extract(payload,'$.trigger.monitor.monitor.condition.disposition')
                              )
                       FROM events WHERE run=? AND seq>? AND seq<=? AND kind='wake.fired'
                       AND json_extract(payload,'$.trigger.monitor.monitor.source.type')='hillclimb'
                       AND json_extract(payload,'$.trigger.monitor.monitor.source.run')=?
                       AND json_extract(payload,'$.trigger.monitor.monitor.condition.type') IN ('finished','failed','outcome')
                       ORDER BY seq DESC LIMIT 1""",
                    (client.run, after, cursor, sources[0]),
                ).fetchone() if len(sources) == 1 else None
                revised = db.execute(
                    """SELECT seq, COALESCE(
                              json_extract(payload,'$.disposition_label'),
                              json_extract(payload,'$.evidence.disposition_label')
                          )
                       FROM events WHERE run=? AND seq>? AND seq<=? AND kind='monitor.evidence.revised'
                       AND json_extract(payload,'$.source_id')=?
                       ORDER BY seq DESC LIMIT 1""",
                    (client.run, after, cursor, sources[0]),
                ).fetchone() if len(sources) == 1 else None
                if fired or not after:
                    self.fired = fired
                if revised and (self.fired is None or revised[0] > self.fired[0]) and revised[1]:
                    self.fired = (revised[0], "outcome", revised[1])
                self.fire_cursor, self.fire_sources = cursor, sources
        except sqlite3.DatabaseError as error:
            if str(error) == "no such table: monitors_v1":
                self.key, self.row = key, None
                return None
            fault = getattr(error, "sqlite_errorname", "SQLITE_ERROR")
            if self.read_error != (client.run, fault):
                logging.getLogger(__name__).error(
                    "monitor_registry_read_failed run=%s cursor=%d code=%s detail=%s",
                    client.run, cursor, fault, error,
                )
            self.read_error = (client.run, fault)
            self.retry_after = time.monotonic() + 1
            self.key = key
            self.row = {"state": "blocked", "agents": {}, "text": "Side agents not readable · trying again"}
            return self.row
        self.read_error = None
        labels = []
        if conditions & {"finished", "completed"}:
            labels.append("completion")
        if conditions & {"failed"}:
            labels.append("failure")
        if "cancelled" in conditions:
            labels.append("cancellation")
        if "in_doubt" in conditions:
            labels.append("uncertainty")
        self.key = key
        self.row = {"state": "running", "agents": {}, "text": "Watching for " + " or ".join(labels)} if labels else None
        if self.fired:
            seq, condition, disposition = self.fired
            disposition_map = {
                "completed": ("done", "Completion"),
                "cancelled": ("done", "Cancellation"),
                "failed": ("blocked", "Failure"),
                "in_doubt": ("blocked", "Outcome in doubt"),
            }
            if disposition in disposition_map:
                state, label = disposition_map[disposition]
            else:
                failed = condition == "failed"
                state, label = ("blocked" if failed else "done"), ("Failure" if failed else "Completion")
            self.row = {"state": state, "agents": {},
                        "text": f"{label} monitor fired · journal #{seq}"}
        return self.row


def visible_monitor(client, monitor):
    if monitor is None or client.viewer is not None:
        return monitor
    marker = client.state / "panel-requests" / f"{client.run}.monitor-hidden"
    try:
        descriptor = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return monitor
    with os.fdopen(descriptor, "rb") as record:
        return None if record.read(32) == str(monitor["seq"]).encode("ascii") else monitor


def _mcp_reply(request, state, run, *, hide_monitor=False):
    method = request["method"]
    params = request.get("params", {})
    if method == "initialize":
        protocol = params.get("protocolVersion")
        return {
            "protocolVersion": protocol if protocol in _PROTOCOLS else "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "synth-view", "version": HOST_RELEASE},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        tools = [
            {
                "name": TOOL,
                "description": "Request opening the side-agent panel in the user's attached terminal for this run.",
                "inputSchema": schema,
            }
        ]
        if hide_monitor:
            tools.append(
                {
                    "name": HIDE_MONITOR,
                    "description": "Hide the completed monitor above the input in the owner terminal.",
                    "inputSchema": schema,
                }
            )
        return {"tools": tools}
    if method == "tools/call":
        if (
            hide_monitor
            and params.get("name") == HIDE_MONITOR
            and params.get("arguments", {}) == {}
        ):
            message, failed = hide_completed_monitor(state, run)
            return {"content": [{"type": "text", "text": message}], "isError": failed}
        if params.get("name") != TOOL or params.get("arguments", {}) != {}:
            raise ValueError("Unknown tool or arguments")
        queued = request_panel(state, run)
        return {
            "content": [
                {
                    "type": "text",
                    "text": "Side-agent panel requested."
                    if queued
                    else "No terminal is attached to this run.",
                }
            ],
            "isError": not queued,
        }
    raise LookupError("Method not found")


def _error(identity, code, message):
    return {"jsonrpc": "2.0", "id": identity, "error": {"code": code, "message": message}}


def _response(raw, state, run, hide_monitor):
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        return _error(None, -32700, "Parse error")
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid Request")
    identity = request.get("id")
    if not isinstance(request.get("method"), str) or type(identity) not in (str, int, float, type(None)):
        return _error(None, -32600, "Invalid Request")
    if "id" not in request:
        return None
    if not isinstance(request.get("params", {}), dict):
        return _error(identity, -32602, "Invalid params")
    try:
        result = _mcp_reply(request, state, run, hide_monitor=hide_monitor)
    except LookupError:
        return _error(identity, -32601, "Method not found")
    except (ValueError, TypeError):
        return _error(identity, -32602, "Invalid params")
    except OSError:
        return _error(identity, -32603, "Terminal request failed")
    return {"jsonrpc": "2.0", "id": identity, "result": result}


def _responses(stream, state, run, hide_monitor):
    while raw := stream.readline(_FRAME_LIMIT + 1):
        if len(raw) > _FRAME_LIMIT:
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(_FRAME_LIMIT + 1)
            yield _error(None, -32600, "MCP request exceeds frame limit")
            continue
        reply = _response(raw, state, run, hide_monitor)
        if reply is not None:
            yield reply


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hide-monitor", action="store_true")
    parser.add_argument("state", type=Path)
    parser.add_argument("run")
    args = parser.parse_args()
    for reply in _responses(sys.stdin.buffer, args.state, args.run, args.hide_monitor):
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
