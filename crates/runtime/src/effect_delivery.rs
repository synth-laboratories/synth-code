//! The run writer commits an effect transition before invoking its delivery authority.

mod file_authority;
mod store;

use self::file_authority::{ApplyFailure, CountReceipt, FileLookup, FileWitness, Prepared};
use self::store::{FileEffect, append_change};
use crate::domain_refusal::DomainRefusalCode;
use crate::tool_registry::{ToolRefusalCode, effect_refusal_code};
use crate::turn_actor::JobPhase;
use anyhow::{Context, Result, ensure};
use engine_core::effect_delivery::{
    Attempt, DispatchOutcome, LookupOutcome, LookupReceipt, claim_change, dispatch_result,
    lookup_result,
};
use engine_core::lifecycle::EffectPhase;
use engine_core::lifecycle::{Effect, EffectChange, OperationId, Timestamp, UpstreamRefusal};
use rusqlite::{Connection, Transaction, params};
use serde::Serialize;
use std::time::{SystemTime, UNIX_EPOCH};

pub(crate) use store::{ProposalReceipt, propose};
pub use store::{ProposalOrigin, SCHEMA};

const LEASE_MILLIS: u64 = 30_000;
const RECOVERY_PAGE: u32 = 128;

#[derive(Serialize)]
pub(crate) struct ApprovalReceipt<'a> {
    approved_digest: &'a str,
}

#[derive(Serialize)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub(crate) enum DeliveryReceipt {
    Approved {
        seq: u64,
    },
    Complete {
        seq: u64,
        output: Option<CountReceipt>,
    },
    Denied {
        seq: u64,
    },
    Unknown {
        seq: u64,
        op_id: OperationId,
    },
}

pub(crate) fn approve<'a>(
    transaction: &Transaction,
    run: &str,
    id: &str,
    digest: &'a str,
) -> Result<ApprovalReceipt<'a>> {
    let effect = FileEffect::read(transaction, run, id)?;
    ensure!(
        effect.digest == digest,
        DomainRefusalCode::ApprovalDigestConflict.required(Some(run), "effect_digest_matches")
    );
    ensure!(
        effect.state != Effect::Denied,
        DomainRefusalCode::ApprovalDenied.required(Some(run), "effect_allows_approval")
    );
    if effect.state == Effect::Proposed {
        append_change(transaction, &effect, &EffectChange::Approve, None)?;
    }
    Ok(ApprovalReceipt {
        approved_digest: digest,
    })
}

/// Deny an effect in the caller's transaction. The returned [`WakeTurn`] names a
/// parked step turn whose call this settled: wake it only after the commit.
///
/// [`WakeTurn`]: crate::step_wake::WakeTurn
pub(crate) fn deny(
    transaction: &Transaction,
    run: &str,
    id: &str,
    digest: &str,
) -> Result<(DeliveryReceipt, Option<crate::step_wake::WakeTurn>)> {
    let effect = FileEffect::read(transaction, run, id)?;
    ensure!(
        effect.digest == digest,
        DomainRefusalCode::ApprovalDigestConflict.required(Some(run), "effect_digest_matches")
    );
    ensure!(
        matches!(
            effect.state,
            Effect::Proposed | Effect::Approved | Effect::Claimed { .. } | Effect::Denied
        ),
        DomainRefusalCode::EffectAlreadyDispatched.required(Some(run), "effect_allows_denial")
    );
    let cursor = if effect.state == Effect::Denied {
        effect.cursor
    } else {
        append_change(transaction, &effect, &EffectChange::Deny, None)?
    };
    let receipt = DeliveryReceipt::Denied { seq: cursor };
    let wake =
        crate::step_wake::settle_step_effect(transaction, run, id, crate::step_wake::StepVerdict::Denied)?;
    Ok((receipt, wake))
}

pub fn deny_for_run_cancel(
    transaction: &Transaction,
    run: &str,
    id: &str,
    cancellation_seq: i64,
    operation: &str,
) -> Result<()> {
    let effect = FileEffect::read(transaction, run, id)?;
    store::append_denied_by_cancellation(transaction, &effect, cancellation_seq, operation)?;
    // Cancellation ends the turn: the call settles as denied, but no wake.
    let _settled =
        crate::step_wake::settle_step_effect(transaction, run, id, crate::step_wake::StepVerdict::Denied)?;
    Ok(())
}

/// The writer's answer to an Execute command.
pub(crate) enum Step {
    Settled(DeliveryReceipt),
    Perform(Box<Pending>),
}

/// A committed Dispatching or InDoubt attempt whose filesystem step runs off the writer.
pub(crate) struct Pending {
    prior: FileEffect,
    attempt: Attempt,
    probe: Probe,
}

enum Probe {
    Dispatch,
    Lookup,
}

/// A durable transition the worker asks the writer to commit, fenced on the observed attempt.
pub(crate) enum Checkpoint {
    /// The staged inode's evidence, committed before the link or rename can publish it.
    Witness {
        run: String,
        id: String,
        cursor: u64,
        attempt: Attempt,
        witness: FileWitness,
    },
    Dispatched(Box<Settlement>),
    LookedUp(Box<Settlement>),
}

pub(crate) struct Settlement {
    run: String,
    id: String,
    cursor: u64,
    attempt: Attempt,
    state: Effect,
    outcome: Outcome,
    output: Option<CountReceipt>,
    failure: Option<DeliveryFailure>,
}

struct DeliveryFailure {
    detail: String,
    code: ToolRefusalCode,
}

impl DeliveryFailure {
    fn from_error(error: &anyhow::Error) -> Self {
        Self { detail: error.to_string(), code: effect_refusal_code(error) }
    }
}

#[derive(Clone, Copy)]
enum Outcome {
    Dispatch(DispatchOutcome),
    Lookup(LookupOutcome),
}

/// The writer's answer to a checkpoint.
pub(crate) enum Ack {
    Committed,
    /// The fenced transition had no effect on the current state.
    Unchanged,
    /// The effect left the observed attempt; nothing was committed.
    Superseded,
}

/// The worker's final word on one order, settled by the writer.
pub(crate) enum Finished {
    /// Render the effect's current committed receipt.
    Current { run: String, id: String },
    /// The authority refused; the refusal is committed and its cause is the reply.
    Refused(anyhow::Error),
}

pub(crate) fn execute(
    connection: &mut Connection,
    run: &str,
    id: &str,
    notify_commit: &impl Fn(),
) -> Result<Step> {
    let mut effect = FileEffect::read(connection, run, id)?;
    match effect.state {
        Effect::Succeeded { .. } | Effect::Refused { .. } => {
            return render_result(&effect).map(Step::Settled);
        }
        // One Execute invocation never both reconciles and starts another attempt.
        Effect::Dispatching { .. } | Effect::InDoubt { .. } => {
            return Pending::new(effect, Probe::Lookup).map(|pending| Step::Perform(Box::new(pending)));
        }
        Effect::Approved | Effect::Claimed { .. } => (),
        _ => anyhow::bail!(
            DomainRefusalCode::ApprovalRequired.required(Some(run), "effect_approved")
        ),
    }
    let now = observation_time()?;
    if let Effect::Claimed { lease_until } = effect.state
        && now < lease_until
    {
        return render_result(&effect).map(Step::Settled);
    }
    let lease_until = Timestamp(now.0.checked_add(LEASE_MILLIS).context("lease_overflow")?);
    let transaction = connection.transaction()?;
    append_change(
        &transaction,
        &effect,
        &claim_change(&effect.state, now, lease_until),
        None,
    )?;
    transaction.commit()?;
    notify_commit();
    #[cfg(feature = "qualification")]
    qualification_crash_at("claimed");

    let transaction = connection.transaction()?;
    effect = FileEffect::read(&transaction, run, id)?;
    append_change(
        &transaction,
        &effect,
        &EffectChange::Dispatch {
            at: observation_time()?,
            lease_until,
            operation: effect.operation.clone(),
        },
        None,
    )?;
    transaction.commit()?;
    notify_commit();
    #[cfg(feature = "qualification")]
    qualification_crash_at("dispatching");

    effect = FileEffect::read(connection, run, id)?;
    Pending::new(effect, Probe::Dispatch).map(|pending| Step::Perform(Box::new(pending)))
}

impl Pending {
    fn new(prior: FileEffect, probe: Probe) -> Result<Self> {
        let attempt = prior.attempt()?;
        Ok(Self {
            prior,
            attempt,
            probe,
        })
    }

    pub(crate) fn run(&self) -> &str {
        &self.prior.run
    }

    fn current(&self) -> Finished {
        Finished::Current {
            run: self.prior.run.clone(),
            id: self.prior.id.clone(),
        }
    }

    fn settlement(
        &self,
        outcome: Outcome,
        output: Option<CountReceipt>,
        failure: Option<DeliveryFailure>,
    ) -> Box<Settlement> {
        Box::new(Settlement {
            run: self.prior.run.clone(),
            id: self.prior.id.clone(),
            cursor: self.prior.cursor,
            attempt: self.attempt.clone(),
            state: self.prior.state.clone(),
            outcome,
            output,
            failure,
        })
    }

    /// Worker side: performs the filesystem step and asks the writer for each durable
    /// transition in order. Never touches the journal itself.
    pub(crate) fn perform(self, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>) -> Result<Finished> {
        match self.probe {
            Probe::Dispatch => self.dispatch(commit),
            Probe::Lookup => self.reconcile(commit),
        }
    }

    fn dispatch(self, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>) -> Result<Finished> {
        let effect = &self.prior;
        #[cfg(feature = "qualification")]
        qualification_stall();
        let prepared = file_authority::prepare(
            &effect.action,
            &effect.name,
            &effect.body,
            effect.before.as_deref(),
            &self.attempt,
        );
        let mut witness = None;
        let result = match prepared {
            Ok(Prepared::Count(receipt)) => Ok(Some(receipt)),
            Ok(Prepared::Write(staged)) => {
                let staged_witness = match staged.witness() {
                    Ok(staged_witness) => staged_witness,
                    Err(error) => {
                        staged.abandon()?;
                        return Err(error);
                    }
                };
                let recorded = commit(Checkpoint::Witness {
                    run: effect.run.clone(),
                    id: effect.id.clone(),
                    cursor: effect.cursor,
                    attempt: self.attempt.clone(),
                    witness: staged_witness,
                });
                match recorded {
                    Ok(Ack::Committed) => (),
                    Ok(Ack::Superseded | Ack::Unchanged) => {
                        staged.abandon()?;
                        return Ok(self.current());
                    }
                    Err(error) => {
                        staged.abandon()?;
                        return Err(error);
                    }
                }
                witness = Some(staged_witness);
                #[cfg(feature = "qualification")]
                qualification_crash_at("staged");
                staged.publish().map(|()| None)
            }
            Err(error) => Err(ApplyFailure::Refused(error)),
        };
        #[cfg(feature = "qualification")]
        if result.is_ok() {
            qualification_crash_at("published");
        }
        let (outcome, output, failure) = match &result {
            Ok(receipt) => (DispatchOutcome::Succeeded, *receipt, None),
            Err(ApplyFailure::Refused(error)) => (
                DispatchOutcome::Refused(UpstreamRefusal::Rejected),
                None,
                Some(DeliveryFailure::from_error(error)),
            ),
            Err(ApplyFailure::InDoubt(error)) => {
                (DispatchOutcome::InDoubt, None, Some(DeliveryFailure::from_error(error)))
            }
        };
        let settled = commit(Checkpoint::Dispatched(self.settlement(
            Outcome::Dispatch(outcome),
            output,
            failure,
        )))?;
        if matches!(settled, Ack::Committed) && outcome != DispatchOutcome::InDoubt {
            self.cleanup(witness.as_ref());
        }
        match result {
            Err(ApplyFailure::Refused(error)) if matches!(settled, Ack::Committed) => {
                Ok(Finished::Refused(error))
            }
            Err(_) | Ok(_) => Ok(self.current()),
        }
    }

    fn reconcile(self, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>) -> Result<Finished> {
        let witness = self.prior.witness()?;
        let lookup = match &witness {
            Some(witness) => file_authority::lookup(&self.prior.name, witness, &self.attempt),
            None => Ok(FileLookup::Unknown),
        };
        let (outcome, failure) = match lookup {
            Ok(FileLookup::Applied) => (LookupOutcome::Succeeded, None),
            Ok(FileLookup::Unknown) => (LookupOutcome::Pending, None),
            Err(error) => (LookupOutcome::Pending, Some(DeliveryFailure::from_error(&error))),
        };
        let settled = commit(Checkpoint::LookedUp(self.settlement(
            Outcome::Lookup(outcome),
            None,
            failure,
        )))?;
        if matches!(settled, Ack::Committed) && outcome == LookupOutcome::Succeeded {
            self.cleanup(witness.as_ref());
        }
        Ok(self.current())
    }

    /// Runs only after the settling commit: an earlier unlink would strand a published
    /// write as unknown forever if the process died in between.
    fn cleanup(&self, witness: Option<&FileWitness>) {
        let Some(witness) = witness else {
            return;
        };
        if let Err(error) = file_authority::cleanup(&self.prior.name, witness, &self.attempt) {
            eprintln!(
                "effect_witness_cleanup_failed run={} op_id={} error={error:#}",
                self.prior.run, self.prior.operation.0
            );
        }
    }

    /// Writer side, when no worker could start: a fresh dispatch never touched the
    /// filesystem and is refused; a lookup commits nothing.
    pub(crate) fn refuse_unperformed(
        self,
        connection: &mut Connection,
        cause: anyhow::Error,
        notify_commit: &impl Fn(),
    ) -> Result<DeliveryReceipt> {
        if let Probe::Dispatch = self.probe {
            let settlement = self.settlement(
                Outcome::Dispatch(DispatchOutcome::Refused(UpstreamRefusal::Rejected)),
                None,
                Some(DeliveryFailure {
                    detail: format!("{cause:#}"),
                    code: effect_refusal_code(&cause),
                }),
            );
            Checkpoint::Dispatched(settlement).commit(connection, notify_commit)?;
        }
        Err(cause)
    }
}

impl Checkpoint {
    /// Writer side: commits one fenced transition, or reports it superseded.
    pub(crate) fn commit(self, connection: &mut Connection, notify_commit: &impl Fn()) -> Result<Ack> {
        match self {
            Self::Witness {
                run,
                id,
                cursor,
                attempt,
                witness,
            } => {
                let transaction = connection.transaction()?;
                let current = FileEffect::read(&transaction, &run, &id)?;
                if current.cursor != cursor
                    || !matches!(current.state, Effect::Dispatching { .. })
                    || current.attempt()? != attempt
                {
                    eprintln!(
                        "effect_witness_superseded run={run} effect={id} observed_cursor={cursor} current_cursor={}",
                        current.cursor
                    );
                    return Ok(Ack::Superseded);
                }
                store::record_witness(&transaction, &current, &witness)?;
                transaction.commit()?;
                Ok(Ack::Committed)
            }
            Self::Dispatched(settlement) | Self::LookedUp(settlement) => {
                settlement.commit(connection, notify_commit)
            }
        }
    }
}

impl Settlement {
    fn commit(self, connection: &mut Connection, notify_commit: &impl Fn()) -> Result<Ack> {
        let transaction = connection.transaction()?;
        let current = FileEffect::read(&transaction, &self.run, &self.id)?;
        if current.cursor != self.cursor
            || current.state != self.state
            || current.attempt()? != self.attempt
        {
            eprintln!(
                "effect_observation_superseded run={} effect={} observed_cursor={} current_cursor={}",
                self.run, self.id, self.cursor, current.cursor
            );
            return Ok(Ack::Superseded);
        }
        let change = match self.outcome {
            Outcome::Dispatch(outcome) => Some(dispatch_result(
                &current.state,
                &self.attempt,
                &self.attempt,
                outcome,
            )?),
            Outcome::Lookup(outcome) => lookup_result(
                &current.state,
                &self.attempt,
                &LookupReceipt {
                    attempt: self.attempt.clone(),
                    outcome,
                },
            )?,
        };
        let Some(change) = change else {
            return Ok(Ack::Unchanged);
        };
        append_change(
            &transaction,
            &current,
            &change,
            Some(store::Resolution {
                output: self.output,
                failure: self.failure.as_ref().map(|failure| failure.detail.as_str()),
            }),
        )?;
        let wake = settle_step_call(
            &transaction,
            &self.run,
            &self.id,
            self.failure.as_ref().map(|failure| failure.code),
        )?;
        transaction.commit()?;
        notify_commit();
        if let Some(wake) = wake {
            wake.wake();
        }
        Ok(Ack::Committed)
    }
}

impl Finished {
    /// Writer side: the reply for a finished order.
    pub(crate) fn settle(self, connection: &Connection) -> Result<DeliveryReceipt> {
        match self {
            Self::Current { run, id } => render_result(&FileEffect::read(connection, &run, &id)?),
            Self::Refused(error) => Err(error),
        }
    }
}

pub fn recover(connection: &mut Connection) -> Result<()> {
    let mut after = (String::new(), String::new());
    loop {
        let page = connection
            .prepare(
                "SELECT e.run,e.id FROM effects e JOIN effect_delivery d USING(run,id)
                 WHERE e.phase IN (?4,?5,?6) AND (e.run,e.id) > (?1,?2)
                 ORDER BY e.run,e.id LIMIT ?3",
            )?
            .query_map(
                params![
                    after.0,
                    after.1,
                    RECOVERY_PAGE,
                    EffectPhase::Claimed.as_str(),
                    EffectPhase::Dispatching.as_str(),
                    EffectPhase::InDoubt.as_str()
                ],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
            )?
            .collect::<Result<Vec<_>, _>>()?;
        if page.is_empty() {
            break;
        }
        for (run, id) in page {
            let effect = FileEffect::read(connection, &run, &id)?;
            if let Effect::Claimed { .. } = effect.state {
                // A claim precedes any possible external receipt. Validate that there
                // is no dispatch record and leave lease re-claim to an explicit execute.
                effect.check_undispatched_claim()?;
            } else {
                let step = Step::Perform(Box::new(Pending::new(effect, Probe::Lookup)?));
                crate::effect_worker::settle_inline(
                    connection,
                    crate::effect_worker::Step::file(step),
                    &|| {},
                )?;
            }
            after = (run, id);
        }
    }
    repair_refused_parked_calls(connection)
}

/// Older runtimes committed the refusal without settling the parked call.
/// The legacy row retains a delivery verdict and prose, so recover with a generic code.
fn repair_refused_parked_calls(connection: &mut Connection) -> Result<()> {
    loop {
        let transaction = connection.transaction()?;
        let stranded = transaction
            .prepare(
                "SELECT c.run,c.effect_id FROM turn_step_calls c
                 JOIN effects e ON e.run=c.run AND e.id=c.effect_id
                 JOIN jobs j ON j.run=c.run AND j.id=c.turn
                 WHERE c.state='awaiting_approval' AND e.phase=?1 AND j.phase=?2
                 ORDER BY c.run,c.turn,c.step,c.ordinal LIMIT ?3",
            )?
            .query_map(
                params![EffectPhase::Refused.as_str(), JobPhase::AwaitingApproval.as_str(), RECOVERY_PAGE],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
            )?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        if stranded.is_empty() {
            return Ok(());
        }
        for (run, effect) in stranded {
            let wake = settle_step_call(&transaction, &run, &effect, None)?;
            ensure!(wake.is_some(), "refused_parked_call_not_settled run={run} effect={effect}");
        }
        // The startup sweep resumes these turns once the node waker is installed.
        transaction.commit()?;
    }
}

/// Settle a step-proposed effect's call from its just-committed terminal state,
/// in the settlement's transaction (TEMPER_TOOL_LOOP.md §1).
fn settle_step_call(
    transaction: &Transaction,
    run: &str,
    id: &str,
    refusal: Option<ToolRefusalCode>,
) -> Result<Option<crate::step_wake::WakeTurn>> {
    use crate::step_wake::{StepVerdict, settle_step_effect};
    let effect = FileEffect::read(transaction, run, id)?;
    match effect.state {
        Effect::Succeeded { .. } | Effect::InDoubt { .. } => {
            let receipt = render_result(&effect)?;
            settle_step_effect(transaction, run, id, StepVerdict::Delivered(&receipt))
        }
        Effect::Refused { .. } => settle_step_effect(
            transaction,
            run,
            id,
            StepVerdict::Refused(refusal.unwrap_or(ToolRefusalCode::EffectDeliveryRefused)),
        ),
        _ => Ok(None),
    }
}

fn render_result(effect: &FileEffect) -> Result<DeliveryReceipt> {
    let cursor = effect.cursor;
    match effect.state {
        Effect::Succeeded { .. } => Ok(DeliveryReceipt::Complete {
            seq: cursor,
            output: effect.output()?,
        }),
        Effect::Refused { .. } => {
            anyhow::bail!("{}", effect.failure.as_deref().unwrap_or("effect_refused"))
        }
        Effect::InDoubt { .. } | Effect::Dispatching { .. } | Effect::Claimed { .. } => {
            Ok(DeliveryReceipt::Unknown {
                seq: cursor,
                op_id: effect.operation.clone(),
            })
        }
        Effect::Approved => Ok(DeliveryReceipt::Approved { seq: cursor }),
        _ => anyhow::bail!(
            DomainRefusalCode::ApprovalRequired.required(Some(&effect.run), "effect_approved")
        ),
    }
}

fn observation_time() -> Result<Timestamp> {
    let milliseconds = SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis();
    Ok(Timestamp(u64::try_from(milliseconds)?))
}

#[cfg(feature = "qualification")]
fn qualification_crash_at(stage: &str) {
    let Ok(configured) = std::env::var("SYNTH_CODE_EXIT_AFTER_WRITE") else {
        return;
    };
    if configured == stage || (configured == "1" && stage == "published") {
        std::process::exit(76);
    }
}

/// Holds the external file step open so isolation checks can observe the writer.
#[cfg(feature = "qualification")]
fn qualification_stall() {
    let Ok(configured) = std::env::var("SYNTH_CODE_EFFECT_STALL_MS") else {
        return;
    };
    match configured.parse::<u64>() {
        Ok(millis) => std::thread::sleep(std::time::Duration::from_millis(millis.min(10_000))),
        Err(error) => eprintln!("effect_stall_ignored value={configured:?} error={error}"),
    }
}
