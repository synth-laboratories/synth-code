//! A Manager request queued to Core reaches Core exactly once, even when Core is idle.
//!
//! Side agents may only queue to Core, and a queued message used to start no Core turn: in run
//! `code-qfn32` the Manager's failure request (`agent.message`, mode `queue`) sat in Core's
//! inbox for good. Now [`fire`] queues one Core wake (key [`KEY`]) beside the inbox row, in the
//! delivery transaction; a still-queued one is superseded, so several Manager requests before
//! Core's next turn start one turn. When an open Core turn's next `step.requested` drains the
//! last pending Manager request, that request transaction supersedes the wake ([`retire_seen`]),
//! so the open turn reads it and no second turn starts. Otherwise the wake's turn reads the
//! inbox at `turn.reserved`. The wake follows the ordinary claim rules (busy Core, approval
//! hold, provider pause keep it queued).
//!
//! Only the Manager's queue does this. Advisor and Visualizer advice (`messaging::advice` and
//! their `queue_to`) still waits in the inbox for Core's next step or turn: advice is not a
//! reason to spend a Core turn.

use anyhow::Result;
use rusqlite::{Transaction, params};

use super::{SupersedeTarget, Trigger, emit_inner};

/// The only sender whose queued request starts a Core turn.
pub(crate) const MANAGER: &str = "manager";

const CORE: &str = "core";

/// The wake key on `wake.fired` and in `/trace`.
pub(crate) const KEY: &str = "message:manager";

/// Wake Core for the Manager's `agent.message` at `msg_seq`, already in Core's inbox.
pub(crate) fn fire(tx: &Transaction<'_>, run: &str, msg_seq: i64) -> Result<()> {
    crate::input_queue::supersede_queued_wakes(tx, run, CORE, KEY)?;
    emit_inner(
        tx,
        run.to_owned(),
        CORE.to_owned(),
        KEY.to_owned(),
        Trigger::Signal { kind: "agent.message".to_owned(), seq: msg_seq },
        0,
        SupersedeTarget::WakeKey,
        None,
    )?;
    Ok(())
}

/// Whether Core's turns have read every request that the Manager queued.
pub(crate) fn all_read(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT count(*)>0 AND count(*)=count(i.consumed) FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
         WHERE i.run=?1 AND i.recipient=?2 AND e.kind='agent.message' AND json_extract(e.payload,'$.from')=?3",
        params![run, CORE, MANAGER],
        |row| row.get(0),
    )?)
}

/// In a Core step's request transaction, after its inbox drain is consumed by `requested_seq`:
/// when that step delivered a Manager request and none is still pending, supersede the queued
/// Manager wake.
pub(crate) fn retire_seen(tx: &Transaction<'_>, run: &str, recipient: &str, requested_seq: i64) -> Result<()> {
    if recipient != CORE {
        return Ok(());
    }
    let manager_rows = "FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
        WHERE i.run=?1 AND i.recipient=?2 AND e.kind='agent.message' AND json_extract(e.payload,'$.from')=?3";
    let (delivered, pending): (bool, bool) = tx.query_row(
        &format!(
            "SELECT EXISTS(SELECT 1 {manager_rows} AND i.consumed=?4),
                    EXISTS(SELECT 1 {manager_rows} AND i.consumed IS NULL)"
        ),
        params![run, CORE, MANAGER, requested_seq],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    if delivered && !pending {
        crate::input_queue::supersede_queued_wakes(tx, run, CORE, KEY)?;
    }
    Ok(())
}
