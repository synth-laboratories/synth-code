//! The other projects of the person whose text a run was shown (SUB-1520).
//!
//! The text stays in the conversation, so it holds for every agent of the run and for a fork of it. Each model request
//! names these projects, and the adapter asks the rule of each one before it sends (`python/synth_code/run_reach.py`).
//! The fact is in the journal: a compaction or a restart loses none.
use std::collections::BTreeSet;
use std::path::PathBuf;

use anyhow::Result;
use rusqlite::{Connection, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

const KIND: &str = "memory.projects.read";

pub(crate) const INDEX: &str = "
CREATE INDEX IF NOT EXISTS memory_projects_read ON events(run,seq) WHERE kind='memory.projects.read';";

#[derive(Deserialize, Serialize)]
struct Read {
    /// Full paths. `/` stands for a note whose project is not known, `?` for one whose record cannot be read.
    projects: BTreeSet<PathBuf>,
}

pub(crate) fn of(db: &Connection, run: &str) -> Result<BTreeSet<PathBuf>> {
    let mut statement = db.prepare_cached("SELECT payload FROM events WHERE run=?1 AND kind='memory.projects.read'")?;
    let rows = statement.query_map([run], |row| row.get::<_, String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
    let mut found = BTreeSet::new();
    for row in rows {
        found.extend(serde_json::from_str::<Read>(&row)?.projects);
    }
    Ok(found)
}

/// Note that RUN was shown text of PROJECTS.
pub(crate) fn note(tx: &Transaction<'_>, run: &str, projects: BTreeSet<PathBuf>) -> Result<()> {
    let known = of(tx, run)?;
    let projects: BTreeSet<PathBuf> = projects.into_iter().filter(|project| !known.contains(project)).collect();
    if projects.is_empty() {
        return Ok(());
    }
    let cause = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?1", params![run], |row| row.get(0))?;
    append_explicit(tx, run, KIND, cause, Read { projects }, FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::System("shared_memory_shown"),
        subject: SubjectId::Run(run),
        turn: None,
        kind_version: 1,
    })?;
    Ok(())
}
