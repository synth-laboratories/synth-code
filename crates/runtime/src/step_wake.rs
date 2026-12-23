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
    turn_steps::{StepKey, close_step, record_call_settled, unsettled_calls},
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
    Refused(ToolRefusalCode, Option<&'a crate::effect_refusal::EffectRefusal>),
    Denied,
    /// The owner answered Later.
    Deferred,
    /// A newer proposal for the same file replaced it; never the owner's denial.
    Superseded { replaced_by: &'a str },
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
    let Some((turn, step, call_id, state, name)) = tx
        .query_row(
            "SELECT turn,step,call_id,state,name FROM turn_step_calls WHERE run=? AND effect_id=?",
            params![run, effect_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, u32>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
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
        StepVerdict::Deferred => Some(ToolOutput::Deferred.encode()),
        StepVerdict::Superseded { replaced_by } => {
            Some(serde_json::json!({"status": "superseded", "replaced_by": replaced_by}).to_string())
        }
        StepVerdict::Delivered(DeliveryReceipt::Complete { output: Some(started), .. })
            if name == crate::command_run::TOOL =>
        {
            let cause = tx.query_row(
                "SELECT answered_seq FROM turn_steps WHERE run=? AND turn=? AND step=?",
                params![run, turn, step], |row| row.get(0),
            )?;
            Some(crate::command_result::inline(tx, run, cause, started)?)
        }
        StepVerdict::Delivered(receipt) => effect_output(receipt)?,
        StepVerdict::Refused(code, refusal) => Some(ToolOutput::Refused { code, refusal: refusal.cloned() }.encode()),
    };
    let Some(output) = output else {
        return Ok(None);
    };
    let key = StepKey { run, turn: &turn, step };
    record_call_settled(tx, &key, &call_id, &output)?;
    if unsettled_calls(tx, run, &turn, step)? == 0 {
        close_step(tx, &key)?;
    }
    let phase: Option<String> = tx
        .query_row("SELECT phase FROM jobs WHERE run=?1 AND id=?2", params![run, turn], |row| row.get(0))
        .optional()?;
    if matches!(
        phase.as_deref().map(crate::turn_actor::JobPhase::from_storage).transpose()?,
        Some(
            crate::turn_actor::JobPhase::Complete
                | crate::turn_actor::JobPhase::Cancelled
                | crate::turn_actor::JobPhase::Refused
                | crate::turn_actor::JobPhase::Unknown
        )
    ) {
        return Ok(None);
    }
    Ok(Some(WakeTurn { run: run.to_owned(), turn }))
}
