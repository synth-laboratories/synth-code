//! Whether the result that a review was asked about is still the newest of its comparison.
//!
//! [`super::enqueue`] replaces a review that still waits. A review that already runs is kept, so its
//! answer has to say that it is about an earlier result. The comparison decides, never the clock.
use super::comparison_key;
use crate::surface::native;
use anyhow::Result;
use rusqlite::{Transaction, params};

/// The newest grade of the comparison that `grade` belongs to, when `grade` is not the newest.
/// Only paired grades share a comparison; any other grade is its own.
pub(crate) fn newer_grade(tx: &Transaction<'_>, run: &str, grade: i64, rev: &str) -> Result<Option<i64>> {
    let Some(asked) = comparison_key(tx, run, grade, rev)? else {
        return Ok(None);
    };
    let later = tx
        .prepare("SELECT seq FROM native_domain_events WHERE run=? AND seq>? AND kind=? ORDER BY seq DESC")?
        .query_map(params![run, grade, native::PAIRED_GRADE], |row| row.get(0))?
        .collect::<rusqlite::Result<Vec<i64>>>()?;
    for seq in later {
        if comparison_key(tx, run, seq, rev)?.as_ref() == Some(&asked) {
            return Ok(Some(seq));
        }
    }
    Ok(None)
}
