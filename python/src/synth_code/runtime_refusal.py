"""Typed refusals for a client that cannot reach the local runtime socket.

Each refusal keeps its builtin ``OSError`` subclass (``FileNotFoundError``,
``ConnectionRefusedError``, ``PermissionError``) so the daemon auto-start probe in
``session.connect`` still recognises a missing or stale socket, while the CLI renders
one typed ``{"error": {...}}`` object instead of a traceback.
"""

from __future__ import annotations

import errno
import os
from enum import StrEnum
from typing import TypedDict

__all__ = [
    "RuntimeAccessDenied",
    "RuntimeConnectRefused",
    "RuntimeDisconnected",
    "RuntimeNotRunning",
    "RuntimeUnreachable",
    "RuntimeUnreachableCode",
    "runtime_unreachable",
]

START_HINT = "start it by running `synth-code` (or `synth-code start`) in this workspace"


class RuntimeUnreachableCode(StrEnum):
    """Why the runtime socket could not be connected; stable codes surfaced verbatim."""

    # No socket file: no runtime has started for this state directory.
    NOT_RUNNING = "runtime_not_running"
    # The socket file exists but nothing accepts on it: the runtime exited uncleanly.
    CONNECT_REFUSED = "runtime_connect_refused"
    # The socket or its directory is not accessible to this user.
    ACCESS_DENIED = "runtime_access_denied"


class RuntimeRefusalPayload(TypedDict):
    code: str
    service: str
    stage: str
    socket: str
    errno: int
    detail: str
    hint: str


class RuntimeUnreachable(OSError):
    """The local runtime socket could not be connected."""

    code: RuntimeUnreachableCode
    service = "synth-code-runtime"
    stage = "socket_connect"
    hint: str

    def __init__(self, socket_path: str, cause: OSError) -> None:
        self.socket_path = socket_path
        self.cause_errno = cause.errno or 0
        super().__init__(
            self.cause_errno,
            f"{self.code.value}: {socket_path}: {cause.strerror or cause}",
            socket_path,
        )

    def payload(self) -> RuntimeRefusalPayload:
        return {
            "code": self.code.value,
            "service": self.service,
            "stage": self.stage,
            "socket": self.socket_path,
            "errno": self.cause_errno,
            "detail": str(self.strerror),
            "hint": self.hint,
        }


class RuntimeNotRunning(RuntimeUnreachable, FileNotFoundError):
    code = RuntimeUnreachableCode.NOT_RUNNING
    hint = f"No Synth Code runtime is running; {START_HINT}"


class RuntimeConnectRefused(RuntimeUnreachable, ConnectionRefusedError):
    code = RuntimeUnreachableCode.CONNECT_REFUSED
    hint = f"The runtime socket is stale (the runtime exited); {START_HINT} to restart it"


class RuntimeAccessDenied(RuntimeUnreachable, PermissionError):
    code = RuntimeUnreachableCode.ACCESS_DENIED
    hint = "The runtime socket is not accessible to this user; check the state directory owner and permissions"


class RuntimeDisconnected(ConnectionError):
    """The runtime closed the socket before it answered a command that it may have received."""

    def payload(self) -> dict[str, object]:
        return {
            "code": "runtime_disconnected",
            "service": "synth-code-runtime",
            "stage": "reply",
            "in_doubt": True,
            "detail": f"{self}. The runtime may have done what this command asked.",
            "hint": "Read what happened with `synth-code trace` before you run the command again",
        }


_BY_ERRNO: dict[int, type[RuntimeUnreachable]] = {
    errno.ENOENT: RuntimeNotRunning,
    errno.ECONNREFUSED: RuntimeConnectRefused,
    errno.EACCES: RuntimeAccessDenied,
    errno.EPERM: RuntimeAccessDenied,
}


def runtime_unreachable(socket_path: os.PathLike[str] | str, cause: OSError) -> OSError:
    """The typed refusal for a socket connect failure, or ``cause`` when no code fits."""
    if isinstance(cause, RuntimeUnreachable):
        return cause
    refusal = _BY_ERRNO.get(cause.errno or 0)
    if refusal is None:
        return cause
    return refusal(os.fspath(socket_path), cause)
