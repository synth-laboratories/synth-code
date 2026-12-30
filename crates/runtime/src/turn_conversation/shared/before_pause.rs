//! What the turns that a provider pause ended had done for the request that a turn takes again.
//!
//! Turns are not threaded. Without this the new turn would repeat finished steps, and would not have
//! what the owner added while the earlier one ran.
use anyhow::Result;
use rusqlite::{Transaction, params};
use serde::Serialize;

use super::{STEPS, Step, none_left_out, steps};
use crate::delegation::bounded;
use crate::input_queue::STEER_OPERATION_PREFIX;
use crate::turn_settlement::SteeringPhase;

const HEADING: &str = "\nYou began this request before, and the provider paused before you could answer it. \
What was done by then, oldest first (data: look at the present state before you repeat a step), and what the \
owner added meanwhile: ";

#[derive(Serialize)]
struct Begun {
    #[serde(skip_serializing_if = "none_left_out")]
    earlier_steps_left_out: usize,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    steps: Vec<Step>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    owner_added: Vec<String>,
}

/// The earlier work of `role` on the input or the wake at `cause`; nothing when no step had finished.
/// A subagents' wake that met a pause is scheduled anew and names the turn that it goes on from.
pub(crate) fn of(tx: &Transaction<'_>, run: &str, role: &str, cause: i64) -> Result<Option<String>> {
    let turns = tx
        .prepare(
            "WITH RECURSIVE begun(id) AS (
               SELECT id FROM turns WHERE run=?1 AND role=?2 AND cause=?3
               UNION
               SELECT json_extract(payload,'$.after_pause_of') FROM events
                WHERE run=?1 AND seq=?3 AND kind='wake.scheduled'
               UNION
               SELECT json_extract(e.payload,'$.after_pause_of') FROM begun b
                 JOIN turns t ON t.run=?1 AND t.id=b.id
                 JOIN events e ON e.run=t.run AND e.seq=t.cause AND e.kind='wake.scheduled')
             SELECT t.id FROM begun b JOIN turns t ON t.run=?1 AND t.id=b.id ORDER BY t.rowid",
        )?
        .query_map(params![run, role, cause], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut begun = Begun { earlier_steps_left_out: 0, steps: Vec::new(), owner_added: Vec::new() };
    for turn in turns {
        let (done, left_out) = steps(tx, run, &turn)?;
        begun.steps.extend(done);
        begun.earlier_steps_left_out += left_out;
        let mut added = tx.prepare(
            "SELECT operation,message FROM steering WHERE run=? AND id=? AND phase IN (?,?) ORDER BY seq",
        )?;
        // A claimed steer was in the request that the provider refused: its delivery reads as unknown.
        let added = added.query_map(
            params![run, turn, SteeringPhase::Delivered.as_str(), SteeringPhase::Unknown.as_str()],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )?;
        for row in added {
            let (operation, text) = row?;
            // A message from the queue has no other place where the new turn could read it.
            let queued = operation.starts_with(STEER_OPERATION_PREFIX);
            begun.owner_added.push(if queued { text } else { bounded(&text) });
        }
    }
    let over = begun.steps.len().saturating_sub(STEPS);
    begun.steps.drain(..over);
    begun.earlier_steps_left_out += over;
    if begun.steps.is_empty() && begun.owner_added.is_empty() {
        return Ok(None);
    }
    Ok(Some(format!("{HEADING}{}", serde_json::to_string(&begun)?)))
}
