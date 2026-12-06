//! Read-only run state projections without read-time lifecycle synthesis.

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension};
use serde::Serialize;
use std::collections::BTreeMap;

use crate::models::{self, ModelOverride, ModelTarget};
use crate::profiles::Profile;
use crate::turn_actor::JobPhase;

#[derive(Serialize)]
pub(crate) struct StateView<'run, Views, Source, Pin> {
    run: &'run str,
    view_state: Views,
    agent_ui: crate::surface::agent_ui::State,
    sources: Vec<Source>,
    tool_pins: Vec<Pin>,
    phase: String,
    cursor: u64,
    profile: Option<Profile>,
    model_overrides: BTreeMap<String, ModelOverride>,
    model_targets: Vec<ModelTarget>,
    nodes: Vec<Node>,
    turns: Vec<Job>,
    paused_providers: Vec<String>,
}

#[derive(Serialize)]
struct Node {
    id: String,
    parent: String,
    assignment: String,
    depth: u32,
    state: String,
    result: Option<String>,
    grants: [&'static str; 1],
}

#[derive(Serialize)]
struct Job {
    id: String,
    provider: String,
    phase: JobPhase,
}

pub(crate) fn snapshot<'run>(
    db: &Connection,
    run: &'run str,
    cursor: u64,
    historical: bool,
) -> Result<StateView<'run, impl Serialize, impl Serialize, impl Serialize>> {
    let (has_events, phase): (bool, Option<String>) = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1),
                (SELECT phase FROM run_state WHERE run=?1)",
        [run],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    anyhow::ensure!(has_events, "unknown_run");
    let phase = phase.context("missing_run_state")?;
    let profile_raw: Option<String> = db
        .query_row(
            "SELECT config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?;
    let profile: Option<Profile> = profile_raw
        .as_deref()
        .map(crate::role_migration::profile)
        .transpose()?;
    let model_snapshot = models::snapshot(db, run, profile.as_ref())?;
    let nodes = db
        .prepare(
            "SELECT id,parent,input,depth,state,result FROM nodes WHERE run=? ORDER BY opened",
        )?
        .query_map([run], |row| {
            Ok(Node {
                id: row.get(0)?,
                parent: row.get(1)?,
                assignment: row.get(2)?,
                depth: row.get(3)?,
                state: row.get(4)?,
                result: row.get(5)?,
                grants: ["return_message"],
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let jobs = db
        .prepare("SELECT id,provider,phase FROM jobs WHERE run=? ORDER BY seq")?
        .query_map([run], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get::<_, String>(2)?))
        })?
        .map(|row| {
            let (id, provider, phase) = row?;
            Ok(Job {
                id,
                provider,
                phase: JobPhase::from_storage(&phase)?,
            })
        })
        .collect::<Result<Vec<_>>>()?;
    let paused_providers = db
        .prepare("SELECT provider FROM provider_pauses WHERE run=?")?
        .query_map([run], |row| row.get(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(StateView {
        run,
        view_state: crate::surface::snapshot(db, run)?,
        agent_ui: crate::surface::agent_ui::snapshot(db, run, i64::try_from(cursor)?)?,
        sources: crate::surface::source_index(db, run)?,
        tool_pins: crate::surface::committed_tool_pins(db, run, historical.then_some(cursor))?,
        phase,
        cursor,
        profile,
        model_overrides: model_snapshot.overrides,
        model_targets: model_snapshot.targets,
        nodes,
        turns: jobs,
        paused_providers,
    })
}
