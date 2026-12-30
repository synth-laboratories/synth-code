//! One IANA time zone, read from the host's TZif file (RFC 8536).
//!
//! `utc_offset` is the wall clock's distance from UTC at an instant; `instants` turns a wall
//! clock reading back into instants, which is where daylight saving shows: a reading can name
//! one instant, two (the clock went back) or none (the clock went forward).
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

const ZONE_ROOT: &str = "/usr/share/zoneinfo";
const LOCAL_LINK: &str = "/etc/localtime";
const NAME_CHARS_MAX: usize = 64;
const HEADER_BYTES: usize = 44;
const DAY: i64 = 86_400;
const HOUR: i64 = 3_600;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ZoneRefusal {
    /// Not a relative IANA name such as `America/New_York`.
    NameInvalid,
    /// The host's zone directory has no such zone.
    Unknown,
    /// The host's zone directory itself is not there, as while the system updates it.
    DirectoryMissing,
    /// The zone's file is there and could not be read.
    Unread(ErrorKind),
    /// The zone's file was read and is not TZif, as when it is half written.
    NotTzif,
}

impl ZoneRefusal {
    pub(crate) const fn cause(self) -> &'static str {
        match self {
            Self::NameInvalid => "time_zone_name_invalid",
            Self::Unknown => "time_zone_unknown",
            Self::DirectoryMissing => "time_zone_directory_missing",
            Self::Unread(_) => "time_zone_file_unreadable",
            Self::NotTzif => "time_zone_file_invalid",
        }
    }

    /// Whether the zone does not exist. Every other refusal can pass, so it is worth another try.
    pub(crate) const fn is_final(self) -> bool {
        match self {
            Self::NameInvalid | Self::Unknown => true,
            Self::DirectoryMissing | Self::Unread(_) | Self::NotTzif => false,
        }
    }
}

/// The instants one wall clock reading names, in seconds since 1970.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Instants {
    One(i64),
    /// The clock went back over this reading: first pass, second pass.
    Two(i64, i64),
    /// The clock skipped this reading; the instant as far past midnight as the reading asks.
    Skipped(i64),
}

#[derive(Clone, Debug)]
pub(crate) struct Zone {
    /// Transition instants with the offset that starts there.
    changes: Vec<(i64, i64)>,
    /// The offset before the first transition.
    before: i64,
    /// The rule for instants after the last transition.
    rule: Rule,
}

#[derive(Clone, Copy, Debug)]
enum Rule {
    Fixed(i64),
    Daylight { standard: i64, daylight: i64, start: Edge, end: Edge },
}

/// A yearly change on the wall clock in force before it.
#[derive(Clone, Copy, Debug)]
struct Edge {
    day: EdgeDay,
    seconds: i64,
}

#[derive(Clone, Copy, Debug)]
enum EdgeDay {
    /// `Mm.w.d`: weekday `d` (0 Sunday) of week `w` (5 last) of month `m`.
    Weekday { month: u32, week: u32, weekday: u32 },
    /// `Jn`: day 1 to 365, 29 February never counted.
    Julian(i64),
    /// `n`: day 0 to 365.
    Ordinal(i64),
}

/// Where zones are read from.
#[derive(Clone, Debug)]
pub(crate) struct Zones {
    root: PathBuf,
}

impl Zones {
    pub(crate) fn host() -> Self {
        Self::at(ZONE_ROOT)
    }

    pub(crate) fn at(root: impl Into<PathBuf>) -> Self {
        Self { root: root.into() }
    }

    pub(crate) fn load(&self, name: &str) -> Result<Zone, ZoneRefusal> {
        let valid = !name.is_empty()
            && name.len() <= NAME_CHARS_MAX
            && name.split('/').all(|part| {
                !part.is_empty()
                    && part.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'+'))
            });
        if !valid {
            return Err(ZoneRefusal::NameInvalid);
        }
        let bytes = std::fs::read(self.root.join(name)).map_err(|error| match error.kind() {
            ErrorKind::NotFound | ErrorKind::NotADirectory if self.root.is_dir() => ZoneRefusal::Unknown,
            ErrorKind::NotFound | ErrorKind::NotADirectory => ZoneRefusal::DirectoryMissing,
            kind => ZoneRefusal::Unread(kind),
        })?;
        Zone::parse(&bytes).ok_or(ZoneRefusal::NotTzif)
    }
}

impl Zone {
    pub(crate) fn load(name: &str) -> Result<Self, ZoneRefusal> {
        Zones::host().load(name)
    }

    /// The IANA name of this computer's own zone, from the `/etc/localtime` link.
    pub(crate) fn local_name() -> Option<String> {
        local_name(&std::fs::read_link(LOCAL_LINK).ok()?)
    }

    fn parse(bytes: &[u8]) -> Option<Self> {
        let first = Header::read(bytes)?;
        if first.version < b'2' {
            return None;
        }
        // The first body repeats the data in 32 bits; the second is the one to read.
        let body = bytes.get(HEADER_BYTES + first.body_bytes(4)..)?;
        let header = Header::read(body)?;
        let data = body.get(HEADER_BYTES..)?;
        let (times, rest) = data.split_at_checked(header.times * 8)?;
        let (indexes, rest) = rest.split_at_checked(header.times)?;
        let (types, _) = rest.split_at_checked(header.types * 6)?;
        let offsets = types
            .chunks_exact(6)
            .map(|entry| Some(i64::from(i32::from_be_bytes(entry.get(..4)?.try_into().ok()?))))
            .collect::<Option<Vec<_>>>()?;
        let changes = times
            .chunks_exact(8)
            .zip(indexes)
            .map(|(at, index)| {
                Some((i64::from_be_bytes(at.try_into().ok()?), *offsets.get(usize::from(*index))?))
            })
            .collect::<Option<Vec<_>>>()?;
        let footer = data.get(header.body_bytes(8)..)?;
        let footer = std::str::from_utf8(footer).ok()?.trim_matches('\n');
        let rule = if footer.is_empty() {
            Rule::Fixed(changes.last().map_or(*offsets.first()?, |(_, offset)| *offset))
        } else {
            Rule::parse(footer)?
        };
        Some(Self { before: *offsets.first()?, changes, rule })
    }

    /// Seconds to add to UTC for the wall clock at `at`.
    pub(crate) fn utc_offset(&self, at: i64) -> i64 {
        match self.changes.last() {
            Some((last, _)) if at < *last => {
                let next = self.changes.partition_point(|(start, _)| *start <= at);
                next.checked_sub(1).and_then(|index| self.changes.get(index)).map_or(self.before, |(_, offset)| *offset)
            }
            _ => self.rule.offset(at),
        }
    }

    /// The instants at which this zone's wall clock reads `wall` (seconds, as if it were UTC).
    pub(crate) fn instants(&self, wall: i64) -> Instants {
        let earlier = self.utc_offset(wall - DAY);
        let later = self.utc_offset(wall + DAY);
        let reads = |offset: i64| self.utc_offset(wall - offset) == offset;
        match (reads(earlier), reads(later)) {
            (true, true) if earlier != later => {
                let (a, b) = (wall - earlier, wall - later);
                Instants::Two(a.min(b), a.max(b))
            }
            (true, _) => Instants::One(wall - earlier),
            (false, true) => Instants::One(wall - later),
            (false, false) => Instants::Skipped(wall - earlier),
        }
    }
}

fn local_name(link: &Path) -> Option<String> {
    let parts: PathBuf = link.components().skip_while(|part| part.as_os_str() != "zoneinfo").skip(1).collect();
    let name = parts.to_str()?;
    (!name.is_empty()).then(|| name.to_owned())
}

struct Header {
    version: u8,
    is_ut: usize,
    is_std: usize,
    leaps: usize,
    times: usize,
    types: usize,
    chars: usize,
}

impl Header {
    fn read(bytes: &[u8]) -> Option<Self> {
        let head = bytes.get(..HEADER_BYTES)?;
        if !head.starts_with(b"TZif") {
            return None;
        }
        let count = |index: usize| -> Option<usize> {
            let at = 20 + index * 4;
            usize::try_from(u32::from_be_bytes(head.get(at..at + 4)?.try_into().ok()?)).ok()
        };
        Some(Self {
            version: *head.get(4)?,
            is_ut: count(0)?,
            is_std: count(1)?,
            leaps: count(2)?,
            times: count(3)?,
            types: count(4)?,
            chars: count(5)?,
        })
    }

    fn body_bytes(&self, time_bytes: usize) -> usize {
        self.times * time_bytes + self.times + self.types * 6 + self.chars
            + self.leaps * (time_bytes + 4) + self.is_std + self.is_ut
    }
}

impl Rule {
    /// The POSIX `TZ` string in the footer, such as `EST5EDT,M3.2.0,M11.1.0`.
    fn parse(text: &str) -> Option<Self> {
        let mut parts = text.split(',');
        let names = parts.next()?;
        let rest = skip_name(names)?;
        let (standard, rest) = take_offset(rest)?;
        let standard = -standard;
        if rest.is_empty() {
            return Some(Self::Fixed(standard));
        }
        let rest = skip_name(rest)?;
        let daylight = if rest.is_empty() { standard + HOUR } else { -take_offset(rest)?.0 };
        Some(Self::Daylight { standard, daylight, start: Edge::parse(parts.next()?)?, end: Edge::parse(parts.next()?)? })
    }

    fn offset(&self, at: i64) -> i64 {
        match *self {
            Self::Fixed(offset) => offset,
            Self::Daylight { standard, daylight, start, end } => {
                let (year, _, _) = civil((at + standard).div_euclid(DAY));
                let starts = start.wall(year) - standard;
                let ends = end.wall(year) - daylight;
                let in_daylight = if starts < ends { at >= starts && at < ends } else { at >= starts || at < ends };
                if in_daylight { daylight } else { standard }
            }
        }
    }
}

impl Edge {
    fn parse(text: &str) -> Option<Self> {
        let (day, time) = text.split_once('/').map_or((text, None), |(day, time)| (day, Some(time)));
        let seconds = match time {
            Some(time) => take_offset(time)?.0,
            None => 2 * HOUR,
        };
        let day = if let Some(rule) = day.strip_prefix('M') {
            let mut numbers = rule.split('.').map(str::parse::<u32>);
            EdgeDay::Weekday { month: numbers.next()?.ok()?, week: numbers.next()?.ok()?, weekday: numbers.next()?.ok()? }
        } else if let Some(day) = day.strip_prefix('J') {
            EdgeDay::Julian(day.parse().ok()?)
        } else {
            EdgeDay::Ordinal(day.parse().ok()?)
        };
        Some(Self { day, seconds })
    }

    fn wall(&self, year: i64) -> i64 {
        let january = days(year, 1, 1);
        let day = match self.day {
            EdgeDay::Weekday { month, week, weekday } => {
                let first = days(year, month, 1);
                let lead = (i64::from(weekday) - i64::from(weekday_of(first))).rem_euclid(7);
                let mut day = first + lead + 7 * i64::from(week.saturating_sub(1));
                while day >= first + i64::from(month_days(year, month)) {
                    day -= 7;
                }
                day
            }
            EdgeDay::Julian(day) => january + day - 1 + i64::from(day >= 60 && month_days(year, 2) == 29),
            EdgeDay::Ordinal(day) => january + day,
        };
        day * DAY + self.seconds
    }
}

fn skip_name(text: &str) -> Option<&str> {
    if let Some(quoted) = text.strip_prefix('<') {
        return quoted.split_once('>').map(|(_, rest)| rest);
    }
    let end = text.find(|c: char| !c.is_ascii_alphabetic()).unwrap_or(text.len());
    (end >= 3).then(|| &text[end..])
}

/// `[+-]hh[:mm[:ss]]` as seconds, and what follows it.
fn take_offset(text: &str) -> Option<(i64, &str)> {
    let (sign, text) = match text.strip_prefix('-') {
        Some(rest) => (-1, rest),
        None => (1, text.strip_prefix('+').unwrap_or(text)),
    };
    let end = text.find(|c: char| !(c.is_ascii_digit() || c == ':')).unwrap_or(text.len());
    // TZif extended transition times can run from -167 through +167 hours.
    let mut seconds = 0_i64;
    for (index, part) in text[..end].split(':').enumerate() {
        let &(unit, maximum) = [(HOUR, 167), (60, 59), (1, 59)].get(index)?;
        let value = part.parse::<i64>().ok()?;
        if value > maximum {
            return None;
        }
        seconds = seconds.checked_add(value.checked_mul(unit)?)?;
    }
    Some((sign * seconds, &text[end..]))
}

/// Days since 1970-01-01 of a civil date.
pub(crate) fn days(year: i64, month: u32, day: u32) -> i64 {
    let shifted = if month <= 2 { year - 1 } else { year };
    let era = shifted.div_euclid(400);
    let of_era = shifted.rem_euclid(400);
    let of_year = (153 * ((i64::from(month) + 9) % 12) + 2) / 5 + i64::from(day) - 1;
    era * 146_097 + of_era * 365 + of_era / 4 - of_era / 100 + of_year - 719_468
}

/// The civil date of a day number: year, month, day.
pub(crate) fn civil(day: i64) -> (i64, u32, u32) {
    let shifted = day + 719_468;
    let era = shifted.div_euclid(146_097);
    let of_era = shifted.rem_euclid(146_097);
    let year_of_era = (of_era - of_era / 1_460 + of_era / 36_524 - of_era / 146_096) / 365;
    let of_year = of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let index = (5 * of_year + 2) / 153;
    let date = u32::try_from(of_year - (153 * index + 2) / 5 + 1).unwrap_or(1);
    let month = u32::try_from(if index < 10 { index + 3 } else { index - 9 }).unwrap_or(1);
    (year_of_era + era * 400 + i64::from(month <= 2), month, date)
}

pub(crate) fn month_days(year: i64, month: u32) -> u32 {
    match month {
        4 | 6 | 9 | 11 => 30,
        2 if (year % 4 == 0 && year % 100 != 0) || year % 400 == 0 => 29,
        2 => 28,
        _ => 31,
    }
}

/// 0 is Sunday.
pub(crate) fn weekday_of(day: i64) -> u32 {
    u32::try_from((day + 4).rem_euclid(7)).unwrap_or(0)
}

#[cfg(test)]
#[path = "zone_tests.rs"]
mod tests;

#[cfg(test)]
#[test]
fn transition_offsets_are_bounded() {
    assert_eq!(take_offset("-3:30:15UTC"), Some((-12_615, "UTC")));
    assert_eq!(take_offset("167:59:59"), Some((604_799, "")));
    for value in ["168", "01:60", "00:09:60", "1:2:3:4", "9223372036854775807"] {
        assert_eq!(take_offset(value), None);
    }
}
