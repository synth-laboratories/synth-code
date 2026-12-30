//! The engine's own inputs to Core around a provider pause: which of them still say something new,
//! and that the owner's messages go first.
//!
//! A notice that waited can be overtaken: a newer one about the same thing waits too, Core has read
//! its mail in another turn, or the owner ended the monitor or the automation that sent it. Such a
//! notice is journaled as `input.not_delivered` with the reason `superseded` and starts no turn.
use anyhow::Result;
use engine_core::lifecycle::Input;
use rusqlite::{OptionalExtension, Transaction, params};

use super::{pause, supersede_input};
use crate::node_actor::NodeActor;
use crate::run_facts::{PROVIDER_PAUSED, PROVIDER_RESUMED};
use crate::wakes::{WAKE_FIRED, core_job_failure, core_manager};

pub(super) const CORE: &str = "core";

/// SQL that is 1 for a notice `q` to Core that waited through a pause while a message of the owner
/// waits too, else 0. Without a pause the queue keeps the order of arrival.
pub(super) fn after_owner_sql() -> String {
    format!(
        "CASE WHEN q.target<>'{CORE}' OR (SELECT m.kind FROM events m WHERE m.run=q.run AND m.seq=q.message_seq)='input.received' THEN 0
              WHEN NOT EXISTS(SELECT 1 FROM input_queue o JOIN events m ON m.run=o.run AND m.seq=o.message_seq
                              WHERE o.run=q.run AND o.target=q.target AND o.status=q.status AND m.kind='input.received') THEN 0
              WHEN EXISTS(SELECT 1 FROM provider_pauses p WHERE p.run=q.run) THEN 1
              ELSE EXISTS(SELECT 1 FROM events p WHERE p.run=q.run AND p.seq>q.message_seq
                            AND p.kind IN ('{PROVIDER_PAUSED}','{PROVIDER_RESUMED}')) END"
    )
}

/// Whether a newer notice that says the same as the one at `message_seq` waits for Core. As when a wake
/// fires (`wakes::emit_inner`): a deadline or a monitor's fire for the same source replaces an older one,
/// and a failed job's, a late answer's or Manager's wake stands for all such mail. Other signals each name an event of their own.
pub(super) fn newer_waits(tx: &Transaction<'_>, run: &str, message_seq: i64) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(
           SELECT 1 FROM events mine
           JOIN input_queue q ON q.run=mine.run AND q.target=?3 AND q.status=?4 AND q.message_seq>mine.seq
           JOIN events newer ON newer.run=q.run AND newer.seq=q.message_seq AND newer.kind=mine.kind
             AND json_extract(newer.payload,'$.key')=json_extract(mine.payload,'$.key')
           WHERE mine.run=?1 AND mine.seq=?2 AND mine.kind=?5
             AND (json_extract(mine.payload,'$.key') IN (?6,?7,?8)
               OR (json_type(mine.payload,'$.trigger.signal') IS NULL
                 AND json_extract(newer.payload,'$.trigger.monitor.monitor.source')
                   IS json_extract(mine.payload,'$.trigger.monitor.monitor.source'))))",
        params![run, message_seq, CORE, Input::Queued.phase(), WAKE_FIRED, core_job_failure::KEY, core_manager::KEY,
                core_job_failure::LATE_ANSWER.key],
        |row| row.get(0),
    )?)
}

/// Whether the queued input `id` to Core, a notice whose fact is at `message_seq`, has nothing left to say.
pub(super) fn outdated(tx: &Transaction<'_>, run: &str, id: &str, target: &str, message_seq: i64) -> Result<bool> {
    if target != CORE {
        return Ok(false);
    }
    let key: Option<String> = tx
        .query_row(
            "SELECT json_extract(payload,'$.key') FROM events WHERE run=? AND seq=? AND kind=?",
            params![run, message_seq, WAKE_FIRED],
            |row| row.get(0),
        )
        .optional()?;
    let Some(key) = key else { return Ok(false) };
    let answered = || Ok::<_, anyhow::Error>(!NodeActor { run, id: CORE }.lost_since(tx, message_seq)?);
    if let Some(news) = core_job_failure::news(&key) {
        return Ok(core_job_failure::all_read(tx, run, news)? && answered()?);
    }
    Ok(match key.as_str() {
        core_manager::KEY => core_manager::all_read(tx, run)? && answered()?,
        // Until its first turn a wake is withdrawn together with its sender.
        _ => {
            pause::begun(tx, run, id)?
                && (crate::automations::control::withdrawn(tx, run, &key)?
                    || crate::monitors::store::occurrence_ended(tx, run, id)?)
        }
    })
}

/// Settles the notice `id`, and the monitor occurrence that it carried, as superseded.
pub(super) fn drop_outdated(tx: &Transaction<'_>, run: &str, id: &str) -> Result<()> {
    supersede_input(tx, run, id)?;
    crate::monitors::store::mark_occurrences_superseded_by_inputs(tx, run, &[id.to_owned()])
}
