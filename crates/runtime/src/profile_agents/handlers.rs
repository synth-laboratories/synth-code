//! Typed `agent_revise`, `agent_add`, `agent_remove` and `agent_rollback` handlers.
//!
//! Each validates the resulting agent set and stages it; nothing applies until the next turn
//! boundary (`store::begin_turn`). Registry dispatch belongs to the tools lane: it decodes the
//! request, calls the handler inside its transaction and encodes the outcome.
use super::store::{self, AgentChange, AgentRevision, ChangeActor};
use super::{AgentEntry, AgentRefusal, ToolCatalog};
use anyhow::Result;
use rusqlite::Connection;
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct AgentReviseRequest {
    pub agent: String,
    pub revision: AgentRevision,
    pub reason: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct AgentAddRequest {
    pub entry: AgentEntry,
    pub reason: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct AgentRemoveRequest {
    pub agent: String,
    pub reason: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct AgentRollbackRequest {
    pub reason: String,
}

/// When a staged change takes effect. One variant today: the spec forbids mid-turn changes.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum AppliesAt {
    NextTurnBoundary,
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub enum AgentChangeOutcome {
    Staged {
        base_version: i64,
        applies_at: AppliesAt,
    },
    Refused {
        refusal: AgentRefusal,
    },
}

/// Turn an `AgentRefusal` into a typed outcome; storage faults stay errors.
fn settle(result: Result<store::StagedChange>) -> Result<AgentChangeOutcome> {
    match result {
        Ok(staged) => Ok(AgentChangeOutcome::Staged {
            base_version: staged.base_version,
            applies_at: AppliesAt::NextTurnBoundary,
        }),
        Err(err) => match err.downcast::<AgentRefusal>() {
            Ok(refusal) => Ok(AgentChangeOutcome::Refused { refusal }),
            Err(fault) => Err(fault),
        },
    }
}

fn revise_entry(entry: &mut AgentEntry, revision: &AgentRevision) {
    match revision.clone() {
        AgentRevision::Enabled(value) => entry.enabled = value,
        AgentRevision::Role(value) => entry.role = value,
        AgentRevision::Prompt(value) => entry.prompt = value,
        AgentRevision::Tools(value) => entry.tools = value,
        AgentRevision::Wake(value) => entry.wake = value,
        AgentRevision::Context(value) => entry.context = value,
        AgentRevision::Grants(value) => entry.grants = value,
        AgentRevision::MonitorTemplates(value) => entry.monitor_templates = value,
    }
}

pub fn agent_revise(
    db: &Connection,
    run: &str,
    actor: &ChangeActor,
    request: &AgentReviseRequest,
    catalog: &ToolCatalog<'_>,
) -> Result<AgentChangeOutcome> {
    settle((|| {
        let mut agents = store::working(db, run)?.agents;
        let entry = agents
            .iter_mut()
            .find(|entry| entry.name == request.agent)
            .ok_or_else(|| AgentRefusal::UnknownAgent {
                agent: request.agent.clone(),
            })?;
        revise_entry(entry, &request.revision);
        let change = AgentChange::Revise {
            agent: request.agent.clone(),
            revision: request.revision.clone(),
        };
        store::stage(db, run, &agents, &change, actor, &request.reason, catalog)
    })())
}

pub fn agent_add(
    db: &Connection,
    run: &str,
    actor: &ChangeActor,
    request: &AgentAddRequest,
    catalog: &ToolCatalog<'_>,
) -> Result<AgentChangeOutcome> {
    settle((|| {
        let mut agents = store::working(db, run)?.agents;
        agents.push(request.entry.clone());
        let change = AgentChange::Add {
            agent: request.entry.name.clone(),
        };
        store::stage(db, run, &agents, &change, actor, &request.reason, catalog)
    })())
}

pub fn agent_remove(
    db: &Connection,
    run: &str,
    actor: &ChangeActor,
    request: &AgentRemoveRequest,
    catalog: &ToolCatalog<'_>,
) -> Result<AgentChangeOutcome> {
    settle((|| {
        let mut agents = store::working(db, run)?.agents;
        let before = agents.len();
        agents.retain(|entry| entry.name != request.agent);
        if agents.len() == before {
            return Err(AgentRefusal::UnknownAgent {
                agent: request.agent.clone(),
            }
            .into());
        }
        let change = AgentChange::Remove {
            agent: request.agent.clone(),
        };
        store::stage(db, run, &agents, &change, actor, &request.reason, catalog)
    })())
}

pub fn agent_rollback(
    db: &Connection,
    run: &str,
    actor: &ChangeActor,
    request: &AgentRollbackRequest,
    catalog: &ToolCatalog<'_>,
) -> Result<AgentChangeOutcome> {
    settle(store::stage_rollback(db, run, actor, &request.reason, catalog))
}
