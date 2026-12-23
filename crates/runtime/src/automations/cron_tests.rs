use super::*;
use anyhow::{Result, anyhow};

fn zone(name: &str) -> Result<Zone> {
    Zone::load(name).map_err(|refusal| anyhow!(refusal.cause()))
}

fn cron(text: &str) -> Result<Cron> {
    Cron::parse(text).map_err(|refusal| anyhow!(refusal.cause()))
}

/// UTC milliseconds.
fn utc(year: i64, month: u32, day: u32, hour: i64, minute: i64) -> i64 {
    (days(year, month, day) * DAY_SECONDS + hour * 3_600 + minute * 60) * MS
}

fn due(text: &str, zone: &Zone, after: i64, count: usize) -> Result<Vec<i64>> {
    let cron = cron(text)?;
    let mut times = Vec::new();
    let mut at = after;
    for _ in 0..count {
        at = cron.next_after(zone, at).ok_or_else(|| anyhow!("no due time"))?;
        times.push(at);
    }
    Ok(times)
}

#[test]
fn nine_in_the_morning_stays_nine_across_both_clock_changes() -> Result<()> {
    let zone = zone("America/New_York")?;
    // Clocks go forward on 2027-03-14 and back on 2027-11-07.
    assert_eq!(due("0 9 * * *", &zone, utc(2027, 3, 13, 0, 0), 3)?,
        [utc(2027, 3, 13, 14, 0), utc(2027, 3, 14, 13, 0), utc(2027, 3, 15, 13, 0)]);
    assert_eq!(due("0 9 * * *", &zone, utc(2027, 11, 6, 0, 0), 3)?,
        [utc(2027, 11, 6, 13, 0), utc(2027, 11, 7, 14, 0), utc(2027, 11, 8, 14, 0)]);
    Ok(())
}

#[test]
fn a_named_time_runs_once_on_the_day_the_clock_skips_or_repeats_it() -> Result<()> {
    let zone = zone("America/New_York")?;
    assert_eq!(due("30 2 * * *", &zone, utc(2027, 3, 13, 12, 0), 2)?,
        [utc(2027, 3, 14, 7, 30), utc(2027, 3, 15, 6, 30)]);
    assert_eq!(due("30 1 * * *", &zone, utc(2027, 11, 6, 12, 0), 2)?,
        [utc(2027, 11, 7, 5, 30), utc(2027, 11, 8, 6, 30)]);
    Ok(())
}

#[test]
fn an_hourly_expression_follows_real_time_through_the_clock_change() -> Result<()> {
    let zone = zone("America/New_York")?;
    let back = due("30 * * * *", &zone, utc(2027, 11, 7, 4, 0), 4)?;
    assert_eq!(back, [utc(2027, 11, 7, 4, 30), utc(2027, 11, 7, 5, 30), utc(2027, 11, 7, 6, 30), utc(2027, 11, 7, 7, 30)]);
    let forward = due("30 * * * *", &zone, utc(2027, 3, 14, 6, 0), 3)?;
    assert_eq!(forward, [utc(2027, 3, 14, 6, 30), utc(2027, 3, 14, 7, 30), utc(2027, 3, 14, 8, 30)]);
    Ok(())
}

#[test]
fn fields_take_lists_ranges_steps_and_names() -> Result<()> {
    let zone = zone("UTC")?;
    assert_eq!(due("*/20 8-9 * * mon-fri", &zone, utc(2026, 12, 25, 9, 20), 2)?,
        [utc(2026, 12, 25, 9, 40), utc(2026, 12, 28, 8, 0)]);
    // Both day fields restricted: the 1st, or any Sunday.
    assert_eq!(due("0 0 1 * 7", &zone, utc(2027, 1, 1, 0, 0), 2)?, [utc(2027, 1, 3, 0, 0), utc(2027, 1, 10, 0, 0)]);
    assert_eq!(due("0 0 29 feb *", &zone, utc(2027, 1, 1, 0, 0), 1)?, [utc(2028, 2, 29, 0, 0)]);
    Ok(())
}

#[test]
fn an_expression_that_cannot_run_is_refused() {
    for (text, refusal) in [
        ("0 9 * *", CronRefusal::FieldCount),
        ("60 9 * * *", CronRefusal::Minute),
        ("0 24 * * *", CronRefusal::Hour),
        ("0 9 0 * *", CronRefusal::DayOfMonth),
        ("0 9 * 13 *", CronRefusal::Month),
        ("0 9 * * fun", CronRefusal::DayOfWeek),
        ("*/0 9 * * *", CronRefusal::Minute),
        ("5-1 9 * * *", CronRefusal::Minute),
        ("0 0 31 2 *", CronRefusal::NeverRuns),
    ] {
        assert_eq!(Cron::parse(text).err(), Some(refusal), "{text}");
    }
}
