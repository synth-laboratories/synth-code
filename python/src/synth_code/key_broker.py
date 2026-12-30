"""Uses the person's key for a command that never sees it (SUB-1526).

Actor: whoever holds the stand-in key: one command, or later one container. Operation: a request of an action that
the card named. Resource: one service. Authority: the person, who keeps the key, approves the card and can take the
key away, which counts from the next request. The project's rule is above the card and the key (`key_rule`).

The program talks plain HTTP to `http://…/github/repos/…` on its way out and sends the stand-in key. The broker
checks the action, puts in the real key and asks the real host over TLS. It follows no redirect. What comes back is
cleaned of the key. It knows nothing of sandboxes: :func:`synth_code.egress_proxy.serving` runs it on any listener.
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import Final

from . import outgoing
from .egress_address import open_public
from .egress_http import CHUNK, Head, answer
from .egress_refusal import EgressFault, EgressRefused
from .key_host import connect, host_tls, request
from .key_model_body import checked
from .key_path import parts_of, written
from .key_refusal import KeyFault, KeyRefused
from .key_rule import KeyRule
from .key_scrub import Scrubber
from .key_services import SERVICES, Body, Grant, Service
from .key_store import KeyInvalid, KeyStore, StoreFailed, check_key
from .limits import LIMITS

__all__ = ("KEY_RECORD", "KeyBroker", "KeyRecord")

KEY_RECORD: Final = "keys.jsonl"
_PASSED: Final = frozenset({"accept", "user-agent", "content-type", "x-github-api-version", "anthropic-version", "anthropic-beta",
                            "openai-beta", "idempotency-key"})
# A read says no more than this, so that it carries none of the project's text.
_READ: Final = frozenset({"accept", "x-github-api-version", "anthropic-version"})
_READ_VALUE: Final = re.compile(r"[A-Za-z0-9/+.*,;=_ -]{1,100}")
_AGENT: Final = "synth-code"
_KEPT_BACK: Final = frozenset({"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding", "trailer",
                               "upgrade", "set-cookie", "proxy-authenticate", "alt-svc"})
_BARE: Final = frozenset({HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED})


class KeyRecord:
    """Which action used a key and how it ended. A line before each request; no path, no text and no value."""

    def __init__(self, path: Path) -> None:
        self._path, self._lock = path, threading.Lock()
        self._refused: dict[str, None] = {}

    def note(self, grant: Grant | None, method: str, result: str) -> None:
        """Raises KeyRefused when the line cannot be written."""
        row = {"at_ms": time.time_ns() // 1_000_000, "action": None if grant is None else str(grant), "method": method,
               "result": result}
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            with self._lock, open(self._path, "ab", opener=lambda name, _: os.open(name, flags, 0o600)) as lines:
                lines.write(json.dumps(row).encode() + b"\n")
        except OSError:
            raise KeyRefused(KeyFault.RECORD_FAILED) from None

    def refused(self, grant: Grant | None, method: str, refusal: KeyRefused) -> None:
        with self._lock:
            self._refused.setdefault(refusal.words)
        self.note(grant, method, refusal.fault.value)

    def refusals(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._refused)


class KeyBroker:
    def __init__(self, grants: Iterable[Grant], store: KeyStore, record: KeyRecord, rule: KeyRule, *, stand_in: str | None = None,
                 dial: Callable[[str, int], socket.socket] = open_public,
                 tls: Callable[[], ssl.SSLContext] = host_tls) -> None:
        self.record = record
        self.stand_in = stand_in or f"synth-stand-in-{secrets.token_urlsafe(32)}"
        self._grants, self._rule = tuple(grants), rule
        self._store, self._dial, self._tls = store, dial, tls
        self._left, self._lock = LIMITS.key_requests_max, threading.Lock()
        self._reading = threading.Lock()
        self._held = 0  # bytes of all bodies that are in memory now

    def environment(self, origin: str) -> dict[str, str]:
        """The variables by which usual programs find each service at ORIGIN, with the stand-in key."""
        services = {grant.service.id: grant.service for grant in self._grants}
        found = {name: text.format(route=f"{origin}/{service.id}", stand_in=self.stand_in)
                 for service in services.values() for name, text in service.environment.items()}
        # These requests go to the broker itself and not through the proxy at the same port.
        return found | {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

    def serve(self, near: socket.socket, head: Head, rest: bytes) -> None:
        """Answer one request. Raises OSError when an end went away."""
        try:
            self._count(head)
        except KeyRefused as refusal:  # Not of this command, or past its limit: neither fills the record.
            _tell(near, refusal)
            return
        grant: Grant | None = None
        try:
            service, parts, query = self._route(head)
            grant = next((each for each in self._grants if each.service is service and each.allows(head.method, parts)), None)
            if grant is None:
                raise KeyRefused(KeyFault.ACTION_NOT_ALLOWED, service.name)
            with self._room(head) as length:
                body, models = self._body(near, head, rest, length, grant)
                if grant.models and not grant.models.issuperset(models):
                    raise KeyRefused(KeyFault.ACTION_NOT_ALLOWED, detail="another model than the one you allowed")
                headers = _headers(head, grant, query)
                admit = partial(self._rule.admit, grant, head.method, models, query)
                self._rule.check(grant, head.method, models, query)
                self._ask(near, head.method, grant, written(parts, query), headers, body, admit)
        except KeyRefused as refusal:
            if not refusal.name and grant is not None:
                refusal = KeyRefused(refusal.fault, grant.service.name, refusal.detail)
            try:
                self.record.refused(grant, head.method, refusal)
            except KeyRefused as unrecorded:
                refusal = unrecorded
            _tell(near, refusal)

    @contextmanager
    def _room(self, head: Head) -> Iterator[int]:
        """Memory for the body of one request: all that are open at once have no more than the largest single one may."""
        try:
            length = head.body_bytes()
        except EgressRefused as refusal:
            detail = "send Content-Length" if refusal.fault is EgressFault.LENGTH_MISSING else ""
            raise KeyRefused(KeyFault.REQUEST_INVALID, detail=detail) from None
        with self._lock:
            if self._held + length > LIMITS.key_request_bytes_max:
                raise KeyRefused(KeyFault.BODY_TOO_LARGE, detail="with the others that are open" if self._held else "")
            self._held += length
        try:
            yield length
        finally:
            with self._lock:
                self._held -= length

    def _count(self, head: Head) -> None:
        given = [value.removeprefix("Bearer ").removeprefix("token ") for name in ("authorization", "x-api-key")
                 for value in head.all(name)]
        if len(given) != 1 or not hmac.compare_digest(given[0].encode("latin-1"), self.stand_in.encode()):
            raise KeyRefused(KeyFault.STAND_IN_WRONG)
        with self._lock:
            if self._left <= 0:
                raise KeyRefused(KeyFault.LIMIT_REACHED)
            self._left -= 1

    def _route(self, head: Head) -> tuple[Service, tuple[str, ...], str]:
        parts, query = parts_of(head.target)
        service = SERVICES.get(parts[0])
        if service is None:
            raise KeyRefused(KeyFault.ACTION_NOT_ALLOWED)
        return service, parts[1:], query

    def _key(self, service: Service) -> str:
        try:
            key = self._store.get(service.id)
            if key is None:
                raise KeyRefused(KeyFault.KEY_MISSING)
            return check_key(key)
        except (StoreFailed, KeyInvalid):
            raise KeyRefused(KeyFault.STORE_FAILED) from None

    def _body(self, near: socket.socket, head: Head, rest: bytes, length: int, grant: Grant) -> tuple[bytes | None, tuple[str, ...]]:
        """The body that goes on, and each model that a question names."""
        try:
            encoded = head.one("content-encoding")
        except EgressRefused:
            raise KeyRefused(KeyFault.REQUEST_INVALID) from None
        if head.method == "GET":
            if length:
                raise KeyRefused(KeyFault.REQUEST_INVALID)
            return None, ()
        held = bytearray(rest[:length])
        while len(held) < length:
            block = near.recv(min(CHUNK, length - len(held)))
            if not block:
                raise KeyRefused(KeyFault.REQUEST_INVALID)
            held += block
        if encoded is not None:
            raise KeyRefused(KeyFault.BODY_UNREADABLE)
        if not grant.action.body.asks_a_model:
            if not held:
                return b"", ()
            try:
                return outgoing.strip(bytes(held)).body, ()
            except outgoing.StripFailed:
                raise KeyRefused(KeyFault.BODY_UNREADABLE) from None
        with self._reading:  # One at a time: read, a question takes about three times its length.
            question = checked(held, keeps_nothing=grant.action.body is Body.AGENT)
        try:
            return outgoing.strip(question.body).body, question.models
        except outgoing.StripFailed:
            raise KeyRefused(KeyFault.BODY_UNREADABLE) from None

    def _ask(self, near: socket.socket, method: str, grant: Grant, path: str, headers: dict[str, str],
             body: bytes | None, admit: Callable[[], None]) -> None:
        service = grant.service
        headers = headers | {"Host": service.host, "Accept-Encoding": "identity", "Connection": "close"}
        if grant.action.body.asks_a_model and body is not None:
            headers = {name: value for name, value in headers.items() if name.lower() != "content-type"}
            headers["Content-Type"] = "application/json"
        if body is not None:
            headers["Content-Length"] = str(len(body))
        with connect(service.host, self._dial, self._tls) as far:
            # Both now and not before the call, which takes time: a key that was taken away or a stricter rule still counts.
            key = self._key(service)
            headers[service.header] = f"{service.prefix}{key}"
            admit()
            self.record.note(grant, method, "sent")
            reply = request(far, service.host, method, path, headers, body)
            self.record.note(grant, method, f"status_{reply.status}")
            _pass_on(near, reply, Scrubber(key))


def _tell(near: socket.socket, refusal: KeyRefused) -> None:
    answer(near, refusal.status, refusal.words, (("X-Synth-Code-Refused", refusal.fault.value),))


def _headers(head: Head, grant: Grant, query: str) -> dict[str, str]:
    """Those that go on."""
    if head.method == "GET":
        if query and grant.action.body.asks_a_model:
            raise KeyRefused(KeyFault.REQUEST_INVALID, detail="a list of models takes no query")
        return {"User-Agent": _AGENT} | {name: value for name, value in head.headers
                                         if name.lower() in _READ and _READ_VALUE.fullmatch(value)}
    return {name: value for name, value in head.headers if name.lower() in _PASSED}


def _pass_on(near: socket.socket, reply: http.client.HTTPResponse, scrubber: Scrubber) -> None:
    """The reply without the key. One that breaks off ends without its last piece, so the program notices."""
    phrase = HTTPStatus(reply.status).phrase if reply.status in HTTPStatus else ""
    lines = [f"HTTP/1.1 {reply.status} {phrase}"]
    for name, value in reply.getheaders():
        line = scrubber.whole(f"{name}: {value}")
        if name.lower() not in _KEPT_BACK and line.isprintable():
            lines.append(line)
    bare = reply.status in _BARE
    sized = reply.length is not None
    if not bare:
        lines.append(f"Content-Length: {reply.length}" if sized else "Transfer-Encoding: chunked")
    near.sendall("\r\n".join([*lines, "Connection: close"]).encode("utf-8", "replace") + b"\r\n\r\n")
    if bare:
        return

    def send(piece: bytes) -> None:
        if piece:
            near.sendall(piece if sized else b"%x\r\n%b\r\n" % (len(piece), piece))

    try:
        while block := reply.read1(CHUNK):
            send(scrubber.next(block))
    except (http.client.HTTPException, ValueError):
        raise ConnectionError("the reply broke off") from None
    send(scrubber.rest())
    if not sized:
        near.sendall(b"0\r\n\r\n")
