//! `playbook_revisions` reads and attributed writes, inside the caller's transaction.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::json;
use sha2::{Digest, Sha256};

use super::{KIND, Playbook, PlaybookRefusal, ReadAt};
use crate::run_facts::ActorRef;
use crate::surface::native;

/// Warning code emitted when a workspace playbook file differs from revision 1 latched on first turn.
pub(crate) const WORKSPACE_PLAYBOOK_DIVERGED: &str = "workspace_playbook_diverged";

/// Structured warning reporting post-first-turn divergence between disk and the latched seed revision.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct WorkspacePlaybookWarning {
    pub(crate) code: &'static str,
    pub(crate) agent: String,
    pub(crate) path: String,
    pub(crate) latched_revision: i64,
    pub(crate) latched_sha256: String,
    pub(crate) workspace_sha256: String,
}

/// Active playbook revision paired with any detected post-first-turn workspace file drift warning.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct PlaybookSnapshot {
    pub(crate) playbook: Playbook,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) workspace_warning: Option<WorkspacePlaybookWarning>,
}

/// Who made a revision; recorded on the row and the fact.
#[derive(Clone, Copy, Debug)]
pub(crate) enum Author<'a> {
    /// Revision 1, read from the pack seed.
    Seed,
    /// The agent itself (lessons, self-tuned provisional edits, self rollback).
    Agent(&'a str),
    /// The user approved `proposer`'s proposal.
    Approved { proposer: &'a str },
    /// Direct owner edit or rollback through a typed operator route.
    #[cfg_attr(not(test), allow(dead_code))]
    Owner,
    /// Core (the user's agent, or an eval driving it) promoted or struck an item.
    Core(&'a str),
}

impl<'a> Author<'a> {
    fn label(self) -> String {
        match self {
            Self::Seed => "seed".into(),
            Self::Agent(name) => format!("agent:{name}"),
            Self::Approved { proposer } => format!("owner:approved:{proposer}"),
            Self::Owner => "owner".into(),
            Self::Core(name) => format!("core:{name}"),
        }
    }

    fn actor(self) -> ActorRef<'a> {
        match self {
            Self::Seed => ActorRef::Engine,
            Self::Agent(name) | Self::Core(name) => ActorRef::Agent(name),
            Self::Approved { .. } | Self::Owner => ActorRef::Owner,
        }
    }
}

/// How a revision came to be.
#[derive(Clone, Copy, Debug)]
pub(crate) enum Operation {
    Seed,
    Lesson,
    Revise,
    Rollback { to: i64 },
    Promote,
    Strike,
}

impl Operation {
    fn label(self) -> &'static str {
        match self {
            Self::Seed => "seed",
            Self::Lesson => "lesson",
            Self::Revise => "revise",
            Self::Rollback { .. } => "rollback",
            Self::Promote => "promote",
            Self::Strike => "strike",
        }
    }
}

pub(crate) fn document_id(agent: &str) -> String {
    format!("{KIND}/{agent}")
}

fn read(tx: &rusqlite::Connection, agent: &str, revision: Option<i64>) -> Result<Option<Playbook>> {
    Ok(tx
        .query_row(
            "SELECT rev,body FROM playbook_revisions WHERE agent=?1
             AND rev=coalesce(?2,(SELECT max(rev) FROM playbook_revisions WHERE agent=?1))",
            params![agent, revision],
            |row| Ok(Playbook { agent: agent.to_owned(), revision: row.get(0)?, body: row.get(1)? }),
        )
        .optional()?)
}

pub(crate) fn current(tx: &rusqlite::Connection, agent: &str) -> Result<Option<Playbook>> {
    read(tx, agent, None)
}

pub(crate) fn at(tx: &rusqlite::Connection, agent: &str, revision: i64) -> Result<Option<Playbook>> {
    read(tx, agent, Some(revision))
}

/// Whether `agent` is an entry of the run's applied agent set (also bounds the seed path).
pub(crate) fn is_agent(tx: &Transaction, run: &str, agent: &str) -> Result<bool> {
    Ok(crate::profile_agents::store::active(tx, run)?
        .is_some_and(|set| set.agents.iter().any(|entry| entry.name == agent)))
}

fn sha256_hex(body: &str) -> String {
    format!("{:x}", Sha256::digest(body.as_bytes()))
}

/// Return a structured warning when a bound workspace playbook file exists and differs from the
/// revision 1 seed snapshot latched before the agent's first turn.
pub(crate) fn workspace_drift_warning(db: &rusqlite::Connection, agent: &str) -> Result<Option<WorkspacePlaybookWarning>> {
    let Some(latched) = at(db, agent, 1)? else {
        return Ok(None);
    };
    match crate::turn_context::docs::playbook_seed(db, agent)?.lookup {
        crate::turn_context::docs::DocLookup::Found {
            path,
            origin: crate::turn_context::docs::DocOrigin::Workspace,
            body,
        } if body != latched.body => Ok(Some(WorkspacePlaybookWarning {
            code: WORKSPACE_PLAYBOOK_DIVERGED,
            agent: agent.to_owned(),
            path,
            latched_revision: latched.revision,
            latched_sha256: sha256_hex(&latched.body),
            workspace_sha256: sha256_hex(&body),
        })),
        _ => Ok(None),
    }
}

/// The current revision paired with any post-first-turn workspace file divergence warning,
/// seeding revision 1 on first use through the configured doc roots.
pub(crate) fn current_or_seed_with_warning(
    tx: &Transaction,
    at: ReadAt<'_>,
    agent: &str,
) -> Result<Result<PlaybookSnapshot, PlaybookRefusal>> {
    if !is_agent(tx, at.run, agent)? {
        return Ok(Err(PlaybookRefusal::AgentUnknown));
    }
    if let Some(playbook) = current(tx, agent)? {
        let workspace_warning = workspace_drift_warning(tx, agent)?;
        return Ok(Ok(PlaybookSnapshot { playbook, workspace_warning }));
    }
    let seed = crate::turn_context::docs::playbook_seed(tx, agent)?;
    if let (Some(refusal), Some(path)) = (seed.refused, seed.lookup.path()) {
        let reader = crate::project_file_notice::Reader { run: at.run, turn: at.turn, cause: at.cause };
        crate::project_file_notice::record(tx, reader, path, refusal)?;
    }
    let body = match seed.lookup {
        crate::turn_context::docs::DocLookup::Found { body, .. } => body,
        crate::turn_context::docs::DocLookup::Missing { .. } => return Ok(Err(PlaybookRefusal::SeedMissing)),
    };
    let playbook = write(tx, at.run, agent, &body, Author::Seed, Operation::Seed, at.cause, at.turn)?;
    Ok(Ok(PlaybookSnapshot { playbook, workspace_warning: None }))
}

/// The current revision, seeding revision 1 on first use from the agent's configured
/// `playbook` path through the doc roots (bound workspace, then the runtime's pack).
pub(crate) fn current_or_seed(tx: &Transaction, at: ReadAt<'_>, agent: &str) -> Result<Result<Playbook, PlaybookRefusal>> {
    Ok(current_or_seed_with_warning(tx, at, agent)?.map(|snapshot| snapshot.playbook))
}

/// Atomically append or replace a bounded heuristic entry, preserving the prior revision row.
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) fn append_heuristic(
    tx: &Transaction,
    read_at: ReadAt<'_>,
    agent: &str,
    id: &str,
    change: &str,
    provisional: bool,
    author: Author<'_>,
) -> Result<Result<PlaybookSnapshot, PlaybookRefusal>> {
    let snapshot = match current_or_seed_with_warning(tx, read_at, agent)? {
        Ok(snapshot) => snapshot,
        Err(refusal) => return Ok(Err(refusal)),
    };
    let updated = match super::edit::revise_item(
        &snapshot.playbook.body,
        super::edit::Section::Heuristics,
        id,
        change,
        provisional,
    ) {
        Ok(body) => body,
        Err(refusal) => return Ok(Err(refusal)),
    };
    let playbook = write(tx, read_at.run, agent, &updated, author, Operation::Revise, read_at.cause, read_at.turn)?;
    Ok(Ok(PlaybookSnapshot { playbook, workspace_warning: snapshot.workspace_warning }))
}

/// Atomically restore the immediately preceding playbook revision as a new revision, failing
/// closed with `PlaybookRefusal::RevisionUnknown` when no earlier revision exists.
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) fn rollback_previous(
    tx: &Transaction,
    read_at: ReadAt<'_>,
    agent: &str,
    author: Author<'_>,
) -> Result<Result<PlaybookSnapshot, PlaybookRefusal>> {
    if !is_agent(tx, read_at.run, agent)? {
        return Ok(Err(PlaybookRefusal::AgentUnknown));
    }
    let Some(latest) = current(tx, agent)? else {
        return Ok(Err(PlaybookRefusal::RevisionUnknown { revision: 0 }));
    };
    let target_revision = latest.revision - 1;
    if target_revision < 1 {
        return Ok(Err(PlaybookRefusal::RevisionUnknown { revision: target_revision }));
    }
    let Some(previous) = at(tx, agent, target_revision)? else {
        return Ok(Err(PlaybookRefusal::RevisionUnknown { revision: target_revision }));
    };
    let playbook = write(
        tx,
        read_at.run,
        agent,
        &previous.body,
        author,
        Operation::Rollback { to: target_revision },
        read_at.cause,
        read_at.turn,
    )?;
    let workspace_warning = workspace_drift_warning(tx, agent)?;
    Ok(Ok(PlaybookSnapshot { playbook, workspace_warning }))
}

/// Append the next revision of `agent` and its attributed `agent.playbook.revised` fact.
#[allow(clippy::too_many_arguments)]
pub(crate) fn write(
    tx: &Transaction,
    run: &str,
    agent: &str,
    body: &str,
    author: Author<'_>,
    operation: Operation,
    cause: i64,
    turn: Option<&str>,
) -> Result<Playbook> {
    let previous = current(tx, agent)?.map(|playbook| playbook.revision);
    let revision = previous.unwrap_or(0) + 1;
    let summary = match operation {
        Operation::Rollback { to } => format!("{} rollback to revision {to}", document_id(agent)),
        other => format!("{} {}", document_id(agent), other.label()),
    };
    let seq = native::append(
        tx,
        run,
        native::revise_kind(KIND)?,
        cause,
        json!({"operation":operation.label(),"document":document_id(agent),"scope":"workspace",
            "revision":revision,"summary":summary,"author":author.label(),
            "supersedes":previous.map(|revision| json!({"revision":revision}))}),
        author.actor(),
        turn,
    )?;
    tx.execute(
        "INSERT INTO playbook_revisions VALUES(?,?,?,?,?,?,?)",
        params![agent, revision, body, author.label(), operation.label(), run, seq],
    )?;
    Ok(Playbook { agent: agent.to_owned(), revision, body: body.to_owned() })
}
