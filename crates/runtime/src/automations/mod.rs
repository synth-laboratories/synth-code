//! Automations: a check on a stream, a schedule, an event, a state machine or a DAG of commands,
//! each approved by the owner once and then run by this process.
//!
//! The ticker is the only thing that fires them ([`tick::pass`], inside `wakes::ticker::journal_pass`),
//! so they run with every client closed and once however many are open. State lives in the
//! journal's own database ([`store`]): a change, its fact, its history and its action are one
//! transaction. Agents ask through [`tool`] and the owner's card ([`approval`]); the owner acts
//! through [`control`]; both clients read [`projection`].
pub(crate) mod approval;
pub(crate) mod control;
mod cron;
mod events;
pub(crate) mod jobs;
pub(crate) mod model;
pub(crate) mod projection;
pub(crate) mod store;
pub(crate) mod tick;
pub(crate) mod tool;
mod zone;

pub(crate) use control::{Control, Link};
pub(crate) use store::SCHEMA;

/// Whether `monitor` belongs to a live automation, which alone may change it.
pub(crate) fn owns_monitor(db: &rusqlite::Connection, run: &str, monitor: &str) -> anyhow::Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM automations_v1 WHERE run=?1 AND phase<>?2
           AND (?3=?4||id OR json_extract(definition,'$.check.monitor_id')=?3))",
        rusqlite::params![run, store::Phase::Removed.as_str(), monitor, tick::MONITOR_PREFIX],
        |row| row.get(0),
    )?)
}

#[cfg(test)]
mod tests;
