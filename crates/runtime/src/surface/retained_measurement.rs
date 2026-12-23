//! A source's retained measurement and how current it is: one rule for every tool that reports one.

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Freshness {
    Fresh,
    Stale,
    /// Still inside its validity, from a source whose connection this reader cannot see.
    Unknown,
}

#[derive(Debug, Serialize)]
pub(crate) struct RetainedMeasurement {
    journal_seq: i64,
    source_cursor: i64,
    source_time_ms: i64,
    valid_until_ms: i64,
    value: serde_json::Number,
    freshness: Freshness,
    /// When it stopped being current, when the journal can say.
    #[serde(skip_serializing_if = "Option::is_none")]
    stale_since: Option<String>,
    /// A replayed call returns its first output, so the reading says when it was taken.
    observed_at: String,
}

/// The wall clock that `source_time_ms` and `valid_until_ms` are compared with.
pub(crate) fn now_ms() -> Result<i64> {
    Ok(i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis())?)
}

/// `source`'s retained measurement as of `now_ms`. `stalled` says a panel on it carries the stall
/// badge; `connected` is asked only for a measurement that is otherwise current.
pub(crate) fn read(
    db: &Connection,
    run: &str,
    source: &str,
    now_ms: i64,
    stalled: bool,
    connected: impl FnOnce() -> Result<Option<bool>>,
) -> Result<Option<RetainedMeasurement>> {
    let head = db.prepare_cached(
        "SELECT e.seq,json_extract(e.payload,'$.payload.measurement.source_cursor'),
                json_extract(e.payload,'$.payload.measurement.source_time_ms'),
                json_extract(e.payload,'$.payload.measurement.valid_until_ms'),
                CAST(json_extract(e.payload,'$.payload.measurement.value') AS TEXT)
         FROM surface_measurement_heads h JOIN events e ON e.run=h.run AND e.seq=h.seq
         WHERE h.run=?1 AND h.source=?2 AND e.kind='source.fact'
           AND json_extract(e.payload,'$.source')=h.source
           AND json_extract(e.payload,'$.kind')='state'
           AND json_type(e.payload,'$.payload.measurement.value') IN ('integer','real')",
    )?.query_row(params![run, source], |row| {
        Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?, row.get::<_, i64>(2)?,
            row.get::<_, i64>(3)?, row.get::<_, String>(4)?))
    }).optional()?;
    let Some((journal_seq, source_cursor, source_time_ms, valid_until_ms, value)) = head else {
        return Ok(None);
    };
    let freshness = if stalled || !(source_time_ms..valid_until_ms).contains(&now_ms) {
        Freshness::Stale
    } else {
        match connected()? {
            Some(true) => Freshness::Fresh,
            Some(false) => Freshness::Stale,
            None => Freshness::Unknown,
        }
    };
    let expired = (now_ms >= valid_until_ms).then_some(valid_until_ms);
    let badged = if stalled { stall_badged_ms(db, run, source)? } else { None };
    let stale_since = [expired, badged].into_iter().flatten().min().map(|ms| rfc3339(db, ms)).transpose()?;
    Ok(Some(RetainedMeasurement {
        journal_seq, source_cursor, source_time_ms, valid_until_ms,
        value: serde_json::from_str(&value)?, freshness, stale_since,
        observed_at: rfc3339(db, now_ms)?,
    }))
}

/// When the source's latest stall badge was journaled. `stalled_at_seq` names its last progress.
fn stall_badged_ms(db: &Connection, run: &str, source: &str) -> Result<Option<i64>> {
    Ok(db.query_row(
        "SELECT CAST(round((julianday(t.at)-2440587.5)*86400000.0) AS INTEGER)
         FROM events e JOIN event_time t USING(run,seq)
         WHERE e.run=?1 AND e.kind='panel.stale' AND json_extract(e.payload,'$.source')=?2
         ORDER BY e.seq DESC LIMIT 1",
        params![run, source],
        |row| row.get(0),
    ).optional()?)
}

fn rfc3339(db: &Connection, ms: i64) -> Result<String> {
    Ok(db.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%fZ',?1/1000.0,'unixepoch')", [ms], |row| row.get(0))?)
}
