"""The one way out of a command whose network is `listed` (SUB-1525).

Actor: one command and what it starts, known by a token made for it. Operation: open a connection. Resource: a
listed site. Authority: the person's list, read again for each connection, so a site that is taken off is closed
at once for the next one. The proxy runs outside the sandbox, in the command's supervisor, and ends with it. The
sandbox lets the command reach this proxy and nothing else (`egress_door`).

It speaks HTTP CONNECT and plain HTTP. It does not look into an encrypted connection: a listed site that passes
text on to others, or that others publish on, stays a way out. That is why the list is short.
"""

from __future__ import annotations

import base64
import hmac
import secrets
import socket
import socketserver
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http import HTTPStatus
from typing import Final
from urllib.parse import urlsplit

from .egress_address import open_public
from .egress_http import CHUNK, Head, answer, carry, copy_body, read_head
from .egress_record import EgressRecord
from .egress_refusal import EgressFault, EgressRefused
from .egress_sites import Sites, SitesUnreadable, host_name
from .key_broker import KeyBroker
from .limits import LIMITS

__all__ = ("Dial", "EgressProxy", "serving")

Dial = Callable[[str, int], socket.socket]
_USER: Final = "command"
_CONNECT: Final = "CONNECT"
# They belong to one connection and not to the request.
_HOP: Final = frozenset({"connection", "proxy-connection", "proxy-authorization", "keep-alive", "te", "trailer", "upgrade", "expect",
                         "host"})


class EgressProxy:
    """What decides about each connection. SITES is asked each time; DIAL opens what is allowed."""

    def __init__(self, sites: Callable[[], Sites], record: EgressRecord, *, dial: Dial = open_public,
                 broker: KeyBroker | None = None) -> None:
        self.token = secrets.token_urlsafe(32)
        self.record = record
        self._sites, self._dial, self._broker = sites, dial, broker
        self._credential = b"Basic " + base64.b64encode(f"{_USER}:{self.token}".encode())
        self._slots = threading.BoundedSemaphore(LIMITS.egress_connections_max)

    def environment(self, port: int) -> dict[str, str]:
        """The variables by which usual programs find a proxy, on PORT of the command's own loopback."""
        url = f"http://{_USER}:{self.token}@127.0.0.1:{port}"
        names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        # Node reads them only when it is told to.
        return {name: url for upper in names for name in (upper, upper.lower())} | {"NODE_USE_ENV_PROXY": "1"} | (
            {} if self._broker is None else self._broker.environment(f"http://127.0.0.1:{port}"))

    def serve(self, near: socket.socket) -> None:
        """Answer one connection of the command."""
        if not self._slots.acquire(timeout=LIMITS.egress_connect_seconds):
            answer(near, HTTPStatus.SERVICE_UNAVAILABLE, EgressRefused(EgressFault.BUSY).words)
            return
        try:
            near.settimeout(LIMITS.egress_idle_seconds)
            self._serve(near)
        except EgressRefused as refusal:
            self._refuse(near, refusal)
        finally:
            self._slots.release()

    def _refuse(self, near: socket.socket, refusal: EgressRefused) -> None:
        try:
            self.record.refused(refusal)
        except EgressRefused as unrecorded:
            refusal = unrecorded
        ask = (("Proxy-Authenticate", 'Basic realm="Synth Code"'),) if refusal.fault is EgressFault.TOKEN_WRONG else ()
        answer(near, refusal.status, refusal.words, (("X-Synth-Code-Refused", refusal.fault.value), *ask))

    def _serve(self, near: socket.socket) -> None:
        head, rest = read_head(near)
        if self._broker is not None and head.target.startswith("/"):
            self._broker.serve(near, head, rest)
            return
        given = (head.one("proxy-authorization") or "").encode("latin-1")
        if not hmac.compare_digest(given, self._credential):
            raise EgressRefused(EgressFault.TOKEN_WRONG)
        if head.method == _CONNECT:
            with self._open(*_place(head.target, None)) as far:
                near.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                far.sendall(rest)
                carry(near, far)
            return
        self._plain(near, head, rest)

    def _plain(self, near: socket.socket, head: Head, rest: bytes) -> None:
        """One request over plain HTTP. The site hears the name that was checked, whatever the command says."""
        try:
            asked = urlsplit(head.target)
        except ValueError as error:
            raise EgressRefused(EgressFault.REQUEST_INVALID) from error
        if asked.scheme != "http" or "@" in asked.netloc:
            raise EgressRefused(EgressFault.REQUEST_INVALID)
        host, port = _place(asked.netloc, 80)
        length = head.body_bytes()
        path = (asked.path or "/") + (f"?{asked.query}" if asked.query else "")
        dropped = _HOP | {name.strip().lower() for value in head.all("connection") for name in value.split(",")}
        kept = [f"{name}: {value}" for name, value in head.headers if name.lower() not in dropped]
        lines = [f"{head.method} {path} HTTP/1.1", f"Host: {host}{'' if port == 80 else f':{port}'}", *kept, "Connection: close"]
        with self._open(host, port) as far:
            far.sendall("\r\n".join(lines).encode("latin-1") + b"\r\n\r\n")
            copy_body(near, rest, length, far)
            while block := far.recv(CHUNK):
                near.sendall(block)

    def _open(self, host: str, port: int) -> socket.socket:
        """A connection to a listed site, noted before it is made. Raises EgressRefused."""
        try:
            allowed = self._sites().allows(host, port)
        except SitesUnreadable as error:
            raise EgressRefused(EgressFault.SITES_UNREADABLE, host, port) from error
        if not allowed:
            raise EgressRefused(EgressFault.SITE_NOT_LISTED, host, port)
        self.record.opened(host, port)
        far = self._dial(host, port)
        far.settimeout(LIMITS.egress_idle_seconds)
        return far


def _place(text: str, usual: int | None) -> tuple[str, int]:
    """The host and port that a request names. An address is shown as it is, and no list holds one."""
    name, colon, digits = text.rpartition(":") if not text.endswith("]") else (text, "", "")
    if not colon:
        name, digits = text, "" if usual is None else str(usual)
    if not (digits.isascii() and digits.isdigit() and 0 < int(digits) < 65536) or not name or len(name) > 255:
        raise EgressRefused(EgressFault.REQUEST_INVALID)
    if not all(char.isalnum() or char in ".-_:[]%" for char in name) or not name.isascii():
        raise EgressRefused(EgressFault.REQUEST_INVALID)
    return host_name(name) or name.lower(), int(digits)


class _Connection(socketserver.BaseRequestHandler):
    server: _Server

    def handle(self) -> None:
        try:
            self.server.proxy.serve(self.request)
        except OSError:  # One of the two ends went away.
            return


class _Server(socketserver.ThreadingTCPServer):
    """On any listener: a port here, or a socket file that a container is given."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, proxy: EgressProxy, listener: socket.socket) -> None:
        super().__init__(listener.getsockname(), _Connection, bind_and_activate=False)
        self.socket.close()
        self.socket, self.proxy = listener, proxy

    def handle_error(self, request: object, client_address: object) -> None:
        """Only the kind of a fault: its words could hold a part of what was sent."""
        print(f"egress_connection_failed cause={type(sys.exception()).__name__}", file=sys.stderr)


@contextmanager
def serving(proxy: EgressProxy, listener: socket.socket) -> Iterator[None]:
    """PROXY answers at LISTENER until the end; LISTENER is closed then."""
    with _Server(proxy, listener) as server:
        thread = threading.Thread(target=server.serve_forever, name="egress-proxy", daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
