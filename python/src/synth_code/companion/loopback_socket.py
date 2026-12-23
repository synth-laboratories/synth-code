"""A WebSocket client for one server on this machine: text in, text out, nothing else.

The standard library has no WebSocket and the product declares none, so this is the client half of
RFC 6455 that a loopback JSON connection needs. The peer is not trusted: every header, frame and
message is bounded, and a message over the bound is thrown away as it arrives, never kept.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import socket
import struct
import time
from enum import Enum, IntEnum, StrEnum
from typing import Final

from ..limits import LIMITS

__all__ = ("LoopbackSocket", "LoopbackSocketError", "Quiet", "SocketFault")

_HOST: Final = "127.0.0.1"
_ACCEPT: Final = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_HEAD_END: Final = b"\r\n\r\n"


class SocketFault(StrEnum):
    """Why there is no connection now. Two causes never share a member."""

    UNREACHABLE = "unreachable"
    TOKEN_REFUSED = "token_refused"
    NOT_WEBSOCKET = "not_websocket"
    BROKEN = "broken"
    CLOSED = "closed"


class LoopbackSocketError(ConnectionError):
    def __init__(self, fault: SocketFault, stage: str) -> None:
        self.fault = fault
        self.stage = stage
        super().__init__(f"{fault.value}: loopback websocket, {stage}")


class Quiet(Enum):
    """What `receive` has when it has no text."""

    NOTHING = "nothing"
    TOO_LARGE = "too_large"


class _Opcode(IntEnum):
    CONTINUATION = 0
    TEXT = 1
    CLOSE = 8
    PING = 9
    PONG = 10


def _masked(opcode: _Opcode, payload: bytes) -> bytes:
    """One final client frame. RFC 6455 wants every client frame masked with a fresh key."""
    size = len(payload)
    if size <= 125:
        head = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
    elif size <= 0xFFFF:
        head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
    key = secrets.token_bytes(4)
    whole = (key * (size // 4 + 1))[:size]
    return head + key + (int.from_bytes(payload) ^ int.from_bytes(whole)).to_bytes(size)


class LoopbackSocket:
    """One open connection. `receive` never loses a half-arrived frame when its time runs out."""

    def __init__(self, connection: socket.socket, held: bytes) -> None:
        self._connection = connection
        self._held = bytearray(held)
        self._message = bytearray()
        self._open_message = False
        self._too_large = False
        self._discard = 0
        self._discard_ends_message = False

    @classmethod
    def connect(cls, port: int, token: str | None) -> LoopbackSocket:
        """TOKEN goes to this address only, in the header Codex reads it from. No redirect is followed."""
        try:
            connection = socket.create_connection((_HOST, port), timeout=LIMITS.codex_answer_seconds)
        except OSError as error:
            raise LoopbackSocketError(SocketFault.UNREACHABLE, "connect") from error
        try:
            return cls(connection, cls._upgrade(connection, port, token))
        except BaseException:
            connection.close()
            raise

    @staticmethod
    def _upgrade(connection: socket.socket, port: int, token: str | None) -> bytes:
        nonce = base64.b64encode(secrets.token_bytes(16))
        lines = ["GET / HTTP/1.1", f"Host: {_HOST}:{port}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {nonce.decode()}", "Sec-WebSocket-Version: 13"]
        if token is not None:
            lines.append(f"Authorization: Bearer {token}")
        deadline = time.monotonic() + LIMITS.codex_answer_seconds
        reply = bytearray()
        try:
            connection.sendall("\r\n".join(lines).encode("ascii") + _HEAD_END)
            while _HEAD_END not in reply:
                if len(reply) > LIMITS.codex_upgrade_bytes or (left := deadline - time.monotonic()) <= 0:
                    raise LoopbackSocketError(SocketFault.NOT_WEBSOCKET, "upgrade")
                connection.settimeout(left)
                if not (chunk := connection.recv(4096)):
                    raise LoopbackSocketError(SocketFault.NOT_WEBSOCKET, "upgrade")
                reply += chunk
        except LoopbackSocketError:
            raise
        except OSError as error:
            raise LoopbackSocketError(SocketFault.NOT_WEBSOCKET, "upgrade") from error
        head, _, rest = bytes(reply).partition(_HEAD_END)
        status, *fields = head.decode("latin-1").split("\r\n")
        words = status.split(" ")
        if len(words) >= 2 and words[0].startswith("HTTP/1.") and words[1] in ("401", "403"):
            raise LoopbackSocketError(SocketFault.TOKEN_REFUSED, "upgrade")
        headers = {name.strip().lower(): value.strip() for name, _, value in (row.partition(":") for row in fields)}
        expected = base64.b64encode(hashlib.sha1(nonce + _ACCEPT, usedforsecurity=False).digest()).decode()
        if (len(words) < 2 or words[1] != "101" or headers.get("upgrade", "").lower() != "websocket"
                or headers.get("sec-websocket-accept") != expected):
            raise LoopbackSocketError(SocketFault.NOT_WEBSOCKET, "upgrade")
        return rest

    def close(self) -> None:
        self._connection.close()

    def send(self, text: str) -> None:
        self._send(_Opcode.TEXT, text.encode())

    def _send(self, opcode: _Opcode, payload: bytes) -> None:
        try:
            self._connection.settimeout(LIMITS.codex_answer_seconds)
            self._connection.sendall(_masked(opcode, payload))
        except OSError as error:
            raise LoopbackSocketError(SocketFault.CLOSED, "send") from error

    def receive(self, seconds: float) -> str | Quiet:
        """The next whole message, or why there is none after SECONDS."""
        deadline = time.monotonic() + seconds
        while True:
            if (message := self._next()) is not None:
                return message
            if (left := deadline - time.monotonic()) <= 0:
                return Quiet.NOTHING
            try:
                self._connection.settimeout(left)
                chunk = self._connection.recv(65536)
            except TimeoutError:
                return Quiet.NOTHING
            except OSError as error:
                raise LoopbackSocketError(SocketFault.CLOSED, "receive") from error
            if not chunk:
                raise LoopbackSocketError(SocketFault.CLOSED, "receive")
            self._held += chunk

    def _next(self) -> str | Quiet | None:
        """Read whole frames out of the held bytes until a message ends. None: more bytes are needed."""
        while True:
            if self._discard:
                gone = min(self._discard, len(self._held))
                del self._held[:gone]
                self._discard -= gone
                if self._discard:
                    return None
                if self._discard_ends_message:
                    return self._end()
            frame = self._frame()
            if frame is None:
                return None
            final, opcode, start, size = frame
            if opcode in (_Opcode.TEXT, _Opcode.CONTINUATION):
                if (opcode is _Opcode.CONTINUATION) is not self._open_message:
                    raise LoopbackSocketError(SocketFault.BROKEN, "frame order")
                if self._too_large or len(self._message) + size > LIMITS.codex_message_bytes:
                    self._open_message = self._too_large = True
                    self._message.clear()
                    del self._held[:start]
                    self._discard, self._discard_ends_message = size, final
                    if not size and final:
                        return self._end()
                    continue
            if len(self._held) < start + size:
                return None
            payload = bytes(self._held[start:start + size])
            del self._held[:start + size]
            if opcode is _Opcode.CLOSE:
                raise LoopbackSocketError(SocketFault.CLOSED, "server ended the connection")
            if opcode is _Opcode.PING:
                self._send(_Opcode.PONG, payload)
            elif opcode is not _Opcode.PONG:
                self._open_message = True
                self._message += payload
                if final:
                    return self._end()

    def _end(self) -> str | Quiet:
        body, too_large = bytes(self._message), self._too_large
        self._message.clear()
        self._open_message = self._too_large = self._discard_ends_message = False
        if too_large:
            return Quiet.TOO_LARGE
        try:
            return body.decode()
        except UnicodeDecodeError as error:
            raise LoopbackSocketError(SocketFault.BROKEN, "text") from error

    def _frame(self) -> tuple[bool, _Opcode, int, int] | None:
        """(final, opcode, where the payload starts, its size) of the first held frame."""
        if len(self._held) < 2:
            return None
        first, second = self._held[0], self._held[1]
        final, size, start = bool(first & 0x80), second & 0x7F, 2
        try:
            opcode = _Opcode(first & 0x0F)
        except ValueError as error:
            raise LoopbackSocketError(SocketFault.BROKEN, "opcode") from error
        # No extension was asked for, a server never masks, and a control frame is short and whole.
        if first & 0x70 or second & 0x80 or (opcode >= _Opcode.CLOSE and (size > 125 or not final)):
            raise LoopbackSocketError(SocketFault.BROKEN, "frame")
        if size >= 126:
            wide = 2 if size == 126 else 8
            if len(self._held) < 2 + wide:
                return None
            start = 2 + wide
            size = int.from_bytes(self._held[2:start])
        return final, opcode, start, size
