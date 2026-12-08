//! Probe monitors behind the user's approval (SIDE_AGENTS_SPEC §2.1, SYN-6424).
//!
//! A `probe` source names a command the agent wants run, so `monitor_create` and
//! `monitor_update` never store one directly. They propose a `files::Action::MonitorProbe`
//! effect whose card shows the owner, id and command, the same way `agent_*` changes become
//! `AgentProfile` proposals. Approval stores the monitor approved ([`deliver`], inside the
//! settling transaction); denial stores nothing and settles the parked call as denied.
//!
//! Evaluation is a named absence for now: the ticker has no safe probe runner, so an approved
//! probe observes as `SourceNotObservable { source: "probe" }` until one exists.
use super::model::{Monitor, MonitorSpec, Source};
use super::store::{self, Approval, MonitorRefusal};
use super::tools::{Manage, MonitorToolOutput};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch};
use anyhow::{Context, Result};
use rusqlite::{OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

/// Which monitor write the approval completes.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ProbeOp {
    Create,
    Update,
}

/// The proposal body the approval card shows and delivery replays.
#[derive(Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProbeProposal {
    pub(crate) op: ProbeOp,
    /// The agent that asked; delivery re-reads its `manage_monitors` grant.
    pub(crate) actor: String,
    /// The monitor's owner: the actor for a create, the stored owner for an update.
    pub(crate) owner: String,
    pub(crate) id: String,
    /// The probe command, lifted out of `spec` so the card shows exactly what will run.
    pub(crate) command: String,
    pub(crate) spec: MonitorSpec,
}

/// The probe command of `spec`, or `None` when its source needs no approval.
pub(crate) fn command(spec: &MonitorSpec) -> Option<&str> {
    match &spec.source {
        Source::Probe { command } => Some(command),
        _ => None,
    }
}

/// What a write needs before it may proceed: nothing, or the user's approval of a probe.
pub(crate) enum Gate<'a> {
    Direct,
    Approval { command: &'a str, owner: String },
}

/// The gate for `monitor_create`: any probe source needs approval. Checks the cheap refusals
/// first so the user is never asked to approve a write that cannot land.
pub(crate) fn create_gate<'a>(tx: &Transaction, run: &str, actor: &str, id: &str, spec: &'a MonitorSpec) -> Result<Result<Gate<'a>, MonitorRefusal>> {
    let Some(command) = command(spec) else { return Ok(Ok(Gate::Direct)) };
    if let Err(cause) = spec.validate() {
        return Ok(Err(MonitorRefusal::Invalid { cause }));
    }
    if store::load(tx, run, id)?.is_some() {
        return Ok(Err(MonitorRefusal::AlreadyExists));
    }
    Ok(Ok(Gate::Approval { command, owner: actor.to_owned() }))
}

/// The gate for `monitor_update`: a probe source needs approval unless the stored monitor is
/// already an approved probe with the same source (the store keeps that approval).
pub(crate) fn update_gate<'a>(
    tx: &Transaction,
    run: &str,
    actor: &str,
    manage: Manage,
    id: &str,
    spec: &'a MonitorSpec,
) -> Result<Result<Gate<'a>, MonitorRefusal>> {
    let Some(command) = command(spec) else { return Ok(Ok(Gate::Direct)) };
    if let Err(cause) = spec.validate() {
        return Ok(Err(MonitorRefusal::Invalid { cause }));
    }
    let Some(stored) = store::load(tx, run, id)? else { return Ok(Err(MonitorRefusal::NotFound)) };
    if stored.monitor.owner_role != actor && manage != Manage::Any {
        return Ok(Err(MonitorRefusal::NotOwner));
    }
    if stored.approval == Approval::Approved && stored.monitor.spec.source == spec.source {
        return Ok(Ok(Gate::Direct));
    }
    Ok(Ok(Gate::Approval { command, owner: stored.monitor.owner_role }))
}

/// Propose the probe write as an effect. A replayed call finds its effect by its
/// deterministic id and proposes nothing new.
pub(crate) fn propose(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    op: ProbeOp,
    id: &str,
    spec: &MonitorSpec,
    command: &str,
    owner: String,
) -> Result<ToolDispatch> {
    let digest_id = crate::tool_registry::effect_id(step.identity, step.step, call.call_id);
    let effect = format!("monitor-probe-{}", &digest_id[..32]);
    if let Some(digest) = tx
        .query_row("SELECT digest FROM effects WHERE run=? AND id=?", [step.run, effect.as_str()], |row| row.get(0))
        .optional()?
    {
        return Ok(ToolDispatch::AwaitingApproval { effect_id: effect, digest });
    }
    let content = serde_json::to_string_pretty(&ProbeProposal {
        op,
        actor: step.actor.to_owned(),
        owner,
        id: id.to_owned(),
        command: command.to_owned(),
        spec: spec.clone(),
    })?;
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        crate::journal::ProposalInput {
            cause: step.cause,
            origin: crate::effect_delivery::ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: crate::files::Action::MonitorProbe,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

/// Delivery arm for an approved `MonitorProbe` effect, inside the settling transaction: store
/// the monitor approved, or return the typed refusal as text (the call settles refused).
pub(crate) fn deliver(tx: &Transaction, run: &str, body: &str) -> Result<Result<Box<RawValue>, String>> {
    let proposal: ProbeProposal = serde_json::from_str(body).context("monitor_probe_proposal_corrupt")?;
    let written = match proposal.op {
        ProbeOp::Create => {
            let monitor = Monitor { id: proposal.id.clone(), owner_role: proposal.owner.clone(), spec: proposal.spec.clone() };
            store::create(tx, run, &monitor)?
        }
        ProbeOp::Update => {
            let manage = super::tools::manage_for(tx, run, &proposal.actor)?;
            store::update(tx, run, &proposal.actor, manage == Manage::Any, &proposal.id, &proposal.spec)?
        }
    };
    // The store records every probe write `pending`; this approval is what flips it.
    match written {
        Ok(()) | Err(MonitorRefusal::ProbeNeedsApproval { .. }) => {}
        Err(refusal) => return Ok(Err(serde_json::to_string(&refusal)?)),
    }
    if let Err(refusal) = store::approve(tx, run, &proposal.id)? {
        return Ok(Err(serde_json::to_string(&refusal)?));
    }
    Ok(Ok(serde_json::value::to_raw_value(&MonitorToolOutput::Applied { id: proposal.id })?))
}
