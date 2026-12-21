"""Bounded replay-resistant trigger routing, filters, and live grant/budget authority."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .events import EventIngestResult, PlatformEvent, PlatformEventKind

__all__ = (
    "FilterClause",
    "FilterOp",
    "RuntimeGrantAuthority",
    "TriggerRouter",
    "TriggerRule",
    "WakeDisposition",
    "WakeReason",
    "WakeReceipt",
)


class FilterOp(StrEnum):
    """Declarative payload filter operators for trigger rules."""

    EQ = "eq"
    NEQ = "neq"
    IN = "in"
    GTE = "gte"
    LTE = "lte"
    GT = "gt"
    LT = "lt"
    EXISTS = "exists"


class WakeDisposition(StrEnum):
    """Auditable outcome of evaluating a trigger rule against an event."""

    ACCEPTED = "accepted"
    SKIPPED = "skipped"
    REFUSED = "refused"
    FAILED = "failed"


class WakeReason(StrEnum):
    """Exact reason code accompanying every WakeReceipt."""

    MATCHED = "matched"
    DUPLICATE_EVENT = "duplicate_event"
    ALREADY_DISPATCHED = "already_dispatched"
    KIND_MISMATCH = "kind_mismatch"
    SOURCE_MISMATCH = "source_mismatch"
    ROLE_INELIGIBLE = "role_ineligible"
    FILTER_MISMATCH = "filter_mismatch"
    GAP_SUPPRESSED = "gap_suppressed"
    OUT_OF_ORDER_SUPPRESSED = "out_of_order_suppressed"
    MISMATCH_SUPPRESSED = "mismatch_suppressed"
    ALREADY_REPORTED = "already_reported"
    COOLDOWN_ACTIVE = "cooldown_active"
    CONCURRENCY_LIMIT = "concurrency_limit"
    RECURSION_LIMIT = "recursion_limit"
    CANCELLED = "cancelled"
    GRANT_REVOKED = "grant_revoked"
    BUDGET_EXCEEDED = "budget_exceeded"
    DELIVERY_ERROR = "delivery_error"


def _req_nonempty(value: object, name: str) -> str:
    from .events import EventError

    if type(value) is not str or not value.strip() or "\x00" in value:
        raise EventError(f"invalid_{name}", f"{name} must be a non-empty string.")
    return value.strip()


def _req_nonneg_int(value: object, name: str) -> int:
    from .events import EventError

    if type(value) is not int or value < 0:
        raise EventError(f"invalid_{name}", f"{name} must be a non-negative integer.")
    return value


def _req_finite(value: object, name: str) -> float:
    from .events import EventError

    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise EventError(f"invalid_{name}", f"{name} must be a finite number.")
    return float(value)


@dataclass(frozen=True, slots=True)
class FilterClause:
    """Declarative payload filter evaluated before admitting a trigger wake."""

    field_path: str
    op: FilterOp
    expected: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "field_path", _req_nonempty(self.field_path, "field_path"))
        object.__setattr__(self, "op", self.op if isinstance(self.op, FilterOp) else FilterOp(str(self.op)))

    def matches(self, payload: Mapping[str, Any]) -> bool:
        current: Any = payload
        found = True
        for part in self.field_path.split("."):
            if isinstance(current, Mapping) and part in current:
                current = current[part]
            else:
                found = False
                current = None
                break

        if self.op is FilterOp.EXISTS:
            return found is bool(self.expected if self.expected is not None else True)
        if not found:
            return False
        if self.op is FilterOp.EQ:
            return current == self.expected
        if self.op is FilterOp.NEQ:
            return current != self.expected
        if self.op is FilterOp.IN:
            return current in self.expected
        if type(current) not in (int, float) or type(self.expected) not in (int, float):
            return False
        if self.op is FilterOp.GTE:
            return float(current) >= float(self.expected)
        if self.op is FilterOp.LTE:
            return float(current) <= float(self.expected)
        if self.op is FilterOp.GT:
            return float(current) > float(self.expected)
        if self.op is FilterOp.LT:
            return float(current) < float(self.expected)
        return False


@dataclass(frozen=True, slots=True)
class TriggerRule:
    """Bounded declarative trigger rule governing role wakes."""

    rule_id: str
    target_role: str
    event_kinds: tuple[PlatformEventKind, ...]
    eligible_roles: frozenset[str]
    filters: tuple[FilterClause, ...] = ()
    allowed_source_ids: frozenset[str] = frozenset()
    max_concurrency: int = 1
    cooldown_seconds: float = 0.0
    max_recursion_depth: int = 2
    required_grants: frozenset[str] = frozenset()
    estimated_cost_usd_micros: int = 0
    suppress_on_gap: bool = True
    suppress_on_mismatch: bool = True
    suppress_if_reported_by_core: bool = False

    def __post_init__(self) -> None:
        from .events import EventError, PlatformEventKind

        object.__setattr__(self, "rule_id", _req_nonempty(self.rule_id, "rule_id"))
        object.__setattr__(self, "target_role", _req_nonempty(self.target_role, "target_role"))
        kinds = tuple(
            k if isinstance(k, PlatformEventKind) else PlatformEventKind(str(k)) for k in self.event_kinds
        )
        if not kinds:
            raise EventError("empty_event_kinds", "TriggerRule requires at least one event kind.")
        object.__setattr__(self, "event_kinds", kinds)
        object.__setattr__(self, "eligible_roles", frozenset(self.eligible_roles))
        object.__setattr__(self, "filters", tuple(self.filters))
        object.__setattr__(self, "allowed_source_ids", frozenset(self.allowed_source_ids))
        if type(self.max_concurrency) is not int or self.max_concurrency < 1:
            raise EventError("invalid_max_concurrency", "max_concurrency must be >= 1.")
        cd = _req_finite(self.cooldown_seconds, "cooldown_seconds")
        if cd < 0.0:
            raise EventError("invalid_cooldown_seconds", "cooldown_seconds must be >= 0.")
        object.__setattr__(self, "cooldown_seconds", cd)
        object.__setattr__(self, "max_recursion_depth", _req_nonneg_int(self.max_recursion_depth, "max_recursion_depth"))
        object.__setattr__(self, "required_grants", frozenset(self.required_grants))
        object.__setattr__(
            self, "estimated_cost_usd_micros", _req_nonneg_int(self.estimated_cost_usd_micros, "estimated_cost_usd_micros")
        )


@dataclass(frozen=True, slots=True)
class WakeReceipt:
    """Explicit auditable disposition for every evaluated trigger rule."""

    wake_id: str
    rule_id: str
    target_role: str
    event_dedup_key: str
    event_seq: int
    event_cursor: str
    disposition: WakeDisposition
    reason: WakeReason
    detail: str
    recursion_depth: int
    cost_charged_usd_micros: int | None
    delivered_at: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "wake_id": self.wake_id,
            "rule_id": self.rule_id,
            "target_role": self.target_role,
            "event_dedup_key": self.event_dedup_key,
            "event_seq": self.event_seq,
            "event_cursor": self.event_cursor,
            "disposition": self.disposition.value,
            "reason": self.reason.value,
            "detail": self.detail,
            "recursion_depth": self.recursion_depth,
            "cost_charged_usd_micros": self.cost_charged_usd_micros,
            "delivered_at": self.delivered_at,
        }


class RuntimeGrantAuthority:
    """Live runtime grant and budget authority re-checked on every trigger delivery."""

    def __init__(
        self,
        *,
        grants_by_role: Mapping[str, frozenset[str] | set[str]] | None = None,
        budget_limit_usd_micros: int = 10_000_000,
    ) -> None:
        self._grants: dict[str, set[str]] = {
            role: set(grants) for role, grants in (grants_by_role or {}).items()
        }
        self._budget_limit_usd_micros = _req_nonneg_int(budget_limit_usd_micros, "budget_limit_usd_micros")
        self._spent_usd_micros = 0
        self._cancelled_rules: set[str] = set()
        self._cancelled_sessions: set[str] = set()

    @property
    def spent_usd_micros(self) -> int:
        return self._spent_usd_micros

    @property
    def remaining_usd_micros(self) -> int:
        return max(0, self._budget_limit_usd_micros - self._spent_usd_micros)

    def grant(self, role: str, capability: str) -> None:
        self._grants.setdefault(role, set()).add(capability)

    def revoke(self, role: str, capability: str) -> None:
        self._grants.setdefault(role, set()).discard(capability)

    def cancel_rule(self, rule_id: str) -> None:
        self._cancelled_rules.add(rule_id)

    def cancel_session(self, session_id: str) -> None:
        self._cancelled_sessions.add(session_id)

    def is_cancelled(self, *, rule_id: str, session_id: str) -> bool:
        return rule_id in self._cancelled_rules or session_id in self._cancelled_sessions

    def check_grants(self, role: str, required: frozenset[str]) -> tuple[bool, tuple[str, ...]]:
        missing = tuple(sorted(required - self._grants.get(role, set())))
        return (len(missing) == 0, missing)

    def try_charge(self, cost_usd_micros: int) -> bool:
        amount = _req_nonneg_int(cost_usd_micros, "cost_usd_micros")
        if self._spent_usd_micros + amount > self._budget_limit_usd_micros:
            return False
        self._spent_usd_micros += amount
        return True


class TriggerRouter:
    """Bounded replay-resistant trigger router with crash-after-dispatch protection."""

    def __init__(
        self,
        *,
        authority: RuntimeGrantAuthority,
        rules: Sequence[TriggerRule] = (),
        deliver: Callable[[TriggerRule, PlatformEvent, str], None] | None = None,
    ) -> None:
        from .events import EventJournal

        self._authority = authority
        self._rules: dict[str, TriggerRule] = {}
        for rule in rules:
            self.register_rule(rule)
        self._deliver = deliver
        self._journal = EventJournal()
        self._dispatched_fences: dict[tuple[str, str], str] = {}
        self._in_flight_by_rule: dict[str, set[str]] = {}
        self._last_wake_ts_by_rule: dict[str, float] = {}
        self._receipts: list[WakeReceipt] = []
        self._reported_failure_ids: set[str] = set()

    @property
    def journal(self) -> Any:
        return self._journal

    @property
    def receipts(self) -> tuple[WakeReceipt, ...]:
        return tuple(self._receipts)

    def register_rule(self, rule: TriggerRule) -> None:
        from .events import EventError

        if rule.rule_id in self._rules:
            raise EventError("duplicate_rule_id", f"TriggerRule {rule.rule_id!r} already registered.")
        self._rules[rule.rule_id] = rule

    def mark_wake_complete(self, rule_id: str, wake_id: str) -> None:
        slots = self._in_flight_by_rule.get(rule_id)
        if slots is not None:
            slots.discard(wake_id)

    def export_durable_state(self) -> dict[str, Any]:
        return {
            "dispatched_fences": [
                {"rule_id": r, "dedup_key": d, "wake_id": w}
                for (r, d), w in sorted(self._dispatched_fences.items())
            ],
            "last_wake_ts_by_rule": dict(sorted(self._last_wake_ts_by_rule.items())),
            "reported_failure_ids": sorted(self._reported_failure_ids),
        }

    def restore_durable_state(self, state: Mapping[str, Any]) -> None:
        self._dispatched_fences.clear()
        for entry in state.get("dispatched_fences", ()):
            self._dispatched_fences[(str(entry["rule_id"]), str(entry["dedup_key"]))] = str(entry["wake_id"])
        self._last_wake_ts_by_rule = {
            str(k): float(v) for k, v in state.get("last_wake_ts_by_rule", {}).items()
        }
        self._reported_failure_ids = {str(x) for x in state.get("reported_failure_ids", ())}

    def route_event(
        self,
        event: PlatformEvent,
        *,
        now: float,
        simulate_crash_after_dispatch: bool = False,
    ) -> tuple[WakeReceipt, ...]:
        from .events import PlatformEventKind

        now_ts = _req_finite(now, "now")
        ingest = self._journal.append(event)

        if (
            event.kind is PlatformEventKind.AGENT_MESSAGE
            and event.provenance.actor_role == "core"
            and isinstance(event.payload.get("reported_failure_id"), str)
        ):
            self._reported_failure_ids.add(str(event.payload["reported_failure_id"]))

        batch: list[WakeReceipt] = []
        for rule in self._rules.values():
            receipt = self._evaluate_rule(
                rule, event, ingest, now_ts=now_ts, simulate_crash_after_dispatch=simulate_crash_after_dispatch
            )
            self._receipts.append(receipt)
            batch.append(receipt)
        return tuple(batch)

    def _evaluate_rule(
        self,
        rule: TriggerRule,
        event: PlatformEvent,
        ingest: EventIngestResult,
        *,
        now_ts: float,
        simulate_crash_after_dispatch: bool,
    ) -> WakeReceipt:
        from .events import IngestStatus

        wake_id = f"wake:{rule.rule_id}:{event.dedup_key}"
        fence_key = (rule.rule_id, event.dedup_key)

        def _rec(
            disposition: WakeDisposition,
            reason: WakeReason,
            detail: str,
            *,
            cost: int | None = None,
            delivered_at: float | None = None,
        ) -> WakeReceipt:
            return WakeReceipt(
                wake_id=wake_id,
                rule_id=rule.rule_id,
                target_role=rule.target_role,
                event_dedup_key=event.dedup_key,
                event_seq=event.seq,
                event_cursor=event.cursor,
                disposition=disposition,
                reason=reason,
                detail=detail,
                recursion_depth=event.provenance.recursion_depth,
                cost_charged_usd_micros=cost,
                delivered_at=delivered_at,
            )

        if event.kind not in rule.event_kinds:
            return _rec(WakeDisposition.SKIPPED, WakeReason.KIND_MISMATCH, f"kind {event.kind.value!r} unsubscribed")
        if rule.allowed_source_ids and event.source_id not in rule.allowed_source_ids:
            return _rec(WakeDisposition.SKIPPED, WakeReason.SOURCE_MISMATCH, f"source {event.source_id!r} disallowed")
        if fence_key in self._dispatched_fences:
            return _rec(WakeDisposition.SKIPPED, WakeReason.ALREADY_DISPATCHED, f"fence persisted for {fence_key}")
        if ingest.status is IngestStatus.DUPLICATE:
            return _rec(WakeDisposition.SKIPPED, WakeReason.DUPLICATE_EVENT, f"duplicate {event.dedup_key!r}")
        if ingest.status is IngestStatus.OUT_OF_ORDER:
            return _rec(WakeDisposition.SKIPPED, WakeReason.OUT_OF_ORDER_SUPPRESSED, f"seq {event.seq} < {ingest.expected_seq}")
        if ingest.status is IngestStatus.GAP_DETECTED and rule.suppress_on_gap:
            return _rec(WakeDisposition.SKIPPED, WakeReason.GAP_SUPPRESSED, f"gap {ingest.gap_range} suppressed wake")
        if rule.target_role not in rule.eligible_roles:
            return _rec(WakeDisposition.REFUSED, WakeReason.ROLE_INELIGIBLE, f"role {rule.target_role!r} ineligible")
        if rule.suppress_on_mismatch and event.payload.get("cohort_compatible") is False:
            return _rec(WakeDisposition.SKIPPED, WakeReason.MISMATCH_SUPPRESSED, "cohort_compatible is False")
        if rule.suppress_if_reported_by_core:
            failure_id = event.payload.get("failure_id")
            if event.payload.get("reported_by_core") is True or (
                isinstance(failure_id, str) and failure_id in self._reported_failure_ids
            ):
                return _rec(WakeDisposition.SKIPPED, WakeReason.ALREADY_REPORTED, f"failure {failure_id!r} reported by Core")
        for clause in rule.filters:
            if not clause.matches(event.payload):
                return _rec(WakeDisposition.SKIPPED, WakeReason.FILTER_MISMATCH, f"filter {clause.field_path} failed")
        if self._authority.is_cancelled(rule_id=rule.rule_id, session_id=event.provenance.session_id):
            return _rec(WakeDisposition.REFUSED, WakeReason.CANCELLED, "rule or session cancelled")
        if event.provenance.recursion_depth > rule.max_recursion_depth:
            return _rec(WakeDisposition.REFUSED, WakeReason.RECURSION_LIMIT, f"depth {event.provenance.recursion_depth} > {rule.max_recursion_depth}")
        if len(self._in_flight_by_rule.get(rule.rule_id, set())) >= rule.max_concurrency:
            return _rec(WakeDisposition.SKIPPED, WakeReason.CONCURRENCY_LIMIT, f"max_concurrency={rule.max_concurrency}")
        last_ts = self._last_wake_ts_by_rule.get(rule.rule_id)
        if last_ts is not None and rule.cooldown_seconds > 0.0 and (now_ts - last_ts) < rule.cooldown_seconds:
            return _rec(WakeDisposition.SKIPPED, WakeReason.COOLDOWN_ACTIVE, f"cooldown {rule.cooldown_seconds}s active")

        grants_ok, missing = self._authority.check_grants(rule.target_role, rule.required_grants)
        if not grants_ok:
            return _rec(WakeDisposition.REFUSED, WakeReason.GRANT_REVOKED, f"missing grants: {list(missing)}")
        if not self._authority.try_charge(rule.estimated_cost_usd_micros):
            return _rec(WakeDisposition.REFUSED, WakeReason.BUDGET_EXCEEDED, "budget limit exceeded")

        self._dispatched_fences[fence_key] = wake_id
        self._last_wake_ts_by_rule[rule.rule_id] = now_ts
        self._in_flight_by_rule.setdefault(rule.rule_id, set()).add(wake_id)

        try:
            if self._deliver is not None:
                self._deliver(rule, event, wake_id)
        except Exception as exc:
            self._in_flight_by_rule[rule.rule_id].discard(wake_id)
            return _rec(
                WakeDisposition.FAILED,
                WakeReason.DELIVERY_ERROR,
                f"delivery callback failed: {type(exc).__name__}: {exc}",
                cost=rule.estimated_cost_usd_micros,
                delivered_at=now_ts,
            )

        if simulate_crash_after_dispatch:
            raise RuntimeError(f"simulated_crash_after_dispatch:{wake_id}")

        return _rec(
            WakeDisposition.ACCEPTED,
            WakeReason.MATCHED,
            f"woke {rule.target_role!r} for {event.kind.value}",
            cost=rule.estimated_cost_usd_micros,
            delivered_at=now_ts,
        )
