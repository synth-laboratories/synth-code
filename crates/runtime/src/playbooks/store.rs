//! `playbook_revisions` reads and attributed writes, inside the caller's transaction.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde_json::json;

use super::{KIND, Playbook, PlaybookRefusal, ReadAt};
use crate::run_facts::ActorRef;
use crate::surface::native;

/// Who made a revision; recorded on the row and the fact.
#[derive(Clone, Copy, Debug)]
pub(crate) enum Author<'a> {
    /// Revision 1, read from the pack seed.
    Seed,
    /// The agent itself (lessons, self-tuned provisional edits, self rollback).
    Agent(&'a str),
    /// The user approved `proposer`'s proposal.
    Approved { proposer: &'a str },
    /// Core (the user's agent, or an eval driving it) promoted or struck an item.
    Core(&'a str),
}

impl<'a> Author<'a> {
    fn label(self) -> String {
        match self {
            Self::Seed => "seed".into(),
            Self::Agent(name) => format!("agent:{name}"),
            Self::Approved { proposer } => format!("owner:approved:{proposer}"),
            Self::Core(name) => format!("core:{name}"),
        }
    }

    fn actor(self) -> ActorRef<'a> {
        match self {
            Self::Seed => ActorRef::Engine,
            Self::Agent(name) | Self::Core(name) => ActorRef::Agent(name),
            Self::Approved { .. } => ActorRef::Owner,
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

/// The current revision, seeding revision 1 on first use from the agent's configured
/// `playbook` path through the doc roots (bound workspace, then the runtime's pack).
pub(crate) fn current_or_seed(tx: &Transaction, at: ReadAt<'_>, agent: &str) -> Result<Result<Playbook, PlaybookRefusal>> {
    if !is_agent(tx, at.run, agent)? {
        return Ok(Err(PlaybookRefusal::AgentUnknown));
    }
    if let Some(playbook) = current(tx, agent)? {
        return Ok(Ok(playbook));
    }
    let body = match crate::turn_context::docs::playbook_seed(tx, agent)? {
        crate::turn_context::docs::DocLookup::Found { body, .. } => body,
        crate::turn_context::docs::DocLookup::Missing { .. } => return Ok(Err(PlaybookRefusal::SeedMissing)),
    };
    Ok(Ok(write(tx, at.run, agent, &body, Author::Seed, Operation::Seed, at.cause, at.turn)?))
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
