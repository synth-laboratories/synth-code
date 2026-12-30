//! The run writer commits an effect transition before invoking its delivery authority.

pub(crate) mod decider;
pub(crate) mod defer; // SUB-328
pub(crate) mod file_authority;
mod store;
pub(crate) mod supersede; // 07B replaced proposals

pub(crate) use self::decider::ByReviewer;
use self::decider::Decider;
use self::file_authority::{ApplyFailure, FileLookup, FileWitness, Prepared};
use self::store::{FileEffect, append_change};
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::{Refusal, RefusalCode};
use crate::set_aside::{self, Row, RowKind};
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
use serde_json::value::{RawValue, to_raw_value};
use std::time::{SystemTime, UNIX_EPOCH};

pub(crate) use store::{ProposalReceipt, phase, propose};
#[cfg(test)]
pub(crate) use store::{intent_digest, operation_for};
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
        output: Option<Box<RawValue>>,
    },
    Denied {
        seq: u64,
        /// The newer proposal that had already replaced this one: the deny changed nothing.
        #[serde(skip_serializing_if = "Option::is_none")]
        replaced_by: Option<String>,
    },
    /// The owner answered Later: nothing changed.
    Deferred {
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
    if crate::plugin_revocation::invalidated(transaction, run, id)? {
        return Err(crate::plugin_revocation::refusal(run));
    }
    ensure!(
        effect.state != Effect::Deferred,
        DomainRefusalCode::ApprovalDeferred.required(Some(run), "effect_awaits_decision")
    );
    ensure!(
        !matches!(effect.state, Effect::Denied | Effect::Superseded),
        DomainRefusalCode::ApprovalDenied.required(Some(run), "effect_allows_approval")
    );
    if effect.state == Effect::Proposed {
        append_change(transaction, &effect, &EffectChange::Approve, None)?;
    }
    Ok(ApprovalReceipt {
        approved_digest: digest,
    })
}

/// Beta-only YOLO policy approval for a core turn holding `workspace_write == true`.
/// Records an explicit `effect.approved` fact with `actor: "yolo_policy"` and owner
/// authority, preserving full journal auditability and crash recovery. Returns whether the
/// effect may run now: a card that is the owner's own stays proposed.
#[cfg(not(feature = "public-edition"))]
pub(crate) fn approve_yolo(
    transaction: &Transaction,
    run: &str,
    id: &str,
) -> Result<bool> {
    let effect = FileEffect::read(transaction, run, id)?;
    ensure!(
        effect.state != Effect::Deferred,
        DomainRefusalCode::ApprovalDeferred.required(Some(run), "effect_awaits_decision")
    );
    ensure!(
        !matches!(effect.state, Effect::Denied | Effect::Superseded),
        DomainRefusalCode::ApprovalDenied.required(Some(run), "effect_allows_approval")
    );
    if effect.state == Effect::Proposed {
        if owners_own_decision(transaction, &effect)? || crate::turn_marks::needs_person(transaction, run, id)? {
            return Ok(false);
        }
        store::append_policy_approve(transaction, &effect, Decider::Yolo)?;
    }
    Ok(true)
}

/// An extension's read, a credential file, an off-limits folder, and what gives agents more: another
/// agent's tools and grants, an extension, or a company that may get the project's text. So is a write with the owner's key. Where the project's rule says
/// how far commands reach, also what goes further, and where it asks before anything leaves this computer, a call to a
/// connected tool and a launch at another company as well. No mode and no grant answers these for the owner.
fn owners_own_decision(db: &Connection, effect: &FileEffect) -> Result<bool> {
    use crate::command_run::Network as Asked;
    use crate::files::Action;
    use crate::project_rules::Network as Rule;
    Ok(match effect.action {
        Action::PluginRead | Action::ReadExternal | Action::AgentProfile | Action::EnablePack | Action::ExpandCapacity | Action::BoxAgentLaunch | Action::SecurityChange | Action::OutsideWrite => true,
        Action::CommandRun => {
            let card = crate::command_run::StoredCard::read(&effect.body)?;
            !card.off_limits_reads.is_empty()
                || !card.keys.is_empty()
                || crate::package_install::asks_person(card.install.as_ref())
                || card.unchecked_install.is_some()
                || match card.network {
                    Asked::Off => false,
                    Asked::Listed => network_rule(db)? > Rule::Listed,
                    Asked::On => network_rule(db)? > Rule::Any,
                }
        }
        Action::ScriptLaunch => match network_rule(db)? {
            Rule::Any => false,
            Rule::Listed => crate::script_launch::uses_network(&effect.body)?,
            Rule::Ask | Rule::None => true,
        },
        Action::McpCall => network_rule(db)? > Rule::Listed || crate::mcp_bridge::paid_index::may_charge(&effect.body)?,
        Action::SwarmLaunch | Action::HillclimbLaunch => network_rule(db)? > Rule::Listed,
        _ => false,
    })
}

/// Whether nobody and nothing answers a waiting action but the person.
pub(crate) fn persons_alone(db: &Connection, run: &str, id: &str) -> Result<bool> {
    Ok(owners_own_decision(db, &FileEffect::read(db, run, id)?)? || crate::turn_marks::needs_person(db, run, id)?)
}

/// How far the person lets commands of this project reach. Rules that cannot be read let nothing out.
fn network_rule(db: &Connection) -> Result<crate::project_rules::Network> {
    use rusqlite::OptionalExtension;
    let project: Option<String> = db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    Ok(crate::project_rules::of(std::path::Path::new(project.as_deref().unwrap_or(".")))
        .map_or(crate::project_rules::Network::None, |rules| rules.network))
}

/// The decision actor on a command the read-only rule approved.
pub(crate) const READ_ONLY_COMMAND_ACTOR: &str = "read_only_command";

/// Owner, 2026-12-11: a `command_run` card that writes nothing and keeps the network off needs
/// no owner decision, in both editions (`command_run::is_read_only`). Only a card still awaiting
/// its first decision. Records `effect.approved` with actor `read_only_command` as the engine's
/// own fact, never the owner's; returns whether it approved.
pub(crate) fn approve_read_only_command(transaction: &Transaction, run: &str, id: &str) -> Result<bool> {
    let effect = FileEffect::read(transaction, run, id)?;
    if effect.state != Effect::Proposed
        || effect.action != crate::files::Action::CommandRun
        || !crate::command_run::is_read_only(&effect.body)?
    {
        return Ok(false);
    }
    store::append_policy_approve(transaction, &effect, Decider::ReadOnlyCommand)?;
    Ok(true)
}

/// Approve the command `id` of an automation: the owner approved its exact text on that card.
/// A replayed proposal is already past `proposed` and keeps its first decision.
pub(crate) fn approve_automation_command(transaction: &Transaction, run: &str, id: &str) -> Result<()> {
    let effect = FileEffect::read(transaction, run, id)?;
    ensure!(effect.action == crate::files::Action::CommandRun, "automation_effect_not_a_command: {id}");
    if effect.state == Effect::Proposed {
        store::append_policy_approve(transaction, &effect, Decider::Automation)?;
    }
    Ok(())
}

/// A read-only command can resume delivery after its approval has committed.
pub(crate) fn read_only_command_approved(connection: &Connection, run: &str, id: &str) -> Result<bool> {
    let effect = FileEffect::read(connection, run, id)?;
    Ok(effect.state == Effect::Approved
        && effect.action == crate::files::Action::CommandRun
        && crate::command_run::is_read_only(&effect.body)?)
}

/// Approval by a standing approval or a beta grant: only a card still awaiting its first decision.
/// Records `effect.approved` with actor `session_grant`, the agent that asked and the grant;
/// returns whether it approved.
pub(crate) fn approve_granted(
    transaction: &Transaction,
    run: &str,
    id: &str,
    granted: crate::approval_grants::Granted<'_>,
) -> Result<bool> {
    let effect = FileEffect::read(transaction, run, id)?;
    if effect.state != Effect::Proposed
        || effect.action == crate::files::Action::WorkspaceCompare
        || owners_own_decision(transaction, &effect)?
        || crate::turn_marks::needs_person(transaction, run, id)?
    {
        return Ok(false);
    }
    store::append_policy_approve(transaction, &effect, Decider::SessionGrant(granted))?;
    Ok(true)
}

/// The decision actor on an action that the reviewer model let run.
pub(crate) const REVIEWER_ACTOR: &str = "auto_approve";

/// Approve what the reviewer let run: only a card still awaiting its first decision, and none that is the person's alone.
pub(crate) fn approve_reviewed(transaction: &Transaction, run: &str, id: &str, reviewed: ByReviewer<'_>) -> Result<()> {
    let active: bool = transaction.query_row(
        "SELECT EXISTS(SELECT 1 FROM run_state WHERE run=?1 AND phase=?2)",
        params![run, engine_core::lifecycle::Run::Active.phase()],
        |row| row.get(0),
    )?;
    ensure!(active, "auto_approve_run_not_active: {run}");
    let effect = FileEffect::read(transaction, run, id)?;
    ensure!(effect.state == Effect::Proposed && !persons_alone(transaction, run, id)?, "auto_approve_card_not_open: {id}");
    store::append_policy_approve(transaction, &effect, Decider::Reviewer(reviewed))?;
    Ok(())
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
    if crate::plugin_revocation::invalidated(transaction, run, id)? {
        return Err(crate::plugin_revocation::refusal(run));
    }
    ensure!(
        effect.state != Effect::Deferred,
        DomainRefusalCode::ApprovalDeferred.required(Some(run), "effect_awaits_decision")
    );
    ensure!(
        matches!(
            effect.state,
            Effect::Proposed | Effect::Approved | Effect::Claimed { .. } | Effect::Denied | Effect::Superseded
        ),
        DomainRefusalCode::EffectAlreadyDispatched.required(Some(run), "effect_allows_denial")
    );
    let replacement = if effect.state == Effect::Proposed {
        supersede::replaced_by(transaction, run, id)?
    } else {
        None
    };
    let cursor = match (&effect.state, &replacement) {
        (Effect::Denied | Effect::Superseded, _) => effect.cursor,
        (_, Some(replaced_by)) => store::append_superseded(transaction, &effect, replaced_by)?,
        (_, None) => append_change(transaction, &effect, &EffectChange::Deny, None)?,
    };
    let replaced_by = match effect.state {
        Effect::Superseded => supersede::superseded_by(transaction, run, id)?,
        _ => replacement,
    };
    let verdict = match &replaced_by {
        Some(replaced_by) => crate::step_wake::StepVerdict::Superseded { replaced_by },
        None => crate::step_wake::StepVerdict::Denied,
    };
    let wake = crate::step_wake::settle_step_effect(transaction, run, id, verdict)?;
    Ok((DeliveryReceipt::Denied { seq: cursor, replaced_by }, wake))
}

/// The owner's revoke ends a still-undelivered read (proposed or approved, 10B): the record goes
/// to the terminal phase with `effect.invalidated {reason, package, operation, actor:"owner"}`.
/// Returns whether it was undelivered and is now closed.
pub(crate) fn invalidate(
    transaction: &Transaction, run: &str, id: &str, reason: &str, package: &str, refusal: &anyhow::Error,
) -> Result<bool> {
    let effect = FileEffect::read(transaction, run, id)?;
    if !matches!(effect.state, Effect::Proposed | Effect::Approved) {
        return Ok(false);
    }
    store::append_invalidated(transaction, &effect, reason, package, &refusal.to_string())?;
    Ok(true)
}

pub fn deny_for_run_cancel(
    transaction: &Transaction,
    run: &str,
    id: &str,
    cancellation_seq: i64,
    operation: &str,
) -> Result<()> {
    close_cancelled(transaction, run, id, store::Cancellation { cause: cancellation_seq, operation, plugin: None })
}

/// As [`deny_for_run_cancel`], for a turn that ends because the owner revoked `package`.
pub(crate) fn deny_for_plugin_revoke(
    transaction: &Transaction,
    run: &str,
    id: &str,
    cause: i64,
    operation: &str,
    package: &str,
) -> Result<()> {
    close_cancelled(transaction, run, id, store::Cancellation { cause, operation, plugin: Some(package) })
}

fn close_cancelled(
    transaction: &Transaction,
    run: &str,
    id: &str,
    cancellation: store::Cancellation<'_>,
) -> Result<()> {
    let effect = FileEffect::read(transaction, run, id)?;
    store::append_denied_by_cancellation(transaction, &effect, cancellation)?;
    // Cancellation ends the turn: the call settles as denied, but no wake.
    let _settled =
        crate::step_wake::settle_step_effect(transaction, run, id, crate::step_wake::StepVerdict::Cancelled)?;
    Ok(())
}

/// The fact of one hand-over to a launcher or file step.
pub(crate) const DISPATCHING: &str = "effect.dispatching";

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
    state: Option<std::path::PathBuf>,
    unclaimed: Unclaimed,
}

/// What a lookup makes of a command whose launcher never claimed its directory.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Unclaimed {
    /// The automation ticker launches it again. The claim is exclusive, so of two launchers for
    /// one operation only one ever starts the command.
    Relaunch,
    /// Nothing would launch it again, so its outcome stays unknown.
    InDoubt,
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
    output: Option<Box<RawValue>>,
    failure: Option<DeliveryFailure>,
}

struct DeliveryFailure {
    detail: String,
    code: ToolRefusalCode,
    /// The adapter's typed refusal, when it reported one (lane:refusecause).
    refusal: Option<crate::effect_refusal::EffectRefusal>,
    /// The file authority's refusal, retained in the journal for side-agent review.
    file_revision_conflict: Option<Box<Refusal>>,
}

impl DeliveryFailure {
    fn from_error(error: &anyhow::Error) -> Self {
        let refusal = crate::effect_refusal::of_error(error);
        let code = if refusal.is_some() { ToolRefusalCode::ResearchEffectRefused } else { effect_refusal_code(error) };
        let file_revision_conflict = error
            .downcast_ref::<Refusal>()
            .filter(|refusal| matches!(refusal.code, RefusalCode::Domain(
                DomainRefusalCode::TargetRevisionConflict | DomainRefusalCode::PluginGrantRevoked
            )))
            .cloned()
            .map(Box::new);
        Self { detail: error.to_string(), code, refusal, file_revision_conflict }
    }

    fn recorded_refusal(&self) -> Option<store::RecordedRefusal<'_>> {
        self.refusal.as_ref().map(store::RecordedRefusal::Adapter).or_else(|| {
            self.file_revision_conflict.as_deref().map(store::RecordedRefusal::FileAuthority)
        })
    }
}

/// lane:advfail: whether the outcome settles the effect refused. In-doubt, pending and absent
/// outcomes are not settled failures (the effect is still resolving or will be retried).
fn settled_refused(outcome: Outcome) -> bool {
    match outcome {
        Outcome::Dispatch(DispatchOutcome::Refused(_)) | Outcome::Lookup(LookupOutcome::Refused(_)) => true,
        Outcome::Dispatch(DispatchOutcome::Succeeded | DispatchOutcome::InDoubt)
        | Outcome::Lookup(LookupOutcome::Succeeded | LookupOutcome::Pending | LookupOutcome::DefinitelyAbsent) => false,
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
    if effect.action == crate::files::Action::PluginRead {
        // 10B: a revoked read is terminal in the store; any apply gets the revoke's own refusal.
        refuse_invalidated(connection, run, id, notify_commit)?;
    }
    match effect.state {
        Effect::Succeeded { .. } | Effect::Refused { .. } => {
            return render_result(&effect).map(Step::Settled);
        }
        // One Execute invocation never both reconciles and starts another attempt.
        Effect::Dispatching { .. } | Effect::InDoubt { .. } => {
            return Pending::new(connection, effect, Probe::Lookup).map(|pending| Step::Perform(Box::new(pending)));
        }
        Effect::Approved | Effect::Claimed { .. } => (),
        _ => anyhow::bail!(
            DomainRefusalCode::ApprovalRequired.required(Some(run), "effect_approved")
        ),
    }
    if effect.action == crate::files::Action::HillclimbLaunch {
        crate::research_actions::require_unique_launch(connection, run, id, &effect.body)?;
    }
    if effect.action == crate::files::Action::PluginRead {
        require_plugin_approval(connection, &effect)?;
    }
    if matches!(effect.action, crate::files::Action::SecurityChange | crate::files::Action::OutsideWrite | crate::files::Action::BoxAgentLaunch) {
        require_owners_approval(connection, &effect)?;
    }
    let now = observation_time()?;
    if let Effect::Claimed { lease_until } = effect.state
        && now < lease_until
    {
        return render_result(&effect).map(Step::Settled);
    }
    let lease_until = Timestamp(now.0.checked_add(LEASE_MILLIS).context("lease_overflow")?);
    let transaction = connection.transaction()?;
    let claimed_cursor = append_change(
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
    ensure!(effect.cursor == claimed_cursor, "effect_claim_superseded");
    let dispatched_cursor = append_change(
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
    ensure!(effect.cursor == dispatched_cursor, "effect_dispatch_superseded");
    Pending::new(connection, effect, Probe::Dispatch).map(|pending| Step::Perform(Box::new(pending)))
}

/// qha43: a read whose plugin access the owner revoked (`effect.invalidated`) is never
/// claimed or dispatched. Core's call settles with the same `plugin_grant_revoked` refusal the
/// admission check gives, and nothing is written to the effect.
fn refuse_invalidated(connection: &mut Connection, run: &str, id: &str, notify_commit: &impl Fn()) -> Result<()> {
    if !crate::plugin_revocation::invalidated(connection, run, id)? {
        return Ok(());
    }
    let error = crate::plugin_revocation::refusal(run);
    let transaction = connection.transaction()?;
    let wake = crate::step_wake::settle_step_effect(
        &transaction, run, id, crate::step_wake::StepVerdict::Refused(effect_refusal_code(&error), None),
    )?;
    transaction.commit()?;
    notify_commit();
    if let Some(wake) = wake {
        wake.wake();
    }
    Err(error)
}

/// The owner approved exactly this effect of Core's turn: no mode, grant or rule of the runtime did.
fn require_owners_approval(connection: &Connection, effect: &FileEffect) -> Result<()> {
    let approved: bool = connection.query_row(
        "SELECT EXISTS(
            SELECT 1 FROM effect_delivery AS delivery
            JOIN turns AS turn ON turn.run=delivery.run AND turn.id=delivery.turn AND turn.role='core'
            JOIN events ON events.run=delivery.run AND events.seq>delivery.origin_seq
            JOIN fact_metadata AS decision ON decision.run=events.run AND decision.seq=events.seq
            WHERE delivery.run=?1 AND delivery.id=?2 AND events.kind='effect.approved'
              AND decision.turn=delivery.turn
              AND json_extract(decision.actor, '$.kind')='owner'
              AND json_extract(decision.subject, '$.kind')='effect'
              AND json_extract(decision.subject, '$.id')=delivery.id
              AND json_extract(events.payload, '$.effect')=delivery.id
              AND json_extract(events.payload, '$.digest')=?3
              AND json_extract(events.payload, '$.op_id')=delivery.operation
              AND json_extract(events.payload, '$.actor')='local_owner'
        )",
        params![effect.run, effect.id, effect.digest],
        |row| row.get(0),
    )?;
    ensure!(approved, DomainRefusalCode::ApprovalRequired.required(Some(&effect.run), "exact_owner_approval"));
    Ok(())
}

fn require_plugin_approval(connection: &Connection, effect: &FileEffect) -> Result<()> {
    require_owners_approval(connection, effect)?;
    let body: crate::core_plugin::Body = serde_json::from_str(&effect.body)?;
    let workspace: String = connection.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))?;
    ensure!(body.workspace == workspace, DomainRefusalCode::InvalidTarget.required(Some(&effect.run), "plugin_workspace_matches"));
    Ok(())
}

impl Pending {
    fn new(connection: &Connection, prior: FileEffect, probe: Probe) -> Result<Self> {
        // SYN-6712: an approved command launches through the same retained effect root and adapter.
        let retained = prior.action.is_research()
            || (prior.action == crate::files::Action::McpCall && connection.path().is_some_and(|p| !p.is_empty()))
            || matches!(prior.action, crate::files::Action::CommandRun | crate::files::Action::SwarmLaunch | crate::files::Action::BoxAgentLaunch);
        let state = retained.then(|| crate::research_actions::state_directory(connection)).transpose()?;
        let attempt = prior.attempt()?;
        let relaunched = prior.action == crate::files::Action::CommandRun
            && crate::automations::jobs::follows(connection, &prior.run, &prior.id)?;
        Ok(Self {
            prior,
            attempt,
            probe,
            state,
            unclaimed: if relaunched { Unclaimed::Relaunch } else { Unclaimed::InDoubt },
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
        output: Option<Box<RawValue>>,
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
        if effect.action == crate::files::Action::SwarmLaunch {
            return self.dispatch_swarm(commit);
        }
        if effect.action == crate::files::Action::BoxAgentLaunch {
            return self.dispatch_host(
                crate::agent_box::agent_run::core_tools::prepare_launch(
                    &effect.run,
                    &effect.id,
                    &effect.body,
                    self.state.as_deref(),
                ),
                commit,
            );
        }
        if effect.action == crate::files::Action::McpCall {
            return self.dispatch_mcp(commit); // lane:mcpbridge
        }
        if let Some(state) = &self.state {
            return self.dispatch_research(state, commit);
        }
        if effect.action == crate::files::Action::SecurityChange {
            return self.dispatch_host(crate::security_change::deliver(&effect.body), commit);
        }
        if effect.action == crate::files::Action::OutsideWrite {
            return self.dispatch_host(crate::outside_write::deliver(&effect.body), commit);
        }
        if effect.action == crate::files::Action::PluginRead {
            return self.dispatch_read(crate::core_plugin::deliver(&effect.run, &effect.body), commit);
        }
        if effect.action == crate::files::Action::ReadExternal {
            return self.dispatch_read(crate::tool_registry::deliver_external_read(&effect.body), commit);
        }
        if effect.action.is_journal() {
            // The change stages inside the settling transaction (`Settlement::commit`).
            let settled = commit(Checkpoint::Dispatched(self.settlement(
                Outcome::Dispatch(DispatchOutcome::Succeeded), None, None,
            )))?;
            let _ = settled; // a refusal at settlement is the committed receipt `current` renders
            return Ok(self.current());
        }
        #[cfg(feature = "qualification")]
        qualification_stall();
        let prepared = file_authority::prepare(
            &effect.action,
            &effect.landing(),
            &effect.body,
            effect.before.as_deref(),
            &self.attempt,
        );
        let mut witness = None;
        let result = match prepared {
            Ok(Prepared::Count(receipt)) => Ok(Some(to_raw_value(&receipt)?)),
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
                match staged.publish() {
                    Ok(receipt) => Ok(Some(to_raw_value(&receipt)?)),
                    Err(failure) => Err(failure),
                }
            }
            Err(error) => Err(ApplyFailure::Refused(error)),
        };
        #[cfg(feature = "qualification")]
        if result.is_ok() {
            qualification_crash_at("published");
        }
        let (outcome, output, failure) = match &result {
            Ok(receipt) => (DispatchOutcome::Succeeded, receipt.clone(), None),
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

    fn dispatch_research(
        &self,
        state: &std::path::Path,
        commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>,
    ) -> Result<Finished> {
        let effect = &self.prior;
        let result = crate::research_actions::deliver(state, &effect.run, &effect.id, &effect.operation, &effect.action);
        let (outcome, output, failure) = match result {
            Ok(output) => (DispatchOutcome::Succeeded, Some(output), None),
            Err(ApplyFailure::Refused(error)) => (
                DispatchOutcome::Refused(UpstreamRefusal::Rejected), None,
                Some(DeliveryFailure::from_error(&error)),
            ),
            Err(ApplyFailure::InDoubt(error)) => (
                DispatchOutcome::InDoubt, None, Some(DeliveryFailure::from_error(&error)),
            ),
        };
        let detail = failure.as_ref().map(|failure| failure.detail.clone());
        let settled = commit(Checkpoint::Dispatched(self.settlement(Outcome::Dispatch(outcome), output, failure)))?;
        if matches!(settled, Ack::Committed) && outcome == DispatchOutcome::Refused(UpstreamRefusal::Rejected) {
            // lane:followups: the first answer is typed too, never a bare string (command_failed).
            return Ok(Finished::Refused(crate::effect_refusal::refused_error(&detail.context("missing_research_refusal")?)));
        }
        Ok(self.current())
    }

    fn mcp_receipt(&self) -> Option<std::path::PathBuf> {
        use sha2::{Digest, Sha256};
        let operation = Sha256::digest(self.attempt.operation.0.as_bytes());
        Some(self.state.as_ref()?.join(format!("mcp-v1-{operation:x}-{}", self.attempt.dispatch_seq)))
    }

    /// An approved MCP write: one host `call`. A pre-send refusal settles refused; any other
    /// failure is in doubt, and an in-doubt write is only ever looked up, never re-sent.
    fn dispatch_mcp(&self, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>) -> Result<Finished> {
        let receipt = self.mcp_receipt();
        let result = crate::mcp_bridge::deliver(
            &crate::mcp_bridge::HostSource::Provider, &self.prior.run, &self.prior.body, receipt.as_deref(),
        );
        let (outcome, output, failure) = match result {
            Ok(output) => (DispatchOutcome::Succeeded, Some(output), None),
            Err(ApplyFailure::Refused(error)) => (
                DispatchOutcome::Refused(UpstreamRefusal::Rejected), None, Some(DeliveryFailure::from_error(&error)),
            ),
            Err(ApplyFailure::InDoubt(error)) => (DispatchOutcome::InDoubt, None, Some(DeliveryFailure::from_error(&error))),
        };
        let ack = commit(Checkpoint::Dispatched(self.settlement(Outcome::Dispatch(outcome), output, failure)))?;
        if matches!(ack, Ack::Committed) && outcome != DispatchOutcome::InDoubt
            && let Some(path) = receipt
        {
            let _ = std::fs::remove_file(path);
        }
        Ok(self.current())
    }

    /// What the Python process that has the permission said.
    fn dispatch_host(
        &self, result: Result<Box<RawValue>, ApplyFailure>, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>,
    ) -> Result<Finished> {
        let (outcome, output, failure) = match result {
            Ok(output) => (DispatchOutcome::Succeeded, Some(output), None),
            Err(ApplyFailure::Refused(error)) => (
                DispatchOutcome::Refused(UpstreamRefusal::Rejected), None, Some(DeliveryFailure::from_error(&error)),
            ),
            Err(ApplyFailure::InDoubt(error)) => (DispatchOutcome::InDoubt, None, Some(DeliveryFailure::from_error(&error))),
        };
        commit(Checkpoint::Dispatched(self.settlement(Outcome::Dispatch(outcome), output, failure)))?;
        Ok(self.current())
    }

    fn dispatch_swarm(
        &self,
        commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>,
    ) -> Result<Finished> {
        let effect = &self.prior;
        let result = crate::swarms::deliver_launch(&effect.run, &effect.body);
        let (outcome, output, failure) = match result {
            Ok(output) => (DispatchOutcome::Succeeded, Some(output), None),
            Err(ApplyFailure::Refused(error)) => (
                DispatchOutcome::Refused(UpstreamRefusal::Rejected),
                None,
                Some(DeliveryFailure::from_error(&error)),
            ),
            Err(ApplyFailure::InDoubt(error)) => (
                DispatchOutcome::InDoubt,
                None,
                Some(DeliveryFailure::from_error(&error)),
            ),
        };
        commit(Checkpoint::Dispatched(self.settlement(
            Outcome::Dispatch(outcome),
            output,
            failure,
        )))?;
        Ok(self.current())
    }

    fn dispatch_read(&self, result: Result<Box<RawValue>>, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>) -> Result<Finished> {
        let (outcome, output, failure) = match &result {
            Ok(output) => (DispatchOutcome::Succeeded, Some(output.clone()), None),
            Err(error) => (
                DispatchOutcome::Refused(UpstreamRefusal::Rejected),
                None,
                Some(DeliveryFailure::from_error(error)),
            ),
        };
        let settled = commit(Checkpoint::Dispatched(self.settlement(
            Outcome::Dispatch(outcome),
            output,
            failure,
        )))?;
        match result {
            Err(error) if matches!(settled, Ack::Committed) => Ok(Finished::Refused(error)),
            Err(_) | Ok(_) => Ok(self.current()),
        }
    }

    fn reconcile(self, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>) -> Result<Finished> {
        if matches!(
            self.prior.action,
            crate::files::Action::PluginRead | crate::files::Action::SwarmLaunch
            | crate::files::Action::BoxAgentLaunch
        ) {
            // lane:mcpbridge: the host keeps no receipt to look up, so the write stays in doubt.
            commit(Checkpoint::LookedUp(self.settlement(Outcome::Lookup(LookupOutcome::Pending), None, None)))?;
            return Ok(self.current());
        }
        let asked = match self.prior.action {
            crate::files::Action::McpCall => {
                match self.mcp_receipt().as_deref().and_then(crate::mcp_bridge::lookup) {
                    Some(result) => Some(result.map_err(|error| ApplyFailure::Refused(error.into()))),
                    None => {
                        commit(Checkpoint::LookedUp(self.settlement(Outcome::Lookup(LookupOutcome::Pending), None, None)))?;
                        return Ok(self.current());
                    }
                }
            }
            // The card's digest still guards it, and a change that was made already changes nothing.
            crate::files::Action::SecurityChange => Some(crate::security_change::deliver(&self.prior.body)),
            // Only looked for. What did not leave settles refused, so nothing sends it later.
            crate::files::Action::OutsideWrite => Some(crate::outside_write::look(&self.prior.body)),
            _ => None,
        };
        if let Some(asked) = asked {
            let (outcome, output, failure) = match asked {
                Ok(output) => (LookupOutcome::Succeeded, Some(output), None),
                Err(ApplyFailure::Refused(error)) => (
                    LookupOutcome::Refused(UpstreamRefusal::Rejected), None, Some(DeliveryFailure::from_error(&error)),
                ),
                Err(ApplyFailure::InDoubt(error)) => (LookupOutcome::Pending, None, Some(DeliveryFailure::from_error(&error))),
            };
            let ack = commit(Checkpoint::LookedUp(self.settlement(Outcome::Lookup(outcome), output, failure)))?;
            if self.prior.action == crate::files::Action::McpCall && matches!(ack, Ack::Committed)
                && outcome != LookupOutcome::Pending && let Some(path) = self.mcp_receipt()
            {
                let _ = std::fs::remove_file(path);
            }
            return Ok(self.current());
        }
        if self.prior.action == crate::files::Action::ReadExternal {
            // Read-only pinned external read: re-verifying path + sha256 settles cleanly on recovery.
            let (outcome, output, failure) = match crate::tool_registry::deliver_external_read(&self.prior.body) {
                Ok(output) => (LookupOutcome::Succeeded, Some(output), None),
                Err(error) => (
                    LookupOutcome::Refused(UpstreamRefusal::Rejected),
                    None,
                    Some(DeliveryFailure::from_error(&error)),
                ),
            };
            commit(Checkpoint::LookedUp(self.settlement(Outcome::Lookup(outcome), output, failure)))?;
            return Ok(self.current());
        }
        if let Some(state) = &self.state {
            let output = crate::research_actions::retained_output(state, &self.prior.operation)?;
            let outcome = if output.is_some() {
                LookupOutcome::Succeeded
            } else if self.unclaimed == Unclaimed::Relaunch
                && !crate::research_actions::launch_claimed(state, &self.prior.operation)?
            {
                LookupOutcome::DefinitelyAbsent
            } else {
                LookupOutcome::Pending
            };
            commit(Checkpoint::LookedUp(self.settlement(Outcome::Lookup(outcome), output, None)))?;
            return Ok(self.current());
        }
        if self.prior.action.is_journal() {
            // Nothing outside the journal: a Dispatching row without a settlement never staged,
            // so settling now stages exactly once.
            let settled = commit(Checkpoint::LookedUp(self.settlement(
                Outcome::Lookup(LookupOutcome::Succeeded), None, None,
            )))?;
            let _ = settled; // a refusal at settlement is the committed receipt `current` renders
            return Ok(self.current());
        }
        let witness = self.prior.witness()?;
        let lookup = match &witness {
            Some(witness) => file_authority::lookup(&self.prior.landing(), witness, &self.attempt),
            None => Ok(FileLookup::Unknown),
        };
        let (outcome, output, failure) = match lookup {
            Ok(FileLookup::Applied) => {
                let receipt = file_authority::WriteReceipt::of(&self.prior.body);
                (LookupOutcome::Succeeded, Some(to_raw_value(&receipt)?), None)
            }
            Ok(FileLookup::Unknown) => (LookupOutcome::Pending, None, None),
            Err(error) => (LookupOutcome::Pending, None, Some(DeliveryFailure::from_error(&error))),
        };
        let settled = commit(Checkpoint::LookedUp(self.settlement(
            Outcome::Lookup(outcome),
            output,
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
        if let Err(error) = file_authority::cleanup(&self.prior.landing(), witness, &self.attempt) {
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
                    refusal: None,
                    file_revision_conflict: None,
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
            if current.action == crate::files::Action::BoxAgentLaunch {
                crate::agent_box::agent_run::core_tools::discard_prepared(&self.run, &self.id);
            }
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
            if current.action == crate::files::Action::BoxAgentLaunch {
                crate::agent_box::agent_run::core_tools::discard_prepared(&self.run, &self.id);
            }
            return Ok(Ack::Unchanged);
        };
        let mut ready_box_agent = None;
        let (change, output, failure) = if current.action == crate::files::Action::BoxAgentLaunch
            && matches!(self.outcome, Outcome::Dispatch(DispatchOutcome::Succeeded))
        {
            match crate::agent_box::agent_run::core_tools::commit_launch(&transaction, &self.run, &self.id)? {
                Ok(ready) => {
                    ready_box_agent = Some(ready);
                    (change, self.output, self.failure)
                }
                Err(refusal) => {
                    let effect_refusal = crate::effect_refusal::EffectRefusal::from(refusal);
                    let detail = serde_json::to_string(&effect_refusal)?;
                    (
                        dispatch_result(
                            &current.state,
                            &self.attempt,
                            &self.attempt,
                            DispatchOutcome::Refused(UpstreamRefusal::Rejected),
                        )?,
                        None,
                        Some(DeliveryFailure {
                            detail,
                            code: ToolRefusalCode::BoxRefused,
                            refusal: Some(effect_refusal),
                            file_revision_conflict: None,
                        }),
                    )
                }
            }
        } else if current.action.is_journal()
            && matches!(self.outcome, Outcome::Dispatch(DispatchOutcome::Succeeded) | Outcome::Lookup(LookupOutcome::Succeeded))
        {
            let (delivered, refused_code) = match current.action {
                crate::files::Action::MonitorProbe => (
                    crate::monitors::probe::deliver(&transaction, &self.run, &current.body)?,
                    ToolRefusalCode::MonitorProbeRefused,
                ),
                crate::files::Action::Automation => {
                    use crate::wakes::ticker::{Observe, SystemObserver};
                    (
                        crate::automations::approval::deliver(
                            &transaction, &self.run, &self.id, &current.body, SystemObserver.observed_ms(),
                        )?,
                        ToolRefusalCode::TemperAutomationRefused,
                    )
                }
                crate::files::Action::MemoryAdopt => (
                    crate::memory_effect::deliver(&current.body)?,
                    ToolRefusalCode::MemoryAdoptRefused,
                ),
                crate::files::Action::ExpandCapacity => (
                    crate::capacity::deliver(&transaction, &self.run, &self.id, &current.body)?,
                    ToolRefusalCode::CapacityExpandRefused,
                ),
                _ => (
                    crate::agent_tools::profile::deliver(&transaction, &self.run, &current.body)?,
                    ToolRefusalCode::AgentProfileRefused,
                ),
            };
            match delivered {
                Ok(staged) => (change, Some(staged), None),
                // A refusal settles on the path that found it: a reconcile after a crash records
                // a typed lookup refusal, never a dispatch receipt the in-doubt phase rejects.
                Err(refusal) => (
                    match self.outcome {
                        Outcome::Dispatch(_) => Some(dispatch_result(
                            &current.state, &self.attempt, &self.attempt,
                            DispatchOutcome::Refused(UpstreamRefusal::Rejected),
                        )?),
                        Outcome::Lookup(_) => lookup_result(
                            &current.state,
                            &self.attempt,
                            &LookupReceipt {
                                attempt: self.attempt.clone(),
                                outcome: LookupOutcome::Refused(UpstreamRefusal::Rejected),
                            },
                        )?,
                    }
                    .context("journal_effect_refusal_unchanged")?,
                    None,
                    Some(DeliveryFailure {
                        detail: refusal,
                        code: refused_code,
                        refusal: None,
                        file_revision_conflict: None,
                    }),
                ),
            }
        } else {
            (change, self.output, self.failure)
        };
        if current.action == crate::files::Action::GlyphMount
            && matches!(self.outcome, Outcome::Dispatch(DispatchOutcome::Succeeded) | Outcome::Lookup(LookupOutcome::Succeeded))
        {
            crate::research_actions::record_mount(
                &transaction, &self.run, &self.id, i64::try_from(current.cursor)?, &self.attempt.operation,
                output.as_deref().context("glyph_mount_missing_result")?,
            )?;
        }
        if current.action == crate::files::Action::WorkspaceEvaluate && matches!(self.outcome, Outcome::Dispatch(DispatchOutcome::Succeeded) | Outcome::Lookup(LookupOutcome::Succeeded)) { crate::research_evaluation::record_evaluation(&transaction, &self.run, &self.id, i64::try_from(current.cursor)?, &self.attempt.operation, output.as_deref().context("workspace_evaluation_missing_result")?)?; } // lane:bridge
        if current.action == crate::files::Action::CommandRun && matches!(self.outcome, Outcome::Dispatch(DispatchOutcome::Succeeded) | Outcome::Lookup(LookupOutcome::Succeeded)) { crate::command_run::record_started(&transaction, &self.run, &self.id, &self.attempt.operation, output.as_deref().context("command_run_missing_result")?)?; } // SYN-6712
        if current.action == crate::files::Action::SwarmLaunch && matches!(self.outcome, Outcome::Dispatch(DispatchOutcome::Succeeded) | Outcome::Lookup(LookupOutcome::Succeeded)) { crate::swarms::record_launched(&transaction, &self.run, &self.id, output.as_deref().context("swarm_launch_missing_result")?)?; } // lane:swarms
        if current.action == crate::files::Action::ScriptLaunch && matches!(self.outcome, Outcome::Dispatch(DispatchOutcome::Succeeded) | Outcome::Lookup(LookupOutcome::Succeeded)) { crate::script_launch::record_launch(&transaction, &self.run, &self.id, &self.attempt.operation, output.as_deref().context("script_launch_missing_result")?)?; } // lane:scriptlaunch
        if current.action == crate::files::Action::WorkspaceEvaluate && settled_refused(self.outcome) { crate::research_evaluation::record_failure(&transaction, &self.run, &self.id, i64::try_from(current.cursor)?, &self.attempt.operation, failure.as_ref().map_or(ToolRefusalCode::ResearchEffectRefused, |failure| failure.code), failure.as_ref().and_then(|failure| failure.refusal.as_ref()))?; } // lane:advfail
        let settled = append_change(
            &transaction,
            &current,
            &change,
            Some(store::Resolution {
                output,
                failure: failure.as_ref().map(|failure| failure.detail.as_str()),
                refusal: failure.as_ref().and_then(DeliveryFailure::recorded_refusal),
            }),
        )?;
        if current.name == crate::approval_summary::POLICY
            && matches!(current.action, crate::files::Action::Create | crate::files::Action::Replace)
            && matches!(change, engine_core::lifecycle::EffectChange::Succeed { .. })
        {
            crate::research_evaluation::record_saved_policy(
                &transaction, &self.run, i64::try_from(settled)?, &self.attempt.operation, &current.body,
            )?;
        }
        let wake = settle_step_call(
            &transaction,
            &self.run,
            &self.id,
            failure.as_ref(),
        )?;
        transaction.commit()?;
        notify_commit();
        if let Some(ready) = ready_box_agent {
            ready.spawn();
        }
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

/// Test hook: put a Dispatching row in doubt, as a lookup that found nothing (or a row written
/// by an earlier runtime) leaves it.
#[cfg(test)]
pub(crate) fn mark_in_doubt(connection: &mut Connection, run: &str, id: &str) -> Result<()> {
    let transaction = connection.transaction()?;
    let effect = FileEffect::read(&transaction, run, id)?;
    let Effect::Dispatching { operation } = &effect.state else {
        anyhow::bail!("effect_not_dispatching run={run} effect={id}");
    };
    append_change(&transaction, &effect, &EffectChange::MarkInDoubt { operation: operation.clone() }, None)?;
    transaction.commit()?;
    Ok(())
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
            set_aside::guard_startup(connection, Row::new(RowKind::Effect, &run, &id), |db| recover_one(db, &run, &id))?;
            after = (run, id);
        }
    }
    repair_refused_parked_calls(connection)
}

fn recover_one(connection: &mut Connection, run: &str, id: &str) -> Result<()> {
    let effect = FileEffect::read(connection, run, id)?;
    if let Effect::Claimed { .. } = effect.state {
        // A claim precedes any possible external receipt. Validate that there
        // is no dispatch record and leave lease re-claim to an explicit execute.
        return effect.check_undispatched_claim();
    }
    let step = Step::Perform(Box::new(Pending::new(connection, effect, Probe::Lookup)?));
    match crate::effect_worker::settle_inline(connection, crate::effect_worker::Step::file(step), &|| {}) {
        // Rendering a committed refusal returns the CLI error. Recovery itself succeeded.
        Err(error) if error.is::<crate::mcp_bridge::host::HostRefusal>() => Ok(()),
        result => result.map(|_| ()),
    }
}

/// Older runtimes committed the refusal without settling the parked call.
/// The legacy row retains a delivery verdict and prose, so recover with a generic code.
fn repair_refused_parked_calls(connection: &mut Connection) -> Result<()> {
    let stranded = connection
        .prepare(
            "SELECT c.run,c.effect_id FROM turn_step_calls c
             JOIN effects e ON e.run=c.run AND e.id=c.effect_id
             JOIN jobs j ON j.run=c.run AND j.id=c.turn
             WHERE c.state=?3 AND e.phase=?1 AND j.phase=?2
             ORDER BY c.run,c.turn,c.step,c.ordinal",
        )?
        .query_map(
            params![
                EffectPhase::Refused.as_str(),
                JobPhase::AwaitingApproval.as_str(),
                crate::turn_steps::CALL_AWAITING_APPROVAL
            ],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (run, effect) in stranded {
        set_aside::guard_startup(connection, Row::new(RowKind::RefusedCall, &run, &effect), |db| {
            let transaction = db.transaction()?;
            let wake = settle_step_call(&transaction, &run, &effect, None)?; // lane:refusecause: legacy rows keep the generic code
            ensure!(wake.is_some(), "refused_parked_call_not_settled run={run} effect={effect}");
            // The startup sweep resumes these turns once the node waker is installed.
            Ok(transaction.commit()?)
        })?;
    }
    Ok(())
}

/// Settle a step-proposed effect's call from its just-committed terminal state,
/// in the settlement's transaction (TEMPER_TOOL_LOOP.md §1).
fn settle_step_call(
    transaction: &Transaction,
    run: &str,
    id: &str,
    failure: Option<&DeliveryFailure>,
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
            StepVerdict::Refused(
                failure.map_or(ToolRefusalCode::EffectDeliveryRefused, |failure| failure.code),
                failure.and_then(|failure| failure.refusal.as_ref()),
            ),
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
            if effect.action == crate::files::Action::McpCall
                && let Some(refusal) = effect.failure.as_deref().and_then(crate::mcp_bridge::host::HostRefusal::stored)
            {
                return Err(refusal.into());
            }
            Err(crate::effect_refusal::refused_error(effect.failure.as_deref().unwrap_or("effect_refused")))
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

#[cfg(test)]
mod advfail_tests {
    use super::*;

    /// lane:advfail: only a refused settle journals `workspace.evaluation.failed`; an effect still
    /// in doubt, pending or absent is no settled failure.
    #[test]
    fn only_a_refused_outcome_settles_an_evaluation_as_failed() {
        let refused = UpstreamRefusal::Rejected;
        assert!(settled_refused(Outcome::Dispatch(DispatchOutcome::Refused(refused))));
        assert!(settled_refused(Outcome::Lookup(LookupOutcome::Refused(refused))));
        for outcome in [
            Outcome::Dispatch(DispatchOutcome::Succeeded),
            Outcome::Dispatch(DispatchOutcome::InDoubt),
            Outcome::Lookup(LookupOutcome::Succeeded),
            Outcome::Lookup(LookupOutcome::Pending),
            Outcome::Lookup(LookupOutcome::DefinitelyAbsent),
        ] {
            assert!(!settled_refused(outcome), "a non-refused outcome settled as failed");
        }
    }

    #[test]
    fn file_revision_conflict_replays_identical_typed_refusal() -> Result<()> {
        const TEST: &str = "effect_delivery::advfail_tests::file_revision_conflict_replays_identical_typed_refusal";
        if std::env::var_os("SYNTH_CODE_ISOLATED_CWD").is_none() {
            let dir = std::env::temp_dir().join(format!("sc-file-refusal-replay-{}", std::process::id()));
            drop(std::fs::remove_dir_all(&dir));
            std::fs::create_dir_all(&dir)?;
            let output = std::process::Command::new(std::env::current_exe()?)
                .args(["--exact", TEST])
                .current_dir(&dir)
                .env("SYNTH_CODE_ISOLATED_CWD", "1")
                .output()?;
            let _ = std::fs::remove_dir_all(&dir);
            let stdout = String::from_utf8_lossy(&output.stdout);
            let stderr = String::from_utf8_lossy(&output.stderr);
            ensure!(output.status.success(), "isolated test failed: {stdout}\n{stderr}");
            ensure!(stdout.contains("1 passed"), "isolated test did not run: {stdout}");
            return Ok(());
        }
        use sha2::{Digest, Sha256};

        let dir = std::env::current_dir()?;
        let original = "original line\n";
        let owner_edit = "owner intervening edit\n";
        let proposed_body = "model stale edit\n";
        std::fs::write(dir.join("note.txt"), original)?;
        let before_sha = format!("{:x}", Sha256::digest(original.as_bytes()));

        let mut db = crate::journal::open(&dir)?;
        let run = "refusal-replay";
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [run])?;
        let cause = crate::journal::append_explicit(
            &tx,
            run,
            "run.started",
            0,
            serde_json::json!({}),
            crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Owner,
                cause: crate::run_facts::CauseRef::System("test"),
                subject: crate::run_facts::SubjectId::Run(run),
                turn: None,
                kind_version: 1,
            },
        )?;
        let receipt = propose(
            &tx,
            run,
            crate::journal::ProposalInput {
                cause,
                origin: ProposalOrigin::Owner,
                action: crate::files::Action::Replace,
                before: Some(before_sha),
                effect: "e-conflict".into(),
                name: "note.txt".into(),
                content: proposed_body.into(),
            },
        )?;
        approve(&tx, run, &receipt.effect, &receipt.digest)?;
        tx.commit()?;

        // Owner edits the target after approval, before execution.
        std::fs::write(dir.join("note.txt"), owner_edit)?;

        let run_execute = |db: &mut Connection| -> Result<serde_json::Value> {
            let step = execute(db, run, &receipt.effect, &|| {});
            let outcome = match step {
                Ok(step) => crate::effect_worker::settle_inline(
                    db,
                    crate::effect_worker::Step::file(step),
                    &|| {},
                ),
                Err(error) => Err(error),
            };
            let error = outcome.err().context("expected target_revision_conflict refusal")?;
            let refusal = error
                .downcast_ref::<Refusal>()
                .with_context(|| format!("expected typed Refusal, got {error:?}"))?;
            assert!(!refusal.retryable, "file revision conflict must not be retryable");
            Ok(serde_json::to_value(refusal)?)
        };

        let first = run_execute(&mut db)?;
        let replay = run_execute(&mut db)?;
        assert_eq!(first["code"], "target_revision_conflict");
        assert_eq!(replay, first, "replay dropped or altered the typed file refusal");
        let digest = crate::side_digest::build(&db, run, "manager", 0, "review", None)?;
        let [crate::side_digest::Failure::Effect { effect, error_class, stage, repeat, .. }] =
            digest.content.failures.as_slice()
        else {
            anyhow::bail!("expected the file refusal in the Manager digest: {:?}", digest.content.failures);
        };
        assert_eq!(effect.as_deref(), Some(receipt.effect.as_str()));
        assert_eq!(error_class.as_deref(), Some("target_revision_conflict"));
        assert_eq!(stage.as_deref(), Some("admission"));
        assert_eq!(*repeat, 1);
        assert_eq!(std::fs::read_to_string(dir.join("note.txt"))?, owner_edit);
        Ok(())
    }

    #[test]
    fn expand_capacity_is_always_owners_own_decision() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("sc-expand-capacity-owner-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&dir));
        std::fs::create_dir_all(&dir)?;
        let result = (|| -> Result<()> {
            let mut db = crate::journal::open(&dir)?;
            let run = "expand-owner-only";
            let tx = db.transaction()?;
            tx.execute("INSERT INTO runs VALUES(?)", [run])?;
            let cause = crate::journal::append_explicit(
                &tx,
                run,
                "run.started",
                0,
                serde_json::json!({}),
                crate::run_facts::FactMetadata {
                    actor: crate::run_facts::ActorRef::Owner,
                    cause: crate::run_facts::CauseRef::System("test"),
                    subject: crate::run_facts::SubjectId::Run(run),
                    turn: None,
                    kind_version: 1,
                },
            )?;
            let receipt = propose(
                &tx,
                run,
                crate::journal::ProposalInput {
                    cause,
                    origin: ProposalOrigin::Turn { id: "turn-1", actor: "core" },
                    action: crate::files::Action::ExpandCapacity,
                    before: None,
                    effect: "e-expand".into(),
                    name: "e-expand.json".into(),
                    content: serde_json::json!({
                        "tool": "expand_subagent_capacity",
                        "requested_max_concurrent": 8,
                        "requested_max_per_run": 32,
                        "reason": "parallel proofs"
                    })
                    .to_string(),
                },
            )?;
            ensure!(
                persons_alone(&tx, run, &receipt.effect)?,
                "Action::ExpandCapacity must always require the owner's own decision"
            );
            #[cfg(not(feature = "public-edition"))]
            ensure!(
                !approve_yolo(&tx, run, &receipt.effect)?,
                "Action::ExpandCapacity must never be auto-approved by YOLO policy"
            );
            Ok(())
        })();
        drop(std::fs::remove_dir_all(&dir));
        result
    }
}
