"""Durable adapters for committed runtime journal entries and MCP observers (SUB-1959).

Each instance is bound by the host to one authenticated source, resource and session.
Never choose an instance by looking inside a notification's data.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..mcp_events_bridge import MultiServerEventHub
from ..mcp_host.events import McpEvent, McpEventKind
from ..mcp_host.registry import Home, ServerDef
from ..mcp_host.sep3415 import SubscriptionStore, derive_subscription_id
from ..plugin_sdk import (
    EventAction,
    EventClaim,
    EventConsumer,
    EventDenied,
    EventLedger,
    EventReceipt,
    EventScope,
)
from ..plugin_sdk.event_catalog import encode
from .contracts import JournalEvent

__all__ = (
    "EventAction",
    "EventClaim",
    "EventConsumer",
    "EventIngress",
    "EventLedger",
    "EventReceipt",
    "EventScope",
)


@dataclass(frozen=True, slots=True)
class EventIngress:
    ledger: EventLedger
    scope: EventScope
    name: str
    version: int

    @property
    def arguments(self) -> dict[str, str]:
        return {"resource": self.scope.resource}

    def journal(self, frame: JournalEvent, *, replay: bool = False) -> tuple[EventReceipt, ...]:
        """The committed journal session is authoritative, including for agent-authored edits."""
        if (
            frame.source != self.scope.session
            or frame.id != f"{frame.source}/{frame.seq}"
            or frame.kind != self.name
            or frame.schema_version != self.version
            or set(frame.payload) != {"scope", "generation", "data"}
            or frame.payload["scope"] != self.scope.key
            or type(frame.payload["generation"]) is not int
            or frame.payload["generation"] != self.scope.generation
        ):
            raise EventDenied("journal_binding_mismatch")
        return self.ledger.admit(
            self.scope,
            self.name,
            self.version,
            self.arguments,
            event_id=frame.id,
            revision=frame.seq,
            cause="journal",
            producer=self.scope.installation,
            source_cursor=frame.id,
            timestamp=frame.at,
            actor_role=None if frame.actor == "human" else frame.actor,
            data=frame.payload["data"],
            replay=replay,
        )

    def observer(self, home: Home, server: ServerDef) -> MultiServerEventHub:
        """Attach a projection-only handler to the SEP-3415 fan-in path before ACK."""
        scope = self.scope
        contract = self.ledger.catalog.resolve(self.name, self.version)
        subscription = derive_subscription_id(scope.server, contract.wire_name, self.arguments)
        stored = SubscriptionStore(home).get(subscription)
        if (
            server.id != scope.server
            or not contract.projection_only
            or not stored
            or stored.server != server.id
            or stored.name != contract.wire_name
            or encode(stored.arguments) != encode(self.arguments)
        ):
            raise EventDenied("observer_binding_mismatch")

        def hint(event: McpEvent) -> None:
            if (
                event.kind != McpEventKind.EVENTS_EVENT.value
                or event.event_name != contract.wire_name
                or event.server != scope.server
                or event.subscription_id != subscription
            ):
                raise EventDenied("unexpected_observation")
            data = (event.payload or {}).get("data")
            if type(data) is not dict or "revision" not in data:
                raise EventDenied("invalid_hint")
            self.ledger.admit(
                scope,
                self.name,
                self.version,
                self.arguments,
                event_id=event.event_id,
                revision=data["revision"],
                cause="refresh",
                producer=scope.installation,
                source_cursor=event.cursor,
                data=data,
            )

        hub = MultiServerEventHub(
            home,
            on_event=hint,
            on_gap_resync=lambda _: self.ledger.mark_gap(scope, contract, self.arguments),
        )
        hub.register_subscription(server, subscription)
        return hub
