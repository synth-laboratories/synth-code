use super::*;
use anyhow::{anyhow, bail};
use serde_json::json;

mod passes;

const RUN: &str = "set-aside-run";

struct Fixture {
    dir: std::path::PathBuf,
    db: Connection,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

fn fixture(label: &str) -> Result<Fixture> {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let dir = std::env::temp_dir().join(format!("set-aside-{label}-{}-{nanos}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.commit()?;
    Ok(Fixture { dir, db })
}

impl Fixture {
    fn told(&self) -> Result<Vec<String>> {
        Ok(self
            .db
            .prepare("SELECT payload FROM events WHERE run=?1 AND kind=?2 ORDER BY seq")?
            .query_map([RUN, SET_ASIDE], |row| row.get(0))?
            .collect::<rusqlite::Result<_>>()?)
    }

    fn count(&self, sql: &str) -> Result<i64> {
        Ok(self.db.query_row(sql, [], |row| row.get(0))?)
    }
}

const WAKE: Row<'static> = Row { kind: RowKind::Wake, run: RUN, id: "core/a", label: "a" };

#[test]
fn a_failing_row_leaves_nothing_behind_and_is_told_once() -> Result<()> {
    let mut journal = fixture("once")?;
    for at in 1..=3 {
        let tx = journal.db.transaction()?;
        let kept = guard(&tx, WAKE, at, || -> Result<()> {
            crate::journal::append_test_fact(&tx, RUN, "run.started", 1, json!({}))?;
            Err(anyhow!("wake_condition_invalid"))
        })?;
        assert!(kept.is_none());
        assert_eq!(guard(&tx, Row { id: "core/b", ..WAKE }, at, || Ok(7))?, Some(7));
        assert!(retry_wanted(&tx, at)?);
        tx.commit()?;
    }
    assert_eq!(journal.count("SELECT count(*) FROM events WHERE kind='run.started'")?, 1);
    let told = journal.told()?;
    assert_eq!(told.len(), 1, "{told:?}");
    assert!(told[0].contains("\"row\":\"wake\"") && told[0].contains("wake_condition_invalid"), "{told:?}");

    // It works again, and a later failure is a new one.
    let tx = journal.db.transaction()?;
    guard(&tx, WAKE, 4, || Ok(()))?;
    assert_eq!(standing(&tx, RUN, RowKind::Wake, WAKE.id)?, None);
    assert!(!retry_wanted(&tx, 4)?);
    guard(&tx, WAKE, 5, || -> Result<()> { bail!("again") })?;
    tx.commit()?;
    assert_eq!(journal.told()?.len(), 2);
    Ok(())
}

#[test]
fn a_fault_of_the_journal_still_ends_the_pass() -> Result<()> {
    let mut journal = fixture("fault")?;
    let locked = || rusqlite::Error::SqliteFailure(rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_BUSY), None);
    let full = || rusqlite::Error::SqliteFailure(rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_FULL), None);
    let tx = journal.db.transaction()?;
    assert!(guard(&tx, WAKE, 1, || -> Result<()> { Err(anyhow::Error::from(locked()).context("wake")) }).is_err());
    drop(tx);
    assert!(guard_startup(&mut journal.db, WAKE, |_| Err(full().into())).is_err());
    assert!(journal.told()?.is_empty());
    // A stored row the journal can read and this build cannot is the row's own fault.
    let malformed = journal.db.query_row("SELECT json_extract('{','$.a')", [], |row| row.get::<_, String>(0));
    let Err(malformed) = malformed else { bail!("a malformed stored row was read") };
    assert!(!is_journal_fault(&malformed.into()));
    Ok(())
}

#[test]
fn a_session_that_cannot_take_the_notice_does_not_stop_the_pass_either() -> Result<()> {
    let mut journal = fixture("no-journal")?;
    let tx = journal.db.transaction()?;
    let nowhere = Row { run: "no-such-run", ..WAKE };
    assert!(guard(&tx, nowhere, 1, || -> Result<()> { bail!("broken") })?.is_none());
    assert_eq!(standing(&tx, "no-such-run", RowKind::Wake, WAKE.id)?.as_deref(), Some("broken"));
    tx.commit()?;
    Ok(())
}

#[test]
fn a_row_that_is_gone_is_forgotten() -> Result<()> {
    let mut journal = fixture("gone")?;
    let tx = journal.db.transaction()?;
    guard(&tx, WAKE, 1, || -> Result<()> { bail!("broken") })?;
    guard(&tx, Row { kind: RowKind::Effect, ..WAKE }, 1, || -> Result<()> { bail!("broken") })?;
    assert!(!retry_wanted(&tx, 2 + SET_ASIDE_GONE_MS)?);
    assert_eq!(standing(&tx, RUN, RowKind::Wake, WAKE.id)?, None);
    // Only a restart tries this one again, so only a restart may forget it.
    assert!(standing(&tx, RUN, RowKind::Effect, WAKE.id)?.is_some());
    Ok(())
}

#[test]
fn the_cause_is_one_bounded_line() -> Result<()> {
    let text = cause_text(&anyhow!("first\nsecond {}", "x".repeat(2 * SET_ASIDE_CAUSE_CHARS_MAX)));
    assert!(text.starts_with("first second x") && !text.contains('\n'));
    assert_eq!(text.chars().count(), SET_ASIDE_CAUSE_CHARS_MAX + 1);
    for kind in RowKind::TICKED {
        assert_eq!(serde_json::to_string(&kind)?, format!("\"{}\"", kind.as_str()));
    }
    Ok(())
}
