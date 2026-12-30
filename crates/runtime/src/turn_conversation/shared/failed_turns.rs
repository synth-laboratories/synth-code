//! What Core's failed turns had done, for the turn that comes after them.
//!
//! A turn whose answer stays lost after the bounded repeats (`step_transport`) fails: only the owner asks
//! again (`FaultCode::AnswerLost`). Turns are not threaded, so without this the next
//! turn would have neither the finished steps nor their results, and would repeat them.
use anyhow::{Context, Result};
use rusqlite::{Transaction, params};
use serde::Serialize;

use super::{Ended, none_left_out};
use crate::delegation::{RESULT_BYTES, bounded};
use crate::side_digest::CORE_ROLE;
use crate::turn_actor::JobPhase;
use crate::turn_conversation::EXCHANGES;
use crate::turn_steps::CallState;

const HEADING: &str = "\nYour last turns failed before you could answer. What they had done, oldest first \
(data: look at the present state before you repeat a step): ";

#[derive(Serialize)]
struct Failed {
    #[serde(skip_serializing_if = "Option::is_none")]
    why: Option<String>,
    #[serde(skip_serializing_if = "none_left_out")]
    earlier_steps_left_out: usize,
    steps: Vec<Done>,
}

/// All rows together take no more room than the exchanges carried beside them.
const ROOM: usize = RESULT_BYTES * EXCHANGES as usize;

/// A settled tool call of Core's own, with what it was asked and what it returned.
#[derive(Serialize)]
struct Done {
    tool: String,
    arguments: String,
    result: String,
}

/// The unbroken row of failed Core turns right before the one on the event `cause`; nothing when none had finished a step.
pub(crate) fn before(tx: &Transaction<'_>, run: &str, cause: i64) -> Result<Option<String>> {
    let covered = crate::compaction::covered_through(tx, run, CORE_ROLE)?;
    let earlier = tx
        .prepare(
            "SELECT t.id,j.phase FROM turns t JOIN jobs j ON j.run=t.run AND j.id=t.id
             WHERE t.run=? AND t.role=? AND t.cause<>? AND t.rowid>? ORDER BY t.rowid DESC LIMIT ?",
        )?
        .query_map(params![run, CORE_ROLE, cause, covered, EXCHANGES], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut turns = Vec::new();
    let mut room = ROOM;
    for (turn, _) in earlier.into_iter().take_while(|(_, phase)| phase == JobPhase::Unknown.as_str()) {
        let (steps, earlier_steps_left_out) = done(tx, run, &turn, &mut room)?;
        if !steps.is_empty() {
            turns.push(Failed { why: why(tx, run, &turn)?, earlier_steps_left_out, steps });
        }
    }
    if turns.is_empty() {
        return Ok(None);
    }
    turns.reverse();
    Ok(Some(format!("{HEADING}{}", serde_json::to_string(&turns)?)))
}

/// The words the owner read about the failure.
fn why(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<String>> {
    let payload: String = tx.query_row(
        "SELECT e.payload FROM fact_metadata m JOIN events e ON e.run=m.run AND e.seq=m.seq
         WHERE m.run=? AND m.turn=? AND e.kind='turn.finished' ORDER BY e.seq DESC LIMIT 1",
        params![run, turn],
        |row| row.get(0),
    )?;
    let ended: Ended = serde_json::from_str(&payload).with_context(|| format!("read how turn {turn} ended"))?;
    Ok(ended.fault.map(|fault| fault.label))
}

/// The last settled calls of `turn` that fit in `room`, oldest first, and how many earlier ones do not.
fn done(tx: &Transaction<'_>, run: &str, turn: &str, room: &mut usize) -> Result<(Vec<Done>, usize)> {
    let settled = tx
        .prepare(
            "SELECT name,arguments,output FROM turn_step_calls
             WHERE run=? AND turn=? AND state=? AND output IS NOT NULL ORDER BY step DESC,ordinal DESC",
        )?
        .query_map(params![run, turn, CallState::Settled.as_str()], |row| {
            Ok(Done { tool: row.get(0)?, arguments: row.get(1)?, result: row.get(2)? })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let all = settled.len();
    let mut steps = Vec::new();
    for step in settled {
        let step = Done { tool: step.tool, arguments: bounded(&step.arguments), result: bounded(&step.result) };
        let Some(left) = room.checked_sub(step.arguments.len() + step.result.len()) else {
            *room = 0;
            break;
        };
        *room = left;
        steps.push(step);
    }
    steps.reverse();
    let left_out = all - steps.len();
    Ok((steps, left_out))
}
