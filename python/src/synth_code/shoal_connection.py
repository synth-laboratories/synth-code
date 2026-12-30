"""The connection to Shoal that a started adapter opens before its step comes.

Every model step is its own process, so every step needs its own connection. Its handshake costs three round trips
and 0.7 to 1.4 s on a poor network. The runtime starts the next step's process while a step runs; that process opens
the connection then, asks `/healthz` without a credential, and learns from the answer which request encodings the
server reads. The step's request is then the first thing sent, packed when the server can read it.

A connection that may be dead is never trusted: it is asked again every `REFRESH_SECONDS`, which is under the edge's
idle limit, and one that is closed, silent or being asked at that moment is left for a new one.
"""

from __future__ import annotations

import gzip
import select
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from http import HTTPStatus
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from threading import Event, Lock, Thread
from time import time
from urllib import error, parse, request

from .limits import LIMITS

ANNOUNCEMENT = "X-Shoal-Request-Encodings"
CONNECT_ARGUMENT = "--connect"
STEP_PATH = "/v1/responses"
# Shoal's edge closed a connection that was unused for 70 s and kept one that was unused for 30 s.
REFRESH_SECONDS = LIMITS.shoal_connection_refresh_seconds
# A person who reads longer than this pays one handshake.
KEPT_SECONDS = LIMITS.shoal_connection_kept_seconds
_ANSWER_SECONDS = LIMITS.shoal_connection_answer_seconds
_REFUSED_AS_UNREADABLE = frozenset({400, 415})


class RequestEncoding(StrEnum):
    GZIP = "gzip"


@dataclass(frozen=True, slots=True)
class Opened:
    host: str
    socket: socket.socket
    encodings: frozenset[RequestEncoding]


def announced(headers) -> frozenset[RequestEncoding]:
    names = {name.strip().lower() for name in (headers.get(ANNOUNCEMENT) or "").split(",")}
    return frozenset(encoding for encoding in RequestEncoding if encoding.value in names)


class Ahead:
    """One connection, opened and kept by a background thread until the step takes it."""

    def __init__(self, host: str, context: ssl.SSLContext, *, clock: Callable[[], float] = time) -> None:
        # Wall time: the monotonic clock stands still while a laptop sleeps, and the connection dies there.
        self._host, self._context, self._clock = host, context, clock
        self._lock, self._taken = Lock(), Event()
        self._connection: HTTPSConnection | None = None
        self._encodings: frozenset[RequestEncoding] = frozenset()
        self._asked_at = 0.0

    def start(self) -> None:
        Thread(target=self.keep, name="shoal-connection", daemon=True).start()

    def keep(self) -> None:
        end = self._clock() + KEPT_SECONDS
        while self._clock() < end:
            with self._lock:
                if self._taken.is_set() or not self._ask():
                    return
            if self._taken.wait(REFRESH_SECONDS):
                return
        with self._lock:
            self._close()

    def _ask(self) -> bool:
        """Ask the server for a sign of life, on a new connection when the old one ended."""
        for _ in range(2):
            used = self._connection is not None
            try:
                if self._connection is None:
                    self._connection = HTTPSConnection(self._host, timeout=_ANSWER_SECONDS, context=self._context)
                self._connection.request("GET", "/healthz")
                answer = self._connection.getresponse()
                answer.read()
            except (OSError, HTTPException):
                self._close()
                if used:
                    continue
                return False
            if self._connection.sock is None:  # The server ends its connections after one answer.
                self._close()
                return False
            self._encodings, self._asked_at = announced(answer.headers), self._clock()
            return True
        return False

    def _close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def take(self) -> Opened | None:
        """The connection if it is known to live. It never waits: a new connection is no slower."""
        self._taken.set()
        if not self._lock.acquire(blocking=False):
            return None
        try:
            connection, self._connection = self._connection, None
            sock = connection.sock if connection is not None else None
            if sock is None:
                return None
            quiet = self._clock() - self._asked_at
            # An unused connection has nothing to read. Bytes or an end there mean that the server closed it.
            if not 0 <= quiet <= REFRESH_SECONDS + _ANSWER_SECONDS or select.select([sock], [], [], 0)[0]:
                sock.close()
                return None
            return Opened(self._host, sock, self._encodings)
        finally:
            self._lock.release()


class _Connection(HTTPSConnection):
    """An ordinary HTTPS connection that starts on an opened socket when it is given one."""

    def __init__(self, *args, opened: socket.socket | None = None, **options) -> None:
        super().__init__(*args, **options)
        self._opened = opened

    def connect(self) -> None:
        if self._opened is None:
            super().connect()
            return
        self.sock, self._opened = self._opened, None
        self.sock.settimeout(self.timeout)


class StepHandler(request.HTTPSHandler):
    """Sends the process's first Shoal request over the connection opened ahead."""

    def __init__(self, context: ssl.SSLContext, ahead: Ahead | None) -> None:
        super().__init__(context=context)
        self._tls, self._ahead = context, ahead

    def https_open(self, req: request.Request) -> HTTPResponse:
        ahead, self._ahead = self._ahead, None
        opened = ahead.take() if ahead is not None else None
        if opened is not None and (req.host != opened.host or req._tunnel_host):
            opened.socket.close()
            opened = None
        if opened is None:
            return self._send(req, None)
        plain = req.data
        packed = (
            RequestEncoding.GZIP in opened.encodings and req.selector == STEP_PATH and isinstance(plain, bytes)
        )
        if packed:
            self._set_body(req, gzip.compress(plain, compresslevel=6, mtime=0))
            req.add_header("Content-Encoding", RequestEncoding.GZIP.value)
        try:
            response = self._send(req, opened.socket)
        except (error.URLError, ConnectionError) as failure:
            cause = failure.reason if isinstance(failure, error.URLError) else failure
            if not isinstance(cause, (ConnectionError, ssl.SSLError)):
                raise
            # It ended as the request was sent. The Idempotency-Key makes a second sending the same request.
            response = self._send(req, None)
        unread = response.status in _REFUSED_AS_UNREADABLE and not announced(response.headers)
        if packed and (unread or response.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE):
            # An older server took the request, as in the middle of a release, or this one shrank by more than
            # a server unpacks. Nothing was read, so nothing ran.
            response.close()
            req.remove_header("Content-encoding")
            self._set_body(req, plain)
            response = self._send(req, None)
        return response

    def _send(self, req: request.Request, opened: socket.socket | None) -> HTTPResponse:
        return self.do_open(partial(_Connection, opened=opened), req, context=self._tls)

    @staticmethod
    def _set_body(req: request.Request, body: bytes) -> None:
        req.data = body
        req.add_unredirected_header("Content-length", str(len(body)))


_ahead: Ahead | None = None


def open_ahead(origin: str, context: ssl.SSLContext) -> None:
    """Start opening the step's connection. A proxied network opens its own with the request."""
    global _ahead
    url = parse.urlsplit(origin)
    if _ahead is None and url.scheme == "https" and url.netloc and "https" not in request.getproxies():
        _ahead = Ahead(url.netloc, context)
        _ahead.start()


def step_handler(context: ssl.SSLContext) -> StepHandler:
    global _ahead
    ahead, _ahead = _ahead, None
    return StepHandler(context, ahead)
