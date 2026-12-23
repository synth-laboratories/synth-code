//! Core steps that are proven to have ended without an answer. One that completed empty has bounded
//! fresh continuations. One that the output limit cut before any text ends the turn: only the owner
//! asks again.
//!
//! In both cases the service settled the step, so its usage and charge are known and journaled, and
//! no tool can have started from it. A lost answer (`FaultCode::AnswerLost`) proves neither.

use anyhow::{Result, ensure};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::fault::FaultCode;
use crate::step_receipt::{StepDisposition, StepReceipt};
use crate::output_status::OutputStatus;
use crate::turn_steps::{CallState, StepKey, StepState};
use engine_core::limits::COMPLETED_EMPTY_CONTINUATIONS_MAX;

pub(crate) const CONTINUATION_INSTRUCTION: &str = concat!(
    "Your previous response contained no visible answer or tool call. Continue from the recorded ",
    "tool results. Do not repeat work already completed or a command already launched. ",
    "Make the next needed tool call, or give the final answer if the work is done.",
);

/// A settled step that gave no answer.
#[derive(Debug, Eq, PartialEq)]
pub(crate) struct Unanswered {
    pub(crate) response_id: String,
    disposition: StepDisposition,
}

impl Unanswered {
    /// How the turn ends when nothing continues from it.
    pub(crate) const fn fault_code(&self) -> FaultCode {
        match self.disposition {
            StepDisposition::CompletedEmpty => FaultCode::EmptyStepOutputRecoveryExhausted,
            StepDisposition::OutputLimit => FaultCode::OutputLimitReached,
        }
    }
}

const fn fact(disposition: StepDisposition) -> &'static str {
    match disposition {
        StepDisposition::CompletedEmpty => "step.completed_empty",
        StepDisposition::OutputLimit => "step.output_limit",
    }
}

/// The receipt is the authority for whether the previous request ended without an answer.
pub(crate) fn unanswered(
    tx: &Transaction<'_>,
    key: &StepKey<'_>,
    step: u32,
) -> Result<Option<Unanswered>> {
    let row: Option<(String, String, String, Option<String>, Option<bool>)> = tx
        .query_row(
            "SELECT s.receipt,s.state,s.idempotency_key,t.role,c.checkpoint_request
             FROM turn_steps s LEFT JOIN turns t ON t.run=s.run AND t.id=s.turn
             LEFT JOIN turn_step_context c ON c.run=s.run AND c.turn=s.turn AND c.step=s.step
             WHERE s.run=?1 AND s.turn=?2 AND s.step=?3 AND json_extract(s.receipt,'$.disposition') IN (?4,?5)",
            params![
                key.run, key.turn, step,
                StepDisposition::CompletedEmpty.wire_name(), StepDisposition::OutputLimit.wire_name()
            ],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?)),
        )
        .optional()?;
    let Some((receipt, state, idempotency_key, role, checkpoint_request)) = row else {
        return Ok(None);
    };
    let receipt: StepReceipt = serde_json::from_str(&receipt)?;
    ensure!(
        role.as_deref() == Some("core")
            && checkpoint_request == Some(false)
            && state == StepState::Closed.as_str()
            && receipt.step == step
            && receipt.request_idempotency_key == idempotency_key
            && receipt.confirmed_unanswered(),
        "completed_empty_replay_receipt_invalid"
    );
    Ok(receipt.disposition.map(|disposition| Unanswered { response_id: receipt.turn, disposition }))
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Continuation {
    Allowed,
    LimitReached,
    NoSettledProgress,
    UncertainHistory,
    OutputLimit,
}

impl Continuation {
    pub(crate) const fn cause(self) -> &'static str {
        match self {
            Self::Allowed => "continuation after no answer allowed",
            Self::LimitReached => "continuation limit after no answer reached",
            Self::NoSettledProgress => "no answer again without a successful settled tool result",
            Self::UncertainHistory => "no answer, with uncertain preceding step history",
            Self::OutputLimit => "max_output_tokens",
        }
    }
}

/// Read the bounded recovery history independently of the input's checkpoint plan.
pub(crate) fn continuation(tx: &Transaction<'_>, key: &StepKey<'_>) -> Result<Continuation> {
    // `record` asks before the step is closed, so this reads the disposition alone.
    let cut: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=?1 AND turn=?2 AND step=?3
         AND json_extract(receipt,'$.disposition')=?4)",
        params![key.run, key.turn, key.step, StepDisposition::OutputLimit.wire_name()],
        |row| row.get(0),
    )?;
    if cut {
        return Ok(Continuation::OutputLimit);
    }
    let mut statement = tx.prepare_cached(
        "SELECT step FROM turn_steps
         WHERE run=?1 AND turn=?2 AND step<?3 AND json_extract(receipt,'$.disposition')=?4
         ORDER BY step DESC LIMIT ?5",
    )?;
    let prior = statement
        .query_map(
            params![
                key.run,
                key.turn,
                key.step,
                StepDisposition::CompletedEmpty.wire_name(),
                COMPLETED_EMPTY_CONTINUATIONS_MAX
            ],
            |row| row.get::<_, u32>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if prior.len() >= usize::from(COMPLETED_EMPTY_CONTINUATIONS_MAX) {
        return Ok(Continuation::LimitReached);
    }
    for &step in &prior {
        ensure!(
            unanswered(tx, key, step)?.is_some(),
            "completed_empty_prior_receipt_missing"
        );
    }
    let last_empty = prior.first().map_or(-1, |&step| i64::from(step));
    let (uncertain, completed_tool): (bool, bool) = tx.query_row(
        "SELECT EXISTS(
            SELECT 1 FROM turn_steps
            WHERE run=?1 AND turn=?2 AND step>?3 AND step<?4 AND state<>?5
         ) OR EXISTS(
            SELECT 1 FROM turn_step_calls
            WHERE run=?1 AND turn=?2 AND step<?4
              AND (state<>?6 OR output IS NULL OR json_extract(output,'$.status') IS NULL
                   OR json_extract(output,'$.status') NOT IN (?7,?8,?9,?10))
         ), EXISTS(
            SELECT 1 FROM turn_step_calls
            WHERE run=?1 AND turn=?2 AND step>?3 AND step<?4 AND state=?6
              AND json_extract(output,'$.status')=?7
         )",
        params![
            key.run,
            key.turn,
            last_empty,
            key.step,
            StepState::Closed.as_str(),
            CallState::Settled.as_str(),
            OutputStatus::Complete.as_str(),
            OutputStatus::Denied.as_str(),
            OutputStatus::Refused.as_str(),
            OutputStatus::Deferred.as_str()
        ],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    if uncertain {
        return Ok(Continuation::UncertainHistory);
    }
    if !prior.is_empty() && !completed_tool {
        return Ok(Continuation::NoSettledProgress);
    }
    Ok(Continuation::Allowed)
}

#[derive(Serialize)]
struct UnansweredFact {
    step: u32,
    continuation_allowed: bool,
}

/// The event and the typed response receipt commit together. The event provides an audit trail.
pub(crate) fn record(
    tx: &Transaction<'_>, key: &StepKey<'_>, answered: i64, disposition: StepDisposition,
) -> Result<()> {
    append_explicit(
        tx,
        key.run,
        fact(disposition),
        answered,
        UnansweredFact {
            step: key.step,
            continuation_allowed: continuation(tx, key)? == Continuation::Allowed,
        },
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(key.turn),
            subject: SubjectId::Turn(key.turn),
            turn: Some(key.turn),
            kind_version: 1,
        },
    )?;
    Ok(())
}
