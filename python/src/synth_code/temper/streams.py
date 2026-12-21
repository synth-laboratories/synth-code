"""Typed live stream subscriptions with durable cursors, backpressure, health, and cleanup (SUB-637)."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .errors import (
    TEMPER_LIMITS,
    TemperStreamError,
    TemperValidationError,
    freeze_json_value,
    normalize_enum,
    thaw_json_value,
    validate_non_empty_text,
    validate_non_negative_int,
    validate_positive_int,
    validate_semantic_id,
    validate_timestamp_ms,
)

__all__ = [
    "BackpressurePolicy",
    "StreamCleanupReceipt",
    "StreamDeliveryReceipt",
    "StreamHealth",
    "StreamItem",
    "StreamSinkKind",
    "StreamSourceKind",
    "StreamSubscription",
    "StreamSubscriptionManager",
    "StreamSubscriptionSpec",
    "SubscriptionLifecycle",
]


class StreamSourceKind(StrEnum):
    """Typed live stream producer categories."""

    BUILD_STREAM = "build_stream"
    REVIEW_QUEUE = "review_queue"
    EVALUATION_STREAM = "evaluation_stream"
    JOURNAL_EVENTS = "journal_events"
    JOB_LOGS = "job_logs"
    MONITOR_FEED = "monitor_feed"


class StreamSinkKind(StrEnum):
    """Typed downstream consumer targets."""

    PANEL = "panel"
    AGENT = "agent"
    MACHINE = "machine"
    NOTIFICATION = "notification"


class StreamHealth(StrEnum):
    """Explicit health states for a live stream subscription."""

    LIVE = "live"
    STALE = "stale"
    OFFLINE = "offline"
    FAILED = "failed"


class BackpressurePolicy(StrEnum):
    """Bounded-buffer overflow handling strategy."""

    DROP_OLDEST = "drop_oldest"
    REJECT_NEW = "reject_new"
    COALESCE_LATEST = "coalesce_latest"


class SubscriptionLifecycle(StrEnum):
    """Control lifecycle of a stream subscription."""

    ACTIVE = "active"
    PAUSED = "paused"
    DISABLED = "disabled"
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class StreamSubscriptionSpec:
    """Declarative specification for a typed live stream subscription."""

    subscription_id: str
    label: str
    source_kind: StreamSourceKind
    source_id: str
    sink_kind: StreamSinkKind
    sink_target: str
    buffer_capacity: int = 64
    stale_after_ms: int = 15_000
    offline_after_ms: int = 60_000
    backpressure: BackpressurePolicy = BackpressurePolicy.DROP_OLDEST
    filter_kinds: tuple[str, ...] = ()
    owner_role: str = "owner"
    linked_panels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        clean_id = validate_semantic_id(self.subscription_id, "subscription_id")
        clean_label = validate_non_empty_text(
            self.label,
            "label",
            max_chars=TEMPER_LIMITS.label_chars_max,
        )
        clean_src_kind = normalize_enum(self.source_kind, StreamSourceKind, "source_kind")
        clean_src_id = validate_semantic_id(self.source_id, "source_id")
        clean_sink_kind = normalize_enum(self.sink_kind, StreamSinkKind, "sink_kind")
        clean_sink_target = validate_non_empty_text(
            self.sink_target,
            "sink_target",
            max_chars=TEMPER_LIMITS.label_chars_max,
        )
        clean_cap = validate_positive_int(
            self.buffer_capacity,
            "buffer_capacity",
            maximum=TEMPER_LIMITS.stream_buffer_capacity_max,
        )
        clean_stale = validate_positive_int(self.stale_after_ms, "stale_after_ms")
        if clean_stale < TEMPER_LIMITS.stream_stale_ms_min:
            raise TemperValidationError(
                "stale_after_too_small",
                "validation",
                f"stale_after_ms must be >= {TEMPER_LIMITS.stream_stale_ms_min}.",
            )
        clean_offline = validate_positive_int(self.offline_after_ms, "offline_after_ms")
        if clean_offline <= clean_stale:
            raise TemperValidationError(
                "offline_before_stale",
                "validation",
                f"offline_after_ms ({clean_offline}) must be > stale_after_ms ({clean_stale}).",
            )
        clean_bp = normalize_enum(self.backpressure, BackpressurePolicy, "backpressure")
        clean_filters = tuple(validate_semantic_id(f, "filter_kinds") for f in self.filter_kinds)
        clean_owner = validate_semantic_id(self.owner_role, "owner_role")
        clean_panels = tuple(validate_semantic_id(p, "linked_panels") for p in self.linked_panels)

        object.__setattr__(self, "subscription_id", clean_id)
        object.__setattr__(self, "label", clean_label)
        object.__setattr__(self, "source_kind", clean_src_kind)
        object.__setattr__(self, "source_id", clean_src_id)
        object.__setattr__(self, "sink_kind", clean_sink_kind)
        object.__setattr__(self, "sink_target", clean_sink_target)
        object.__setattr__(self, "buffer_capacity", clean_cap)
        object.__setattr__(self, "stale_after_ms", clean_stale)
        object.__setattr__(self, "offline_after_ms", clean_offline)
        object.__setattr__(self, "backpressure", clean_bp)
        object.__setattr__(self, "filter_kinds", clean_filters)
        object.__setattr__(self, "owner_role", clean_owner)
        object.__setattr__(self, "linked_panels", clean_panels)

    @property
    def target_summary(self) -> str:
        return f"{self.label} → {self.sink_target}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "subscription_id": self.subscription_id,
            "label": self.label,
            "source_kind": self.source_kind.value,
            "source_id": self.source_id,
            "sink_kind": self.sink_kind.value,
            "sink_target": self.sink_target,
            "buffer_capacity": self.buffer_capacity,
            "stale_after_ms": self.stale_after_ms,
            "offline_after_ms": self.offline_after_ms,
            "backpressure": self.backpressure.value,
            "filter_kinds": list(self.filter_kinds),
            "owner_role": self.owner_role,
            "linked_panels": list(self.linked_panels),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> StreamSubscriptionSpec:
        allowed = {
            "subscription_id",
            "label",
            "source_kind",
            "source_id",
            "sink_kind",
            "sink_target",
            "buffer_capacity",
            "stale_after_ms",
            "offline_after_ms",
            "backpressure",
            "filter_kinds",
            "owner_role",
            "linked_panels",
        }
        extra = sorted(set(raw.keys()) - allowed)
        if extra:
            raise TemperValidationError(
                "unknown_stream_spec_fields",
                "validation",
                f"StreamSubscriptionSpec received unknown fields: {extra}.",
            )
        return cls(
            subscription_id=raw["subscription_id"],
            label=raw["label"],
            source_kind=raw["source_kind"],
            source_id=raw["source_id"],
            sink_kind=raw["sink_kind"],
            sink_target=raw["sink_target"],
            buffer_capacity=raw.get("buffer_capacity", 64),
            stale_after_ms=raw.get("stale_after_ms", 15_000),
            offline_after_ms=raw.get("offline_after_ms", 60_000),
            backpressure=raw.get("backpressure", BackpressurePolicy.DROP_OLDEST),
            filter_kinds=tuple(raw.get("filter_kinds", ())),
            owner_role=raw.get("owner_role", "owner"),
            linked_panels=tuple(raw.get("linked_panels", ())),
        )


@dataclass(frozen=True, slots=True)
class StreamItem:
    """One sequenced item arriving from a live stream source."""

    cursor: int
    event_kind: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    timestamp_ms: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "cursor", validate_positive_int(self.cursor, "item.cursor"))
        object.__setattr__(
            self, "event_kind", validate_semantic_id(self.event_kind, "item.event_kind")
        )
        if not isinstance(self.payload, Mapping):
            raise TemperValidationError(
                "invalid_item_payload",
                "validation",
                "StreamItem.payload must be a mapping.",
            )
        object.__setattr__(
            self, "payload", freeze_json_value(self.payload, field_name="item.payload")
        )
        object.__setattr__(
            self, "timestamp_ms", validate_timestamp_ms(self.timestamp_ms, "item.timestamp_ms")
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cursor": self.cursor,
            "event_kind": self.event_kind,
            "payload": thaw_json_value(self.payload),
            "timestamp_ms": self.timestamp_ms,
        }


@dataclass(frozen=True, slots=True)
class StreamDeliveryReceipt:
    """Receipt describing how one published stream item was handled."""

    subscription_id: str
    cursor: int
    accepted: bool
    deduplicated: bool
    filtered: bool
    backpressure_applied: bool
    dropped_count: int
    buffered_depth: int
    health: StreamHealth
    reason: str


@dataclass(frozen=True, slots=True)
class StreamCleanupReceipt:
    """Receipt proving handle detachment and buffer cleanup on pause/disable/remove."""

    subscription_id: str
    prior_lifecycle: SubscriptionLifecycle
    new_lifecycle: SubscriptionLifecycle
    drained_items: int
    retained_cursor: int
    handle_detached: bool
    timestamp_ms: int
    reason: str


class StreamSubscription:
    """Live stream subscription runtime with durable cursor, bounded buffer, and health tracking."""

    def __init__(
        self,
        spec: StreamSubscriptionSpec,
        *,
        connected_at_ms: int,
        initial_cursor: int = 0,
    ) -> None:
        if not isinstance(spec, StreamSubscriptionSpec):
            raise TemperValidationError(
                "invalid_stream_spec",
                "validation",
                "Expected a StreamSubscriptionSpec instance.",
            )
        self._spec = spec
        self._lifecycle = SubscriptionLifecycle.ACTIVE
        self._health = StreamHealth.LIVE
        self._last_committed_cursor = validate_non_negative_int(initial_cursor, "initial_cursor")
        self._high_water_cursor = self._last_committed_cursor
        self._buffer: deque[StreamItem] = deque()
        self._last_activity_ms = validate_timestamp_ms(connected_at_ms, "connected_at_ms")
        self._dropped_total = 0
        self._backpressure_events = 0
        self._delivered_total = 0
        self._handle_attached = True
        self._failure_code: str | None = None
        self._failure_detail: str | None = None
        self._cleanup_history: list[StreamCleanupReceipt] = []

    @property
    def spec(self) -> StreamSubscriptionSpec:
        return self._spec

    @property
    def lifecycle(self) -> SubscriptionLifecycle:
        return self._lifecycle

    @property
    def health(self) -> StreamHealth:
        return self._health

    @property
    def last_committed_cursor(self) -> int:
        return self._last_committed_cursor

    @property
    def high_water_cursor(self) -> int:
        return self._high_water_cursor

    @property
    def buffered_count(self) -> int:
        return len(self._buffer)

    @property
    def dropped_total(self) -> int:
        return self._dropped_total

    @property
    def backpressure_events(self) -> int:
        return self._backpressure_events

    @property
    def delivered_total(self) -> int:
        return self._delivered_total

    @property
    def handle_attached(self) -> bool:
        return self._handle_attached

    @property
    def failure_code(self) -> str | None:
        return self._failure_code

    @property
    def failure_detail(self) -> str | None:
        return self._failure_detail

    @property
    def cleanup_history(self) -> tuple[StreamCleanupReceipt, ...]:
        return tuple(self._cleanup_history)

    def publish(self, item: StreamItem) -> StreamDeliveryReceipt:
        """Ingest one sequenced stream item with cursor dedup and bounded backpressure."""
        if not isinstance(item, StreamItem):
            raise TemperValidationError(
                "invalid_stream_item",
                "stream",
                "Expected a StreamItem instance.",
            )
        if self._lifecycle is not SubscriptionLifecycle.ACTIVE or not self._handle_attached:
            return StreamDeliveryReceipt(
                subscription_id=self._spec.subscription_id,
                cursor=item.cursor,
                accepted=False,
                deduplicated=False,
                filtered=False,
                backpressure_applied=False,
                dropped_count=0,
                buffered_depth=len(self._buffer),
                health=self._health,
                reason=f"subscription_{self._lifecycle.value}",
            )
        if self._health is StreamHealth.FAILED:
            return StreamDeliveryReceipt(
                subscription_id=self._spec.subscription_id,
                cursor=item.cursor,
                accepted=False,
                deduplicated=False,
                filtered=False,
                backpressure_applied=False,
                dropped_count=0,
                buffered_depth=len(self._buffer),
                health=self._health,
                reason=f"stream_failed:{self._failure_code or 'unknown'}",
            )
        if item.cursor <= self._high_water_cursor:
            return StreamDeliveryReceipt(
                subscription_id=self._spec.subscription_id,
                cursor=item.cursor,
                accepted=False,
                deduplicated=True,
                filtered=False,
                backpressure_applied=False,
                dropped_count=0,
                buffered_depth=len(self._buffer),
                health=self._health,
                reason="cursor_already_seen",
            )
        if self._spec.filter_kinds and item.event_kind not in self._spec.filter_kinds:
            self._high_water_cursor = item.cursor
            self._last_committed_cursor = max(self._last_committed_cursor, item.cursor)
            self._last_activity_ms = max(self._last_activity_ms, item.timestamp_ms)
            self._health = StreamHealth.LIVE
            return StreamDeliveryReceipt(
                subscription_id=self._spec.subscription_id,
                cursor=item.cursor,
                accepted=False,
                deduplicated=False,
                filtered=True,
                backpressure_applied=False,
                dropped_count=0,
                buffered_depth=len(self._buffer),
                health=self._health,
                reason="filtered_out",
            )

        dropped = 0
        backpressure_applied = False
        if len(self._buffer) >= self._spec.buffer_capacity:
            backpressure_applied = True
            self._backpressure_events += 1
            if self._spec.backpressure is BackpressurePolicy.REJECT_NEW:
                return StreamDeliveryReceipt(
                    subscription_id=self._spec.subscription_id,
                    cursor=item.cursor,
                    accepted=False,
                    deduplicated=False,
                    filtered=False,
                    backpressure_applied=True,
                    dropped_count=0,
                    buffered_depth=len(self._buffer),
                    health=self._health,
                    reason="backpressure_buffer_full",
                )
            if self._spec.backpressure is BackpressurePolicy.DROP_OLDEST:
                self._buffer.popleft()
                dropped = 1
                self._dropped_total += 1
            elif self._spec.backpressure is BackpressurePolicy.COALESCE_LATEST:
                self._buffer.pop()
                dropped = 1
                self._dropped_total += 1

        self._buffer.append(item)
        self._high_water_cursor = item.cursor
        self._last_activity_ms = max(self._last_activity_ms, item.timestamp_ms)
        self._health = StreamHealth.LIVE
        return StreamDeliveryReceipt(
            subscription_id=self._spec.subscription_id,
            cursor=item.cursor,
            accepted=True,
            deduplicated=False,
            filtered=False,
            backpressure_applied=backpressure_applied,
            dropped_count=dropped,
            buffered_depth=len(self._buffer),
            health=self._health,
            reason="coalesced" if (backpressure_applied and self._spec.backpressure is BackpressurePolicy.COALESCE_LATEST) else "buffered",
        )

    def drain(self, *, max_items: int | None = None, commit_cursor: bool = True) -> tuple[StreamItem, ...]:
        """Consume buffered items and optionally advance the durable committed cursor."""
        count = len(self._buffer) if max_items is None else min(len(self._buffer), validate_positive_int(max_items, "max_items"))
        items: list[StreamItem] = []
        for _ in range(count):
            items.append(self._buffer.popleft())
        if items:
            self._delivered_total += len(items)
            if commit_cursor:
                self._last_committed_cursor = max(self._last_committed_cursor, items[-1].cursor)
        return tuple(items)

    def commit_cursor(self, cursor: int) -> None:
        """Explicitly commit a durable cursor after downstream sink acknowledgement."""
        clean_cursor = validate_non_negative_int(cursor, "cursor")
        if clean_cursor < self._last_committed_cursor:
            raise TemperStreamError(
                "cursor_regression",
                "stream",
                f"Cannot regress durable cursor from {self._last_committed_cursor} to {clean_cursor}.",
            )
        self._last_committed_cursor = clean_cursor
        self._high_water_cursor = max(self._high_water_cursor, clean_cursor)

    def heartbeat(self, *, timestamp_ms: int) -> StreamHealth:
        """Record a source heartbeat without advancing the data cursor."""
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._lifecycle is SubscriptionLifecycle.ACTIVE and self._health is not StreamHealth.FAILED:
            self._last_activity_ms = max(self._last_activity_ms, clean_ts)
            self._health = StreamHealth.LIVE
        return self._health

    def evaluate_health(self, *, now_ms: int) -> StreamHealth:
        """Deterministically evaluate live/stale/offline/failed health at observed `now_ms`."""
        clean_now = validate_timestamp_ms(now_ms, "now_ms")
        if self._health is StreamHealth.FAILED:
            return StreamHealth.FAILED
        if self._lifecycle is not SubscriptionLifecycle.ACTIVE or not self._handle_attached:
            self._health = StreamHealth.OFFLINE
            return self._health
        elapsed = max(0, clean_now - self._last_activity_ms)
        if elapsed >= self._spec.offline_after_ms:
            self._health = StreamHealth.OFFLINE
        elif elapsed >= self._spec.stale_after_ms:
            self._health = StreamHealth.STALE
        else:
            self._health = StreamHealth.LIVE
        return self._health

    def mark_offline(self, *, timestamp_ms: int) -> StreamHealth:
        validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._health is not StreamHealth.FAILED:
            self._health = StreamHealth.OFFLINE
        return self._health

    def mark_failed(self, *, error_code: str, detail: str, timestamp_ms: int) -> StreamHealth:
        clean_code = validate_semantic_id(error_code, "error_code")
        clean_detail = validate_non_empty_text(detail, "detail")
        self._last_activity_ms = max(
            self._last_activity_ms, validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        )
        self._failure_code = clean_code
        self._failure_detail = clean_detail
        self._health = StreamHealth.FAILED
        return self._health

    def _cleanup(
        self,
        *,
        new_lifecycle: SubscriptionLifecycle,
        reason: str,
        timestamp_ms: int,
    ) -> StreamCleanupReceipt:
        clean_reason = validate_non_empty_text(reason, "cleanup.reason")
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        prior = self._lifecycle
        drained = len(self._buffer)
        self._buffer.clear()
        self._high_water_cursor = self._last_committed_cursor
        self._handle_attached = False
        self._lifecycle = new_lifecycle
        if self._health is not StreamHealth.FAILED:
            self._health = StreamHealth.OFFLINE
        receipt = StreamCleanupReceipt(
            subscription_id=self._spec.subscription_id,
            prior_lifecycle=prior,
            new_lifecycle=new_lifecycle,
            drained_items=drained,
            retained_cursor=self._last_committed_cursor,
            handle_detached=True,
            timestamp_ms=clean_ts,
            reason=clean_reason,
        )
        self._cleanup_history.append(receipt)
        return receipt

    def pause(self, *, reason: str = "owner_paused", timestamp_ms: int) -> StreamCleanupReceipt:
        return self._cleanup(
            new_lifecycle=SubscriptionLifecycle.PAUSED,
            reason=reason,
            timestamp_ms=timestamp_ms,
        )

    def disable(self, *, reason: str = "owner_disabled", timestamp_ms: int) -> StreamCleanupReceipt:
        return self._cleanup(
            new_lifecycle=SubscriptionLifecycle.DISABLED,
            reason=reason,
            timestamp_ms=timestamp_ms,
        )

    def remove(self, *, reason: str = "owner_removed", timestamp_ms: int) -> StreamCleanupReceipt:
        return self._cleanup(
            new_lifecycle=SubscriptionLifecycle.REMOVED,
            reason=reason,
            timestamp_ms=timestamp_ms,
        )

    def resume(self, *, timestamp_ms: int) -> None:
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._lifecycle not in {SubscriptionLifecycle.PAUSED, SubscriptionLifecycle.DISABLED}:
            raise TemperStreamError(
                "cannot_resume_stream",
                "stream",
                f"Cannot resume stream {self._spec.subscription_id!r} from lifecycle {self._lifecycle.value!r}.",
            )
        self._lifecycle = SubscriptionLifecycle.ACTIVE
        self._handle_attached = True
        self._failure_code = None
        self._failure_detail = None
        self._last_activity_ms = clean_ts
        self._high_water_cursor = self._last_committed_cursor
        self._health = StreamHealth.LIVE

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self._spec.to_dict(),
            "lifecycle": self._lifecycle.value,
            "health": self._health.value,
            "last_committed_cursor": self._last_committed_cursor,
            "last_activity_ms": self._last_activity_ms,
            "dropped_total": self._dropped_total,
            "backpressure_events": self._backpressure_events,
            "delivered_total": self._delivered_total,
            "handle_attached": self._handle_attached,
            "failure_code": self._failure_code,
            "failure_detail": self._failure_detail,
        }


class StreamSubscriptionManager:
    """Registry managing live stream subscriptions and automatic resource cleanup."""

    def __init__(self) -> None:
        self._subscriptions: dict[str, StreamSubscription] = {}
        self._cleanup_receipts: list[StreamCleanupReceipt] = []

    def subscribe(
        self,
        spec: StreamSubscriptionSpec,
        *,
        connected_at_ms: int,
        initial_cursor: int = 0,
    ) -> StreamSubscription:
        if spec.subscription_id in self._subscriptions:
            raise TemperStreamError(
                "duplicate_subscription",
                "stream",
                f"Subscription {spec.subscription_id!r} already exists.",
            )
        sub = StreamSubscription(
            spec,
            connected_at_ms=connected_at_ms,
            initial_cursor=initial_cursor,
        )
        self._subscriptions[spec.subscription_id] = sub
        return sub

    def get(self, subscription_id: str) -> StreamSubscription:
        sub = self._subscriptions.get(subscription_id)
        if sub is None:
            raise TemperStreamError(
                "subscription_not_found",
                "stream",
                f"Stream subscription {subscription_id!r} was not found.",
            )
        return sub

    def all_subscriptions(self) -> tuple[StreamSubscription, ...]:
        return tuple(self._subscriptions.values())

    def pause(self, subscription_id: str, *, reason: str = "owner_paused", timestamp_ms: int) -> StreamCleanupReceipt:
        receipt = self.get(subscription_id).pause(reason=reason, timestamp_ms=timestamp_ms)
        self._cleanup_receipts.append(receipt)
        return receipt

    def disable(self, subscription_id: str, *, reason: str = "owner_disabled", timestamp_ms: int) -> StreamCleanupReceipt:
        receipt = self.get(subscription_id).disable(reason=reason, timestamp_ms=timestamp_ms)
        self._cleanup_receipts.append(receipt)
        return receipt

    def remove(self, subscription_id: str, *, reason: str = "owner_removed", timestamp_ms: int) -> StreamCleanupReceipt:
        sub = self.get(subscription_id)
        receipt = sub.remove(reason=reason, timestamp_ms=timestamp_ms)
        del self._subscriptions[subscription_id]
        self._cleanup_receipts.append(receipt)
        return receipt

    def evaluate_all_health(self, *, now_ms: int) -> dict[str, StreamHealth]:
        return {
            sub_id: sub.evaluate_health(now_ms=now_ms)
            for sub_id, sub in self._subscriptions.items()
        }

    @property
    def cleanup_receipts(self) -> tuple[StreamCleanupReceipt, ...]:
        return tuple(self._cleanup_receipts)
