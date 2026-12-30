//! Registry adapters for the profile lane's `agent_*` handlers (SIDE_AGENTS_SPEC §0.1).
//!
//! Who may change what is data, read from the caller's own entry in the active agent set:
//! - an agent may tune itself;
//! - an agent whose entry grants `revise_others` may adjust other agents, remove one, or roll the
//!   set back;
//! - changing tools or grants, adding an agent, or rolling back needs the user's approval.
//!
//! Approval-gated changes become `files::Action::AgentProfile` effect proposals whose card shows
//! the profile diff; approval stages them (`deliver`), rejection stages nothing.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::profile_diff::{EntryChange, FieldChange, NoEntry, ProfileDiff};
use super::{LaneTool, once};
use crate::profile_agents::{
    AgentEntry, AgentRefusal, ToolCatalog,
    handlers::{self, AgentAddRequest, AgentChangeOutcome, AgentRemoveRequest, AgentReviseRequest, AgentRollbackRequest},
    store::{self, AgentRevision, AgentVersion, ChangeActor},
};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};
// lane:approve — `deliver` is the AgentProfile effect arm in `effect_delivery::Settlement::commit`.

/// What the caller's grants allow for one requested change.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Authority {
    Allowed,
    /// §0.1: the change needs the user's approval.
    NeedsApproval,
    /// The caller may not make this change at all.
    NotGranted,
}

/// The change a request asks for, as the authority sees it.
#[derive(Clone, Copy, Debug)]
pub(crate) enum Requested<'a> {
    Revise { agent: &'a str, revision: &'a AgentRevision },
    Add,
    Remove { agent: &'a str },
    Rollback,
}

/// Pure §0.1 grant check over the caller's active entry (`None`: the caller is not an agent
/// entry, e.g. core) and the requested change.
pub(crate) fn authority(caller: Option<&AgentEntry>, requested: Requested<'_>) -> Authority {
    let Some(caller) = caller else {
        return Authority::NotGranted;
    };
    let may_target = |agent: &str| agent == caller.name || caller.grants.revise_others;
    match requested {
        Requested::Revise { agent, .. } if !may_target(agent) => Authority::NotGranted,
        // Its role decides the pool of tools. An agent that is off may be off by the owner's choice.
        Requested::Revise {
            revision: AgentRevision::Tools(_) | AgentRevision::Grants(_) | AgentRevision::Role(_) | AgentRevision::Enabled(true),
            ..
        } => Authority::NeedsApproval,
        Requested::Revise { .. } => Authority::Allowed,
        Requested::Remove { agent } if may_target(agent) && agent != caller.name => {
            if caller.grants.revise_others { Authority::Allowed } else { Authority::NotGranted }
        }
        Requested::Remove { .. } => Authority::NotGranted,
        Requested::Add | Requested::Rollback if caller.grants.revise_others => Authority::NeedsApproval,
        Requested::Add | Requested::Rollback => Authority::NotGranted,
    }
}

/// A profile refusal with its typed detail; `status` stays `refused`, never `complete`.
#[derive(Serialize)]
struct ProfileRefusalOutput<'a> {
    status: &'static str,
    code: &'static str,
    refusal: &'a AgentRefusal,
}

fn settle(outcome: AgentChangeOutcome) -> Result<ToolDispatch> {
    match outcome {
        AgentChangeOutcome::Staged { .. } => complete(&outcome),
        AgentChangeOutcome::Refused { refusal } => Ok(ToolDispatch::Completed {
            output_json: serde_json::to_string(&ProfileRefusalOutput {
                status: "refused",
                code: "agent_profile_refused",
                refusal: &refusal,
            })?,
        }),
    }
}

/// The tool names the registry knows: every advertised-or-not built-in plus lane tools.
fn catalog() -> ToolCatalog<'static> {
    ToolCatalog::new(crate::tool_registry::catalog_names())
}

/// Gate, then stage exactly once per call key.
fn gated(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    requested: Requested<'_>,
    stage: impl FnOnce(&ChangeActor, &ToolCatalog<'_>) -> Result<AgentChangeOutcome>,
) -> Result<ToolDispatch> {
    // Grants come from the applied set, so a staged grant confers nothing until it applies.
    let Some(active) = store::active(tx, step.run)? else {
        return settle(AgentChangeOutcome::Refused { refusal: AgentRefusal::NoAgentVersion });
    };
    let caller = active.agents.iter().find(|entry| entry.name == step.actor);
    match authority(caller, requested) {
        Authority::NotGranted => return Ok(refused(ToolRefusalCode::AgentChangeNotGranted)),
        Authority::NeedsApproval => return propose(tx, step, call, &active, requested),
        Authority::Allowed => {}
    }
    let actor = ChangeActor::Agent { name: step.actor.to_owned() };
    once(tx, step, call, |_| settle(stage(&actor, &catalog())?))
}

/// The proposal body: what to stage on approval, and the diff the user approves.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ProfileProposal {
    tool: String,
    actor: String,
    arguments: Box<RawValue>,
    diff: Vec<ProfileDiff>,
}

fn names(agents: &[AgentEntry]) -> Vec<String> {
    agents.iter().map(|entry| entry.name.clone()).collect()
}

/// The card's diff against the applied set. A rollback shows the set it restores, read from the
/// profile store; with no earlier version there is nothing to restore (typed refusal).
fn diff(
    tx: &Transaction,
    run: &str,
    active: &AgentVersion,
    requested: Requested<'_>,
    call: &ToolCall<'_>,
) -> Result<Result<Vec<ProfileDiff>, AgentRefusal>> {
    let agents = &active.agents;
    let named = |name: &str| agents.iter().find(|entry| entry.name == name);
    Ok(Ok(match requested {
        Requested::Revise { agent, revision } => vec![ProfileDiff {
            entry: agent.to_owned(),
            change: FieldChange::revised(named(agent), revision),
        }],
        Requested::Add => {
            let request: AgentAddRequest = serde_json::from_str(call.arguments)?;
            vec![ProfileDiff {
                entry: request.entry.name.clone(),
                change: FieldChange::Entry(EntryChange::Added { before: NoEntry, after: Box::new(request.entry) }),
            }]
        }
        Requested::Rollback => {
            let Some(previous) = store::previous(tx, run, active)? else {
                return Ok(Err(AgentRefusal::NoPreviousVersion));
            };
            vec![
                ProfileDiff {
                    entry: "*".into(),
                    change: FieldChange::Version { before: active.version, after: active.version - 1 },
                },
                ProfileDiff {
                    entry: "*".into(),
                    change: FieldChange::Agents { before: names(agents), after: names(&previous) },
                },
            ]
        }
        Requested::Remove { agent } => vec![ProfileDiff {
            entry: agent.to_owned(),
            change: FieldChange::Entry(EntryChange::Removed {
                before: named(agent).map(|entry| entry.name.clone()),
                after: NoEntry,
            }),
        }],
    }))
}

/// §0.1 approval path: propose the change as an effect. A replayed call finds its effect by its
/// deterministic id and proposes nothing new.
fn propose(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    active: &AgentVersion,
    requested: Requested<'_>,
) -> Result<ToolDispatch> {
    let id = crate::tool_registry::effect_id(step.identity, step.step, call.call_id);
    let effect = format!("agent-profile-{}", &id[..32]);
    if let Some(digest) = tx
        .query_row("SELECT digest FROM effects WHERE run=? AND id=?", [step.run, effect.as_str()], |row| row.get(0))
        .optional()?
    {
        return Ok(ToolDispatch::AwaitingApproval { effect_id: effect, digest });
    }
    let diff = match diff(tx, step.run, active, requested, call)? {
        Ok(diff) => diff,
        Err(refusal) => return once(tx, step, call, |_| settle(AgentChangeOutcome::Refused { refusal })),
    };
    let content = serde_json::to_string_pretty(&ProfileProposal {
        tool: call.name.to_owned(),
        actor: step.actor.to_owned(),
        arguments: RawValue::from_string(call.arguments.to_owned())?,
        diff,
    })?;
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        crate::journal::ProposalInput {
            cause: step.cause,
            origin: crate::effect_delivery::ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: crate::files::Action::AgentProfile,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

/// Delivery arm for an approved `AgentProfile` effect, inside the settling transaction: stage
/// the change (it applies at the next turn boundary) or return the typed refusal as text.
pub(crate) fn deliver(tx: &Transaction, run: &str, body: &str) -> Result<Result<Box<RawValue>, String>> {
    let proposal: ProfileProposal = serde_json::from_str(body)?;
    let actor = ChangeActor::Agent { name: proposal.actor };
    let catalog = catalog();
    let arguments = proposal.arguments.get();
    let outcome = match proposal.tool.as_str() {
        "agent_revise" => handlers::agent_revise(tx, run, &actor, &serde_json::from_str(arguments)?, &catalog)?,
        "agent_add" => handlers::agent_add(tx, run, &actor, &serde_json::from_str(arguments)?, &catalog)?,
        "agent_rollback" => handlers::agent_rollback(tx, run, &actor, &serde_json::from_str(arguments)?, &catalog)?,
        "agent_remove" => handlers::agent_remove(tx, run, &actor, &serde_json::from_str(arguments)?, &catalog)?,
        tool @ ("playbook_revise" | "playbook_rollback") => return crate::playbooks::tools::deliver(tx, run, tool, match &actor { ChangeActor::Agent { name } => name, ChangeActor::User => "user" }, arguments), // lane:playbook
        other => anyhow::bail!("agent_profile_tool_unknown tool={other}"),
    };
    Ok(match outcome {
        AgentChangeOutcome::Staged { .. } => Ok(serde_json::value::to_raw_value(&outcome)?),
        AgentChangeOutcome::Refused { refusal } => Err(serde_json::to_string(&refusal)?),
    })
}

fn agent_revise(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(request) = serde_json::from_str::<AgentReviseRequest>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    gated(
        tx,
        step,
        call,
        Requested::Revise { agent: &request.agent, revision: &request.revision },
        |actor, catalog| handlers::agent_revise(tx, step.run, actor, &request, catalog),
    )
}

fn agent_add(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(request) = serde_json::from_str::<AgentAddRequest>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    gated(tx, step, call, Requested::Add, |actor, catalog| {
        handlers::agent_add(tx, step.run, actor, &request, catalog)
    })
}

fn agent_remove(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(request) = serde_json::from_str::<AgentRemoveRequest>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    gated(tx, step, call, Requested::Remove { agent: &request.agent }, |actor, catalog| {
        handlers::agent_remove(tx, step.run, actor, &request, catalog)
    })
}

fn agent_rollback(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(request) = serde_json::from_str::<AgentRollbackRequest>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    gated(tx, step, call, Requested::Rollback, |actor, catalog| {
        handlers::agent_rollback(tx, step.run, actor, &request, catalog)
    })
}

pub(crate) const REVISE: LaneTool = LaneTool {
    name: "agent_revise",
    description: "Revise one field of an agent entry; applies at that agent's next turn boundary. Tools and grants changes need the user's approval.",
    parameters: r#"{"type":"object","properties":{"agent":{"type":"string"},"revision":{"type":"object","properties":{"field":{"enum":["enabled","role","prompt","tools","wake","context","grants"]},"value":{}},"required":["field","value"],"additionalProperties":false},"reason":{"type":"string"}},"required":["agent","revision","reason"],"additionalProperties":false}"#,
    handler: agent_revise,
};

pub(crate) const ADD: LaneTool = LaneTool {
    name: "agent_add",
    description: "Propose adding an agent entry. Needs the user's approval.",
    parameters: r#"{"type":"object","properties":{"entry":{"type":"object"},"reason":{"type":"string"}},"required":["entry","reason"],"additionalProperties":false}"#,
    handler: agent_add,
};

pub(crate) const REMOVE: LaneTool = LaneTool {
    name: "agent_remove",
    description: "Remove another agent entry at the next turn boundary; needs the revise_others grant.",
    parameters: r#"{"type":"object","properties":{"agent":{"type":"string"},"reason":{"type":"string"}},"required":["agent","reason"],"additionalProperties":false}"#,
    handler: agent_remove,
};

pub(crate) const ROLLBACK: LaneTool = LaneTool {
    name: "agent_rollback",
    description: "Restore the previous agent set. Needs the revise_others grant and the user's approval.",
    parameters: r#"{"type":"object","properties":{"reason":{"type":"string"}},"required":["reason"],"additionalProperties":false}"#,
    handler: agent_rollback,
};
