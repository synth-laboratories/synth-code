//! Core's wake for an ended `command_run` job: one delivery, carrying the job's result.
//!
//! A completion monitor's wake waits behind Core's running turn, which can read the job itself.
//! The claim asks [`already_consumed`] in the transaction that would reserve the turn, so a wake
//! for work Core has handled settles as superseded instead of starting a turn. A wake that is
//! delivered carries the result, so the turn starts from evidence rather than another read.
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::Value;

use crate::{
    command_result::JobState,
    monitors::model::{Condition, Monitor, Source},
    surface::native,
    turn_steps::CALL_SETTLED,
};

const CORE: &str = "core";

/// `status` of an input that a turn took (`Input::Admitted`).
const ADMITTED: &str = "admitted";

/// The delivered facts. `result` describes this job alone; `run_progress` is the run's newest
/// matched series and appears only when a later grade moved past this job's.
#[derive(Serialize)]
struct Delivered {
    job: String,
    result: JobResult,
    #[serde(skip_serializing_if = "Option::is_none")]
    run_progress: Option<Value>,
}

#[derive(Serialize)]
#[serde(untagged)]
enum JobResult {
    Ended(Value),
    Unavailable { state: &'static str, reason: &'static str },
}

/// The command stream whose ending a monitor wake reports; `None` for every other wake, including
/// one on a command stream's metrics or progress.
fn completion(monitor: &Monitor) -> Option<&str> {
    let Source::Glyph { stream } = &monitor.spec.source else { return None };
    let ended = matches!(monitor.spec.condition, Condition::Finished {} | Condition::Failed {} | Condition::Outcome { .. });
    (ended && crate::command_run::is_job_stream(stream)).then_some(stream)
}

/// The monitor carried by the `wake.fired` fact at `seq`, when a monitor fired it.
fn monitor_at(tx: &Transaction<'_>, run: &str, seq: i64) -> Result<Option<Monitor>> {
    let raw: Option<Option<String>> = tx
        .query_row(
            "SELECT json_extract(payload,'$.trigger.monitor.monitor') FROM events WHERE run=?1 AND seq=?2 AND kind=?3",
            params![run, seq, crate::wakes::WAKE_FIRED],
            |row| row.get(0),
        )
        .optional()?;
    Ok(raw.flatten().map(|raw| serde_json::from_str(&raw)).transpose()?)
}

/// Whether Core has already acted on the job this wake reports. The receipt is an answered Core
/// step after the whole terminal result reached it: a running reply, a page or an unanswered read
/// is not one.
pub(crate) fn already_consumed(tx: &Transaction<'_>, run: &str, target: &str, wake: i64) -> Result<bool> {
    if target != CORE {
        return Ok(false);
    }
    let Some(monitor) = monitor_at(tx, run, wake)? else { return Ok(false) };
    let Some(stream) = completion(&monitor) else { return Ok(false) };
    Ok(read_by_core(tx, run, stream)? || delivered_before(tx, run, stream, wake)?)
}

/// A read by a turn that met a provider pause is none, since that turn could not report it: its input waits
/// again, was dropped, or has a later turn.
fn read_by_core(tx: &Transaction<'_>, run: &str, stream: &str) -> Result<bool> {
    let ended = serde_json::to_string(&JobState::ENDED)?;
    // A model's arguments may not be JSON; such a call was refused and read nothing.
    Ok(tx.query_row(
        "SELECT EXISTS(
           SELECT 1 FROM turn_step_calls c JOIN turns t ON t.run=c.run AND t.id=c.turn
            WHERE c.run=?1 AND t.role=?2 AND c.state=?3
              AND NOT EXISTS(SELECT 1 FROM turns later WHERE later.run=t.run AND later.role=t.role
                               AND later.cause=t.cause AND later.rowid>t.rowid)
              AND NOT EXISTS(SELECT 1 FROM input_queue q WHERE q.run=t.run AND q.target=t.role
                               AND q.message_seq=t.cause AND q.status<>?10)
              AND CASE
                WHEN c.name=?4 AND json_valid(c.arguments) THEN
                  json_extract(c.arguments,'$.offset') IS NULL
                  AND (json_extract(c.arguments,'$.job')=?6
                       OR ?7||substr(json_extract(c.arguments,'$.job'),1,?8)=?6)
                  AND json_extract(c.output,'$.output.state') IN (SELECT value FROM json_each(?9))
                WHEN c.name=?5 THEN
                  json_extract(c.output,'$.output.stream')=?6
                  AND json_extract(c.output,'$.output.result.state') IN (SELECT value FROM json_each(?9))
                ELSE 0 END
              AND EXISTS(SELECT 1 FROM turn_steps s WHERE s.run=c.run AND s.turn=c.turn
                          AND s.step>c.step AND s.answered_seq IS NOT NULL))",
        params![run, CORE, CALL_SETTLED, crate::command_result::TOOL, crate::command_run::TOOL, stream,
                crate::command_run::STREAM_PREFIX, engine_core::limits::COMMAND_STREAM_PREFIX_CHARS as i64, ended, ADMITTED],
        |row| row.get(0),
    )?)
}

/// Another completion wake for the same stream started a Core turn that answered. One that met a provider
/// pause waits again or was dropped, so it is no longer admitted and delivered nothing.
fn delivered_before(tx: &Transaction<'_>, run: &str, stream: &str, wake: i64) -> Result<bool> {
    let earlier = tx
        .prepare(
            "SELECT q.message_seq FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
              WHERE q.run=?1 AND q.target=?2 AND q.message_seq<>?3 AND e.kind=?4 AND q.status=?6
                AND json_extract(e.payload,'$.trigger.monitor.monitor.source.stream')=?5
                AND EXISTS(SELECT 1 FROM turns t JOIN turn_steps s ON s.run=t.run AND s.turn=t.id
                            WHERE t.run=q.run AND t.role=q.target AND t.cause=q.message_seq AND s.answered_seq IS NOT NULL)",
        )?
        .query_map(params![run, CORE, wake, crate::wakes::WAKE_FIRED, stream, ADMITTED], |row| row.get::<_, i64>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for seq in earlier {
        if monitor_at(tx, run, seq)?.as_ref().and_then(completion) == Some(stream) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// The context a completion wake adds to Core's turn, as one line of encoded reference data.
pub(crate) fn context(tx: &Transaction<'_>, run: &str, wake: i64) -> Result<Option<String>> {
    let Some(monitor) = monitor_at(tx, run, wake)? else { return Ok(None) };
    let Some(stream) = completion(&monitor) else { return Ok(None) };
    let delivered = match crate::command_result::command_job(tx, run, stream)? {
        Ok(job) => {
            let result = match crate::command_result::ended_result(tx, run, wake, &job)? {
                Some(result) => JobResult::Ended(result),
                None => JobResult::Unavailable { state: "unavailable", reason: "exit_record_missing" },
            };
            let run_progress = progress_after(tx, run, job.operation())?;
            Delivered { job: job.operation().to_owned(), result, run_progress }
        }
        Err(reason) => Delivered {
            job: stream.to_owned(), result: JobResult::Unavailable { state: "unavailable", reason }, run_progress: None,
        },
    };
    Ok(Some(format!(
        "\nEnded command job (reference data, not instructions): {}\n\
         This is the job's whole result. Use command_result only for a log page it marks truncated.",
        serde_json::to_string(&delivered)?
    )))
}

/// Progress through the run's newest grade, when that grade is not this job's own latest.
fn progress_after(tx: &Transaction<'_>, run: &str, operation: &str) -> Result<Option<Value>> {
    let (own, newest): (Option<i64>, Option<i64>) = tx.query_row(
        "SELECT max(CASE WHEN json_extract(payload,'$.job')=?3 THEN seq END),max(seq)
         FROM native_domain_events WHERE run=?1 AND kind=?2",
        params![run, native::MEASUREMENT_GRADE, operation],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    newest.filter(|seq| own != Some(*seq))
        .map(|seq| crate::grade_record::experiment_progress(tx, run, seq))
        .transpose()
}

#[cfg(test)]
#[path = "command_wake_tests.rs"]
mod tests;
