//! The zone file of a schedule goes away for a while, across both changes of the clock.
use super::super::tick;
use super::super::zone::Zones;
use super::*;

/// 2027-03-13 and 14, 9 AM in New York: 14:00 UTC, then 13:00 UTC once daylight time began.
const MARCH_13: i64 = NINE + 68 * DAY;
const MARCH_14: i64 = NINE + 69 * DAY - HOUR;
/// 2027-11-06 and 07: 13:00 UTC, then 14:00 UTC once standard time began.
const NOVEMBER_6: i64 = NINE + 306 * DAY - HOUR;
const NOVEMBER_7: i64 = NINE + 307 * DAY;
const MINUTE: i64 = 60_000;
const ZONE: &str = "America/New_York";

struct Outage {
    journal: Fixture,
    root: PathBuf,
}

impl Outage {
    /// A schedule due at `due`, whose zone file can no longer be read.
    fn at(label: &str, missed: &str, due: i64) -> Result<Self> {
        let mut journal = fixture(label)?;
        journal.deploy("nightly", &nine(missed), due - HOUR)?;
        assert_eq!(journal.row("nightly", due - HOUR)?["next_run_ms"], due);
        let root = journal.dir.join("zoneinfo");
        let outage = Self { journal, root };
        // A directory where the file was: it is there, and it cannot be read.
        std::fs::create_dir_all(outage.root.join(ZONE))?;
        Ok(outage)
    }

    fn file(&self) -> PathBuf {
        self.root.join(ZONE)
    }

    fn unreadable(&self) -> Result<()> {
        std::fs::remove_file(self.file())?;
        Ok(std::fs::create_dir(self.file())?)
    }

    /// The file is back, with the rules of `zone`.
    fn restored_as(&self, zone: &str) -> Result<()> {
        std::fs::remove_dir(self.file())?;
        std::fs::copy(std::path::Path::new("/usr/share/zoneinfo").join(zone), self.file())?;
        Ok(())
    }

    fn pass(&mut self, at: i64) -> Result<Pass> {
        let tx = self.journal.db.transaction()?;
        let mut pass = Pass::default();
        tick::pass_with(&tx, &Zones::at(&self.root), at, &mut pass)?;
        tx.commit()?;
        Ok(pass)
    }

    fn acted(&self) -> Result<i64> {
        self.count("SELECT count(*) FROM events WHERE kind='wake.fired' AND json_extract(payload,'$.key')='automation:nightly'")
    }

    fn count(&self, sql: &str) -> Result<i64> {
        Ok(self.journal.db.query_row(sql, [], |row| row.get(0))?)
    }

    fn state(&self, at: i64) -> Result<(String, String)> {
        let row = self.journal.row("nightly", at)?;
        let text = |value: &Wire| value.as_str().unwrap_or_default().to_owned();
        Ok((text(&row["state"]), text(&row["state_reason"]["code"])))
    }
}

#[test]
fn an_outage_is_shown_and_ends_nothing() -> Result<()> {
    let mut outage = Outage::at("zone-shown", "run_once", MARCH_13)?;
    let facts = outage.count("SELECT count(*) FROM events")?;
    for minute in 0..3 {
        let at = MARCH_13 + minute * MINUTE;
        assert_eq!(outage.pass(at)?.next_due_ms, Some(at + MINUTE));
        assert_eq!(outage.state(at)?, ("stale".to_owned(), "time_zone_unreadable".to_owned()));
    }
    assert_eq!(outage.count("SELECT count(*) FROM events")?, facts, "an outage journals nothing by itself");
    outage.restored_as(ZONE)?;
    outage.pass(MARCH_13 + 3 * MINUTE)?;
    assert_eq!((outage.acted()?, outage.state(MARCH_13 + 3 * MINUTE)?.0.as_str()), (1, "waiting"));
    assert_eq!(outage.journal.row("nightly", MARCH_13 + 3 * MINUTE)?["next_run_ms"], MARCH_14);
    Ok(())
}

#[test]
fn a_file_back_after_the_clock_changed_runs_once_and_counts_the_missed_day() -> Result<()> {
    for (label, first, second) in [("zone-spring", MARCH_13, MARCH_14), ("zone-autumn", NOVEMBER_6, NOVEMBER_7)] {
        let mut outage = Outage::at(label, "run_once", first)?;
        outage.pass(first)?;
        outage.pass(second)?;
        assert_eq!(outage.acted()?, 0, "{label}");
        outage.restored_as(ZONE)?;
        for at in [second + MINUTE, second + 2 * MINUTE, second + HOUR, second + 2 * HOUR] {
            outage.pass(at)?;
            assert_eq!(outage.acted()?, 1, "{label} {at}");
        }
        let row = outage.journal.row("nightly", second + 2 * HOUR)?;
        assert_eq!(row["next_run_ms"], second + DAY, "{label}");
        assert_eq!(row["history"][0]["missed"], 1, "{label}: {}", row["history"]);
    }
    Ok(())
}

#[test]
fn a_skipping_schedule_names_every_run_the_outage_cost() -> Result<()> {
    for (label, first, second) in [("skip-spring", MARCH_13, MARCH_14), ("skip-autumn", NOVEMBER_6, NOVEMBER_7)] {
        let mut outage = Outage::at(label, "skip", first)?;
        outage.pass(first)?;
        outage.restored_as(ZONE)?;
        outage.pass(second + 2 * HOUR)?;
        let row = outage.journal.row("nightly", second + 2 * HOUR)?;
        assert_eq!((outage.acted()?, row["next_run_ms"].as_i64()), (0, Some(second + DAY)), "{label}");
        assert_eq!(row["history"][0]["missed"], 2, "{label}: {}", row["history"]);
    }
    Ok(())
}

#[test]
fn a_file_back_with_other_rules_still_runs_each_reading_once() -> Result<()> {
    // Under the new rules 9 AM is an hour after the time already worked out.
    let mut later = Outage::at("zone-later", "run_once", MARCH_13)?;
    later.pass(MARCH_13)?;
    later.restored_as("America/Chicago")?;
    assert_eq!(later.pass(MARCH_13 + MINUTE)?.next_due_ms, Some(MARCH_13 + HOUR));
    assert_eq!(later.acted()?, 0);
    later.pass(MARCH_13 + HOUR)?;
    later.pass(MARCH_13 + HOUR + MINUTE)?;
    assert_eq!(later.acted()?, 1);
    assert_eq!(later.journal.row("nightly", MARCH_13 + 2 * HOUR)?["next_run_ms"], MARCH_14 + HOUR);

    // Here it was an hour before, so the time already worked out is the one to act on.
    let mut earlier = Outage::at("zone-earlier", "run_once", MARCH_13)?;
    earlier.pass(MARCH_13)?;
    earlier.restored_as("America/Halifax")?;
    for at in [MARCH_13 + MINUTE, MARCH_13 + HOUR] {
        earlier.pass(at)?;
        assert_eq!(earlier.acted()?, 1);
    }
    assert_eq!(earlier.journal.row("nightly", MARCH_13 + HOUR)?["next_run_ms"], MARCH_14 - HOUR);
    Ok(())
}

#[test]
fn only_a_zone_that_does_not_exist_ends_the_schedule() -> Result<()> {
    let mut outage = Outage::at("zone-gone", "run_once", MARCH_13)?;
    // Half written, as while the system replaces it.
    outage.restored_as(ZONE)?;
    std::fs::write(outage.file(), "TZif2")?;
    outage.pass(MARCH_13)?;
    assert_eq!(outage.state(MARCH_13)?.1, "time_zone_unreadable");
    outage.unreadable()?;
    // The whole directory is away.
    let away = outage.journal.dir.join("away");
    std::fs::rename(&outage.root, &away)?;
    outage.pass(MARCH_13 + MINUTE)?;
    assert_eq!(outage.state(MARCH_13 + MINUTE)?.1, "time_zone_unreadable");
    std::fs::rename(&away, &outage.root)?;

    std::fs::remove_dir(outage.file())?;
    outage.pass(MARCH_13 + 2 * MINUTE)?;
    let row = outage.journal.row("nightly", MARCH_13 + 2 * MINUTE)?;
    assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("failed"), Some("time_zone_unavailable")));
    assert_eq!(row["state_reason"]["cause"], ZONE);
    Ok(())
}
