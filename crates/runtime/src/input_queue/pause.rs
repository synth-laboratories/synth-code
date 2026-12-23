//! An input to Core, and any message of the owner, that met a provider pause waits in the queue and
//! gets a new turn.
//!
//! An input's first turn takes the input's id. When the provider pauses before that turn has answered,
//! the settlement puts the input back in its place in the queue, in the same transaction, so a restart
//! finds either both facts or neither. `claim` holds it while the provider is paused. The turn that takes
//! it later has an id of its own and the same cause: the input. Mail that the first turn had taken from
//! its inbox is unread again.
//!
//! Side agents look again by themselves, so a wake of theirs that met a pause is not repeated.
//! Only a settlement puts an input back. One that an older runtime left with a failed turn stays as it is.
use anyhow::Result;
use engine_core::input_queue::Delivery;
use engine_core::lifecycle::EntityId;
use rusqlite::{Connection, OptionalExtension, Transaction, params};

use super::{Stored, decode_row, lookup, notice, owner_submitted, persist, stored_row};
use crate::node_actor::NodeActor;

/// Starts the id of a turn that takes an input again. No submitted input may use it.
pub(crate) const AGAIN_PREFIX: &str = "again-";

/// The turns of run `?1` that a pause ended and that a later turn for the same input replaced.
pub(crate) fn replaced_turns_sql() -> String {
    format!(
        "SELECT earlier.rowid FROM turns again JOIN turns earlier
           ON earlier.run=again.run AND earlier.role=again.role AND earlier.cause=again.cause
              AND earlier.rowid<again.rowid
         WHERE again.run=?1 AND again.id GLOB '{AGAIN_PREFIX}*'"
    )
}

/// The provider of `turn` paused: what the turn was to answer waits for a new turn.
pub(crate) fn wait_out(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<()> {
    let Some(input) = of_turn(tx, run, turn)? else {
        return crate::delegation::wake_again(tx, run, turn);
    };
    let message_seq = input.message_seq;
    let submission = input.entry.submission();
    let (id, target) = (submission.id.0.clone(), submission.target.0.clone());
    let from_owner = owner_submitted(tx, run, message_seq)?;
    if !from_owner && target != notice::CORE {
        return Ok(());
    }
    NodeActor { run, id: &target }.give_back(tx, turn)?;
    let next = input.entry.evidence(Delivery::ProviderPaused { turn: &EntityId(turn.to_owned()) })?;
    persist(tx, run, input, next, "input.queued")?;
    if !from_owner && notice::newer_waits(tx, run, message_seq)? {
        notice::drop_outdated(tx, run, &id)?;
    }
    Ok(())
}

/// Whether a turn has already taken `input` and met a pause.
pub(super) fn begun(tx: &Transaction<'_>, run: &str, input: &str) -> Result<bool> {
    Ok(tx.query_row("SELECT EXISTS(SELECT 1 FROM turns WHERE run=? AND id=?)", params![run, input], |row| row.get(0))?)
}

/// The id of the turn that takes `input` now.
pub(super) fn next_turn(tx: &Transaction<'_>, run: &str, input: &Stored) -> Result<EntityId> {
    let id = &input.entry.submission().id;
    Ok(if begun(tx, run, &id.0)? {
        // The fact that put the input back is its own number in this run.
        EntityId(format!("{AGAIN_PREFIX}{}", input.status_seq))
    } else {
        id.clone()
    })
}

/// The queued input that `turn` takes: the one with its id, or the one that it takes again.
pub(super) fn of_turn(db: &Connection, run: &str, turn: &str) -> Result<Option<Stored>> {
    if let Some(input) = lookup(db, run, turn)? {
        return Ok(Some(input));
    }
    if !turn.starts_with(AGAIN_PREFIX) {
        return Ok(None);
    }
    db.query_row(
        "SELECT q.entry,q.message_seq,q.status_seq FROM turns t
         JOIN input_queue q ON q.run=t.run AND q.message_seq=t.cause AND q.target=t.role
         WHERE t.run=? AND t.id=?",
        params![run, turn],
        stored_row,
    )
    .optional()?
    .map(decode_row)
    .transpose()
}
