//! A five-field cron expression on one time zone's wall clock.
//!
//! Daylight saving, stated once: an hourly expression (hour field `*`) follows real time, so it
//! runs through the repeated hour twice and skips the missing one. Any other expression names a
//! time of day, so it runs once: at the first pass of a repeated reading, and at the shifted
//! instant for a reading the clock skipped (2:30 AM runs at 3:30 AM that day).
use super::zone::{Instants, Zone, civil, days, month_days, weekday_of};

const DAY_SECONDS: i64 = 86_400;
const MS: i64 = 1_000;
/// Long enough for 29 February, whichever weekday it must fall on.
const SEARCH_DAYS: i64 = 366 * 41;
const MONTHS: [&str; 12] = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
const WEEKDAYS: [&str; 7] = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CronRefusal {
    FieldCount,
    Minute,
    Hour,
    DayOfMonth,
    Month,
    DayOfWeek,
    /// The fields are each valid, but no date ever matches (`0 0 31 2 *`).
    NeverRuns,
}

impl CronRefusal {
    pub(crate) const fn cause(self) -> &'static str {
        match self {
            Self::FieldCount => "cron_needs_five_fields",
            Self::Minute => "cron_minute_invalid",
            Self::Hour => "cron_hour_invalid",
            Self::DayOfMonth => "cron_day_of_month_invalid",
            Self::Month => "cron_month_invalid",
            Self::DayOfWeek => "cron_day_of_week_invalid",
            Self::NeverRuns => "cron_never_runs",
        }
    }
}

#[derive(Clone, Debug)]
pub(crate) struct Cron {
    minutes: Field,
    hours: Field,
    dates: Field,
    months: Field,
    weekdays: Field,
}

/// The values one field admits, as bits.
#[derive(Clone, Copy, Debug)]
struct Field {
    bits: u64,
    /// The field starts with `*`: it restricts nothing on its own.
    star: bool,
}

impl Field {
    fn has(self, value: u32) -> bool {
        self.bits & (1 << value) != 0
    }

    fn values(self) -> impl Iterator<Item = u32> {
        (0..64).filter(move |value| self.has(*value))
    }

    fn parse(text: &str, low: u32, high: u32, names: &[&str], first_name: u32) -> Option<Self> {
        let mut bits = 0_u64;
        for item in text.split(',') {
            let (range, step) = match item.split_once('/') {
                Some((range, step)) => (range, step.parse::<u32>().ok().filter(|step| *step > 0)?),
                None => (item, 1),
            };
            let value = |raw: &str| -> Option<u32> {
                let named = names.iter().position(|name| name.eq_ignore_ascii_case(raw));
                let value = match named {
                    Some(index) => u32::try_from(index).ok()? + first_name,
                    None if raw.bytes().all(|b| b.is_ascii_digit()) => raw.parse().ok()?,
                    None => return None,
                };
                (low..=high).contains(&value).then_some(value)
            };
            let (from, to) = if range == "*" {
                (low, high)
            } else if let Some((from, to)) = range.split_once('-') {
                (value(from)?, value(to)?)
            } else {
                let from = value(range)?;
                (from, if item.contains('/') { high } else { from })
            };
            if from > to {
                return None;
            }
            bits |= (from..=to).step_by(usize::try_from(step).ok()?).fold(0, |bits, value| bits | 1 << value);
        }
        (bits != 0).then_some(Self { bits, star: text.starts_with('*') })
    }
}

impl Cron {
    pub(crate) fn parse(text: &str) -> Result<Self, CronRefusal> {
        let fields: Vec<&str> = text.split_whitespace().collect();
        let [minute, hour, date, month, weekday] = fields.as_slice() else {
            return Err(CronRefusal::FieldCount);
        };
        let mut weekdays = Field::parse(weekday, 0, 7, &WEEKDAYS, 0).ok_or(CronRefusal::DayOfWeek)?;
        if weekdays.has(7) {
            weekdays.bits |= 1; // 7 is Sunday too
        }
        let cron = Self {
            minutes: Field::parse(minute, 0, 59, &[], 0).ok_or(CronRefusal::Minute)?,
            hours: Field::parse(hour, 0, 23, &[], 0).ok_or(CronRefusal::Hour)?,
            dates: Field::parse(date, 1, 31, &[], 0).ok_or(CronRefusal::DayOfMonth)?,
            months: Field::parse(month, 1, 12, &MONTHS, 1).ok_or(CronRefusal::Month)?,
            weekdays,
        };
        let runs = (days(2024, 1, 1)..days(2024, 1, 1) + SEARCH_DAYS).any(|day| cron.on_day(day));
        if runs { Ok(cron) } else { Err(CronRefusal::NeverRuns) }
    }

    /// Cron's own rule: with both day fields restricted, either one is enough.
    fn on_day(&self, day: i64) -> bool {
        let (year, month, date) = civil(day);
        debug_assert!(date <= month_days(year, month));
        let (by_date, by_weekday) = (self.dates.has(date), self.weekdays.has(weekday_of(day)));
        self.months.has(month)
            && if self.dates.star || self.weekdays.star { by_date && by_weekday } else { by_date || by_weekday }
    }

    fn hourly(&self) -> bool {
        self.hours.values().count() == 24
    }

    /// The first due time strictly after `after_ms`.
    pub(crate) fn next_after(&self, zone: &Zone, after_ms: i64) -> Option<i64> {
        let after = after_ms.div_euclid(MS);
        let today = (after + zone.utc_offset(after)).div_euclid(DAY_SECONDS);
        // The day before covers a reading that a clock change pushed past midnight.
        (today - 1..today + SEARCH_DAYS)
            .filter(|day| self.on_day(*day))
            .find_map(|day| self.first_on_day(zone, day, after))
            .map(|at| at * MS)
    }

    fn first_on_day(&self, zone: &Zone, day: i64, after: i64) -> Option<i64> {
        let hourly = self.hourly();
        let mut first: Option<i64> = None;
        for hour in self.hours.values() {
            for minute in self.minutes.values() {
                let wall = day * DAY_SECONDS + i64::from(hour) * 3_600 + i64::from(minute) * 60;
                let due = match zone.instants(wall) {
                    Instants::One(at) => [Some(at), None],
                    Instants::Two(at, again) => [Some(at), hourly.then_some(again)],
                    Instants::Skipped(at) => [(!hourly).then_some(at), None],
                };
                for at in due.into_iter().flatten().filter(|at| *at > after) {
                    first = Some(first.map_or(at, |first| first.min(at)));
                }
            }
        }
        first
    }
}

#[cfg(test)]
#[path = "cron_tests.rs"]
mod tests;
