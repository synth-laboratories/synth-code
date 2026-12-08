"""Read a running Hillclimb-beta daemon over its native event stream and Canvas API."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import stat
import time
from collections.abc import Callable, Iterator
from urllib.parse import unquote, urlsplit
from uuid import UUID

from synth_code.limits import LIMITS
from synth_code_plugins._sdk.contracts import (
    ContractError,
    Health,
    Refusal,
    RefusalCode,
)

from .canvas import canvas

_DOCUMENT_BYTES_MAX = 256 * 1024
_EVENT_BYTES_MAX = 64 * 1024
_TERMINAL = frozenset({"completed", "cancelled", "failed"})
# An SSE comment line (`: heartbeat`): the daemon is alive and has no new event.
_COMMENT = b":"


class Daemon:
    def __init__(self, endpoint: str) -> None:
        address = urlsplit(endpoint)
        if address.scheme != "http" or address.hostname is None or address.port is None:
            raise ValueError(
                "Hillclimb endpoint must be a local HTTP origin with an explicit port"
            )
        if (
            address.username
            or address.password
            or address.query
            or address.fragment
            or address.path not in {"", "/"}
        ):
            raise ValueError("Hillclimb endpoint must be an origin")
        ip = ipaddress.ip_address(address.hostname)
        if not ip.is_loopback:
            raise ValueError("Hillclimb endpoint must designate a loopback daemon")
        self.host, self.port = str(ip), address.port

    def _connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port, timeout=5)

    def document(self, path: str) -> dict:
        gateway = self._connect()
        try:
            gateway.request("GET", path, headers={"Accept": "application/json"})
            reply = gateway.getresponse()
            if reply.status != 200:
                raise OSError(f"Hillclimb {path} returned HTTP {reply.status}")
            data = reply.read(_DOCUMENT_BYTES_MAX + 1)
            if len(data) > _DOCUMENT_BYTES_MAX:
                raise ValueError(f"Hillclimb {path} exceeds its document budget")
            value = json.loads(data)
            if not isinstance(value, dict):
                raise TypeError(f"Hillclimb {path} returned a non-object")
            return value
        finally:
            gateway.close()

    def events(self, after: int) -> Iterator[int | None]:
        """Event cursors as they arrive; ``None`` for a daemon keepalive (an SSE comment)."""
        gateway = self._connect()
        try:
            gateway.request(
                "GET",
                "/v1/events",
                headers={"Accept": "text/event-stream", "Last-Event-ID": str(after)},
            )
            reply = gateway.getresponse()
            if reply.status != 200 or not reply.getheader(
                "Content-Type", ""
            ).startswith("text/event-stream"):
                raise OSError(
                    f"Hillclimb event stream refused with HTTP {reply.status}"
                )
            identity = None
            # Stream lifetime is owned by the daemon and the foreground attach.
            while True:
                line = reply.readline(_EVENT_BYTES_MAX + 1)
                if not line:
                    return
                if len(line) > _EVENT_BYTES_MAX:
                    raise ValueError("Hillclimb event exceeds its frame budget")
                if line.startswith(_COMMENT):
                    yield None
                    continue
                if line.startswith(b"id:"):
                    identity = int(line[3:])
                if not line.strip() and identity is not None:
                    if identity <= after:
                        raise ValueError("Hillclimb event cursor did not advance")
                    after, identity = identity, None
                    yield after
        finally:
            gateway.close()


def _project(source, gateway: Daemon, status: dict) -> tuple[bool, Health]:
    """Publish the run's snapshot; returns whether it is terminal and the health reported."""
    cursor = status["event_seq"]
    if type(cursor) is not int or not 0 <= cursor < 1 << 64:
        raise ValueError("Hillclimb status cursor is invalid")
    bundle = gateway.document("/v1/visuals")
    revision = bundle.get("core", {}).get("event_seq")
    if revision is not None and (type(revision) is not int or revision < cursor):
        raise ValueError("Hillclimb Canvas is behind its status cursor")
    payload = canvas(status, bundle, dialect_version=source.spec.dialect_version)
    state = payload["status"]
    terminal = state in _TERMINAL
    source.bind_job(status["run_id"], {"run": payload["run"]})
    if terminal:
        source.fact(
            f"{source.job_key}-final-{revision if revision is not None else cursor}",
            payload,
        )
    source.update(payload)
    health = Health.IN_DOUBT if state == "in_doubt" else Health.CONNECTED
    source.health(health)
    return terminal, health


def _recorded(source, endpoint: str) -> None:
    address = urlsplit(endpoint)
    if address.netloc or address.query or address.fragment or not address.path.startswith("/"):
        raise ValueError("Hillclimb results require a local file")
    fd = os.open(unquote(address.path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            raise ContractError(
                Refusal(
                    RefusalCode.PAYLOAD_INVALID,
                    "hillclimb",
                    "results_export_required",
                    "Export the run with the Hillclimb version that created it. "
                    "For 0.1.0 run `hillclimb status RUN_ID --directory RUN_DIR --offline --json`. "
                    'Wrap the status in {"schema_version":"hillclimb.cli.results.v1",'
                    '"run_id":RUN_ID,"summary":STATUS}, then attach it with --results-file.',
                    expected="hillclimb.cli.results.v1 file",
                    actual="run directory",
                )
            )
        if not stat.S_ISREG(mode):
            raise ValueError("Hillclimb results require a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(_DOCUMENT_BYTES_MAX + 1)
    finally:
        os.close(fd)
    if len(raw) > _DOCUMENT_BYTES_MAX:
        raise ValueError("Hillclimb results exceed the document budget")
    receipt = json.loads(raw)
    if not isinstance(receipt, dict) or receipt.get("schema_version") != "hillclimb.cli.results.v1":
        raise ValueError("Unsupported Hillclimb results schema")
    summary = receipt.get("summary")
    run = receipt.get("run_id")
    if not isinstance(summary, dict) or not isinstance(run, str) or str(UUID(run)) != run or summary.get("run_id") != run:
        raise ValueError("Hillclimb results run identity mismatch")
    state = summary.get("status")
    if not isinstance(state, str) or not state:
        raise ValueError("Hillclimb results have no lifecycle state")
    payload = canvas(
        {"run_id": run, "status": state, "target_id": summary.get("target_id")},
        {"core": {"summary_metrics": summary}},
        dialect_version=source.spec.dialect_version,
    )
    source.bind_job(run, {"run": run})
    source.fact(f"{source.job_key}-results-{hashlib.sha256(raw).hexdigest()[:16]}", payload)
    source.update(payload)
    source.health(Health.IN_DOUBT if state == "in_doubt" else Health.STALE)


def follow(
    source, endpoint: str | None, *, clock: Callable[[], float] = time.monotonic
) -> None:
    """Follow the daemon until its run is terminal or its stream ends.

    An idle run sends no frame, so the daemon would declare the feed silent
    (``rust_source_silent_seconds``). The Hillclimb daemon writes an SSE comment
    while idle; each one proves it alive, and the feed re-reports its last health
    every ``source_heartbeat_seconds``. No keepalive, no heartbeat: a dead daemon
    still lapses STALE (or the read times out with ERROR).
    """
    if endpoint is None:
        raise ValueError("Hillclimb requires its daemon origin")
    if urlsplit(endpoint).scheme == "file":
        _recorded(source, endpoint)
        return
    gateway = Daemon(endpoint)
    status = gateway.document("/v1/status")
    terminal, health = _project(source, gateway, status)
    if terminal:
        return
    heard = clock()
    cursor = status["event_seq"]
    for sequence in gateway.events(cursor):
        if sequence is None:
            if clock() - heard >= LIMITS.source_heartbeat_seconds:
                source.health(health)
                heard = clock()
            continue
        if sequence <= cursor:
            continue
        status = gateway.document("/v1/status")
        if status["event_seq"] < sequence:
            raise ValueError("Hillclimb status is behind its event cursor")
        terminal, health = _project(source, gateway, status)
        if terminal:
            return
        heard = clock()
        cursor = status["event_seq"]
    source.health(Health.STALE)
