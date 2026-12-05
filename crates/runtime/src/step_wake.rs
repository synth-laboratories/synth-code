//! Approval wake for step-loop effects (TEMPER_TOOL_LOOP.md §1, §3).
//!
//! An effect proposed by a step call (`turn_step_calls.effect_id`) parks its turn.
//! When the effect reaches a terminal verdict (Complete, Unknown, Refused, Denied)
//! the call is settled in the same transaction as the effect fact, and the turn is
//! woken so `drive` continues it. The turn is never redispatched: the woken loop
//! reads the settled call output from the journal.

use std::sync::OnceLock;

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};

use crate::{
    effect_delivery::DeliveryReceipt,
    tool_registry::{ToolOutput, ToolRefusalCode, effect_output},
    turn_steps::{StepKey, close_step, record_call_settled},
};

/// `function_call_output` for a denied effect (§3).
pub(crate) const DENIED_OUTPUT: &str = r#"{"status":"denied"}"#;

/// Continues a parked step turn. Implemented by the turn actor
/// (`resume_step_turn(run, turn)`); a wake is a hint, idempotent, and the woken
/// turn re-reads the committed journal.
pub(crate) trait StepTurnWaker: Send + Sync {
    fn wake(&self, run: &str, turn: &str);
}

static WAKER: OnceLock<Box<dyn StepTurnWaker>> = OnceLock::new();

/// Typed refusal: a second waker install.
#[derive(Debug)]
pub(crate) struct StepWakerAlreadyInstalled;

impl std::fmt::Display for StepWakerAlreadyInstalled {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("step_waker_already_installed: the step turn waker is process-wide")
    }
}

impl std::error::Error for StepWakerAlreadyInstalled {}

/// Install the process-wide waker once, at node start.
pub(crate) fn install(waker: Box<dyn StepTurnWaker>) -> Result<()> {
    WAKER.set(waker).map_err(|_| StepWakerAlreadyInstalled.into())
}

/// A turn whose parked call just settled. Wake it after the settling commit.
#[derive(Debug, PartialEq, Eq)]
#[must_use = "wake the turn after the settling transaction commits"]
pub(crate) struct WakeTurn {
    pub(crate) run: String,
    pub(crate) turn: String,
}

impl WakeTurn {
    pub(crate) fn wake(self) {
        if let Some(waker) = WAKER.get() {
            waker.wake(&self.run, &self.turn);
        }
    }
}

/// The terminal verdict on a step-proposed effect.
pub(crate) enum StepVerdict<'a> {
    Delivered(&'a DeliveryReceipt),
    Refused(ToolRefusalCode),
    Denied,
}

/// Settle the step call that proposed `effect_id`, inside the caller's transaction.
/// `None` when the effect has no step origin, the verdict is not terminal, or the
/// call already settled (a second approve/deny is a no-op, never a re-execute).
pub(crate) fn settle_step_effect(
    tx: &Transaction,
    run: &str,
    effect_id: &str,
    verdict: StepVerdict<'_>,
) -> Result<Option<WakeTurn>> {
    let Some((turn, step, call_id, state)) = tx
        .query_row(
            "SELECT turn,step,call_id,state FROM turn_step_calls WHERE run=? AND effect_id=?",
            params![run, effect_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, u32>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                ))
            },
        )
        .optional()?
    else {
        return Ok(None);
    };
    if state == "settled" {
        return Ok(None);
    }
    let output = match verdict {
        StepVerdict::Denied => Some(DENIED_OUTPUT.to_owned()),
        StepVerdict::Delivered(receipt) => effect_output(receipt)?,
        StepVerdict::Refused(code) => Some(ToolOutput::Refused { code }.encode()),
    };
    let Some(output) = output else {
        return Ok(None);
    };
    let key = StepKey { run, turn: &turn, step };
    record_call_settled(tx, &key, &call_id, &output)?;
    let open: i64 = tx.query_row(
        "SELECT COUNT(*) FROM turn_step_calls WHERE run=? AND turn=? AND step=? AND state<>'settled'",
        params![run, turn, step],
        |row| row.get(0),
    )?;
    if open == 0 {
        close_step(tx, &key)?;
    }
    Ok(Some(WakeTurn { run: run.to_owned(), turn }))
}
