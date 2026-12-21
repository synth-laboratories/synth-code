//! The owner's own monitor controls in the window, in words.
//!
//! An owner pause, resume or remove is a decision, not a fault: the digest names the actor
//! ("owner removed open reviews scheduled check at 17:58:14 UTC") so a side agent never reads
//! it as an anomaly, and a cadence review whose only news is such a control is skipped.

use anyhow::Result;
use rusqlite::{Connection, params};
use serde::Serialize;

const DAY_MS: u64 = 86_400_000;

/// One owner control of a monitor in the window.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct OwnerControl {
    pub(crate) text: String,
}

/// Owner-made `monitor.paused|resumed|removed` facts after `since`, at most `limit` rows.
pub(super) fn read(db: &Connection, run: &str, since: i64, limit: i64) -> Result<Vec<OwnerControl>> {
    let mut statement = db.prepare(
        "SELECT e.seq,e.kind,json_extract(e.payload,'$.identity.monitor_id'),
                json_extract(e.payload,'$.observed_at_ms')
         FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
         WHERE e.run=?1 AND e.seq>?2
           AND e.kind IN ('monitor.paused','monitor.resumed','monitor.removed')
           AND json_extract(m.actor,'$.kind')='owner'
         ORDER BY e.seq LIMIT ?3",
    )?;
    let rows = statement
        .query_map(params![run, since, limit], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, Option<String>>(2)?,
                row.get::<_, Option<i64>>(3)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows
        .into_iter()
        .map(|(_, kind, monitor, at_ms)| OwnerControl { text: sentence(&kind, monitor.as_deref(), at_ms) })
        .collect())
}

fn sentence(kind: &str, monitor: Option<&str>, at_ms: Option<i64>) -> String {
    let verb = match kind {
        "monitor.paused" => "paused",
        "monitor.resumed" => "resumed",
        _ => "removed",
    };
    let name = monitor.map_or_else(|| "a monitor".to_owned(), display_name);
    match at_ms.and_then(|ms| u64::try_from(ms).ok()).filter(|ms| *ms > 0) {
        Some(ms) => format!("owner {verb} {name} at {} UTC", clock(ms)),
        None => format!("owner {verb} {name}"),
    }
}

/// A monitor's name in words: `open-reviews-scheduled-check` reads "open reviews scheduled
/// check"; a panel's `panel.<id>.stale|shape` reads "<id> panel stale-data|schema check".
pub(crate) fn display_name(monitor: &str) -> String {
    let words = |text: &str| text.replace(['-', '_', '.'], " ");
    if let Some(rest) = monitor.strip_prefix("panel.")
        && let Some((panel, check)) = rest.rsplit_once('.')
    {
        let check = match check {
            "stale" => "stale-data check",
            "shape" => "schema check",
            other => return format!("{} panel {}", words(panel), words(other)),
        };
        return format!("{} panel {check}", words(panel));
    }
    words(monitor)
}

fn clock(ms: u64) -> String {
    let seconds = (ms % DAY_MS) / 1000;
    format!("{:02}:{:02}:{:02}", seconds / 3600, (seconds / 60) % 60, seconds % 60)
}

#[cfg(test)]
mod tests {
    #[test]
    fn sentence_names_the_owner_verb_monitor_and_clock_time() {
        assert_eq!(
            super::sentence("monitor.removed", Some("open-reviews-scheduled-check"), Some(1_797_703_094_468)),
            "owner removed open reviews scheduled check at 17:58:14 UTC",
        );
        assert_eq!(super::sentence("monitor.paused", Some("m"), None), "owner paused m");
        assert_eq!(
            super::display_name("panel.live-open-reviews.stale"),
            "live open reviews panel stale-data check",
        );
    }
}
