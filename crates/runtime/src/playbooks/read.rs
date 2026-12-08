//! The `playbook` daemon read (F2 side pane): one agent's revisions, oldest first, each with
//! its author, operation and body. Read-only; it never seeds (an unseeded agent has none).

use anyhow::Result;
use rusqlite::{Connection, params};
use serde::Serialize;

/// One revision as the side pane shows it.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct RevisionView {
    pub(crate) revision: i64,
    pub(crate) author: String,
    pub(crate) operation: String,
    pub(crate) body: String,
}

/// The reply of `{"op":"playbook","agent":...}`.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct PlaybookHistory {
    pub(crate) agent: String,
    pub(crate) document: String,
    /// Oldest first; empty until the agent's first turn seeds revision 1.
    pub(crate) revisions: Vec<RevisionView>,
}

pub(crate) fn history(db: &Connection, agent: &str) -> Result<PlaybookHistory> {
    let mut statement =
        db.prepare("SELECT rev,author,operation,body FROM playbook_revisions WHERE agent=? ORDER BY rev")?;
    let rows = statement.query_map(params![agent], |row| {
        Ok(RevisionView { revision: row.get(0)?, author: row.get(1)?, operation: row.get(2)?, body: row.get(3)? })
    })?;
    Ok(PlaybookHistory {
        agent: agent.to_owned(),
        document: super::store::document_id(agent),
        revisions: rows.collect::<rusqlite::Result<_>>()?,
    })
}
