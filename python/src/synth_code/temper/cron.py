"""Cron schedule parsing, 'Due <time>' formatting, and missed-wake coalescing (SUB-639)."""

from __future__ import annotations

import calendar
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import (
    TEMPER_LIMITS,
    TemperScheduleError,
    TemperValidationError,
    ensure_utc_datetime,
    validate_non_empty_text,
    validate_non_negative_int,
    validate_semantic_id,
    validate_timestamp_ms,
)
from .machine import ActionSpec

__all__ = [
    "CronSchedule",
    "CronScheduler",
    "CronWakeReceipt",
    "CronWakeSpec",
    "format_due_badge",
]

_CRON_ALIASES: Final[dict[str, str]] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


def _parse_cron_field(
    raw: str,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
    allow_seven_as_zero: bool = False,
) -> tuple[frozenset[int], bool]:
    """Parse one 5-field cron component into a sorted set of integers and wildcard flag."""
    token = raw.strip()
    if not token:
        raise TemperScheduleError(
            "invalid_cron_expression", "cron", f"Cron field {field_name!r} is empty."
        )
    is_wildcard = token == "*"
    values: set[int] = set()
    for part in token.split(","):
        part = part.strip()
        if not part:
            raise TemperScheduleError(
                "invalid_cron_expression",
                "cron",
                f"Empty list element in cron field {field_name!r}.",
            )
        step = 1
        base = part
        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[1].isdigit():
                raise TemperScheduleError(
                    "invalid_cron_expression",
                    "cron",
                    f"Malformed step in cron field {field_name!r}: {part!r}.",
                )
            base, step_raw = pieces
            step = int(step_raw)
            if step <= 0:
                raise TemperScheduleError(
                    "invalid_cron_expression",
                    "cron",
                    f"Step must be >= 1 in cron field {field_name!r}: {part!r}.",
                )
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise TemperScheduleError(
                    "invalid_cron_expression",
                    "cron",
                    f"Malformed range in cron field {field_name!r}: {part!r}.",
                )
            start, end = int(bounds[0]), int(bounds[1])
            if start > end:
                raise TemperScheduleError(
                    "invalid_cron_expression",
                    "cron",
                    f"Inverted range {start}-{end} in cron field {field_name!r}.",
                )
        else:
            if not base.isdigit():
                raise TemperScheduleError(
                    "invalid_cron_expression",
                    "cron",
                    f"Invalid value {part!r} in cron field {field_name!r}.",
                )
            start = end = int(base)

        upper_allowed = maximum + (1 if allow_seven_as_zero else 0)
        if start < minimum or end > upper_allowed:
            raise TemperScheduleError(
                "invalid_cron_expression",
                "cron",
                f"Value {part!r} out of range [{minimum}, {upper_allowed}] for {field_name!r}.",
            )
        for v in range(start, end + 1, step):
            values.add(0 if (allow_seven_as_zero and v == 7) else v)

    if not values:
        raise TemperScheduleError(
            "invalid_cron_expression", "cron", f"Cron field {field_name!r} matched no values."
        )
    return frozenset(values), is_wildcard


def _resolve_timezone(name: str) -> ZoneInfo:
    clean = validate_semantic_id(name, "timezone_name")
    try:
        return ZoneInfo(clean)
    except ZoneInfoNotFoundError as exc:
        raise TemperScheduleError(
            "invalid_timezone", "cron", f"Unknown IANA timezone {clean!r}."
        ) from exc


def format_due_badge(due: datetime | int, *, timezone_name: str = "UTC") -> str:
    """Format a committed wake timestamp as a concise badge such as 'Due 9 AM' or 'Due 9:30 PM'."""
    tz = _resolve_timezone(timezone_name)
    local_dt = ensure_utc_datetime(due).astimezone(tz)
    hour24 = local_dt.hour
    minute = local_dt.minute
    meridiem = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12 or 12
    if minute == 0:
        return f"Due {hour12} {meridiem}"
    return f"Due {hour12}:{minute:02d} {meridiem}"


@dataclass(frozen=True, slots=True)
class CronSchedule:
    """Deterministic 5-field cron schedule with timezone-aware evaluation."""

    expression: str
    timezone_name: str = "UTC"
    minutes: frozenset[int] = field(init=False)
    hours: frozenset[int] = field(init=False)
    days_of_month: frozenset[int] = field(init=False)
    months: frozenset[int] = field(init=False)
    days_of_week: frozenset[int] = field(init=False)
    dom_wildcard: bool = field(init=False)
    dow_wildcard: bool = field(init=False)

    def __post_init__(self) -> None:
        raw_expr = validate_non_empty_text(self.expression, "cron.expression")
        _resolve_timezone(self.timezone_name)
        expanded = _CRON_ALIASES.get(raw_expr.lower(), raw_expr)
        fields = expanded.split()
        if len(fields) != 5:
            raise TemperScheduleError(
                "invalid_cron_expression",
                "cron",
                f"Cron expression must have 5 fields (got {len(fields)}): {raw_expr!r}.",
            )
        minutes, _ = _parse_cron_field(fields[0], field_name="minute", minimum=0, maximum=59)
        hours, _ = _parse_cron_field(fields[1], field_name="hour", minimum=0, maximum=23)
        dom, dom_wc = _parse_cron_field(fields[2], field_name="day_of_month", minimum=1, maximum=31)
        months, _ = _parse_cron_field(fields[3], field_name="month", minimum=1, maximum=12)
        dow, dow_wc = _parse_cron_field(
            fields[4],
            field_name="day_of_week",
            minimum=0,
            maximum=6,
            allow_seven_as_zero=True,
        )
        if not dom_wc:
            max_days = max(calendar.monthrange(2024, m)[1] for m in months)
            if min(dom) > max_days:
                raise TemperScheduleError(
                    "cron_impossible_date",
                    "cron",
                    f"Cron expression {raw_expr!r} specifies an impossible calendar day for months {sorted(months)}.",
                )
        object.__setattr__(self, "expression", raw_expr)
        object.__setattr__(self, "minutes", minutes)
        object.__setattr__(self, "hours", hours)
        object.__setattr__(self, "days_of_month", dom)
        object.__setattr__(self, "months", months)
        object.__setattr__(self, "days_of_week", dow)
        object.__setattr__(self, "dom_wildcard", dom_wc)
        object.__setattr__(self, "dow_wildcard", dow_wc)

    def _day_matches(self, candidate: datetime) -> bool:
        cron_dow = (candidate.weekday() + 1) % 7
        dom_match = candidate.day in self.days_of_month
        dow_match = cron_dow in self.days_of_week
        if self.dom_wildcard and self.dow_wildcard:
            return True
        if self.dom_wildcard:
            return dow_match
        if self.dow_wildcard:
            return dom_match
        return dom_match or dow_match

    def next_fire_after(self, after: datetime | int) -> datetime:
        """Compute the next committed wake timestamp strictly after `after` (UTC)."""
        tz = _resolve_timezone(self.timezone_name)
        base_local = ensure_utc_datetime(after).astimezone(tz)
        candidate = base_local.replace(second=0, microsecond=0) + timedelta(minutes=1)
        max_year = candidate.year + TEMPER_LIMITS.cron_search_years_max
        sorted_hours = sorted(self.hours)
        sorted_minutes = sorted(self.minutes)

        while candidate.year <= max_year:
            if candidate.month not in self.months:
                next_months = [m for m in sorted(self.months) if m > candidate.month]
                if next_months:
                    candidate = candidate.replace(
                        month=next_months[0], day=1, hour=sorted_hours[0], minute=sorted_minutes[0]
                    )
                else:
                    candidate = candidate.replace(
                        year=candidate.year + 1,
                        month=min(self.months),
                        day=1,
                        hour=sorted_hours[0],
                        minute=sorted_minutes[0],
                    )
                continue

            if not self._day_matches(candidate):
                next_day = candidate + timedelta(days=1)
                candidate = next_day.replace(hour=sorted_hours[0], minute=sorted_minutes[0])
                continue

            if candidate.hour not in self.hours:
                next_hours = [h for h in sorted_hours if h > candidate.hour]
                if next_hours:
                    candidate = candidate.replace(hour=next_hours[0], minute=sorted_minutes[0])
                else:
                    next_day = candidate + timedelta(days=1)
                    candidate = next_day.replace(hour=sorted_hours[0], minute=sorted_minutes[0])
                continue

            if candidate.minute not in self.minutes:
                next_mins = [m for m in sorted_minutes if m > candidate.minute]
                if next_mins:
                    candidate = candidate.replace(minute=next_mins[0])
                else:
                    next_hour = candidate + timedelta(hours=1)
                    candidate = next_hour.replace(minute=sorted_minutes[0])
                continue

            return candidate.astimezone(UTC)

        raise TemperScheduleError(
            "cron_no_matching_date",
            "cron",
            f"Cron expression {self.expression!r} has no matching wake within {TEMPER_LIMITS.cron_search_years_max} years.",
        )

    def next_fire_ms_after(self, after_ms: int) -> int:
        due = self.next_fire_after(after_ms)
        return int(due.timestamp() * 1000)

    def format_due(self, due: datetime | int) -> str:
        return format_due_badge(due, timezone_name=self.timezone_name)


@dataclass(frozen=True, slots=True)
class CronWakeSpec:
    """Declarative cron wake registration."""

    automation_id: str
    label: str
    schedule: CronSchedule
    action: ActionSpec
    target_summary: str = ""
    owner_role: str = "owner"
    linked_panels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "automation_id", validate_semantic_id(self.automation_id, "automation_id")
        )
        object.__setattr__(
            self,
            "label",
            validate_non_empty_text(self.label, "label", max_chars=TEMPER_LIMITS.label_chars_max),
        )
        if not isinstance(self.schedule, CronSchedule):
            raise TemperValidationError(
                "invalid_schedule", "validation", "schedule must be a CronSchedule."
            )
        if not isinstance(self.action, ActionSpec):
            raise TemperValidationError(
                "invalid_action", "validation", "action must be an ActionSpec."
            )
        object.__setattr__(
            self,
            "target_summary",
            validate_non_empty_text(self.target_summary, "target_summary", allow_empty=True),
        )
        object.__setattr__(self, "owner_role", validate_semantic_id(self.owner_role, "owner_role"))
        object.__setattr__(
            self,
            "linked_panels",
            tuple(validate_semantic_id(p, "linked_panels") for p in self.linked_panels),
        )


@dataclass(frozen=True, slots=True)
class CronWakeReceipt:
    """Receipt emitted when a cron wake fires (coalescing any missed slots without bursts)."""

    automation_id: str
    dedupe_key: str
    scheduled_for_ms: int
    observed_at_ms: int
    next_committed_wake_ms: int
    coalesced_missed_count: int
    action: ActionSpec
    due_badge: str


class _CronEntry:
    __slots__ = (
        "spec",
        "next_committed_wake_ms",
        "last_fired_wake_ms",
        "paused",
        "coalesced_total",
        "fire_count",
        "history",
    )

    def __init__(self, spec: CronWakeSpec, *, next_committed_wake_ms: int) -> None:
        self.spec = spec
        self.next_committed_wake_ms = next_committed_wake_ms
        self.last_fired_wake_ms: int | None = None
        self.paused = False
        self.coalesced_total = 0
        self.fire_count = 0
        self.history: list[CronWakeReceipt] = []


class CronScheduler:
    """Deterministic cron wake scheduler with missed-wake coalescing and replay dedup."""

    def __init__(self) -> None:
        self._entries: dict[str, _CronEntry] = {}
        self._committed_dedupe_keys: set[str] = set()

    def register(self, spec: CronWakeSpec, *, now_ms: int) -> int:
        """Register a cron wake and return its first committed wake timestamp (ms)."""
        clean_now = validate_timestamp_ms(now_ms, "now_ms")
        if spec.automation_id in self._entries:
            raise TemperScheduleError(
                "duplicate_cron_automation",
                "cron",
                f"Cron automation {spec.automation_id!r} is already registered.",
            )
        next_wake_ms = spec.schedule.next_fire_ms_after(clean_now)
        self._entries[spec.automation_id] = _CronEntry(spec, next_committed_wake_ms=next_wake_ms)
        return next_wake_ms

    def unregister(self, automation_id: str) -> bool:
        return self._entries.pop(automation_id, None) is not None

    def next_wake_ms(self, automation_id: str) -> int | None:
        entry = self._entries.get(automation_id)
        if entry is None or entry.paused:
            return None
        return entry.next_committed_wake_ms

    def is_paused(self, automation_id: str) -> bool:
        entry = self._entries.get(automation_id)
        if entry is None:
            raise TemperScheduleError(
                "cron_not_found", "cron", f"Cron automation {automation_id!r} not found."
            )
        return entry.paused

    def history(self, automation_id: str) -> tuple[CronWakeReceipt, ...]:
        entry = self._entries.get(automation_id)
        return tuple(entry.history) if entry is not None else ()

    def pause(self, automation_id: str, *, timestamp_ms: int) -> None:
        validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        entry = self._entries.get(automation_id)
        if entry is None:
            raise TemperScheduleError(
                "cron_not_found", "cron", f"Cron automation {automation_id!r} not found."
            )
        entry.paused = True

    def resume(self, automation_id: str, *, timestamp_ms: int) -> int:
        """Resume a paused cron schedule, advancing to the next future wake without catch-up bursts."""
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        entry = self._entries.get(automation_id)
        if entry is None:
            raise TemperScheduleError(
                "cron_not_found", "cron", f"Cron automation {automation_id!r} not found."
            )
        entry.paused = False
        entry.next_committed_wake_ms = entry.spec.schedule.next_fire_ms_after(clean_ts)
        return entry.next_committed_wake_ms

    def tick(self, *, now_ms: int) -> tuple[CronWakeReceipt, ...]:
        """Fire due cron wakes at observed `now_ms`, coalescing missed occurrences into one fire."""
        clean_now = validate_timestamp_ms(now_ms, "now_ms")
        fired: list[CronWakeReceipt] = []
        for automation_id in sorted(self._entries):
            entry = self._entries[automation_id]
            if entry.paused or clean_now < entry.next_committed_wake_ms:
                continue

            latest_due_ms = entry.next_committed_wake_ms
            due_slots = 1
            while True:
                following_ms = entry.spec.schedule.next_fire_ms_after(latest_due_ms)
                if following_ms <= clean_now:
                    latest_due_ms = following_ms
                    due_slots += 1
                else:
                    next_future_ms = following_ms
                    break

            entry.next_committed_wake_ms = next_future_ms
            dedupe_key = f"cron:{automation_id}:{latest_due_ms}"
            if dedupe_key in self._committed_dedupe_keys:
                continue

            missed = due_slots - 1
            self._committed_dedupe_keys.add(dedupe_key)
            entry.last_fired_wake_ms = latest_due_ms
            entry.coalesced_total += missed
            entry.fire_count += 1
            receipt = CronWakeReceipt(
                automation_id=automation_id,
                dedupe_key=dedupe_key,
                scheduled_for_ms=latest_due_ms,
                observed_at_ms=clean_now,
                next_committed_wake_ms=next_future_ms,
                coalesced_missed_count=missed,
                action=entry.spec.action,
                due_badge=entry.spec.schedule.format_due(next_future_ms),
            )
            entry.history.append(receipt)
            if len(entry.history) > TEMPER_LIMITS.history_entries_max:
                del entry.history[: len(entry.history) - TEMPER_LIMITS.history_entries_max]
            fired.append(receipt)
        return tuple(fired)

    def snapshot(self) -> dict[str, Any]:
        return {
            "entries": {
                aid: {
                    "next_committed_wake_ms": e.next_committed_wake_ms,
                    "last_fired_wake_ms": e.last_fired_wake_ms,
                    "paused": e.paused,
                    "coalesced_total": e.coalesced_total,
                    "fire_count": e.fire_count,
                }
                for aid, e in self._entries.items()
            },
            "committed_dedupe_keys": sorted(self._committed_dedupe_keys),
        }

    def restore_state(self, snapshot: Mapping[str, Any]) -> None:
        """Restore committed wake cursors and dedupe keys after restart/replay."""
        for key in snapshot.get("committed_dedupe_keys", ()):
            self._committed_dedupe_keys.add(validate_semantic_id(key, "dedupe_key"))
        entries_raw = snapshot.get("entries", {})
        for aid, state in entries_raw.items():
            entry = self._entries.get(aid)
            if entry is None:
                continue
            entry.next_committed_wake_ms = validate_timestamp_ms(
                state["next_committed_wake_ms"], "next_committed_wake_ms"
            )
            entry.last_fired_wake_ms = state.get("last_fired_wake_ms")
            entry.paused = bool(state.get("paused", False))
            entry.coalesced_total = validate_non_negative_int(
                state.get("coalesced_total", 0), "coalesced_total"
            )
            entry.fire_count = validate_non_negative_int(state.get("fire_count", 0), "fire_count")
