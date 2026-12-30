//! Probe monitors behind the user's approval (SIDE_AGENTS_SPEC §2.1, SYN-6424).
//!
//! A `probe` source names a command the agent wants run, so `monitor_create` and
//! `monitor_update` never store one directly. They propose a `files::Action::MonitorProbe`
//! effect whose card shows the owner, id and command, the same way `agent_*` changes become
//! `AgentProfile` proposals. Approval stores the monitor approved ([`deliver`], inside the
//! settling transaction); denial stores nothing and settles the parked call as denied.
//!
//! Approved probes execute via [`super::probe_runner`] inside an offline read-only sandbox
//! with exact SHA-256 verification of the command text and any workspace script (SYN-6465).
use super::model::{Monitor, MonitorSpec, Source};
use super::probe_runner::{SCRIPT_SIBLINGS_NOTE, compute_approval_pin, constant_time_eq};
use super::store::{self, Approval, MonitorRefusal, ProbeApprovalPin};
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
    /// Workspace-relative script path pinned at proposal time, when the command runs a local script.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) script_path: Option<String>,
    /// Lowercase SHA-256 hex digest of `script_path` at proposal time; re-verified at delivery and exec.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) script_sha256: Option<String>,
    /// Shown with a pinned script: its sibling modules are read live, not pinned (SYN-6710).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) script_siblings: Option<String>,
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
    let workspace = store::bound_workspace(tx)?;
    if let Err(error) = compute_approval_pin(command, workspace.as_deref()) {
        return Ok(Err(MonitorRefusal::ProbeInvalid { cause: error.validation_refusal_cause() }));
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
    let Some(stored) = store::load(tx, run, id)? else { return Ok(Err(MonitorRefusal::NotFound)) };
    if stored.monitor.owner_role != actor && manage != Manage::Any {
        return Ok(Err(MonitorRefusal::NotOwner));
    }
    if let Err(cause) = spec.validate() {
        return Ok(Err(MonitorRefusal::Invalid { cause }));
    }
    if stored.monitor.spec.semantically_eq(spec)
        || (stored.approval == Approval::Approved && stored.monitor.spec.source == spec.source)
    {
        return Ok(Ok(Gate::Direct));
    }
    let workspace = store::bound_workspace(tx)?;
    if let Err(error) = compute_approval_pin(command, workspace.as_deref()) {
        return Ok(Err(MonitorRefusal::ProbeInvalid { cause: error.validation_refusal_cause() }));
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
    let workspace = store::bound_workspace(tx)?;
    let pin = match compute_approval_pin(command, workspace.as_deref()) {
        Ok(pin) => pin,
        Err(error) => {
            return crate::tool_registry::complete(&MonitorToolOutput::Refused {
                refusal: MonitorRefusal::ProbeInvalid { cause: error.validation_refusal_cause() },
            });
        }
    };
    let content = serde_json::to_string_pretty(&ProbeProposal {
        op,
        actor: step.actor.to_owned(),
        owner,
        id: id.to_owned(),
        command: command.to_owned(),
        script_siblings: pin.script_path.as_ref().map(|_| SCRIPT_SIBLINGS_NOTE.to_owned()),
        script_path: pin.script_path,
        script_sha256: pin.script_sha256,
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

/// Delivery arm for an approved `MonitorProbe` effect, inside the settling transaction: verify
/// command/script pins still match the approved proposal, then store the monitor approved, or
/// return the typed refusal as text (the call settles refused).
pub(crate) fn deliver(tx: &Transaction, run: &str, body: &str) -> Result<Result<Box<RawValue>, String>> {
    let proposal: ProbeProposal = serde_json::from_str(body).context("monitor_probe_proposal_corrupt")?;
    if command(&proposal.spec) != Some(proposal.command.as_str()) {
        let refusal = MonitorRefusal::ProbeInvalid { cause: "proposal_command_mismatch".to_owned() };
        return Ok(Err(serde_json::to_string(&refusal)?));
    }
    let workspace = store::bound_workspace(tx)?;
    let pin = match compute_approval_pin(&proposal.command, workspace.as_deref()) {
        Ok(pin) => pin,
        Err(error) => {
            let refusal = MonitorRefusal::ProbeInvalid { cause: error.validation_refusal_cause() };
            return Ok(Err(serde_json::to_string(&refusal)?));
        }
    };
    if !proposal_pin_matches(&proposal, &pin) {
        let refusal = MonitorRefusal::ProbeInvalid { cause: "probe_digest_mismatch".to_owned() };
        return Ok(Err(serde_json::to_string(&refusal)?));
    }
    let written = match proposal.op {
        ProbeOp::Create => {
            let monitor = Monitor { id: proposal.id.clone(), owner_role: proposal.owner.clone(), spec: proposal.spec.clone() };
            let written = store::create(tx, run, &monitor)?;
            if matches!(written, Ok(()) | Err(MonitorRefusal::ProbeNeedsApproval { .. })) {
                super::facts::record_created(tx, run, &monitor)?;
            }
            written
        }
        ProbeOp::Update => {
            let manage = super::tools::manage_for(tx, run, &proposal.actor)?;
            store::update(tx, run, &proposal.actor, manage == Manage::Any, &proposal.id, &proposal.spec)?
        }
    };
    // The store records every probe write `pending`; this approval is what flips it with its pin.
    match written {
        Ok(()) | Err(MonitorRefusal::ProbeNeedsApproval { .. }) => {}
        Err(refusal) => return Ok(Err(serde_json::to_string(&refusal)?)),
    }
    if let Err(refusal) = store::approve_pinned(tx, run, &proposal.id, &pin)? {
        return Ok(Err(serde_json::to_string(&refusal)?));
    }
    Ok(Ok(serde_json::value::to_raw_value(&MonitorToolOutput::Applied { id: proposal.id })?))
}

fn proposal_pin_matches(proposal: &ProbeProposal, pin: &ProbeApprovalPin) -> bool {
    if proposal.script_path != pin.script_path {
        return false;
    }
    match (&proposal.script_sha256, &pin.script_sha256) {
        (None, None) => true,
        (Some(expected), Some(actual)) => constant_time_eq(expected, actual),
        _ => false,
    }
}
