"""MCP Events Beta over stdio, with a host-bound principal and no listener (SUB-1958).

Pinned protocol and fixtures are documented in tests/test_event_peers.py.
"""

from __future__ import annotations

import json
import os
import select
import sys
import time
from dataclasses import dataclass

from ..mcp_host.sep3415 import (
    ERR_FORBIDDEN,
    ERR_NOT_FOUND,
    ERR_UNSUPPORTED,
    EVENTS_EXTENSION_ID,
    SUBSCRIPTION_ID_META_KEY,
)
from ..plugin_sdk import EventContract, EventDenied, EventLedger, EventLifetime, EventScope
from ..plugin_sdk._event_ledger import channel
from ..plugin_sdk.event_catalog import digest, encode
from ..versioning import HOST_RELEASE
from .mcp_client import EventClient

__all__ = ("EventClient", "EventServer")
VERSION = "2026-07-28"
BETA = "537c03d0815f422ce2b347651185164d53abbd32"
PREFIX = "io.modelcontextprotocol/"
_MAX_FRAME = 262144


def _reply(request, **payload):
    return {"jsonrpc": "2.0", "id": request, "result": {"resultType": "complete", **payload}}


def _error(request, code, message, **data):
    return {
        "jsonrpc": "2.0",
        "id": request,
        "error": {"code": code, "message": message, "data": data},
    }


def _notify(request, method, **payload):
    return {
        "jsonrpc": "2.0",
        "method": f"notifications/{method}",
        "params": {
            **payload,
            "_meta": {SUBSCRIPTION_ID_META_KEY: request, **payload.get("_meta", {})},
        },
    }


@dataclass(slots=True)
class _Stream:
    contract: EventContract
    args: dict
    cursor: str | None
    interval: int
    deadline: float
    serial: int = 0


class EventServer:
    """One host-authorized peer per instance. Poll is stateless, push ends on EOF."""

    def __init__(self, ledger: EventLedger, scope: EventScope):
        self.ledger = ledger
        self.scope = scope
        self.streams: dict[int | str, _Stream] = {}
        self.listeners: dict[int | str, str] = {}

    def _list(self):
        return self.ledger.discover(self.scope, "external")

    def _resolve(self, name):
        if not any(item["name"] == name for item in self._list()):
            raise EventDenied("unavailable")
        return next(c for c in self.ledger.catalog.contracts() if c.wire_name == name)

    def handle(self, request: dict) -> list[dict]:
        identifier = request.get("id")
        method = request.get("method")
        params = request.get("params", {})
        if request.get("jsonrpc") != "2.0" or type(params) is not dict:
            return [_error(identifier, -32600, "Invalid request")]
        if method == "notifications/cancelled":
            target = params.get("requestId")
            if type(target) in (str, int):
                self.streams.pop(target, None)
                self.listeners.pop(target, None)
            return []
        if (
            type(identifier) not in (int, str)
            or identifier in self.streams
            or identifier in self.listeners
        ):
            return [_error(None, -32600, "Invalid request")]
        meta = params.get("_meta")
        version = meta.get(PREFIX + "protocolVersion") if isinstance(meta, dict) else None
        if version != VERSION:
            return [
                _error(
                    identifier,
                    -32022,
                    "Unsupported protocol version",
                    supported=[VERSION],
                    requested=version if type(version) is str and len(version) <= 16 else None,
                )
            ]
        if method == "server/discover":
            return [
                _reply(
                    identifier,
                    supportedVersions=[VERSION],
                    capabilities={"extensions": {EVENTS_EXTENSION_ID: {"listChanged": True}}},
                    _meta={PREFIX + "serverInfo": {"name": "synth-code", "version": HOST_RELEASE}},
                )
            ]
        try:
            if method == "events/list":
                return [_reply(identifier, events=self._list())]
            if method == "subscriptions/listen":
                if (
                    len(self.listeners) >= 32
                    or params["notifications"].get("eventsListChanged") is not True
                ):
                    raise EventDenied("invalid_listener")
                self.listeners[identifier] = digest(self._list())
                return [
                    _notify(
                        identifier,
                        "subscriptions/acknowledged",
                        notifications={"eventsListChanged": True},
                    )
                ]
            if method not in ("events/poll", "events/stream"):
                return [_error(identifier, -32601, "Method not found")]
            contract = self._resolve(params["name"])
            args = params["arguments"]
            contract.check(self.scope, args)
            mode = "poll" if method == "events/poll" else "push"
            if mode not in contract.delivery or "maxAgeMs" in params:
                return [
                    _error(identifier, ERR_UNSUPPORTED, "Unsupported mode or replay constraint")
                ]
            cursor = params["cursor"]
            if cursor is not None:
                if type(cursor) is not str:
                    raise EventDenied("invalid_cursor")
                try:
                    cursor_bytes = len(cursor.encode("utf-8"))
                except UnicodeEncodeError as exc:
                    raise EventDenied("invalid_cursor") from exc
                if not 0 < cursor_bytes <= 512:
                    raise EventDenied("invalid_cursor")
            limit = params.get("maxEvents", 16)
            interval = params.get("heartbeatMs", 15000)
            if type(limit) is not int or limit < 1 or type(interval) is not int or interval < 1:
                raise EventDenied("invalid_limits")
            interval = min(30000, max(1000, interval))
            stream = _Stream(contract, args, cursor, interval, time.monotonic() + interval / 1000)
            if mode == "poll":
                events, new, gap, more = self._page(stream, min(limit, 16))
                return [
                    _reply(
                        identifier,
                        events=events,
                        cursor=new,
                        truncated=gap,
                        hasMore=more,
                        nextPollMs=1000,
                    )
                ]
            if len(self.streams) >= 32:
                return [_error(identifier, -32025, "Stream limit")]
            _, new, gap, _ = self._page(stream, 0)
            stream.cursor = new
            self.streams[identifier] = stream
            return [
                _notify(
                    identifier, "events/active", cursor=new, truncated=gap, heartbeatMs=interval
                )
            ]
        except EventDenied as exc:
            if str(exc) == "changed":
                return [_error(identifier, ERR_UNSUPPORTED, "Contract changed")]
            if str(exc) == "unavailable":
                return [_error(identifier, ERR_NOT_FOUND, "Unknown event")]
            if str(exc) in {
                "revoked_or_stale",
                "provider_expired",
                "missing_permission",
                "resource_mismatch",
            }:
                return [_error(identifier, ERR_FORBIDDEN, "Forbidden")]
            return [_error(identifier, -32602, "Invalid parameters")]
        except (KeyError, TypeError, AttributeError, ValueError):
            return [_error(identifier, -32602, "Invalid parameters")]

    def _page(self, stream, limit):
        contract = stream.contract
        key = (self.scope.key, self.scope.generation, channel(contract, stream.args))
        if contract.lifetime != EventLifetime.OCCURRENCE:
            value = self.ledger.volatile.get(key)
            if value is None:
                return [], None, False, False
            number, entry, local = value
            if not local:
                self.ledger._authority(self.scope, "forward")
            if number <= stream.serial or (
                not limit and contract.lifetime == EventLifetime.TRANSIENT
            ):
                stream.serial = number
                return [], None, False, False
            if not limit:
                return [], None, False, False
            stream.serial = number
            return (
                [
                    {
                        **entry,
                        "name": contract.wire_name,
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "_meta": {
                            "synth.ai/revision": number,
                            "synth.ai/cause": "refresh",
                            "synth.ai/producer": self.scope.installation,
                        },
                    }
                ],
                None,
                False,
                False,
            )
        start = digest(["start", *key])
        base = "FROM journal JOIN origins USING(seq) WHERE scope=? AND generation=? AND channel=?"
        if "forward" not in json.loads(
            self.ledger._authority(self.scope, "subscribe", "publish_external")["permissions"]
        ):
            base += " AND local=1"
        db = self.ledger.db
        cursor = stream.cursor
        position = 0
        cutoff = db.execute(
            "SELECT low_water FROM gaps WHERE scope=? AND generation=? AND channel=?", key
        ).fetchone()
        if cursor == start and cutoff:
            last = db.execute(
                "SELECT cursor " + base + " ORDER BY seq DESC LIMIT 1", key
            ).fetchone()
            return [], last[0] if last else start, True, False
        if cursor != start:
            row = db.execute("SELECT seq " + base + " AND cursor=?", (*key, cursor)).fetchone()
            if row is None or (cutoff and row[0] <= cutoff[0]):
                last = db.execute(
                    "SELECT cursor " + base + " ORDER BY seq DESC LIMIT 1", key
                ).fetchone()
                return [], last[0] if last else start, cursor is not None, False
            position = row[0]
        rows = db.execute(
            "SELECT * " + base + " AND seq>? ORDER BY seq LIMIT ?", (*key, position, limit + 1)
        ).fetchall()
        events = []
        for row in rows[:limit]:
            if row["pin"] != contract.fingerprint:
                raise EventDenied("changed")
            data = json.loads(row["data"])
            contract.check(self.scope, stream.args, data)
            events.append(
                {
                    "eventId": row["event"],
                    "name": contract.wire_name,
                    "timestamp": row["stamp"],
                    "data": data,
                    "_meta": {
                        "synth.ai/producer": row["producer"],
                        "synth.ai/revision": row["revision"],
                        "synth.ai/cause": row["cause"],
                        "synth.ai/actorRole": row["actor"],
                    },
                }
            )
            cursor = row["cursor"]
        return events, cursor, False, len(rows) > limit

    def tick(self) -> list[dict]:
        """Emit ready frames in bounded batches. Every stream rechecks grants."""
        out = []
        for identifier, prior in list(self.listeners.items()):
            try:
                current = digest(self._list())
            except EventDenied:
                current = digest([])
            if prior != current:
                out.append(_notify(identifier, "events/list_changed"))
                self.listeners[identifier] = current
        for identifier, stream in list(self.streams.items()):
            try:
                if (
                    self._resolve(stream.contract.wire_name).fingerprint
                    != stream.contract.fingerprint
                ):
                    raise EventDenied("changed")
                events, cursor, gap, _ = self._page(stream, 1)
            except EventDenied as exc:
                code = {"changed": ERR_UNSUPPORTED, "unavailable": ERR_NOT_FOUND}.get(
                    str(exc), ERR_FORBIDDEN
                )
                out.append(
                    _notify(
                        identifier,
                        "events/terminated",
                        error={"code": code, "message": "Subscription ended"},
                    )
                )
                out.append(_reply(identifier, _meta={SUBSCRIPTION_ID_META_KEY: identifier}))
                del self.streams[identifier]
                continue
            stream.cursor = cursor
            now = time.monotonic()
            if gap:
                out.append(
                    _notify(
                        identifier,
                        "events/active",
                        cursor=cursor,
                        truncated=True,
                        heartbeatMs=stream.interval,
                    )
                )
            elif events:
                out.append(_notify(identifier, "events/event", cursor=cursor, **events[0]))
            elif now >= stream.deadline:
                out.append(_notify(identifier, "events/heartbeat", cursor=cursor))
            else:
                continue
            stream.deadline = now + stream.interval / 1000
        return out

    def serve(self) -> None:
        """Run until the owner closes stdin. A partial frame never blocks heartbeats."""
        pending = b""
        try:
            while True:
                frames = []
                if select.select([sys.stdin], [], [], 0.05)[0]:
                    chunk = os.read(sys.stdin.fileno(), 65536)
                    if not chunk:
                        break
                    pending += chunk
                    lines = pending.split(b"\n")
                    pending = lines.pop()
                    if len(pending) > _MAX_FRAME:
                        raise EventDenied("frame_limit")
                    for line in lines:
                        try:
                            request = json.loads(line)
                            if type(request) is not dict or len(line) > _MAX_FRAME:
                                raise ValueError("invalid_frame")
                            frames.extend(self.handle(request))
                        except (ValueError, RecursionError):
                            frames.append(_error(None, -32700, "Parse error"))
                for frame in frames + self.tick():
                    sys.stdout.write(encode(frame) + "\n")
                sys.stdout.flush()
        finally:
            self.streams.clear()
            self.listeners.clear()
