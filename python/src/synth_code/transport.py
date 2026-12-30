"""Persistent, bounded NDJSON transport over the local engine socket."""

from __future__ import annotations

import array
import errno
import json
import os
import socket
import subprocess
import sys
from collections import deque
from concurrent.futures import Future
from pathlib import Path
from select import select
from threading import Condition, Event, Lock, Thread
from time import monotonic

from .limits import LIMITS
from .rex_protocol import scrub_osc7577_env
from .runtime_refusal import RuntimeDisconnected, RuntimeUnreachable, RuntimeUnreachableCode, runtime_unreachable

REQUEST_BYTES = LIMITS.transport_request_bytes_max
RESPONSE_BYTES = LIMITS.transport_response_bytes_max
PENDING_LIMIT = LIMITS.transport_pending_max
PUSH_LIMIT = LIMITS.transport_push_frames_max
PUSH_BYTES = LIMITS.transport_push_bytes_max

# The helper's cwd is private. Transfer the connected descriptor to the
# parent once so the helper never reads a command or a viewer credential.
_CONNECT = """
import array, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as control, socket.socket(socket.AF_UNIX) as engine:
    engine.settimeout(float(sys.argv[3]))
    try:
        engine.connect(sys.argv[2])
    except OSError as error:
        control.send(str(error.errno or 5).encode())
    else:
        control.sendmsg([b'0'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                  array.array('i', [engine.fileno()]))])
        control.settimeout(4)
        control.recv(1)
"""


class _RuntimePathNotDirectory(RuntimeUnreachable, NotADirectoryError):
    code = RuntimeUnreachableCode.ACCESS_DENIED
    hint = "The runtime state path is not a directory; check `--state`, `SYNTH_CODE_HOME`, and `XDG_STATE_HOME`"


def connect(address):
    """Connect to the runtime socket, or raise its typed ``RuntimeUnreachable`` refusal."""
    try:
        return connect_socket(address)
    except OSError as error:
        refusal = runtime_unreachable(address, error)
        if refusal is error:
            if error.errno == errno.ENOTDIR:
                raise _RuntimePathNotDirectory(os.fspath(address), error) from error
            raise
        raise refusal from error


# Relative bind in an isolated child preserves both the listener and the parent cwd.
_BIND = """
import socket, sys
with socket.socket(fileno=int(sys.argv[1])) as listener:
    try:
        listener.bind(sys.argv[2])
    except OSError as error:
        sys.exit(error.errno or 5)
"""


def bind_socket(listener: socket.socket, address: Path) -> None:
    if len(os.fsencode(address)) < 103:
        listener.bind(str(address))
        return
    fd = listener.fileno()
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _BIND, str(fd), address.name],
            cwd=address.parent, env=scrub_osc7577_env(), pass_fds=(fd,),
            timeout=LIMITS.transport_child_exit_seconds, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("local socket bind timed out") from exc
    if result.returncode:
        raise OSError(result.returncode, "local socket bind failed", address)


def connect_socket(address, *, timeout=3.0):
    """Connect to a workspace socket, preserving OS errors for lifecycle callers."""
    path = os.fspath(address)
    # Use the absolute path: concurrent clients may attach to different states.
    if len(os.fsencode(path)) < 103:
        channel = socket.socket(socket.AF_UNIX)
        try:
            channel.settimeout(timeout)
            channel.connect(path)
            return channel
        except OSError:
            channel.close()
            raise

    addr_path = Path(os.fsdecode(path))
    if not addr_path.parent.is_dir():
        if addr_path.parent.exists():
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)

    parent, child = socket.socketpair()
    with parent, child:
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _CONNECT, str(child.fileno()), addr_path.name, str(timeout)],
            cwd=addr_path.parent,
            env=scrub_osc7577_env(),
            pass_fds=(child.fileno(),),
        )
        child.close()
        descriptors = array.array("i")
        parent.settimeout(timeout)
        try:
            status, ancillary, _, _ = parent.recvmsg(32, socket.CMSG_SPACE(descriptors.itemsize))
            for level, kind, data in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    descriptors.frombytes(data[: len(data) - len(data) % descriptors.itemsize])
            if status == b"0" and len(descriptors) == 1:
                # On Darwin the helper must retain the original descriptor until
                # recvmsg has installed the socket in the receiving process.
                parent.sendall(b"a")
        except OSError:
            for descriptor in descriptors:
                os.close(descriptor)
            raise
        finally:
            parent.close()
            try:
                process.wait(timeout=LIMITS.transport_child_exit_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if status == b"0" and len(descriptors) == 1:
            os.set_inheritable(descriptors[0], False)
            channel = socket.socket(fileno=descriptors[0])
            channel.settimeout(timeout)
            return channel
        for descriptor in descriptors:
            os.close(descriptor)
        if status and status.isdigit() and status != b"0":
            error = int(status)
            raise OSError(error, os.strerror(error), path)
        raise ConnectionError("Could not connect to the local engine socket")


class CommandCapacity(ValueError):
    """The local pending-command table is full."""


class Connection:
    def __init__(self, address, run, viewer, version):
        self._socket = connect(address)
        self._socket.settimeout(None)
        self._frame = {"version": version, "run": run}
        if viewer is not None:
            self._frame["viewer"] = viewer
        self._condition = Condition()
        self._send_lock = Lock()
        self._pending = {}
        self._next_id = 1
        self.pending_limit = PENDING_LIMIT
        self._push = deque()
        self._push_bytes = 0
        self._error = None
        Thread(target=self._read, daemon=True, name="synth-socket-reader").start()

    @property
    def closed(self):
        with self._condition:
            return self._error is not None

    def close(self, error=None):
        with self._condition:
            if self._error is not None:
                return
            self._error = error or RuntimeDisconnected("Local engine connection closed")
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._socket.close()
            for future in self._pending.values():
                future.set_exception(self._error)
            self._pending.clear()
            self._condition.notify_all()

    def request(self, op, fields, timeout):
        future = Future()
        with self._condition:
            if self._error is not None:
                raise self._error
            if len(self._pending) >= self.pending_limit + (op == "subscribe"):
                raise CommandCapacity(
                    f"Local command limit reached ({self.pending_limit})"
                )
            request_id = self._next_id
            self._next_id += 1
            data = json.dumps(
                {**self._frame, "id": request_id, "command": {"op": op, **fields}},
                ensure_ascii=False,
            ).encode() + b"\n"
            if len(data) > REQUEST_BYTES:
                raise ValueError(f"Request exceeds the local frame limit ({REQUEST_BYTES} bytes)")
            self._pending[request_id] = future

        try:
            # The read side stays blocking while each write has a finite deadline.
            with self._send_lock:
                _send(self._socket, data)
            return future.result(timeout=timeout)
        except TimeoutError as error:
            failure = TimeoutError(f"Local command {op} timed out; result unknown")
            self.close(failure)
            raise failure from error
        except OSError as error:
            self.close(error)
            raise

    def next_push(self, stopped: Event):
        with self._condition:
            self._condition.wait_for(lambda: stopped.is_set() or self._push or self._error)
            if stopped.is_set():
                return None
            if self._push:
                size, frame = self._push.popleft()
                self._push_bytes -= size
                return frame
            raise self._error

    def _read(self):
        try:
            with self._socket.makefile("rb") as source:
                while line := source.readline(RESPONSE_BYTES + 1):
                    if len(line) > RESPONSE_BYTES or not line.endswith(b"\n"):
                        raise ConnectionError("Invalid frame from the local engine")
                    frame = json.loads(line)
                    if not isinstance(frame, dict):
                        raise TypeError("Expected a local engine frame object")
                    with self._condition:
                        if self._error is not None:
                            return
                        kind = frame.get("type")
                        if kind == "reply":
                            identity = frame.get("id")
                            future = self._pending.pop(identity, None) if type(identity) is int else None
                            if future is None:
                                raise ValueError("Invalid local engine reply ID")
                            future.set_result(frame)
                        elif kind in {"event", "caught_up", "lagged", "live", "refused"}:
                            if (
                                len(self._push) >= PUSH_LIMIT
                                or self._push_bytes + len(line) > PUSH_BYTES
                            ):
                                raise ConnectionError("Local subscription buffer limit reached")
                            self._push.append((len(line), frame))
                            self._push_bytes += len(line)
                            self._condition.notify_all()
                        else:
                            raise ValueError("Invalid local engine frame type")
            self.close()
        except ConnectionResetError:
            self.close(RuntimeDisconnected("Local engine connection reset"))
        except (OSError, TypeError, ValueError, RecursionError) as error:
            self.close(ConnectionError(str(error)))


def _send(channel, data):
    remaining = memoryview(data)
    deadline = monotonic() + 3
    while remaining:
        try:
            _, ready, _ = select([], [channel], [], max(0, deadline - monotonic()))
        except ValueError as error:
            raise RuntimeDisconnected("Local engine socket closed during write") from error
        if not ready or monotonic() >= deadline:
            raise TimeoutError("Local engine socket write timed out")
        try:
            sent = channel.send(remaining, socket.MSG_DONTWAIT)
        except BlockingIOError:
            continue
        if sent == 0:
            raise RuntimeDisconnected("Local engine socket closed during write")
        remaining = remaining[sent:]
