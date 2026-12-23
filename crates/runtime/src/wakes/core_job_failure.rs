//! Core learns of a background job it launched that failed (or never launched, or timed out),
//! in runs with no Manager armed for `signal:job.failed` ([`manager_armed`]). With a Manager,
//! the Manager reviews the failure first and its queued request wakes Core (`core_manager`).
//!
//! The Manager's `signal:job.failed` review is a side-agent wake; side agents may only queue
//! to Core, and a queued message starts no Core turn. So a failure that landed during Core's
//! last step, or while Core was idle, left the owner's task stalled for good (run `code-qfn32`).
//!
//! Settling a Core-launched job as failed now does two things in the settlement's transaction:
//! - it puts the failure in Core's inbox, which an open Core turn drains at its next provider
//!   step (`step_inbox`) and a new Core turn reads at its start (`node_actor::pending`);
//! - it queues one Core wake (key [`KEY`]), coalesced while one is already queued, so a Core
//!   turn that never requests another step still gets a turn for the failure.
//!
//! When an open turn's step request drains the last pending failure notice, that same request
//! transaction supersedes the queued wake ([`retire_seen`]): exactly one of the two deliveries
//! reaches Core, decided in the journal (run `code-qfn4`: the turn still open at the failure
//! handles it in later steps and gets no second turn). The wake follows the ordinary claim
//! rules: a busy Core reads it at its next turn boundary, and a provider pause or a turn held
//! on an approval keeps it queued.

use anyhow::Result;
use rusqlite::{Transaction, params};
use serde::Serialize;

use super::{SupersedeTarget, Trigger, WAKE_FIRED, emit_inner};
use crate::job_launch_custody::FailedJob;

/// The role this wake starts.
pub(crate) const ROLE: &str = "core";

/// The wake key on `wake.fired` and in `/trace`: the `job.failed` signal, delivered to Core.
pub(crate) const KEY: &str = "signal:job.failed";

/// The journal kinds a failure notice in Core's inbox is keyed by (its row seq is the fact).
const FAILURE_KINDS: &str = "'job.failed','job.launch.settled'";

/// True whether Core reads it mid-turn or in a new turn.
const NOTICE: &str = "Runtime notice: a background job launched during your work failed.";

const WAKE_NOTICE: &str = "Runtime notice: a background job launched during your work failed; \
    the failure is listed under your delivered messages. Decide whether a retry or another route \
    serves the owner's request, then continue the task or report the blocker.";

/// The inbox message for one failure.
#[derive(Serialize)]
struct Notice<'a> {
    notice: &'static str,
    failure: &'a FailedJob,
}

/// The `detail` of Core's failure wake.
#[derive(Serialize)]
struct WakeDetail {
    notice: &'static str,
}

/// Whether a Manager's `signal:job.failed` review is armed for `run`: its wake row exists and
/// was not cleared (removing or disabling the Manager clears it, `wakes::clear_role`). Then the
/// Manager reviews the failure and its queued request brings Core back (`core_manager`); this
/// direct notice is the fallback for runs with no Manager.
pub(crate) fn manager_armed(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM wakes WHERE run=?1 AND role=?2 AND key=?3 AND state<>?4)",
        params![
            run,
            super::core_manager::MANAGER,
            super::policy::signal_key(super::SignalSource::JobFailed.event_kind()),
            super::WakeState::Cleared.as_str(),
        ],
        |row| row.get(0),
    )?)
}

/// Deliver `failure` (journaled as `kind` at `failure.seq`) to Core: an inbox notice plus one
/// coalesced Core wake.
pub(crate) fn deliver(tx: &Transaction<'_>, run: &str, kind: &str, failure: &FailedJob) -> Result<()> {
    let message = serde_json::to_string(&Notice { notice: NOTICE, failure })?;
    tx.execute(
        "INSERT INTO inbox(run,seq,recipient,message,consumed) VALUES(?1,?2,?3,?4,NULL)",
        params![run, failure.seq, ROLE, message],
    )?;
    if wake_queued(tx, run)? {
        // The queued wake's turn reads every pending notice at its start.
        return Ok(());
    }
    emit_inner(
        tx,
        run.to_owned(),
        ROLE.to_owned(),
        KEY.to_owned(),
        Trigger::Signal { kind: kind.to_owned(), seq: failure.seq },
        0,
        SupersedeTarget::WakeKey,
        Some(serde_json::to_value(WakeDetail { notice: WAKE_NOTICE })?),
    )?;
    Ok(())
}

fn wake_queued(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(
             SELECT 1 FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
             WHERE q.run=?1 AND q.target=?2 AND q.status=?3 AND e.kind=?4
               AND json_extract(e.payload,'$.key')=?5)",
        params![run, ROLE, engine_core::lifecycle::Input::Queued.phase(), WAKE_FIRED, KEY],
        |row| row.get(0),
    )?)
}

/// Whether Core's turns have read every failure that it was told.
pub(crate) fn all_read(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    Ok(tx.query_row(
        &format!(
            "SELECT count(*)>0 AND count(*)=count(i.consumed) FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
             WHERE i.run=?1 AND i.recipient=?2 AND e.kind IN ({FAILURE_KINDS})"
        ),
        params![run, ROLE],
        |row| row.get(0),
    )?)
}

/// In a Core step's request transaction, after its inbox drain is consumed by `requested_seq`:
/// when that step delivered a failure notice and none is still pending, the open turn has seen
/// every failure, so the queued Core failure wake is superseded instead of starting a turn.
pub(crate) fn retire_seen(tx: &Transaction<'_>, run: &str, recipient: &str, requested_seq: i64) -> Result<()> {
    if recipient != ROLE {
        return Ok(());
    }
    let (delivered, pending): (bool, bool) = tx.query_row(
        &format!(
            "SELECT
               EXISTS(SELECT 1 FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
                      WHERE i.run=?1 AND i.recipient=?2 AND i.consumed=?3 AND e.kind IN ({FAILURE_KINDS})),
               EXISTS(SELECT 1 FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
                      WHERE i.run=?1 AND i.recipient=?2 AND i.consumed IS NULL AND e.kind IN ({FAILURE_KINDS}))"
        ),
        params![run, ROLE, requested_seq],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    if delivered && !pending {
        crate::input_queue::supersede_queued_wakes(tx, run, ROLE, KEY)?;
    }
    Ok(())
}
