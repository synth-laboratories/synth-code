"""Pure, revisioned trial decisions and lossless adapters. See SUB-1965.

Only the projected trial identifier and integer measurements enter this
contract. Event envelopes, grants and transport metadata are not checkpoints.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Protocol

from .job_contracts import JobHold, JobIdentity

if TYPE_CHECKING:
    from ..plugin_runtime.services import ServiceRegistry

__all__ = ("Binding", "Conversion", "Decision", "SubscribedRules", "Subscription", "TrialRule")

_NAME = re.compile(r"[a-zA-Z][A-Za-z0-9_.-]{0,95}")
_MAXIMUM = 2**53 - 1
_SCALE = {"s": 1000, "ms": 1}


class Subscription(Protocol):
    """The live host must resolve this from the current service registry."""

    def __call__(self, consumer: str) -> TrialRule: ...


@dataclass(frozen=True, slots=True)
class Binding:
    consumer: str
    consumer_revision: str
    provider: str
    provider_revision: str
    interface: str

    def __post_init__(self) -> None:
        if not all(
            type(value) is str and _NAME.fullmatch(value) for value in asdict(self).values()
        ):
            raise ValueError("invalid service binding")


@dataclass(frozen=True, slots=True)
class Decision:
    run_id: str
    delta: int
    unit: str
    selected: bool


def _measurement(value: object) -> int:
    if type(value) is not int or abs(value) > _MAXIMUM:
        raise JobHold("expected a bounded exact integer measurement")
    return value


@dataclass(frozen=True, slots=True)
class TrialRule:
    revision: str
    field: str
    unit: str
    threshold: int
    binding: Binding
    schema: str = "synth.trial-decision.v1"

    def __post_init__(self) -> None:
        if self.schema != "synth.trial-decision.v1":
            raise JobHold("unsupported decision schema")
        if not _NAME.fullmatch(self.field) or self.field in ("baseline", "run_id"):
            raise ValueError("invalid measured field")
        if not _NAME.fullmatch(self.revision) or self.unit not in {"points", "s", "ms"}:
            raise ValueError("unsupported rule identity or unit")
        _measurement(self.threshold)

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()

    def decide(self, event: dict) -> Decision:
        if set(event) != {"run_id", "baseline", self.field}:
            raise JobHold("event fields do not match recorded rule")
        run = event["run_id"]
        if type(run) is not str or not _NAME.fullmatch(run):
            raise JobHold("invalid trial identifier")
        delta = _measurement(_measurement(event[self.field]) - _measurement(event["baseline"]))
        return Decision(run, delta, self.unit, delta > self.threshold)


@dataclass(frozen=True, slots=True)
class Conversion:
    """Explicit source and destination rule digests plus checkpoint boundary."""

    source_rule: str
    target_rule: str
    event_position: int
    minimum_delta: int | None = None

    def apply(
        self,
        event: dict,
        source: TrialRule,
        target: TrialRule,
        identity: JobIdentity,
        updated: JobIdentity,
    ) -> dict:
        if self.source_rule != source.fingerprint or self.target_rule != target.fingerprint:
            raise JobHold("adapter does not name both rules")
        if type(self.event_position) is not int or self.event_position != identity.event_position:
            raise JobHold("adapter boundary changed")
        if source.revision == target.revision and source != target:
            raise JobHold("changed rules require a new revision")
        if replace(identity, rule_revision=target.revision) != updated:
            raise JobHold("different authority, event or checkpoint requires a new binding")
        left, right = source.binding, target.binding
        if (left.consumer, left.provider, left.interface) != (
            right.consumer,
            right.provider,
            right.interface,
        ):
            raise JobHold("different subscription destination requires fresh review")
        source.decide(event)
        if source.unit != target.unit and not {source.unit, target.unit} <= _SCALE.keys():
            raise JobHold("incompatible measurement dimensions")

        def convert(value: int) -> int:
            if source.unit == target.unit:
                return value
            converted, remainder = divmod(value * _SCALE[source.unit], _SCALE[target.unit])
            if remainder:
                raise JobHold("adapter would lose precision")
            return _measurement(converted)

        converted = {
            "run_id": event["run_id"],
            "baseline": convert(event["baseline"]),
            target.field: convert(event[source.field]),
        }
        decision = target.decide(converted)
        if self.minimum_delta is not None and decision.delta < _measurement(self.minimum_delta):
            raise JobHold("projected delta does not meet the reviewed output minimum")
        return converted


@dataclass(frozen=True, slots=True)
class SubscribedRules:
    """Resolve the effective rule of a currently subscribed service consumer."""

    registry: ServiceRegistry
    interface: str

    def __call__(self, consumer: str) -> TrialRule:
        rows = [
            row
            for row in self.registry.active_subscriptions(consumer_id=consumer)
            if row.interface_name == self.interface
        ]
        if len(rows) != 1:
            raise JobHold("trial subscription is absent or ambiguous")
        provider = rows[0].provider_id
        expected = Binding(
            consumer,
            self.registry.spec(consumer).revision,
            provider,
            self.registry.spec(provider).revision,
            self.interface,
        )
        rule = self.registry.instance(consumer)
        if not isinstance(rule, TrialRule) or rule.binding != expected:
            raise JobHold("live rule is not bound to current service revisions")
        return rule
