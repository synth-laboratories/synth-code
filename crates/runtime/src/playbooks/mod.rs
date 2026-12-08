//! Living side-agent playbooks (SYN-6432, SIDE_AGENTS_SPEC §0.1 "Playbooks").
//!
//! Each side agent has one `agent.playbook` document in workspace scope: every revision is a
//! row of `playbook_revisions` (keyed by agent and revision, never by run, so lessons persist
//! across runs in one journal) plus one attributed `agent.playbook.revised` native fact. A
//! rollback is a new revision restoring an older body; nothing is deleted.
//!
//! The first use seeds revision 1 from the agent's `[temper.roles.<agent>] playbook` path,
//! resolved like a role doc (`turn_context::docs`: bound workspace target, then the runtime's
//! pack), read at runtime and never embedded.

use anyhow::Result;
use rusqlite::Transaction;
use serde::Serialize;

pub(crate) mod edit;
pub(crate) mod read;
pub(crate) mod store;
pub(crate) mod tools;

#[cfg(test)]
mod tests;
#[cfg(test)]
mod cross_run_tests;

/// Migration step `playbooks_v1` (lane:playbook).
pub(crate) const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS playbook_revisions(
    agent TEXT NOT NULL,
    rev INTEGER NOT NULL,
    body TEXT NOT NULL,
    author TEXT NOT NULL,
    operation TEXT NOT NULL,
    run TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(agent, rev));";

/// The document kind; its revision fact is `agent.playbook.revised`.
pub(crate) const KIND: &str = "agent.playbook";

/// One playbook revision as a turn reads it.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct Playbook {
    pub(crate) agent: String,
    pub(crate) revision: i64,
    pub(crate) body: String,
}

/// Where a playbook read happens: the run, the fact that caused it, and the turn (if any).
#[derive(Clone, Copy, Debug)]
pub(crate) struct ReadAt<'a> {
    pub(crate) run: &'a str,
    pub(crate) cause: i64,
    pub(crate) turn: Option<&'a str>,
}

/// The one playbook seam: the revision an agent's turn (or tool) reads, seeding revision 1 on
/// first use. `Ok(Err(_))` is a typed absence (no seed, unknown agent), never a fault.
pub(crate) trait PlaybookSource {
    fn current(&self, tx: &Transaction, at: ReadAt<'_>, agent: &str) -> Result<Result<Playbook, PlaybookRefusal>>;
}

/// The journal-backed source: `playbook_revisions`, seeded through the doc roots.
pub(crate) struct JournalPlaybooks;

impl PlaybookSource for JournalPlaybooks {
    fn current(&self, tx: &Transaction, at: ReadAt<'_>, agent: &str) -> Result<Result<Playbook, PlaybookRefusal>> {
        store::current_or_seed(tx, at, agent)
    }
}

/// A typed playbook refusal; the model sees `{"status":"refused","code":...}`.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum PlaybookRefusal {
    /// The target is not an agent of the applied set.
    AgentUnknown,
    /// No seed file `<agent>.md` in the pack and no revision yet.
    SeedMissing,
    /// A fixed heading the edit needs is missing from the playbook.
    SectionMissing,
    /// Lesson or change text is empty or spans lines.
    TextInvalid,
    /// A heuristic or scenario id is not a short stable label.
    ItemIdInvalid,
    /// A lesson must cite at least one journal fact.
    LessonUncited,
    /// A cited seq is not a fact of this run.
    CiteUnknown { seq: i64 },
    /// Lessons are at the limit: propose consolidating them into heuristics.
    ConsolidateRequired { lessons: usize, max: usize },
    /// A consolidation names a lesson number the Lessons section does not hold.
    LessonUnknown { lesson: usize },
    /// The edit would grow the playbook past its line bound.
    SizeExceeded { lines: usize, max: usize },
    /// Rollback names a revision that does not exist.
    RevisionUnknown { revision: i64 },
    /// Promote or strike names an item id the playbook does not hold.
    ItemUnknown,
    /// Promote names an item that is not provisional.
    NotProvisional,
    /// Strike names an item that is already struck out.
    AlreadyStruck,
    /// A strike must cite at least one journal fact that contradicts the item.
    StrikeUncited,
}

impl std::fmt::Display for PlaybookRefusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match serde_json::to_string(self) {
            Ok(text) => write!(f, "playbook_refused {text}"),
            Err(_) => write!(f, "playbook_refused {self:?}"),
        }
    }
}

impl std::error::Error for PlaybookRefusal {}
