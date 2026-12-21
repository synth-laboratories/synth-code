"""Bounded local following of explicitly deployed owner Temper streams."""

from __future__ import annotations

import os
import stat
import threading
import time
from bisect import bisect_right
from contextlib import contextmanager
from pathlib import Path

from ..client import Client, _result
from ..limits import LIMITS
from ..transport import Connection
from .bridge_stream import BridgeProtocolError
from .temper_store_codec import workspace_temper_store_path

__all__ = ["NativeTemperFollower", "follow_owner_temper"]

READ_TIMEOUT_SECONDS = 0.75
PASS_TIMEOUT_SECONDS = 3.0
JOIN_TIMEOUT_SECONDS = 4.0
READ_ACTIONS = frozenset({"source.snapshot", "source.events", "ui_manage"})


class _LocalNativeReader:
    viewer = None

    def __init__(self, connection, run, stopped, deadline):
        self.connection = connection
        self.run = run
        self.stopped = stopped
        self.deadline = deadline

    def send(self, operation, **fields):
        if operation not in READ_ACTIONS:
            raise BridgeProtocolError("temper_follow_read_only", "Temper following only reads native facts.")
        return self.read(operation, fields)

    def read(self, operation, fields):
        if operation not in READ_ACTIONS | {"initialize", "describe"} or (
            operation == "ui_manage" and fields != {"action": "observe", "args": {}}
        ):
            raise BridgeProtocolError("temper_follow_read_only", "Temper following only reads native facts.")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.stopped():
            raise TimeoutError("Native Temper follow pass cancelled or expired.")
        return _result(self.connection.request(
            operation, fields, timeout=min(remaining, READ_TIMEOUT_SECONDS),
        ))


class NativeTemperFollower:
    """At most one bounded native source page per pass, with no cursor kept in the worker."""

    def __init__(
        self, controller, state: Path, run: str, *, wake=lambda: None, enabled=lambda: True,
        connection_factory=Connection, interval_seconds=LIMITS.live_job_update_interval_seconds,
    ):
        path = controller.store_path
        if not isinstance(path, Path) or tuple(path.parts[-3:]) != (".synth", "temper", "automations.json"):
            raise BridgeProtocolError("temper_follow_workspace_store", "Following requires the workspace Temper store.")
        if not path.is_absolute() or path.resolve() != path or not state.is_absolute() or state.resolve() != state:
            raise BridgeProtocolError("temper_follow_path_invalid", "Temper following requires canonical local paths.")
        if not isinstance(run, str) or not run or interval_seconds <= 0:
            raise ValueError("Invalid native Temper follow scope or interval.")
        self._controller = controller
        self._store_path = path
        self._workspace = path.parents[2]
        self._socket = state / "agent.sock"
        self._run = run
        self._wake = wake
        self._enabled = enabled
        self._factory = connection_factory
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._connection = None
        self._thread = None
        self._previous = ""
        self.last_error = None

    def _cancelled(self):
        return self._stop.is_set() or not self._enabled()

    def start(self):
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError("A stopped Temper follower cannot restart.")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._loop, name="temper-native-follow", daemon=True,
                )
                self._thread.start()
        return self

    def _disconnect(self):
        with self._lock:
            connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()

    def close(self):
        self._stop.set()
        self._disconnect()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(JOIN_TIMEOUT_SECONDS)
            if thread.is_alive():
                raise RuntimeError("Native Temper follower did not stop within its shutdown bound.")

    def _reader(self, deadline):
        if self._cancelled():
            raise TimeoutError("Native Temper follow pass cancelled.")
        with self._lock:
            connection = self._connection
        fresh = connection is None or connection.closed
        if fresh:
            info = self._socket.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise BridgeProtocolError("temper_follow_endpoint_invalid", "Expected the local owner Unix socket.")
            if self._socket.parent.resolve() != self._socket.parent:
                raise BridgeProtocolError("temper_follow_endpoint_invalid", "Owner socket parent changed.")
            connection = self._factory(self._socket, self._run, None, 2)
            with self._lock:
                if self._stop.is_set():
                    connection.close()
                    raise TimeoutError("Native Temper follow stopped during connect.")
                self._connection = connection
        reader = _LocalNativeReader(connection, self._run, self._cancelled, deadline)
        if fresh:
            try:
                self._verify_daemon(reader)
            except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                self._disconnect()
                raise
        return reader

    def _verify_daemon(self, reader):
        hello = reader.read("initialize", {
            "client_version": "0.0.4", "capabilities": ["multiplexed_commands"],
        })
        if hello.get("schema") != 2:
            raise BridgeProtocolError("temper_follow_protocol_invalid", "Expected the local daemon v2 protocol.")
        described = reader.read("describe", {})
        if described.get("target") != str(self._workspace):
            raise BridgeProtocolError("temper_follow_workspace_mismatch", "Owner daemon is for another workspace.")

    def poll_once(self):
        """Reconcile one active binding. Duplicate writers are fenced at the durable commit."""
        if self._cancelled():
            return None
        if self._store_path.resolve() != self._store_path:
            self._disconnect()
            raise BridgeProtocolError("temper_follow_path_invalid", "Temper store path changed.")
        active = self._controller.active_native_stream_ids(self._run)
        if not active:
            self._disconnect()
            return None
        selected = active[bisect_right(active, self._previous) % len(active)]
        self._previous = selected
        reader = self._reader(time.monotonic() + PASS_TIMEOUT_SECONDS)
        receipt = self._controller.poll_native_stream(reader, selected, cancelled=self._cancelled)
        if receipt["status"] == "recorded" and not self._cancelled():
            self._wake()
        return receipt

    def _loop(self):
        try:
            while not self._stop.is_set():
                try:
                    self.poll_once()
                except (OSError, KeyError, TypeError, ValueError, RuntimeError) as error:
                    if not self._cancelled():
                        self.last_error = error
                    self._disconnect()
                else:
                    self.last_error = None
                self._stop.wait(self._interval)
        finally:
            self._disconnect()


@contextmanager
def follow_owner_temper(client, workspace, *, wake=lambda: None):
    """Own a follower for the lifetime of one real local TUI owner attachment."""
    if not isinstance(client, Client) or client.viewer is not None or not workspace:
        yield None
        return
    from .temper_bridge import TemperSessionController

    work = Path(workspace).resolve(strict=True)
    controller = TemperSessionController(workspace_temper_store_path(work))
    follower = NativeTemperFollower(controller, client.state, client.run, wake=wake).start()
    try:
        yield follower
    finally:
        follower.close()
