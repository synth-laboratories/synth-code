"""The few parts of HTTP that the proxy reads itself: the head of a request, and carrying bytes (SUB-1525)."""

from __future__ import annotations

import select
import socket
from dataclasses import dataclass
from http import HTTPStatus
from typing import Final

from .egress_refusal import EgressFault, EgressRefused
from .limits import LIMITS

__all__ = ("CHUNK", "Head", "answer", "carry", "copy_body", "read_head")

CHUNK: Final = 65_536
_END: Final = b"\r\n\r\n"


@dataclass(frozen=True, slots=True)
class Head:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]

    def all(self, name: str) -> tuple[str, ...]:
        return tuple(value for key, value in self.headers if key.lower() == name)

    def one(self, name: str) -> str | None:
        """The value of a header that may stand once. Raises EgressRefused when it stands twice."""
        values = self.all(name)
        if len(values) > 1:
            raise EgressRefused(EgressFault.REQUEST_INVALID)
        return values[0] if values else None

    def body_bytes(self) -> int:
        """How long the body is. A body without a length is refused: its end would be a guess."""
        if self.all("transfer-encoding"):
            raise EgressRefused(EgressFault.LENGTH_MISSING)
        length = self.one("content-length")
        if length is None:
            return 0
        if not (length.isascii() and length.isdigit()):
            raise EgressRefused(EgressFault.REQUEST_INVALID)
        try:
            return int(length)
        except ValueError as error:  # Python reads no number of thousands of digits.
            raise EgressRefused(EgressFault.REQUEST_INVALID) from error


def read_head(near: socket.socket) -> tuple[Head, bytes]:
    """The head of the next request, and what came after it. Raises EgressRefused, OSError."""
    held = b""
    while _END not in held:
        block = near.recv(CHUNK)
        if not block or (len(held) > LIMITS.egress_head_bytes_max):
            raise EgressRefused(EgressFault.REQUEST_INVALID)
        held += block
    raw, rest = held.split(_END, 1)
    try:
        first, *lines = raw.decode("latin-1").split("\r\n")
        method, target, version = first.split(" ")
        headers = tuple(_header(line) for line in lines)
    except ValueError as error:
        raise EgressRefused(EgressFault.REQUEST_INVALID) from error
    if version not in ("HTTP/1.1", "HTTP/1.0") or not method.isalpha() or not target.isprintable():
        raise EgressRefused(EgressFault.REQUEST_INVALID)
    head = Head(method, target, headers)
    head.one("host")  # Two of them are read in two ways by different servers.
    return head, rest


def _header(line: str) -> tuple[str, str]:
    name, colon, value = line.partition(":")
    # A bare line end or a space before the colon is read in two ways by different servers.
    if not colon or not name or name != name.strip() or any(char in line for char in "\r\n\0"):
        raise ValueError("header")
    return name, value.strip()


def answer(near: socket.socket, status: HTTPStatus, text: str = "", headers: tuple[tuple[str, str], ...] = ()) -> None:
    body = f"{text}\n".encode() if text else b""
    lines = [f"HTTP/1.1 {status.value} {status.phrase}", *(f"{name}: {value}" for name, value in headers),
             "Content-Type: text/plain; charset=utf-8", f"Content-Length: {len(body)}", "Connection: close"]
    near.sendall("\r\n".join(lines).encode() + _END + body)


def copy_body(near: socket.socket, rest: bytes, length: int, far: socket.socket) -> None:
    """Exactly LENGTH bytes of the body, of which REST came with the head. What follows is not passed on."""
    first = rest[:length]
    far.sendall(first)
    left = length - len(first)
    while left:
        block = near.recv(min(left, CHUNK))
        if not block:
            raise EgressRefused(EgressFault.REQUEST_INVALID)
        far.sendall(block)
        left -= len(block)


def carry(one: socket.socket, other: socket.socket) -> None:
    """Both ways until both ends are done, or until neither says anything for a long time."""
    peers = {one: other, other: one}
    while peers:
        ready = select.select(list(peers), [], [], LIMITS.egress_idle_seconds)[0]
        if not ready:
            return
        for source in ready:
            if block := source.recv(CHUNK):
                peers[source].sendall(block)
            else:
                peers.pop(source).shutdown(socket.SHUT_WR)
