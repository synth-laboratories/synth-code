//! 09B (qna39): Core may end a step with nothing when its answer is the wake turn's to give (it
//! delegated and the subagents have not reported). That is a clean end, not a provider fault:
//! the step is admitted, the turn completes with no final message, and `turn.awaiting_wake
//! {step, pending}` says why. An empty step with nothing of its own pending stays a fault.

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Serialize;

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::step_inbox::Drained;
use crate::turn_steps::StepKey;

pub(crate) const KIND: &str = "turn.awaiting_wake";

/// Subagents this turn opened whose result has not yet been delivered to Core: each wakes Core
/// when it settles. Delivered means its settlement message reached Core's inbox and a step
/// consumed it (or this step drains it now); a refused settlement will never wake Core. Facts
/// after this step's first request are ignored, so a replay re-derives the same request bytes.
/// A row this step delivered is consumed at that request's own seq, so a resend, which drains
/// nothing, still counts it as delivered.
pub(crate) fn pending(tx: &Connection, key: &StepKey<'_>, drained: &Drained) -> Result<Vec<String>> {
    let bound: i64 = tx
        .query_row(
            "SELECT requested_seq FROM turn_steps WHERE run=? AND turn=? AND step=?",
            params![key.run, key.turn, key.step],
            |row| row.get(0),
        )
        .optional()?
        .unwrap_or(i64::MAX);
    let drained = serde_json::to_string(drained.events())?;
    let mut statement = tx.prepare(
        "SELECT json_extract(o.payload,'$.display_name') FROM events o
           JOIN fact_metadata m ON m.run=o.run AND m.seq=o.seq
          WHERE o.run=?1 AND o.kind='node.opened' AND m.turn=?2 AND o.seq<?3
            AND NOT EXISTS(
                SELECT 1 FROM events a JOIN inbox i ON i.run=a.run AND i.seq=a.seq
                 WHERE a.run=o.run AND a.kind='agent.message' AND a.seq>o.seq AND a.seq<?3
                   AND json_extract(a.payload,'$.from')=json_extract(o.payload,'$.display_name')
                   AND json_extract(a.payload,'$.to')='core'
                   AND json_extract(a.payload,'$.settlement_cause') IS NOT NULL
                   AND (i.consumed<=?3
                        OR a.seq IN (SELECT value FROM json_each(?4))))
            AND NOT EXISTS(
                SELECT 1 FROM events r WHERE r.run=o.run AND r.kind='agent.message_refused'
                   AND r.seq>o.seq AND r.seq<?3
                   AND json_extract(r.payload,'$.from')=json_extract(o.payload,'$.display_name'))
          ORDER BY o.seq",
    )?;
    let rows = statement.query_map(params![key.run, key.turn, bound, drained], |row| row.get::<_, Option<String>>(0))?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?.into_iter().flatten().collect())
}

#[derive(Serialize)]
struct Awaiting<'a> {
    step: u32,
    pending: &'a [String],
}

pub(crate) fn record(tx: &Transaction<'_>, key: &StepKey<'_>, answered: i64, pending: &[String]) -> Result<()> {
    append_explicit(
        tx, key.run, KIND, answered, Awaiting { step: key.step, pending },
        FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::Turn(key.turn),
            subject: SubjectId::Turn(key.turn), turn: Some(key.turn), kind_version: 1,
        },
    )?;
    Ok(())
}
