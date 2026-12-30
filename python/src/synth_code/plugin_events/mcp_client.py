"""MCP Events client for a host-bound plugin subscription. See SUB-1958."""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..mcp_host.events import normalize_sep3415_occurrence
from ..mcp_host.sep3415 import (
    ERR_UNSUPPORTED,
    EVENTS_EXTENSION_ID,
    SUBSCRIPTION_ID_META_KEY,
    _choose_delivery_mode,
    _parse_descriptor,
    derive_subscription_id,
)
from ..plugin_sdk import EventDenied, EventLedger, EventLifetime, EventScope
from ..plugin_sdk.event_catalog import encode
from ..versioning import HOST_RELEASE

PREFIX = "io.modelcontextprotocol/"
VERSION = "2026-07-28"


@dataclass(slots=True)
class _Request:
    method: str
    params: dict
    replay: bool = False
    active: bool = False


class EventClient:
    """An adapter for an already authenticated transport. No address is inferred from the peer."""

    def __init__(self, ledger: EventLedger, scope: EventScope):
        self.ledger = ledger
        self.scope = scope
        self.descriptors = {}
        self._requests = {}
        self._serial = 0
        self.supported = False
        self.status = "unnegotiated"
        self._closed = set()
        self.receipts = ()

    def _request(self, method, params, replay=False):
        if len(self._requests) >= 64:
            raise EventDenied("request_limit")
        self._serial += 1
        self._requests[self._serial] = _Request(method, json.loads(encode(params)), replay)
        meta = {
            PREFIX + "protocolVersion": VERSION,
            PREFIX + "clientInfo": {"name": "synth-code", "version": HOST_RELEASE},
            PREFIX + "clientCapabilities": {"extensions": {EVENTS_EXTENSION_ID: {}}},
        }
        return {
            "jsonrpc": "2.0",
            "id": self._serial,
            "method": method,
            "params": {**params, "_meta": meta},
        }

    def _invalidate_catalog(self):
        # Retire outstanding reads before a late reply can restore a withdrawn offer.
        for serial, pending in tuple(self._requests.items()):
            if pending.method in ("server/discover", "events/list"):
                del self._requests[serial]
        self.descriptors.clear()

    def discover(self):
        self.ledger.discover(self.scope, "local")
        self._invalidate_catalog()
        self.supported = False
        self.status = "unnegotiated"
        return self._request("server/discover", {})

    def listen(self):
        if not self.supported:
            raise EventDenied("unsupported")
        return self._request("subscriptions/listen", {"notifications": {"eventsListChanged": True}})

    def subscribe(
        self,
        name: str,
        version: int,
        arguments: dict,
        *,
        preferred: str | None = None,
        replay: bool = False,
    ):
        contract = self.ledger.catalog.resolve(name, version)
        contract.check(self.scope, arguments)
        mode = self._mode(contract, preferred)
        self.ledger.check_subscription(self.scope, contract, arguments)
        cursor = self.ledger.cursor(self.scope, contract, arguments)
        method = "events/stream" if mode == "push" else "events/poll"
        params = {"name": contract.wire_name, "arguments": arguments, "cursor": cursor}
        if mode == "poll":
            params["maxEvents"] = 16
        return self._request(method, params, replay)

    def _mode(self, contract, preferred):
        descriptor = self.descriptors.get(contract.wire_name)
        if not self.supported or not descriptor or descriptor.webhook_only:
            self.status = "unsupported"
            raise EventDenied("unsupported")
        if preferred is not None and preferred not in ("poll", "push"):
            raise EventDenied("unsupported")
        available = set(contract.delivery).intersection(descriptor.delivery)
        if not available:
            self.status = "unsupported"
            raise EventDenied("unsupported")
        choice = (
            preferred if preferred in available else ("push" if "push" in available else "poll")
        )
        mode = _choose_delivery_mode(descriptor, choice)
        if "external" not in contract.audiences:
            raise EventDenied("audience_denied")
        return mode

    def cancel(self, identifier):
        self._requests.pop(identifier, None)
        return {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": identifier},
        }

    def _catalog(self, events):
        self.descriptors.clear()
        self.status = "unsupported"
        if type(events) is not list or len(events) > 64:
            raise EventDenied("invalid_catalog")
        parsed = {}
        for item in events:
            descriptor = _parse_descriptor(item)
            if descriptor is None or descriptor.name in parsed:
                raise EventDenied("invalid_descriptor")
            for contract in self.ledger.catalog.contracts():
                if descriptor.name == contract.wire_name:
                    local = contract.descriptor()
                    meta = item.get("_meta", {})
                    if (
                        not isinstance(meta, dict)
                        or encode(descriptor.input_schema) != encode(local["inputSchema"])
                        or encode(descriptor.payload_schema) != encode(local["payloadSchema"])
                        or encode(meta.get("synth.ai/version", contract.version)) != encode(contract.version)
                        or meta.get("synth.ai/lifetime", contract.lifetime) != contract.lifetime
                    ):
                        raise EventDenied("incompatible_schema")
                    parsed[descriptor.name] = descriptor
        self.descriptors = parsed
        self.status = "ready"

    def accept(self, frame: dict) -> list[dict]:
        """Return follow-up requests. Ignore unrelated progress and invalidations."""
        self.receipts = ()
        try:
            if len(encode(frame)) > 262144:
                raise EventDenied("frame_limit")
            return self._accept(frame)
        except EventDenied:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise EventDenied("invalid_frame") from None

    def _accept(self, frame):
        if frame.get("jsonrpc") != "2.0":
            raise EventDenied("invalid_frame")
        method = frame.get("method")
        if method and not method.startswith(
            ("notifications/events/", "notifications/subscriptions/")
        ):
            return []
        params = frame.get("params", {})
        identifier = (
            params.get("_meta", {}).get(SUBSCRIPTION_ID_META_KEY) if method else frame.get("id")
        )
        if type(identifier) is int and identifier in self._closed and not method:
            self._closed.remove(identifier)
            return []
        if type(identifier) is not int or identifier not in self._requests:
            raise EventDenied("unexpected_response")
        request = self._requests[identifier]
        if method is None or method == "notifications/events/terminated":
            del self._requests[identifier]
        if "error" in frame:
            if frame["error"]["code"] == ERR_UNSUPPORTED and request.method == "events/stream":
                contract = self._contract(request.params["name"])
                descriptor = self.descriptors[contract.wire_name]
                if descriptor.supports_poll and "poll" in contract.delivery:
                    return [
                        self.subscribe(
                            contract.name,
                            contract.version,
                            request.params["arguments"],
                            preferred="poll",
                            replay=request.replay,
                        )
                    ]
            self.status = (
                "unsupported"
                if frame["error"]["code"] in (-32601, -32022, ERR_UNSUPPORTED)
                else "refused"
            )
            return []
        result = frame.get("result", {})
        if request.method == "server/discover":
            versions = result.get("supportedVersions")
            extensions = result.get("capabilities", {}).get("extensions")
            self.supported = (
                isinstance(versions, list) and VERSION in versions
                and isinstance(extensions, dict) and EVENTS_EXTENSION_ID in extensions
            )
            if not self.supported:
                self.status = "unsupported"
                return []
            return [self._request("events/list", {})]
        if request.method == "events/list":
            self._catalog(result.get("events"))
            return []
        if request.method == "subscriptions/listen":
            if method == "notifications/subscriptions/acknowledged":
                request.active = params.get("notifications", {}).get("eventsListChanged") is True
            elif request.active and self.supported and method == "notifications/events/list_changed":
                self._invalidate_catalog()
                return [self._request("events/list", {})]
            return []
        if method == "notifications/events/terminated":
            if len(self._closed) >= 64:
                self._closed.remove(min(self._closed))
            self._closed.add(identifier)
            self.status = "terminated"
            return []
        if method is None and request.method == "events/stream":
            self.status = "closed"
            return []
        contract = self._contract(request.params["name"])
        args = request.params["arguments"]
        if request.method == "events/poll" and method is None:
            entries = result["events"]
            if type(entries) is not list or len(entries) > 16:
                raise EventDenied("invalid_page")
            source = result
        elif request.method == "events/stream" and method in (
            "notifications/events/active",
            "notifications/events/event",
            "notifications/events/heartbeat",
        ):
            if method != "notifications/events/active" and not request.active:
                raise EventDenied("inactive_stream")
            entries = [params] if method == "notifications/events/event" else []
            source = params
        else:
            raise EventDenied("unexpected_response")
        if type(source.get("truncated", False)) is not bool:
            raise EventDenied("invalid_gap")
        if source.get("truncated") is True:
            if request.method == "events/stream":
                self._requests.pop(identifier, None)
                if len(self._closed) >= 64:
                    self._closed.remove(min(self._closed))
                self._closed.add(identifier)
            self.ledger.mark_gap(self.scope, contract, args)
            self.status = "resync_required"
            return []
        cursor = source["cursor"]
        if cursor is None and contract.lifetime == EventLifetime.OCCURRENCE:
            if request.method == "events/stream":
                self._requests.pop(identifier, None)
                if len(self._closed) >= 64:
                    self._closed.remove(min(self._closed))
                self._closed.add(identifier)
            self.status = "replay_unavailable"
            self.ledger.mark_gap(self.scope, contract, args)
            return []
        items = [self._normalize(entry, contract, args) for entry in entries]
        self.receipts = self.ledger.receive_page(
            self.scope,
            contract,
            args,
            expected=request.params["cursor"],
            cursor=cursor,
            items=items,
            replay=request.replay,
        )
        # A rejected activation must leave the stream unable to advance its cursor.
        if method == "notifications/events/active":
            request.active = True
        request.params["cursor"] = cursor
        self.status = "committed" if entries else "active"
        return []

    def _contract(self, name):
        if name not in self.descriptors:
            raise EventDenied("rediscovery_required")
        return next(c for c in self.ledger.catalog.contracts() if c.wire_name == name)

    def _normalize(self, item, contract, args):
        if item.get("name") != contract.wire_name or type(item.get("data")) is not dict:
            raise EventDenied("event_mismatch")
        contract.check(self.scope, args, item["data"])
        normalized = normalize_sep3415_occurrence(
            self.scope.server,
            item,
            subscription_id=derive_subscription_id(self.scope.server, contract.wire_name, args),
        )
        if (
            normalized.event_id != item.get("eventId")
            or normalized.event_name != contract.wire_name
        ):
            raise EventDenied("identity_changed")
        meta = item.get("_meta", {})
        if meta.get("synth.ai/producer", self.scope.installation) != self.scope.installation:
            raise EventDenied("producer_mismatch")
        revision = meta.get("synth.ai/revision", item["data"].get("revision"))
        if revision is None or (
            "revision" in item["data"] and item["data"]["revision"] != revision
        ):
            raise EventDenied("revision_mismatch")
        return {
            "event_id": normalized.event_id,
            "revision": revision,
            "cause": meta.get("synth.ai/cause", "observation"),
            "timestamp": item["timestamp"],
            "actor_role": meta.get("synth.ai/actorRole"),
            "data": item["data"],
        }
