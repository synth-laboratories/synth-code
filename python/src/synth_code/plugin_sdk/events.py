"""Public typed plugin events and in-process host routing. See SUB-1958 and SUB-1959."""

from __future__ import annotations

import math
import re
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ._research_wire import (
    PLUGIN_EVENT_SCHEMA_VERSION,
    _req_enum,
    _req_int,
    _req_sha256,
    _req_slug,
    _req_str,
    _req_utc,
    _require,
)
from .contracts import Capability
from .research_objects import (
    LIMITS,
    ContractErrorCode,
    ObjectRef,
    Provenance,
    ResearchObjectKind,
    VisibilityPolicy,
    VisibilityScope,
    canonical_json_bytes,
    check_exact_keys,
    loads_strict_json,
    sha256_canonical,
    to_plain_dict,
    validate_object_id,
)

__all__ = (
    "PLUGIN_EVENT_SCHEMA_VERSION",
    "DeliveryStatus",
    "EventDeliveryReceipt",
    "EventRouter",
    "EventSubscription",
    "OverflowPolicy",
    "PluginEventEnvelope",
    "ProfileGrantContext",
    "SubscriberKind",
    "WakePolicy",
)


_IDEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/|=-]{0,159}$")
_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,5}$")


def _freeze(value: Any) -> Any:
    """Snapshot already bounded JSON so one subscriber cannot alter another's delivery."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(child) for child in value)
    return value


class WakePolicy(StrEnum):
    NO_WAKE = "no_wake"
    EXPLICIT_AGENT_WAKE = "explicit_agent_wake"


class SubscriberKind(StrEnum):
    BLOCK = "block"
    VIEW = "view"
    PROJECTION = "projection"
    AGENT_TRIGGER = "agent_trigger"


class OverflowPolicy(StrEnum):
    REJECT_BACKPRESSURE = "reject_backpressure"
    DROP_NEWEST_WITH_GAP = "drop_newest_with_gap"


class DeliveryStatus(StrEnum):
    ENQUEUED = "enqueued"
    DEDUPLICATED = "deduplicated"
    FILTERED_DENIED = "filtered_denied"
    QUEUE_FULL = "queue_full"
    DROPPED_WITH_GAP = "dropped_with_gap"


@dataclass(frozen=True, slots=True)
class PluginEventEnvelope:
    """Typed event frame compatible with `JournalEvent` (`<source>/<seq>`) with anti-wake defaults."""

    schema_version: str
    event_id: str
    source: str
    seq: int
    event_type: str
    idempotency_key: str
    emitted_at_utc: str
    provenance: Provenance
    visibility: VisibilityPolicy
    payload: Mapping[str, Any]
    content_digest_sha256: str
    object_id: str | None = None
    object_kind: ResearchObjectKind | None = None
    object_revision: int | None = None
    wake: bool = False
    wake_policy: WakePolicy = WakePolicy.NO_WAKE
    wake_reason: str | None = None
    telemetry: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        _require(
            self.schema_version == PLUGIN_EVENT_SCHEMA_VERSION,
            ContractErrorCode.SCHEMA_VERSION_MISMATCH,
            "event.schema_version",
            f"expected {PLUGIN_EVENT_SCHEMA_VERSION!r}",
        )
        _require(
            type(self.provenance) is Provenance,
            ContractErrorCode.INVALID_FIELD,
            "event.provenance",
            "expected Provenance",
        )
        _require(
            type(self.visibility) is VisibilityPolicy,
            ContractErrorCode.INVALID_FIELD,
            "event.visibility",
            "expected VisibilityPolicy",
        )
        _req_str(self.event_type, "event.event_type", max_len=128)
        _req_slug(self.source, "event.source")
        _req_int(self.seq, "event.seq", low=1, high=10**12)
        _require(
            self.event_id == f"{self.source}/{self.seq}",
            ContractErrorCode.INVALID_ID,
            "event.event_id",
            "must equal <source>/<seq>",
        )
        _require(
            isinstance(self.event_type, str) and bool(_EVENT_TYPE_RE.fullmatch(self.event_type)),
            ContractErrorCode.INVALID_FIELD,
            "event.event_type",
            "invalid event_type",
        )
        _require(
            isinstance(self.idempotency_key, str)
            and bool(_IDEM_RE.fullmatch(self.idempotency_key)),
            ContractErrorCode.INVALID_FIELD,
            "event.idempotency_key",
            "invalid idempotency_key",
        )
        _req_utc(self.emitted_at_utc, "event.emitted_at_utc")
        _require(
            type(self.wake) is bool,
            ContractErrorCode.ANTI_WAKE_VIOLATION,
            "event.wake",
            "wake must be exact bool",
        )
        if self.wake:
            _require(
                self.wake_policy is WakePolicy.EXPLICIT_AGENT_WAKE,
                ContractErrorCode.ANTI_WAKE_VIOLATION,
                "event.wake_policy",
                "wake=True requires wake_policy=explicit_agent_wake",
            )
            _require(
                isinstance(self.wake_reason, str) and bool(self.wake_reason.strip()),
                ContractErrorCode.ANTI_WAKE_VIOLATION,
                "event.wake_reason",
                "wake=True requires non-empty wake_reason",
            )
            _req_str(self.wake_reason, "event.wake_reason", max_len=256)
        else:
            _require(
                self.wake_policy is WakePolicy.NO_WAKE,
                ContractErrorCode.ANTI_WAKE_VIOLATION,
                "event.wake_policy",
                "wake=False requires wake_policy=no_wake",
            )
            _require(
                self.wake_reason is None,
                ContractErrorCode.ANTI_WAKE_VIOLATION,
                "event.wake_reason",
                "wake=False must not set wake_reason",
            )
        if any(x is not None for x in (self.object_id, self.object_kind, self.object_revision)):
            _require(
                all(
                    x is not None for x in (self.object_id, self.object_kind, self.object_revision)
                ),
                ContractErrorCode.INVALID_FIELD,
                "event.object",
                "object_id, object_kind, object_revision must be set together",
            )
            _require(
                isinstance(self.object_kind, ResearchObjectKind),
                ContractErrorCode.INVALID_FIELD,
                "event.object_kind",
                "expected ResearchObjectKind",
            )
            validate_object_id(
                self.object_id, expected_kind=self.object_kind, field="event.object_id"
            )
            _req_int(self.object_revision, "event.object_revision", low=1, high=1_000_000)
        _require(
            self.content_digest_sha256 == sha256_canonical(self.payload, field="event.payload"),
            ContractErrorCode.DIGEST_MISMATCH,
            "event.content_digest_sha256",
            "payload digest mismatch",
        )
        if self.telemetry is not None:
            canonical_json_bytes(self.telemetry, field="event.telemetry", max_bytes=8_192)
            object.__setattr__(self, "telemetry", _freeze(self.telemetry))
        object.__setattr__(self, "payload", _freeze(self.payload))
        # Bound the entire frame before admission, even for in-process delivery.
        self.to_canonical_json()

    @classmethod
    def emit(
        cls,
        *,
        source: str,
        seq: int,
        event_type: str,
        idempotency_key: str,
        emitted_at_utc: str,
        provenance: Provenance,
        visibility: VisibilityPolicy,
        payload: Mapping[str, Any],
        object_ref: ObjectRef | None = None,
        wake: bool = False,
        wake_policy: WakePolicy = WakePolicy.NO_WAKE,
        wake_reason: str | None = None,
        telemetry: Mapping[str, Any] | None = None,
    ) -> PluginEventEnvelope:
        _require(
            object_ref is None or isinstance(object_ref, ObjectRef),
            ContractErrorCode.INVALID_FIELD,
            "event.object_ref",
            "expected ObjectRef",
        )
        _require(
            isinstance(payload, Mapping),
            ContractErrorCode.INVALID_FIELD,
            "event.payload",
            "expected object",
        )
        frozen = MappingProxyType(dict(payload))
        return cls(
            PLUGIN_EVENT_SCHEMA_VERSION,
            f"{source}/{seq}",
            source,
            seq,
            event_type,
            idempotency_key,
            emitted_at_utc,
            provenance,
            visibility,
            frozen,
            sha256_canonical(frozen, field="event.payload"),
            None if object_ref is None else object_ref.object_id,
            None if object_ref is None else object_ref.kind,
            None if object_ref is None else object_ref.revision,
            wake,
            wake_policy,
            wake_reason,
            telemetry,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "source": self.source,
            "seq": self.seq,
            "event_type": self.event_type,
            "idempotency_key": self.idempotency_key,
            "emitted_at_utc": self.emitted_at_utc,
            "provenance": self.provenance.to_dict(),
            "visibility": self.visibility.to_dict(),
            "payload": to_plain_dict(self.payload),
            "content_digest_sha256": self.content_digest_sha256,
            "object_id": self.object_id,
            "object_kind": None if self.object_kind is None else self.object_kind.value,
            "object_revision": self.object_revision,
            "wake": self.wake,
            "wake_policy": self.wake_policy.value,
            "wake_reason": self.wake_reason,
        }
        if self.telemetry is not None:
            out["telemetry"] = to_plain_dict(self.telemetry)
        return out

    def to_canonical_json(self) -> str:
        return canonical_json_bytes(
            self.to_dict(), field="event", max_bytes=LIMITS.max_event_bytes
        ).decode("utf-8")

    @classmethod
    def from_dict(cls, raw: object) -> PluginEventEnvelope:
        d = check_exact_keys(
            raw,
            frozenset(
                {
                    "schema_version",
                    "event_id",
                    "source",
                    "seq",
                    "event_type",
                    "idempotency_key",
                    "emitted_at_utc",
                    "provenance",
                    "visibility",
                    "payload",
                    "content_digest_sha256",
                    "object_id",
                    "object_kind",
                    "object_revision",
                    "wake",
                    "wake_policy",
                    "wake_reason",
                }
            ),
            "event",
            optional=frozenset({"telemetry"}),
        )
        _require(
            isinstance(d["payload"], dict),
            ContractErrorCode.INVALID_FIELD,
            "event.payload",
            "expected object",
        )
        telem = d.get("telemetry")
        if telem is not None:
            _require(
                isinstance(telem, dict),
                ContractErrorCode.INVALID_FIELD,
                "event.telemetry",
                "expected object or None",
            )
        return cls(
            _req_str(d["schema_version"], "event.schema_version", max_len=64),
            _req_str(d["event_id"], "event.event_id", max_len=160),
            _req_slug(d["source"], "event.source"),
            _req_int(d["seq"], "event.seq", low=1, high=10**12),
            _req_str(d["event_type"], "event.event_type", max_len=128),
            _req_str(
                d["idempotency_key"], "event.idempotency_key", max_len=LIMITS.max_idem_key_len
            ),
            _req_utc(d["emitted_at_utc"], "event.emitted_at_utc"),
            Provenance.from_dict(d["provenance"], "event.provenance"),
            VisibilityPolicy.from_dict(d["visibility"], "event.visibility"),
            MappingProxyType(dict(d["payload"])),
            _req_sha256(d["content_digest_sha256"], "event.content_digest_sha256"),
            None
            if d["object_id"] is None
            else _req_str(d["object_id"], "event.object_id", max_len=64),
            None
            if d["object_kind"] is None
            else _req_enum(ResearchObjectKind, d["object_kind"], "event.object_kind"),
            None
            if d["object_revision"] is None
            else _req_int(d["object_revision"], "event.object_revision", low=1, high=1_000_000),
            d["wake"],
            _req_enum(WakePolicy, d["wake_policy"], "event.wake_policy"),
            None
            if d["wake_reason"] is None
            else _req_str(d["wake_reason"], "event.wake_reason", max_len=256),
            None if telem is None else MappingProxyType(dict(telem)),
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> PluginEventEnvelope:
        return cls.from_dict(
            loads_strict_json(raw, field="event", max_bytes=LIMITS.max_event_bytes)
        )


@dataclass(frozen=True, slots=True)
class ProfileGrantContext:
    """Per-profile authorization snapshot evaluated before queuing or projecting any event."""

    profile_id: str
    workspace_id: str
    approved_capabilities: frozenset[str]
    allowed_visibilities: frozenset[VisibilityScope]
    allowed_roles: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _req_slug(self.profile_id, "profile.profile_id")
        _req_slug(self.workspace_id, "profile.workspace_id")
        for field, values in (
            ("approved_capabilities", self.approved_capabilities),
            ("allowed_visibilities", self.allowed_visibilities),
            ("allowed_roles", self.allowed_roles),
        ):
            _require(
                type(values) is frozenset and len(values) <= LIMITS.max_subscribers,
                ContractErrorCode.INVALID_FIELD,
                f"profile.{field}",
                "expected bounded frozenset",
            )
        for role in self.allowed_roles:
            _req_slug(role, "profile.allowed_roles")
        for scope in self.allowed_visibilities:
            _require(
                isinstance(scope, VisibilityScope),
                ContractErrorCode.INVALID_FIELD,
                "profile.allowed_visibilities",
                "expected VisibilityScope",
            )
        for cap in self.approved_capabilities:
            _require(
                cap in frozenset(Capability),
                ContractErrorCode.INVALID_FIELD,
                "profile.approved_capabilities",
                f"unknown capability {cap!r}",
            )

    def permits_event(self, visibility: VisibilityPolicy) -> tuple[bool, str]:
        if Capability.EVENT_SUBSCRIBE not in self.approved_capabilities:
            return False, "missing_event_subscribe_capability"
        if visibility.visibility not in self.allowed_visibilities:
            return False, f"visibility_scope_denied:{visibility.visibility.value}"
        if visibility.visibility is VisibilityScope.PRIVATE_LOCAL:
            if (
                self.profile_id != visibility.owner_profile_id
                and self.profile_id not in visibility.allowed_profiles
            ):
                return False, "private_local_owner_mismatch"
        elif (
            visibility.visibility is VisibilityScope.WORKSPACE
            and self.workspace_id != visibility.workspace_id
        ):
            return False, "workspace_boundary_mismatch"
        if (
            visibility.visibility is not VisibilityScope.PRIVATE_LOCAL
            and visibility.allowed_profiles
            and self.profile_id not in visibility.allowed_profiles
        ):
            return False, "profile_not_in_allowlist"
        missing_caps = set(visibility.required_capabilities) - set(self.approved_capabilities)
        if missing_caps:
            return False, f"missing_required_capabilities:{','.join(sorted(missing_caps))}"
        return True, "granted"


@dataclass(frozen=True, slots=True)
class EventSubscription:
    """Bounded subscription for a block, view, projection, or explicit agent trigger."""

    subscriber_id: str
    plugin_id: str
    profile_id: str
    kind: SubscriberKind
    event_types: tuple[str, ...]
    object_kinds: tuple[ResearchObjectKind, ...] = ()
    allow_wake: bool = False
    target_roles: tuple[str, ...] = ()
    max_queue_depth: int = LIMITS.default_queue_depth
    overflow_policy: OverflowPolicy = OverflowPolicy.REJECT_BACKPRESSURE
    cooldown_seconds: int = 0

    def __post_init__(self) -> None:
        _req_slug(self.subscriber_id, "subscription.subscriber_id")
        _req_slug(self.plugin_id, "subscription.plugin_id")
        _req_slug(self.profile_id, "subscription.profile_id")
        _require(
            isinstance(self.kind, SubscriberKind),
            ContractErrorCode.INVALID_FIELD,
            "subscription.kind",
            "expected SubscriberKind",
        )
        _require(
            isinstance(self.overflow_policy, OverflowPolicy),
            ContractErrorCode.INVALID_FIELD,
            "subscription.overflow_policy",
            "expected OverflowPolicy",
        )
        for field, values in (
            ("target_roles", self.target_roles),
            ("event_types", self.event_types),
            ("object_kinds", self.object_kinds),
        ):
            _require(
                type(values) is tuple and len(values) <= LIMITS.max_subscribers,
                ContractErrorCode.INVALID_FIELD,
                f"subscription.{field}",
                "expected bounded tuple",
            )
        for role in self.target_roles:
            _req_slug(role, "subscription.target_roles")
        for kind in self.object_kinds:
            _require(
                isinstance(kind, ResearchObjectKind),
                ContractErrorCode.INVALID_FIELD,
                "subscription.object_kinds",
                "expected ResearchObjectKind",
            )
        _require(
            bool(self.event_types),
            ContractErrorCode.INVALID_FIELD,
            "subscription.event_types",
            "at least one event_type required",
        )
        for et in self.event_types:
            _req_str(et, "subscription.event_types", max_len=128)
            _require(
                et == "*" or bool(_EVENT_TYPE_RE.fullmatch(et)),
                ContractErrorCode.INVALID_FIELD,
                "subscription.event_types",
                f"invalid event_type {et!r}",
            )
        _req_int(
            self.max_queue_depth, "subscription.max_queue_depth", low=1, high=LIMITS.max_queue_depth
        )
        _req_int(self.cooldown_seconds, "subscription.cooldown_seconds", low=0, high=86_400)
        _require(
            type(self.allow_wake) is bool,
            ContractErrorCode.ANTI_WAKE_VIOLATION,
            "subscription.allow_wake",
            "must be exact bool",
        )
        if self.kind is not SubscriberKind.AGENT_TRIGGER:
            _require(
                not self.allow_wake,
                ContractErrorCode.ANTI_WAKE_VIOLATION,
                "subscription.allow_wake",
                f"passive subscriber {self.kind.value!r} cannot set allow_wake=True",
            )
            _require(
                not self.target_roles,
                ContractErrorCode.ANTI_WAKE_VIOLATION,
                "subscription.target_roles",
                "passive subscribers cannot target agent roles",
            )
        elif self.allow_wake:
            _require(
                bool(self.target_roles),
                ContractErrorCode.ANTI_WAKE_VIOLATION,
                "subscription.target_roles",
                "wake-enabled agent trigger requires target_roles",
            )


@dataclass(frozen=True, slots=True)
class EventDeliveryReceipt:
    subscriber_id: str
    plugin_id: str
    profile_id: str
    event_id: str
    idempotency_key: str
    status: DeliveryStatus
    wake_granted: bool
    reason: str
    queue_depth: int
    wake_roles: tuple[str, ...] = ()


class _SubscriberState:
    __slots__ = ("dedupe_order", "dedupe_set", "gaps", "last_wake_epoch", "queue", "subscription")

    def __init__(self, subscription: EventSubscription) -> None:
        self.subscription = subscription
        self.queue: deque[PluginEventEnvelope] = deque()
        self.dedupe_order: deque[str] = deque()
        self.dedupe_set: set[str] = set()
        self.gaps: int = 0
        self.last_wake_epoch: float | None = None

    def record_idem(self, key: str) -> None:
        if key in self.dedupe_set:
            return
        if len(self.dedupe_order) >= LIMITS.max_dedupe_window:
            self.dedupe_set.discard(self.dedupe_order.popleft())
        self.dedupe_order.append(key)
        self.dedupe_set.add(key)


class EventRouter:
    """Bounded, grant-filtered, anti-wake event fan-out router (SUB-1958 / SUB-1959)."""

    def __init__(self) -> None:
        self._profiles: dict[str, ProfileGrantContext] = {}
        self._subscribers: dict[str, _SubscriberState] = {}
        self._woken: dict[tuple[str, str, str], set[str]] = {}

    def register_profile(self, profile: ProfileGrantContext) -> None:
        _require(
            type(profile) is ProfileGrantContext,
            ContractErrorCode.INVALID_FIELD,
            "profile",
            "expected ProfileGrantContext",
        )
        _require(
            profile.profile_id in self._profiles or len(self._profiles) < LIMITS.max_subscribers,
            ContractErrorCode.LIMIT_EXCEEDED,
            "profiles",
            "profile limit reached",
        )
        self._profiles[profile.profile_id] = profile
        # Remove queued content on grant changes before the next drain.
        for state in self._subscribers.values():
            if state.subscription.profile_id == profile.profile_id:
                state.queue = deque(
                    item for item in state.queue if profile.permits_event(item.visibility)[0]
                )

    def revoke_profile(self, profile_id: str) -> None:
        self._profiles.pop(profile_id, None)
        for state in self._subscribers.values():
            if state.subscription.profile_id == profile_id:
                state.queue.clear()

    def subscribe(self, subscription: EventSubscription) -> None:
        _require(
            type(subscription) is EventSubscription,
            ContractErrorCode.INVALID_FIELD,
            "subscription",
            "expected EventSubscription",
        )
        _require(
            subscription.profile_id in self._profiles,
            ContractErrorCode.UNKNOWN_PROFILE,
            "subscription.profile_id",
            f"unregistered profile {subscription.profile_id!r}",
        )
        _require(
            subscription.subscriber_id not in self._subscribers,
            ContractErrorCode.DUPLICATE_SUBSCRIBER,
            "subscription.subscriber_id",
            f"duplicate subscriber {subscription.subscriber_id!r}",
        )
        _require(
            len(self._subscribers) < LIMITS.max_subscribers,
            ContractErrorCode.LIMIT_EXCEEDED,
            "subscribers",
            f"max {LIMITS.max_subscribers} subscribers reached",
        )
        self._subscribers[subscription.subscriber_id] = _SubscriberState(subscription)

    def unsubscribe(self, subscriber_id: str) -> None:
        self._subscribers.pop(subscriber_id, None)

    def publish(
        self,
        event: PluginEventEnvelope,
        *,
        now_epoch_seconds: float | None = None,
        replay: bool = False,
    ) -> tuple[EventDeliveryReceipt, ...]:
        """Only receipt.wake_roles may run. Replay refreshes projections without inference."""
        _require(type(replay) is bool, ContractErrorCode.INVALID_FIELD, "replay", "expected bool")
        now = time.monotonic() if now_epoch_seconds is None else now_epoch_seconds
        _require(
            type(event) is PluginEventEnvelope,
            ContractErrorCode.INVALID_FIELD,
            "event",
            "expected PluginEventEnvelope",
        )
        _require(
            type(now) in (int, float) and 0 <= now < math.inf,
            ContractErrorCode.INVALID_FIELD,
            "now_epoch_seconds",
            "expected finite non-negative time",
        )
        return tuple(
            self._deliver(state, event, now, replay)
            for _, state in sorted(self._subscribers.items())
            if self._matches(state.subscription, event)
        )

    def _deliver(
        self, state: _SubscriberState, event: PluginEventEnvelope, now: float, replay: bool
    ) -> EventDeliveryReceipt:
        subscription = state.subscription

        def receipt(
            status: DeliveryStatus, reason: str, roles: tuple[str, ...] = ()
        ) -> EventDeliveryReceipt:
            return EventDeliveryReceipt(
                subscription.subscriber_id,
                subscription.plugin_id,
                subscription.profile_id,
                event.event_id,
                event.idempotency_key,
                status,
                bool(roles),
                reason,
                len(state.queue),
                roles,
            )

        profile = self._profiles.get(subscription.profile_id)
        if profile is None:
            return receipt(DeliveryStatus.FILTERED_DENIED, "profile_revoked")
        permitted, reason = profile.permits_event(event.visibility)
        if not permitted:
            return receipt(DeliveryStatus.FILTERED_DENIED, reason)
        if event.idempotency_key in state.dedupe_set:
            return receipt(DeliveryStatus.DEDUPLICATED, "duplicate_idempotency_key")
        if len(state.queue) >= subscription.max_queue_depth:
            if subscription.overflow_policy is OverflowPolicy.DROP_NEWEST_WITH_GAP:
                state.gaps += 1
                return receipt(DeliveryStatus.DROPPED_WITH_GAP, f"queue_overflow_gap:{state.gaps}")
            return receipt(DeliveryStatus.QUEUE_FULL, "backpressure_queue_full")
        wake, reason = self._evaluate_wake(state, profile, event, now)
        state.queue.append(event)
        state.record_idem(event.idempotency_key)
        if not wake:
            return receipt(DeliveryStatus.ENQUEUED, reason)
        if replay:
            return receipt(DeliveryStatus.ENQUEUED, "wake_suppressed_replay")

        # Different selectors may project one occurrence, but share the same intended effect.
        key = (profile.workspace_id, profile.profile_id, event.idempotency_key)
        if key not in self._woken and len(self._woken) >= LIMITS.max_dedupe_window:
            del self._woken[next(iter(self._woken))]
        prior = self._woken.setdefault(key, set())
        roles = tuple(sorted(set(subscription.target_roles) - prior))
        if not roles:
            return receipt(DeliveryStatus.ENQUEUED, "wake_suppressed_duplicate_role")
        prior.update(roles)
        state.last_wake_epoch = now
        return receipt(DeliveryStatus.ENQUEUED, reason, roles)

    def drain(
        self, subscriber_id: str, *, max_items: int = LIMITS.default_queue_depth
    ) -> tuple[PluginEventEnvelope, ...]:
        _require(
            subscriber_id in self._subscribers,
            ContractErrorCode.UNKNOWN_SUBSCRIBER,
            "subscriber_id",
            f"unknown subscriber {subscriber_id!r}",
        )
        _req_int(max_items, "max_items", low=1, high=LIMITS.max_queue_depth)
        queue = self._subscribers[subscriber_id].queue
        items: list[PluginEventEnvelope] = []
        while queue and len(items) < max_items:
            items.append(queue.popleft())
        return tuple(items)

    def queue_depth(self, subscriber_id: str) -> int:
        _require(
            subscriber_id in self._subscribers,
            ContractErrorCode.UNKNOWN_SUBSCRIBER,
            "subscriber_id",
            f"unknown subscriber {subscriber_id!r}",
        )
        return len(self._subscribers[subscriber_id].queue)

    def gap_count(self, subscriber_id: str) -> int:
        _require(
            subscriber_id in self._subscribers,
            ContractErrorCode.UNKNOWN_SUBSCRIBER,
            "subscriber_id",
            f"unknown subscriber {subscriber_id!r}",
        )
        return self._subscribers[subscriber_id].gaps

    @staticmethod
    def _matches(sub: EventSubscription, event: PluginEventEnvelope) -> bool:
        if "*" not in sub.event_types and event.event_type not in sub.event_types:
            return False
        return not sub.object_kinds or event.object_kind in sub.object_kinds

    @staticmethod
    def _evaluate_wake(
        state: _SubscriberState,
        profile: ProfileGrantContext,
        event: PluginEventEnvelope,
        now: float,
    ) -> tuple[bool, str]:
        if not event.wake:
            return False, "enqueued_no_wake"
        sub = state.subscription
        if sub.kind is not SubscriberKind.AGENT_TRIGGER or not sub.allow_wake:
            return False, "wake_suppressed_passive_subscriber"
        if Capability.AGENT_MESSAGE not in profile.approved_capabilities:
            return False, "wake_denied_missing_agent_message_capability"
        if not set(sub.target_roles).issubset(profile.allowed_roles):
            return False, "wake_denied_unauthorized_target_role"
        if (
            state.last_wake_epoch is not None
            and (now - state.last_wake_epoch) < sub.cooldown_seconds
        ):
            return False, "wake_suppressed_cooldown_active"
        return True, "wake_granted"
