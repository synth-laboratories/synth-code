//! Steering a stepped (Inkling) turn is refused, never dropped.
//!
//! A step turn has no live steering channel: a steer claimed by the pulse is
//! refused with `active_turn_not_steerable` and the owner's message is kept as
//! input for the next turn of the same node. Queue steers go back to `queued`
//! through `input_queue::acknowledge_steer`; steering-table steers are marked
//! rejected and their message is submitted as a fresh queued input first, so a
//! crash between the two steps keeps the message (the claimed row then settles
//! as delivery-unknown at turn end).

use anyhow::Result;
use engine_core::{EntityId, input_queue::{Part, Submission}};
use rusqlite::{Connection, params};
use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::{
    fault::FaultCode,
    journal::append_explicit,
    journal_reply::CommandReply,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};

/// Operation prefix of queue-owned steers (`input_queue::STEER_OPERATION_PREFIX`).
const QUEUE_STEER_PREFIX: &str = "input:";

/// The refusal fact a refused step steer leaves in the journal.
pub(crate) const STEER_REFUSED: &str = "turn.steer_refused";

#[derive(Serialize)]
struct SteerRefused<'a> {
    turn: &'a str,
    operation: &'a str,
    code: &'static str,
    requeued_as: Option<&'a str>,
}

/// Refuse one claimed steer of step turn `turn` and keep its message as input.
pub(crate) fn refuse(
    db: &mut Connection,
    run: &str,
    turn: &str,
    operation: &str,
    message: &str,
) -> Result<CommandReply> {
    let queue_steer = operation.starts_with(QUEUE_STEER_PREFIX);
    let requeued = if queue_steer { None } else { Some(requeue(db, run, turn, operation, message)?) };
    let tx = db.transaction()?;
    let reservation: i64 =
        tx.query_row("SELECT seq FROM jobs WHERE run=? AND id=?", params![run, turn], |row| row.get(0))?;
    if !crate::input_queue::acknowledge_steer(&tx, run, turn, operation, false)? {
        crate::turn_settlement::steering::acknowledge(&tx, run, turn, operation, false)?;
    }
    append_explicit(
        &tx,
        run,
        STEER_REFUSED,
        reservation,
        SteerRefused {
            turn,
            operation,
            code: FaultCode::ActiveTurnNotSteerable.name(),
            requeued_as: requeued.as_deref(),
        },
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(turn),
            subject: SubjectId::Turn(turn),
            turn: Some(turn),
            kind_version: 1,
        },
    )?;
    tx.commit()?;
    Ok(CommandReply::Empty(()))
}

/// Submit a steering-table message as a queued input for the turn's node.
/// The id is derived from (turn, operation), so a retried refusal dedupes.
fn requeue(db: &mut Connection, run: &str, turn: &str, operation: &str, message: &str) -> Result<String> {
    let target: String = db.query_row("SELECT role FROM turns WHERE run=? AND id=?", params![run, turn], |row| row.get(0))?;
    let digest = Sha256::digest(format!("{turn}/{operation}").as_bytes());
    let id = format!("steer-refused-{}", &format!("{digest:x}")[..32]);
    crate::input_queue::submit(
        db,
        run,
        Submission {
            id: EntityId(id.clone()),
            target: EntityId(target),
            parts: vec![Part::Text { text: message.to_owned() }],
            expected_turn_id: None,
            cause_seq: None,
        },
    )?;
    Ok(id)
}
