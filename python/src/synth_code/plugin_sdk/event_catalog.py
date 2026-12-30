"""Versioned, transport-neutral event contracts. See SUB-1958 and SUB-1959."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from ..redact import redact_value
from .contracts import SdkErrorCode, SdkValidationError
from .schemas import SchemaCatalog


class EventDenied(ValueError):
    """Safe machine-readable reason. Never interpolate untrusted payloads."""


def check_timestamp(timestamp: object) -> None:
    if type(timestamp) is not str or len(timestamp) > 64:
        raise EventDenied("invalid_timestamp")
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError as exc:
        raise EventDenied("invalid_timestamp") from exc
    if parsed.tzinfo is None:
        raise EventDenied("invalid_timestamp")


def stored_event_field(raw: object, shape: type) -> Any:
    """Validate persisted grants and payloads before using their contents."""
    if not isinstance(raw, str):
        raise EventDenied("invalid_stored_event")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise EventDenied("invalid_stored_event") from exc
    if type(value) is not shape or (shape is list and any(type(item) is not str for item in value)):
        raise EventDenied("invalid_stored_event")
    return value


class EventAction(StrEnum):
    PROJECT = "project"
    NEXT_TURN = "next_turn"
    INBOX = "inbox"
    WAKE = "wake"
    WORKFLOW = "workflow"
    EDIT = "edit"
    SPEND = "spend"
    FORWARD = "forward"


SUPPORTED_HOST_ACTIONS: frozenset[EventAction] = frozenset(
    {EventAction.PROJECT, EventAction.WAKE, EventAction.NEXT_TURN}
)


def require_supported_host_action(action: object) -> EventAction:
    """Fail closed for event actions that have no mounted host consumer."""
    if not isinstance(action, EventAction) or action not in SUPPORTED_HOST_ACTIONS:
        raise EventDenied("action_unsupported")
    return action


class EventLifetime(StrEnum):
    OCCURRENCE = "occurrence"
    LATEST = "latest"
    TRANSIENT = "transient"


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()


def label(value: object) -> None:
    if type(value) is not str or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@=-]{0,159}", value):
        raise EventDenied("invalid_identifier")


def positive(value: object) -> None:
    if type(value) is not int or not 0 < value < 2**53:
        raise EventDenied("invalid_revision")


@dataclass(frozen=True, slots=True)
class EventScope:
    """Constructed by the host from a verified session, never decoded from a peer."""

    server: str
    principal: str
    installation: str
    workspace: str
    resource: str
    session: str
    generation: int

    def __post_init__(self) -> None:
        positive(self.generation)
        for name, value in asdict(self).items():
            if name != "generation":
                label(value)

    @property
    def key(self) -> str:
        return digest(
            [
                self.server,
                self.principal,
                self.installation,
                self.workspace,
                self.resource,
                self.session,
            ]
        )


@dataclass(frozen=True, slots=True)
class EventConsumer:
    """The destination names a host-owned role or projection. Selectors confer no authority."""

    target: str
    action: EventAction = EventAction.PROJECT
    rule: str = "v1"
    cost_micros: int = 0

    def __post_init__(self) -> None:
        label(self.target)
        label(self.rule)
        if not isinstance(self.action, EventAction):
            raise EventDenied("invalid_action")
        if type(self.cost_micros) is not int or not 0 <= self.cost_micros < 2**53:
            raise EventDenied("invalid_cost")
        if self.action == EventAction.SPEND and not self.cost_micros:
            raise EventDenied("missing_cost")


def _private(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            re.sub("[^a-z]", "", key.lower())
            in {
                "rawpen",
                "pen",
                "pointer",
                "microphone",
                "audio",
                "rawaudio",
                "privatefocus",
                "focus",
                "uncommittedinput",
                "uncommitted",
                "draft",
                "keystrokes",
                "strokes",
            }
            or _private(item)
            for key, item in value.items()
        )
    return isinstance(value, list) and any(_private(item) for item in value)


@dataclass(frozen=True, slots=True)
class EventContract:
    name: str
    version: int
    arguments: dict[str, Any]
    payload: dict[str, Any]
    lifetime: EventLifetime = EventLifetime.OCCURRENCE
    delivery: tuple[str, ...] = ("poll", "push")
    audiences: frozenset[str] = frozenset({"local"})
    projection_only: bool = False
    _schemas: SchemaCatalog = field(init=False, repr=False, compare=False)
    _wire: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        positive(self.version)
        if (
            type(self.name) is not str
            or not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,5}", self.name)
            or len(self.name) > 112
        ):
            raise EventDenied("invalid_name")
        if not isinstance(self.lifetime, EventLifetime) or type(self.projection_only) is not bool:
            raise EventDenied("invalid_behavior")
        if (
            type(self.delivery) is not tuple
            or not self.delivery
            or len(self.delivery) > 2
            or len(set(self.delivery)) != len(self.delivery)
            or not set(self.delivery) <= {"poll", "push"}
        ):
            raise EventDenied("unsupported_mode")
        if (
            type(self.audiences) is not frozenset
            or not self.audiences
            or not self.audiences <= {"local", "host", "external"}
        ):
            raise EventDenied("invalid_audience")
        if self.lifetime != EventLifetime.OCCURRENCE and "poll" in self.delivery:
            raise EventDenied("non_replayable_requires_push")
        for schema in (self.arguments, self.payload):
            if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
                raise EventDenied("closed_schema_required")
        if "resource" not in self.arguments.get("required", ()):
            raise EventDenied("resource_required")
        schemas = SchemaCatalog(self.name, {"arguments": self.arguments, "payload": self.payload})
        object.__setattr__(self, "_schemas", schemas)
        object.__setattr__(
            self,
            "_wire",
            encode(
                {
                    "name": self.wire_name,
                    "inputSchema": self.arguments,
                    "payloadSchema": self.payload,
                    "delivery": self.delivery,
                    "_meta": {"synth.ai/version": self.version, "synth.ai/lifetime": self.lifetime},
                }
            ),
        )

    @property
    def wire_name(self) -> str:
        return self.name if self.version == 1 else f"{self.name}.v{self.version}"

    @property
    def fingerprint(self) -> str:
        return digest([self._wire, self.projection_only, sorted(self.audiences)])

    def descriptor(self) -> dict[str, Any]:
        return json.loads(self._wire)

    def check(self, scope: EventScope, arguments: dict, data: dict | None = None) -> None:
        try:
            self._schemas.validate_object(
                "arguments",
                "subscription",
                arguments,
                error_code=SdkErrorCode.INPUT_INVALID,
                max_bytes=2048,
            )
            if data is not None:
                self._schemas.validate_object(
                    "payload", "event", data, error_code=SdkErrorCode.OUTPUT_INVALID, max_bytes=8192
                )
        except SdkValidationError:
            raise EventDenied("schema_mismatch") from None
        if arguments["resource"] != scope.resource:
            raise EventDenied("resource_mismatch")
        # Reject before journaling. Rewriting signed payloads would change replay identity.
        if _private(arguments) or _private(data) or redact_value(arguments) != arguments or redact_value(data) != data:
            raise EventDenied("private_input")


class EventCatalog:
    def __init__(self, *contracts: EventContract) -> None:
        self._contracts = {contract.wire_name: contract for contract in contracts}
        if not 1 <= len(contracts) <= 64 or len(contracts) != len(self._contracts):
            raise EventDenied("ambiguous_catalog")

    def contracts(self) -> tuple[EventContract, ...]:
        return tuple(self._contracts.values())

    def resolve(self, name: str, version: int) -> EventContract:
        positive(version)
        for contract in self.contracts():
            if (contract.name, contract.version) == (name, version):
                return contract
        raise EventDenied("unsupported_contract")

    def preview(
        self, scope: EventScope, name: str, version: int, arguments: dict, data: dict
    ) -> dict:
        """Validate a sample entirely in memory, without dispatching a request."""
        contract = self.resolve(name, version)
        # None means arguments-only validation for subscriptions, never a valid occurrence.
        if type(data) is not dict:
            raise EventDenied("invalid_occurrence")
        contract.check(scope, arguments, data)
        return {
            "descriptor": contract.descriptor(),
            "fingerprint": contract.fingerprint,
            "validated": True,
        }


def _object(**properties: dict) -> dict:
    return {
        "type": "object",
        "required": list(properties),
        "properties": properties,
        "additionalProperties": False,
    }


def _text(limit: int) -> dict:
    return {"type": "string", "minLength": 1, "maxLength": limit}


def board_events() -> EventCatalog:
    """An Explain command and an annotation are distinct public occurrences."""
    arguments = _object(resource=_text(160))
    audiences = frozenset({"local", "host", "external"})
    return EventCatalog(
        EventContract(
            "board.question.created",
            1,
            arguments,
            _object(region=_text(160), question=_text(2048)),
            audiences=audiences,
        ),
        EventContract(
            "board.annotation.created",
            1,
            arguments,
            _object(region=_text(160), annotation=_text(2048)),
            audiences=audiences,
            projection_only=True,
        ),
    )


def observation_events() -> EventCatalog:
    """A hint identifies a revision. Only a separate authorized read supplies rows."""
    return EventCatalog(
        EventContract(
            "connections.snapshot.changed",
            1,
            _object(resource=_text(160)),
            _object(revision={"type": "integer", "minimum": 1}),
            audiences=frozenset({"local", "host", "external"}),
            projection_only=True,
        )
    )
