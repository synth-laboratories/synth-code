//! Journaled agent-set versions: stage a change, apply it at the next turn boundary, roll back.
//!
//! Every applied change is a new row in `agent_profile_versions` with who made it and why.
//! A staged change waits in `agent_profile_staged` until `begin_turn`, so a turn never sees its
//! agent set change mid-turn. `agent_profile_turns` records the version each turn ran under.
use super::{AgentEntry, AgentRefusal, ToolCatalog, parse, validate};
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};

/// Migration step `profile_v1` (append-only; see `journal_schema.rs`).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS agent_profile_versions(run TEXT REFERENCES runs,version INTEGER,
    agents TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,change TEXT NOT NULL,
    PRIMARY KEY(run,version));
CREATE TABLE IF NOT EXISTS agent_profile_staged(run TEXT PRIMARY KEY REFERENCES runs,
    base INTEGER NOT NULL,agents TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,
    change TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS agent_profile_turns(run TEXT REFERENCES runs,turn TEXT,
    version INTEGER NOT NULL,PRIMARY KEY(run,turn));";

/// Who asked for a change.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ChangeActor {
    User,
    Agent { name: String },
}

/// One field of an agent entry, with its new value.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "field", content = "value", rename_all = "snake_case")]
pub enum AgentRevision {
    Enabled(bool),
    Role(super::RoleClass),
    Prompt(super::PromptSource),
    Tools(Vec<String>),
    Wake(super::WakePolicy),
    Context(super::ContextRecipe),
    Grants(super::AgentGrants),
    /// The whole template list; validated like configure (`validate_shape`) before staging.
    MonitorTemplates(Vec<super::MonitorTemplate>),
}

/// What a version records as its cause.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum AgentChange {
    Seed,
    Revise { agent: String, revision: AgentRevision },
    Add { agent: String },
    Remove { agent: String },
    Rollback { restores: i64 },
    /// A profile configure that turned the subagents pack on with its own agent set.
    Configure,
}

/// A change waiting for the next turn boundary.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub struct StagedChange {
    pub base_version: i64,
}

/// The applied agent set a turn runs under.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AgentVersion {
    pub version: i64,
    pub agents: Vec<AgentEntry>,
}

fn encode<T: Serialize>(value: &T) -> Result<String> {
    Ok(serde_json::to_string(value)?)
}

pub fn active(db: &Connection, run: &str) -> Result<Option<AgentVersion>> {
    let row: Option<(i64, String)> = db
        .query_row(
            "SELECT version,agents FROM agent_profile_versions WHERE run=? \
             ORDER BY version DESC LIMIT 1",
            [run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    row.map(|(version, raw)| -> Result<AgentVersion> {
        Ok(AgentVersion {
            version,
            agents: parse(&raw)?,
        })
    })
    .transpose()
}

fn load(db: &Connection, run: &str, version: i64) -> Result<Option<Vec<AgentEntry>>> {
    let raw: Option<String> = db
        .query_row(
            "SELECT agents FROM agent_profile_versions WHERE run=? AND version=?",
            params![run, version],
            |row| row.get(0),
        )
        .optional()?;
    Ok(raw.map(|raw| parse(&raw)).transpose()?)
}

/// The set recorded as `version`, if the run has one.
pub fn at(db: &Connection, run: &str, version: i64) -> Result<Option<Vec<AgentEntry>>> {
    load(db, run, version)
}

/// The set `stage_rollback` would restore from CURRENT: the version before it, if any.
pub fn previous(db: &Connection, run: &str, current: &AgentVersion) -> Result<Option<Vec<AgentEntry>>> {
    load(db, run, current.version - 1)
}

/// The set the next change builds on: the staged set if one waits, else the active set.
pub fn working(db: &Connection, run: &str) -> Result<AgentVersion> {
    let active = active(db, run)?.ok_or(AgentRefusal::NoAgentVersion)?;
    let staged: Option<String> = db
        .query_row(
            "SELECT agents FROM agent_profile_staged WHERE run=?",
            [run],
            |row| row.get(0),
        )
        .optional()?;
    Ok(match staged {
        Some(raw) => AgentVersion {
            version: active.version,
            agents: parse(&raw)?,
        },
        None => active,
    })
}

/// Write version 1 for a run that has none. Idempotent once seeded.
pub fn seed(
    db: &Connection,
    run: &str,
    agents: &[AgentEntry],
    catalog: &ToolCatalog<'_>,
    actor: &ChangeActor,
) -> Result<i64> {
    if let Some(current) = active(db, run)? {
        return Ok(current.version);
    }
    validate(agents, catalog)?;
    db.execute(
        "INSERT INTO agent_profile_versions VALUES(?,1,?,?,?,?)",
        params![run, encode(&agents)?, encode(actor)?, "seed", encode(&AgentChange::Seed)?],
    )?;
    Ok(1)
}

/// Apply `agents` at once as the next version, cause `configure`, at an idle profile boundary
/// where no job is `running` or `stopping` (`profiles::configure` enforces `active_jobs == 0`).
pub fn apply_configured(
    db: &Connection,
    run: &str,
    agents: &[AgentEntry],
    catalog: &ToolCatalog<'_>,
    actor: &ChangeActor,
) -> Result<i64> {
    validate(agents, catalog)?;
    let current = active(db, run)?.ok_or(AgentRefusal::NoAgentVersion)?;
    let version = current.version + 1;
    db.execute(
        "INSERT INTO agent_profile_versions VALUES(?,?,?,?,?,?)",
        params![run, version, encode(&agents)?, encode(actor)?, "configure", encode(&AgentChange::Configure)?],
    )?;
    db.execute("DELETE FROM agent_profile_staged WHERE run=?", [run])?;
    Ok(version)
}

/// Apply `agents` at once as the next version, cause `configure`. Only for a run whose active
/// set is empty: no agent exists, so no turn or wake runs under the set being replaced.
pub fn apply_over_empty(
    db: &Connection,
    run: &str,
    agents: &[AgentEntry],
    catalog: &ToolCatalog<'_>,
    actor: &ChangeActor,
) -> Result<i64> {
    let current = active(db, run)?.ok_or(AgentRefusal::NoAgentVersion)?;
    debug_assert!(current.agents.is_empty(), "apply_over_empty over a non-empty set");
    apply_configured(db, run, agents, catalog, actor)
}

/// Validate `agents` and stage it; it applies at the next `begin_turn`.
pub fn stage(
    db: &Connection,
    run: &str,
    agents: &[AgentEntry],
    change: &AgentChange,
    actor: &ChangeActor,
    reason: &str,
    catalog: &ToolCatalog<'_>,
) -> Result<StagedChange> {
    validate(agents, catalog)?;
    let base = active(db, run)?.ok_or(AgentRefusal::NoAgentVersion)?.version;
    db.execute(
        "INSERT INTO agent_profile_staged VALUES(?,?,?,?,?,?) ON CONFLICT(run) DO UPDATE SET \
         base=excluded.base,agents=excluded.agents,actor=excluded.actor,reason=excluded.reason,\
         change=excluded.change",
        params![run, base, encode(&agents)?, encode(actor)?, reason, encode(change)?],
    )?;
    Ok(StagedChange { base_version: base })
}

/// Stage the version before the active one.
pub fn stage_rollback(
    db: &Connection,
    run: &str,
    actor: &ChangeActor,
    reason: &str,
    catalog: &ToolCatalog<'_>,
) -> Result<StagedChange> {
    let current = active(db, run)?.ok_or(AgentRefusal::NoAgentVersion)?;
    let restores = current.version - 1;
    let previous = self::previous(db, run, &current)?.ok_or(AgentRefusal::NoPreviousVersion)?;
    stage(
        db,
        run,
        &previous,
        &AgentChange::Rollback { restores },
        actor,
        reason,
        catalog,
    )
}

/// The turn boundary: apply a staged change as a new version, then record the version the turn
/// runs under. Replaying a recorded turn returns its recorded version and applies nothing.
pub fn begin_turn(db: &Connection, run: &str, turn: &str) -> Result<i64> {
    if let Some(version) = version_for_turn(db, run, turn)? {
        return Ok(version);
    }
    let current = active(db, run)?.ok_or(AgentRefusal::NoAgentVersion)?.version;
    let applied = db.execute(
        "INSERT INTO agent_profile_versions \
         SELECT run,?2,agents,actor,reason,change FROM agent_profile_staged WHERE run=?1",
        params![run, current + 1],
    )?;
    let version = if applied == 1 {
        db.execute("DELETE FROM agent_profile_staged WHERE run=?", [run])?;
        current + 1
    } else {
        current
    };
    db.execute(
        "INSERT INTO agent_profile_turns VALUES(?,?,?)",
        params![run, turn, version],
    )?;
    Ok(version)
}

pub fn version_for_turn(db: &Connection, run: &str, turn: &str) -> Result<Option<i64>> {
    Ok(db
        .query_row(
            "SELECT version FROM agent_profile_turns WHERE run=? AND turn=?",
            params![run, turn],
            |row| row.get(0),
        )
        .optional()?)
}
