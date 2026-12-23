//! An agent's change to an automation, on the owner's approval card.
//!
//! The proposal is the effect's content, so the approval binds every field the card shows.
//! Nothing is written before the owner approves; [`deliver`] then applies it in the settling
//! transaction, after checking that the automation is still the one the card described.
use anyhow::{Context, Result};
use rusqlite::{OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::control::{self, Action};
use super::model::{Action as Then, Definition, InvalidCode, Kind};
use super::store::{self, Automation, Cause, Change, Entry, Phase, Progress, Unreadable};
use super::tick;
use crate::effect_delivery::ProposalOrigin;
use crate::effect_refusal::{EffectRefusal, bounded_cause};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch};

const STAGE: &str = "automation";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Op {
    Deploy,
    Revise,
    Pause,
    Resume,
    Remove,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Proposal {
    pub(crate) op: Op,
    /// The agent that asked.
    pub(crate) actor: String,
    pub(crate) automation_id: String,
    /// The revision this change makes, or for pause, resume and remove the one it applies to.
    pub(crate) revision: u32,
    pub(crate) label: String,
    pub(crate) definition: Definition,
}

#[derive(Debug, Serialize)]
pub(crate) struct Applied {
    pub(crate) automation_id: String,
    pub(crate) revision: u32,
    pub(crate) kind: Kind,
    pub(crate) state: Phase,
    pub(crate) next_run_ms: Option<i64>,
}

pub(crate) fn refusal(code: &str, cause: impl AsRef<str>) -> EffectRefusal {
    EffectRefusal { code: code.to_owned(), stage: STAGE.to_owned(), cause: bounded_cause(cause.as_ref()) }
}

/// Everything a definition must satisfy in this run, before a card and again at approval.
pub(crate) fn check(tx: &Transaction<'_>, run: &str, id: &str, label: &str, definition: &Definition) -> Result<Result<(), EffectRefusal>> {
    if let Err(invalid) = definition.validate(label) {
        return Ok(Err(refusal(invalid.code.as_str(), invalid.cause)));
    }
    let workspace = crate::monitors::store::bound_workspace(tx)?;
    for job in definition.commands() {
        if let Err(refused) = crate::command_run::literal_writes(workspace.as_deref(), &job.writes) {
            return Ok(Err(refusal(InvalidCode::AutomationCommandInvalid.as_str(), refused.cause)));
        }
    }
    for action in definition.actions() {
        if let Then::Wake { role, .. } = action
            && let Some(code) = crate::wakes::schedule::refusal(tx, run, role, &tick::wake_key(id))?
        {
            return Ok(Err(refusal(InvalidCode::AutomationTargetUnknown.as_str(), format!("{role}: {}", code.name()))));
        }
    }
    Ok(Ok(()))
}

/// The revision a change must name to apply, given what is stored now.
pub(crate) fn expected(op: Op, stored: Option<&Result<Automation, Unreadable>>) -> Result<u32, &'static str> {
    match (op, stored) {
        (Op::Deploy, None) => Ok(1),
        (Op::Deploy, Some(Err(unreadable))) if unreadable.key.removed => Ok(unreadable.key.revision + 1),
        (_, Some(Err(unreadable))) if unreadable.key.removed => Err("automation_not_found"),
        // Only the owner ends one that cannot be read: no card can show what it does.
        (_, Some(Err(_))) => Err("automation_unreadable"),
        (Op::Deploy, Some(Ok(item))) if item.phase.finished() => Ok(item.revision + 1),
        (Op::Deploy, Some(Ok(_))) => Err("automation_already_exists"),
        (_, None) => Err("automation_not_found"),
        (_, Some(Ok(item))) if item.phase == Phase::Removed => Err("automation_not_found"),
        (Op::Revise, Some(Ok(item))) => Ok(item.revision + 1),
        (Op::Pause | Op::Resume | Op::Remove, Some(Ok(item))) => Ok(item.revision),
    }
}

/// Put `proposal` on the owner's approval card. A replayed call finds the card it made before.
pub(crate) fn propose(
    tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>, proposal: &Proposal,
) -> Result<ToolDispatch> {
    let effect = effect_id(step, call);
    if let Some(waiting) = proposed(tx, step, call)? {
        return Ok(waiting);
    }
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        crate::journal::ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: crate::files::Action::Automation,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content: serde_json::to_string_pretty(proposal)?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

fn effect_id(step: &StepContext<'_>, call: &ToolCall<'_>) -> String {
    format!("automation-{}", &crate::tool_registry::effect_id(step.identity, step.step, call.call_id)[..32])
}

/// The card this exact call already made, when the step is being replayed.
pub(crate) fn proposed(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<Option<ToolDispatch>> {
    let effect = effect_id(step, call);
    let digest: Option<String> = tx
        .query_row("SELECT digest FROM effects WHERE run=?1 AND id=?2", [step.run, effect.as_str()], |row| row.get(0))
        .optional()?;
    Ok(digest.map(|digest| ToolDispatch::AwaitingApproval { effect_id: effect, digest }))
}

/// Apply an approved proposal, or say why it no longer can be.
pub(crate) fn deliver(
    tx: &Transaction<'_>, run: &str, effect: &str, body: &str, observed_ms: i64,
) -> Result<Result<Box<RawValue>, String>> {
    let proposal: Proposal = serde_json::from_str(body).context("automation_proposal_corrupt")?;
    let refuse = |refusal: EffectRefusal| Ok(Err(serde_json::to_string(&refusal)?));
    let stored = store::find(tx, run, &proposal.automation_id)?;
    match expected(proposal.op, stored.as_ref()) {
        Ok(revision) if revision == proposal.revision => {}
        Ok(revision) => {
            return refuse(refusal("automation_revision_changed", format!("now at {revision}, approved for {}", proposal.revision)));
        }
        Err(code) => return refuse(refusal(code, &proposal.automation_id)),
    }
    let cause = Cause::Approval { effect: effect.to_owned() };
    let item = match (proposal.op, stored.and_then(Result::ok)) {
        (Op::Deploy | Op::Revise, stored) => {
            if let Err(refused) = check(tx, run, &proposal.automation_id, &proposal.label, &proposal.definition)? {
                return refuse(refused);
            }
            match install(tx, run, &proposal, stored, cause, observed_ms)? {
                Ok(item) => item,
                Err(refused) => return refuse(refused),
            }
        }
        (op, Some(mut item)) => {
            let action = match op {
                Op::Pause => Action::Pause,
                Op::Resume => Action::Resume,
                Op::Deploy | Op::Revise | Op::Remove => Action::Remove,
            };
            if let Err(code) = control::permitted(&item, action) {
                return refuse(refusal(code.name(), &proposal.automation_id));
            }
            control::change(tx, &mut item, action, cause, observed_ms)?;
            item
        }
        (_, None) => anyhow::bail!("automation_missing_after_revision_check"),
    };
    Ok(Ok(serde_json::value::to_raw_value(&Applied {
        kind: item.definition.kind(),
        automation_id: item.id,
        revision: item.revision,
        state: item.phase,
        next_run_ms: item.next_run_ms,
    })?))
}

/// Write the approved definition as the live automation, replacing the revision before it.
fn install(
    tx: &Transaction<'_>, run: &str, proposal: &Proposal, stored: Option<Automation>, cause: Cause, observed_ms: i64,
) -> Result<Result<Automation, EffectRefusal>> {
    if let Some(prior) = &stored {
        // What the old revision still had queued no longer speaks for this automation.
        control::withdraw_wakes(tx, prior)?;
        super::jobs::withdraw(tx, prior)?;
        control::remove_monitor(tx, prior)?;
    }
    let next_run_ms = match tick::first_due(&proposal.definition, observed_ms) {
        Ok(due) => due,
        Err(cause) => return Ok(Err(refusal(InvalidCode::AutomationScheduleInvalid.as_str(), cause))),
    };
    let item = Automation {
        run: run.to_owned(),
        id: proposal.automation_id.clone(),
        revision: proposal.revision,
        label: proposal.label.clone(),
        owner_role: proposal.actor.clone(),
        progress: match &proposal.definition {
            Definition::StateMachine { initial, .. } => Progress::Machine { current: initial.clone(), used: 0 },
            _ => Progress::None,
        },
        definition: proposal.definition.clone(),
        phase: Phase::Active,
        reason: None,
        cursor: store::head(tx, run)?,
        next_run_ms,
        last_checked_ms: None,
    };
    if let Err(refused) = control::create_monitor(tx, &item)? {
        return Ok(Err(refusal(InvalidCode::AutomationCheckInvalid.as_str(), serde_json::to_string(&refused)?)));
    }
    store::save(tx, &item)?;
    let change = if proposal.op == Op::Deploy { Change::Deployed } else { Change::Revised };
    store::record(tx, &item, &Entry::new(change, cause), observed_ms)?;
    Ok(Ok(item))
}
