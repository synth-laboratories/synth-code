"""Display metadata for an atomic measurement published by a registered source."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .cells import sanitize_text
from .limits import LIMITS

__all__ = ["SourceMeasurement", "local_clock"]


def local_clock(moment: datetime, today: date) -> str:
    """`3:00:51 PM`; `Dec 18 3:00:51 PM` when MOMENT is not today."""
    clock = f"{moment.hour % 12 or 12}:{moment:%M:%S} {'AM' if moment.hour < 12 else 'PM'}"
    return clock if moment.date() == today else f"{moment:%b %d} {clock}"


@dataclass(frozen=True, slots=True)
class SourceMeasurement:
    project: str
    value: int | float
    source_cursor: int
    source_time_ms: int
    valid_until_ms: int

    @classmethod
    def from_fact(cls, raw: object) -> SourceMeasurement:
        """Read a complete measurement from one source fact revision."""
        keys = {"project", "value", "source_cursor", "source_time_ms", "valid_until_ms"}
        if not isinstance(raw, dict) or raw.keys() != keys:
            raise ValueError("invalid_source_measurement_fields")
        project = raw["project"]
        if (
            not isinstance(project, str)
            or not project.strip()
            or len(project) > LIMITS.plugin_host_identity_chars_max
            or sanitize_text(project) != project
        ):
            raise ValueError("invalid_source_measurement_project")
        value = raw["value"]
        if type(value) not in (float, int) or abs(value) > 1e15 or not math.isfinite(value):
            raise ValueError("invalid_source_measurement_value")
        cursor = raw["source_cursor"]
        if type(cursor) is not int or not 0 <= cursor < 2**63:
            raise ValueError("invalid_source_measurement_cursor")
        source_time_ms = raw["source_time_ms"]
        valid_until_ms = raw["valid_until_ms"]
        if (
            type(source_time_ms) is not int
            or type(valid_until_ms) is not int
            or not 0 <= source_time_ms < valid_until_ms <= 253402300799999
        ):
            raise ValueError("invalid_source_measurement_time")
        return cls(project, value, cursor, source_time_ms, valid_until_ms)

    def is_fresh(self, *, connected: bool, now_ms: int) -> bool:
        return connected and self.source_time_ms <= now_ms < self.valid_until_ms

    def local_source_time(self, *, now_ms: int) -> str:
        """`3:00:51 PM` in local time; `Dec 18 3:00:51 PM` when the source time is not today.

        A 12-hour clock with its AM/PM: qha19's `15:00:51` sat next to the agent's
        `20:00:51 UTC` and read as a third time zone.
        """
        moment = datetime.fromtimestamp(self.source_time_ms / 1000, UTC).astimezone()
        return local_clock(moment, datetime.fromtimestamp(now_ms / 1000, UTC).astimezone().date())

    def rows(self, *, fresh: bool) -> tuple[tuple[str, Any], ...]:
        source_time = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
            milliseconds=self.source_time_ms
        )
        return (
            ("Project", self.project),
            ("Value" if fresh else "Last value", self.value),
            ("Source cursor", self.source_cursor),
            ("Source time", source_time.isoformat(timespec="milliseconds").replace("+00:00", "Z")),
            ("Freshness", "Fresh" if fresh else "Stale"),
        )
