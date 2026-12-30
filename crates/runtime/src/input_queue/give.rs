//! The owner gives a message that waits in the queue to Core now.
//!
//! The message never leaves the queue before a turn has it. Where the running turn takes additions, it is
//! bound to that turn in one step and read with the next model request; if the turn ends first, it waits
//! again in its old place. Where it does not, the message goes before the older ones and the turn is
//! stopped. Asked again for the same message, the runtime says where it is and does nothing.
use anyhow::{Result, ensure};
use engine_core::input_queue::{Delivery, SteeringPhase};
use engine_core::lifecycle::{EntityId, Input};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Serialize;

use super::{InputReceipt, STEER_OPERATION_PREFIX, Stored, append_status, decode_row, owner_submitted, persist, refusal, require, resolve_parts, stored_row};
use crate::turn_actor::{JobPhase, Steering};
use crate::turn_settlement::SteeringPhase as ControlPhase;

/// Where a message is after the owner gave it to Core.
#[derive(Serialize)]
pub(crate) struct Given {
    #[serde(flatten)]
    input: InputReceipt,
    /// The turn that this request stops, so that the message can start the next one.
    #[serde(skip_serializing_if = "Option::is_none")]
    stopping: Option<String>,
}

pub(crate) fn give(db: &mut Connection, run: &str, id: &str) -> Result<Given> {
    let tx = db.transaction()?;
    let input = require(&tx, run, id)?;
    ensure!(owner_submitted(&tx, run, input.message_seq)?, "input_not_of_the_owner");
    let taken = matches!(input.entry.outcome(), Input::Admitted { .. } | Input::Steered { .. });
    if taken || (*input.entry.outcome() == Input::Queued && !input.entry.ready()) {
        return Ok(Given { input: input.receipt(), stopping: None });
    }
    let target = &input.entry.submission().target.0;
    let running: Option<(String, i64, String)> = tx
        .query_row(
            &format!(
                "SELECT j.id,j.seq,j.phase FROM jobs j JOIN turns t USING(run,id)
                 WHERE j.run=? AND t.role=? AND j.phase IN ({}) ORDER BY j.seq DESC LIMIT 1",
                crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
            ),
            params![run, target],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    if let Some((turn, reservation, _)) = &running
        && crate::step_steering::admits(&tx, run, turn, *reservation)?
    {
        let next = input.entry.evidence(Delivery::Give { turn: &EntityId(turn.clone()) })
            .map_err(|error| refusal(run, id, error))?;
        let given = persist(&tx, run, input, next, "input.queued")?.receipt();
        tx.commit()?;
        return Ok(Given { input: given, stopping: None });
    }
    input.entry.may_go_first().map_err(|error| refusal(run, id, error))?;
    let given = put_first(&tx, run, input)?.receipt();
    tx.commit()?;
    // The message is first already, so a stop that fails or is lost leaves it waiting.
    let mut stopping = None;
    if let Some((turn, _, phase)) = running
        && matches!(JobPhase::from_storage(&phase)?, JobPhase::Running | JobPhase::AwaitingApproval)
    {
        crate::turn_settlement::cancel(db, run, &turn)?;
        stopping = Some(turn);
    }
    Ok(Given { input: given, stopping })
}

/// The row itself moves: Synth Code 0.0.7 orders the queue by it too, and refuses an entry with a field that it does not know.
fn put_first(tx: &Transaction<'_>, run: &str, input: Stored) -> Result<Stored> {
    let id = &input.entry.submission().id.0;
    let older: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_queue o JOIN input_queue q ON o.run=q.run AND o.target=q.target
                       WHERE q.run=? AND q.id=? AND o.status=q.status AND o.rowid<q.rowid)",
        params![run, id],
        |row| row.get(0),
    )?;
    if !older {
        return Ok(input);
    }
    let status_seq = append_status(tx, run, input.status_seq, "input.queued", &input.entry, Some(&input.entry), None)?;
    let moved = tx.execute(
        "UPDATE input_queue SET rowid=(SELECT min(rowid)-1 FROM input_queue),status_seq=? WHERE run=? AND id=? AND status_seq=?",
        params![status_seq, run, id, input.status_seq],
    )?;
    ensure!(moved == 1, "input_status_conflict");
    Ok(Stored { status_seq, ..input })
}

/// When the oldest message that the owner gave to `turn`, and that no request holds yet, was given.
pub(crate) fn given_at(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<i64>> {
    Ok(tx.query_row(
        "SELECT min(status_seq) FROM input_queue WHERE run=? AND steer_turn=? AND steer_phase=?",
        params![run, turn, SteeringPhase::Pending.as_str()],
        |row| row.get(0),
    )?)
}

/// Takes that message for the next request of `turn`. Its row in `steering` carries the whole text, as for a typed steer.
pub(crate) fn claim_for_step(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<Steering>> {
    let Some(input) = tx.query_row(
        "SELECT entry,message_seq,status_seq FROM input_queue WHERE run=? AND steer_turn=? AND steer_phase=?
         ORDER BY status_seq LIMIT 1",
        params![run, turn, SteeringPhase::Pending.as_str()],
        stored_row,
    ).optional()?.map(decode_row).transpose()? else {
        return Ok(None);
    };
    let submission = input.entry.submission();
    let operation = format!("{STEER_OPERATION_PREFIX}{}", submission.id.0);
    let message = resolve_parts(tx, run, &submission.parts)?;
    let message_seq = input.message_seq;
    let next = input.entry.evidence(Delivery::ClaimSteer { turn: &EntityId(turn.to_owned()) })?;
    persist(tx, run, input, next, "input.steer_claimed")?;
    tx.execute(
        "INSERT INTO steering(run,id,operation,message,seq,phase) VALUES(?,?,?,?,?,?)",
        params![run, turn, operation, message, message_seq, ControlPhase::StepClaimed.as_str()],
    )?;
    Ok(Some(Steering { operation, message }))
}
