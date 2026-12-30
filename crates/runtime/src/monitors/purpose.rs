//! What an agent says for the person that its monitor watches, and until when. It decides nothing.
//!
//! It stands beside the monitor and never in it: a released version refuses a spec, a proposal or a wake
//! with a field it does not know, and passes over a table it does not know. The digest binds the words to
//! the exact spec they were said of, so one that another version changed or made again shows none.
use super::model::{MonitorSpec, SpecInvalid};
use anyhow::Result;
use engine_core::limits::MONITOR_PURPOSE_CHARS_MAX;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use sha2::{Digest, Sha256};

/// One line of plain text for the person, or nothing.
pub(super) fn check(purpose: Option<&str>) -> Result<(), SpecInvalid> {
    let fits = |text: &str| {
        !text.trim().is_empty() && text.chars().count() <= MONITOR_PURPOSE_CHARS_MAX && !text.chars().any(char::is_control)
    };
    if purpose.is_none_or(fits) { Ok(()) } else { Err(SpecInvalid::PurposeInvalid { max: MONITOR_PURPOSE_CHARS_MAX }) }
}

/// Keep PURPOSE for `id` as SPEC defines it, also while that spec still waits for the owner's approval.
pub(super) fn keep(tx: &Transaction, run: &str, id: &str, spec: &MonitorSpec, purpose: Option<&str>) -> Result<()> {
    let spec = digest(spec)?;
    match purpose {
        Some(purpose) => tx.execute(
            "INSERT OR REPLACE INTO monitor_purposes_v1(run,id,spec_sha256,purpose) VALUES(?1,?2,?3,?4)",
            params![run, id, spec, purpose],
        )?,
        None => tx.execute(
            "DELETE FROM monitor_purposes_v1 WHERE run=?1 AND id=?2 AND spec_sha256=?3",
            params![run, id, spec],
        )?,
    };
    Ok(())
}

pub(crate) fn of(db: &Connection, run: &str, id: &str, spec: &MonitorSpec) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT purpose FROM monitor_purposes_v1 WHERE run=?1 AND id=?2 AND spec_sha256=?3",
            params![run, id, digest(spec)?],
            |row| row.get(0),
        )
        .optional()?)
}

/// The monitor is gone, or another one takes its name.
pub(super) fn forget(tx: &Transaction, run: &str, id: &str) -> Result<()> {
    tx.execute("DELETE FROM monitor_purposes_v1 WHERE run=?1 AND id=?2", params![run, id])?;
    Ok(())
}

fn digest(spec: &MonitorSpec) -> Result<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(spec)?)))
}
