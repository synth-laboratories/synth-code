"""Times, spans and cron expressions as the words both clients show."""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Final
from zoneinfo import ZoneInfo

__all__ = ["LocalClock", "cron_words", "due_text", "moment_text", "schedule_words", "span_text"]

_DAYS: Final = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_SHORT_DAYS: Final = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
_MONTHS: Final = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_NUMBER: Final = re.compile(r"\d{1,2}")
_WEEKDAYS: Final = frozenset({1, 2, 3, 4, 5})
_WEEKEND: Final = frozenset({0, 6})
_TIMES_SHOWN: Final = 4
_WEEK: Final = timedelta(days=7)
_HOUR: Final = timedelta(hours=1)
# Two zones that agree at each of these moments keep the same time all year.
_YEAR: Final = tuple(timedelta(days=30 * month) for month in range(12))
_OTHER_DAY: Final = {-1: " the day before", 0: "", 1: " the next day"}


@dataclass(frozen=True, slots=True)
class LocalClock:
    """The person's own clock at one moment. No ZONE means this computer's."""

    now_ms: int
    zone: tzinfo | None = None

    @classmethod
    def here(cls) -> LocalClock:
        return cls(time.time_ns() // 1_000_000)

    def at(self, moment: datetime) -> datetime:
        return moment.astimezone(self.zone)


def _clock(hour: int, minute: int) -> str:
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def _date(moment: datetime) -> str:
    return f"{_MONTHS[moment.month - 1]} {moment.day}"


def moment_text(at_ms: int, now_ms: int, zone: tzinfo | None) -> str:
    """`9:00 AM` today, `Dec 20 9:00 AM` on another day; no ZONE means this computer's."""
    at, now = (datetime.fromtimestamp(ms / 1000, zone) for ms in (at_ms, now_ms))
    clock = _clock(at.hour, at.minute)
    return clock if at.date() == now.date() else f"{_date(at)} {clock}"


def due_text(at_ms: int, now_ms: int, zone: tzinfo | None) -> str:
    """`Due 9:00 AM` today, `Due Tue 9:00 AM` within a week, `Due Jan 4 9:00 AM` after that."""
    at, now = (datetime.fromtimestamp(ms / 1000, zone) for ms in (at_ms, now_ms))
    clock = _clock(at.hour, at.minute)
    if at.date() == now.date():
        return f"Due {clock}"
    ahead = at.date() - now.date()
    day = _SHORT_DAYS[at.isoweekday() % 7] if timedelta(0) < ahead < _WEEK else _date(at)
    return f"Due {day} {clock}"


def span_text(ms: int) -> str:
    """`30 s`, `5 min`, `2 h`: the largest unit that says it exactly."""
    for size, unit in ((3_600_000, "h"), (60_000, "min"), (1_000, "s")):
        if ms >= size and ms % size == 0:
            return f"{ms // size} {unit}"
    return f"{ms} ms"


def schedule_words(cron: str, time_zone: str, clock: LocalClock) -> str:
    """`Every day at 9:00 AM` in the person's own zone, else both: `Every day at 11:48 AM UTC · 6:48 AM EST`."""
    words = cron_words(cron)
    try:
        zone = ZoneInfo(time_zone)
    except (OSError, ValueError, KeyError):
        # The runtime names an unreadable zone itself (`time_zone_unreadable`); there is nothing to compare here.
        return f"{words} · {time_zone}"
    now = datetime.fromtimestamp(clock.now_ms / 1000, zone)
    apart = [moment.utcoffset() - clock.at(moment).utcoffset() for moment in (now + ahead for ahead in _YEAR)]
    fields = cron.split()
    hourly = len(fields) == 5 and fields[1:] == ["*"] * 4
    if not any(apart) or hourly and not any(gap % _HOUR for gap in apart):
        return words
    here = _local_times(fields, now, clock)
    return f"{words} {time_zone} · {here}" if here else f"{words} · {time_zone}"


def _local_times(fields: Sequence[str], now: datetime, clock: LocalClock) -> str | None:
    """The clock times of a cron expression on the person's own clock: `9:00 PM EST the day before`."""
    if len(fields) != 5 or _common(fields) is None or _times(*fields[:2]) is None:
        return None
    shown = []
    for hour in sorted({int(value) for value in fields[1].split(",")}):
        kept = now.replace(hour=hour, minute=int(fields[0]), second=0, microsecond=0)
        local = clock.at(kept)
        named = " ".join(filter(None, (_clock(local.hour, local.minute), local.strftime("%Z"))))
        shown.append(named + _OTHER_DAY[(local.date() - kept.date()).days])
    return ", ".join(shown)


def cron_words(cron: str) -> str:
    """A common cron expression in words; an unusual one shows its own fields."""
    fields = cron.split()
    return _common(fields) or f"Cron {' '.join(fields)}"


def _common(fields: Sequence[str]) -> str | None:
    if len(fields) != 5:
        return None
    minute, hour, date, month, weekday = fields
    if month != "*":
        return None
    if (date, weekday) == ("*", "*") and (repeating := _repeating(minute, hour)) is not None:
        return repeating
    times = _times(minute, hour)
    days = _which_days(date, weekday)
    return f"{days} at {times}" if times and days else None


def _repeating(minute: str, hour: str) -> str | None:
    """Intervals that divide the hour or the day evenly; `*/7` is not every seven minutes."""
    if hour == "*":
        if minute in ("*", "*/1"):
            return "Every minute"
        if (step := _step(minute, 60)) is not None:
            return f"Every {step} minutes"
        if _NUMBER.fullmatch(minute):
            return "Every hour" + _past(minute)
    if (step := _step(hour, 24)) is not None and _NUMBER.fullmatch(minute):
        return f"Every {step} hours" + _past(minute)
    return None


def _past(minute: str) -> str:
    return f" at :{int(minute):02d}" if int(minute) else ""


def _step(field: str, whole: int) -> int | None:
    head, sep, step = field.partition("/")
    if head != "*" or not sep or not step.isdigit() or int(step) < 2 or whole % int(step):
        return None
    return int(step)


def _times(minute: str, hour: str) -> str | None:
    hours = hour.split(",")
    if not _NUMBER.fullmatch(minute) or len(hours) > _TIMES_SHOWN or not all(map(_NUMBER.fullmatch, hours)):
        return None
    return ", ".join(_clock(value, int(minute)) for value in sorted({int(value) for value in hours}))


def _which_days(date: str, weekday: str) -> str | None:
    if date == "*":
        return "Every day" if weekday == "*" else _weekday_words(weekday)
    if weekday == "*" and _NUMBER.fullmatch(date):
        return f"Day {int(date)} of every month"
    return None


def _weekday_words(field: str) -> str | None:
    days: set[int] = set()
    for item in field.split(","):
        first, sep, last = item.partition("-")
        low = _weekday(first)
        high = _weekday(last) if sep else low
        if low is None or high is None or low > high:
            return None
        days.update(day % 7 for day in range(low, high + 1))
    if days == _WEEKDAYS:
        return "Weekdays"
    if days == _WEEKEND:
        return "Weekends"
    if len(days) == 7:
        return "Every day"
    if len(days) == 1:
        return f"Every {_DAYS[days.pop()]}"
    # The week reads Monday first.
    return "Every " + ", ".join(_SHORT_DAYS[day] for day in sorted(days, key=lambda day: day or 7))


def _weekday(text: str) -> int | None:
    if text.isdigit():
        return int(text) if int(text) <= 7 else None
    names = [day.lower() for day in _SHORT_DAYS]
    return names.index(text.lower()) if text.lower() in names else None
