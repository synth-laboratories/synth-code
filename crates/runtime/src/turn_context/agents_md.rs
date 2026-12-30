//! SYN-6628: the project's `AGENTS.md` files, injected into core turns at session start.
//!
//! **Discovery.** The first core turn of a run walks from the bound workspace target up through
//! its ancestors and reads every `AGENTS.md` file it finds, stopping at the filesystem root or
//! before `$HOME`'s parent (so `~/AGENTS.md` is read, nothing above it). Each file is recorded as
//! an `agents_md` context doc, outermost first and nearest last, so the nearest instructions are
//! the last the model reads. No bound workspace or no file records nothing.
//!
//! **Session stability.** Like the `MEMORY.md` index ([`super::memory_index`]), every later core
//! turn of the run reuses the bodies the first read recorded, so the prompt is stable for the
//! session even if a file changes on disk.
//!
//! **Cap.** A body over [`BODY_MAX_BYTES`] keeps its first bytes (cut at a UTF-8 boundary) and is
//! recorded with state `truncated`; a whole body is `used`.
//!
//! **Read failures.** The file is opened like every other project file ([`crate::project_file`]):
//! it must be a regular file of the repository it stands in, and hold no credentials. One that is
//! refused, cannot be read (`agents_md_unreadable`) or is not UTF-8 (`agents_md_not_utf8`) is
//! recorded with that code as its state and no body: the turn proceeds without it, one
//! `project_file.refused` fact tells the person, and `/context` shows why.
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Transaction, params};

use super::docs::{DocState, ReadFailure};
use crate::project_file::{self, ProjectFileRefusal};

/// Largest `AGENTS.md` body a turn carries, per file.
pub(crate) const BODY_MAX_BYTES: usize = 32 * 1024;
const FILE_NAME: &str = "AGENTS.md";

/// One `AGENTS.md` as read at session start.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct AgentsFile {
    /// Absolute path of the file.
    pub(crate) path: String,
    /// The path as the owner reads it: `~/...` under `$HOME`, else absolute.
    pub(crate) origin: String,
    pub(crate) read: AgentsRead,
}

/// What reading one found `AGENTS.md` produced.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum AgentsRead {
    /// The body; `truncated` when the file was longer than [`BODY_MAX_BYTES`] and `body` holds
    /// its first bytes.
    Body { body: String, truncated: bool },
    /// The file exists but is not carried into the turn.
    Failed(ProjectFileRefusal),
}

/// One `agents_md` row an earlier core turn of the run recorded.
pub(crate) struct RecordedFile {
    pub(crate) path: String,
    pub(crate) origin: String,
    /// `None` for a read failure: no body was recorded.
    pub(crate) sha256: Option<String>,
    pub(crate) state: String,
}

/// What a core turn does with the project's `AGENTS.md` files.
pub(crate) enum SessionAgents {
    /// An earlier core turn of this run recorded them: reuse those rows, in order.
    Recorded(Vec<RecordedFile>),
    /// This is the run's first read (possibly empty: nothing is recorded then).
    Read(Vec<AgentsFile>),
}

#[cfg(not(test))]
pub(crate) fn home() -> Option<PathBuf> {
    std::env::var_os("HOME").map(PathBuf::from)
}

#[cfg(test)]
thread_local! {
    /// Tests name the home dir; `None` searches the workspace dir alone, so files above a
    /// temp fixture never leak in.
    pub(crate) static TEST_HOME: std::cell::RefCell<Option<PathBuf>> = const { std::cell::RefCell::new(None) };
}

#[cfg(test)]
pub(crate) fn home() -> Option<PathBuf> {
    TEST_HOME.with(|home| home.borrow().clone())
}

/// The directories searched, nearest first: `workspace` and its ancestors, stopping at the
/// filesystem root or before `$HOME`'s parent.
fn search_dirs(workspace: &Path) -> Vec<&Path> {
    let home = home();
    #[cfg(test)]
    if home.is_none() {
        return vec![workspace];
    }
    let ceiling = home.as_deref().and_then(Path::parent);
    workspace.ancestors().take_while(|dir| Some(*dir) != ceiling).collect()
}

/// `path` as `~/...` when it is under `$HOME`, else as given.
pub(crate) fn owner_path(path: &Path) -> String {
    match home().as_deref().and_then(|home| path.strip_prefix(home).ok()) {
        Some(rel) => format!("~/{}", rel.display()),
        None => path.display().to_string(),
    }
}

/// Read one `AGENTS.md`; `None` when `dir` has no such file. Any other outcome without a body is a
/// recorded [`AgentsRead::Failed`], never a silent absence and never a failed turn.
fn read_file(dir: &Path) -> Result<Option<AgentsFile>> {
    let file = dir.join(FILE_NAME);
    let found = |read| AgentsFile { path: file.display().to_string(), origin: owner_path(&file), read };
    let mut bytes = match project_file::read_head(dir, Path::new(FILE_NAME), BODY_MAX_BYTES) {
        Ok(Some(bytes)) => bytes,
        Ok(None) => return Ok(None),
        Err(refusal) => return Ok(Some(found(AgentsRead::Failed(refusal)))),
    };
    let truncated = bytes.len() > BODY_MAX_BYTES;
    bytes.truncate(BODY_MAX_BYTES);
    let body = match String::from_utf8(bytes) {
        Ok(body) => body,
        // The cap cut a multi-byte character: keep the whole characters before it.
        Err(error) if truncated && error.utf8_error().error_len().is_none() => {
            let valid = error.utf8_error().valid_up_to();
            let mut bytes = error.into_bytes();
            bytes.truncate(valid);
            String::from_utf8(bytes).context("agents_md_utf8")?
        }
        Err(_) => return Ok(Some(found(AgentsRead::Failed(ProjectFileRefusal::NotUtf8)))),
    };
    Ok(Some(found(AgentsRead::Body { body, truncated })))
}

/// Every `AGENTS.md` from `workspace` up, outermost first and nearest last.
pub(crate) fn discover(workspace: &Path) -> Result<Vec<AgentsFile>> {
    anyhow::ensure!(workspace.is_absolute(), "agents_md_workspace_not_absolute: {}", workspace.display());
    let mut files = Vec::new();
    for dir in search_dirs(workspace) {
        files.extend(read_file(dir)?);
    }
    files.reverse();
    Ok(files)
}

/// The bound workspace target, when the journal has one.
fn workspace(db: &Connection) -> Result<Option<PathBuf>> {
    let target: Option<String> =
        db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    Ok(target.map(PathBuf::from))
}

pub(crate) fn session_agents(tx: &Transaction, run: &str) -> Result<SessionAgents> {
    let first: Option<String> = tx
        .query_row(
            "SELECT turn FROM turn_context_docs WHERE run=?1 AND kind=?2 ORDER BY rowid LIMIT 1",
            params![run, super::docs::DocKind::AgentsMd.as_str()],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(turn) = first {
        let mut statement = tx.prepare(
            "SELECT path,origin,sha256,state FROM turn_context_docs WHERE run=?1 AND turn=?2 AND kind=?3 ORDER BY ord",
        )?;
        let rows = statement
            .query_map(params![run, turn, super::docs::DocKind::AgentsMd.as_str()], |row| {
                Ok(RecordedFile { path: row.get(0)?, origin: row.get(1)?, sha256: row.get(2)?, state: row.get(3)? })
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        return Ok(SessionAgents::Recorded(rows));
    }
    Ok(SessionAgents::Read(match workspace(tx)? {
        Some(root) => discover(&root)?,
        None => Vec::new(),
    }))
}

impl AgentsFile {
    pub(crate) const fn state(&self) -> DocState {
        match &self.read {
            AgentsRead::Body { truncated: true, .. } => DocState::Truncated,
            AgentsRead::Body { truncated: false, .. } => DocState::Used,
            AgentsRead::Failed(refusal) => DocState::Failed(ReadFailure::ProjectFile(*refusal)),
        }
    }

    /// The body carried into the turn; `None` for a read failure.
    pub(crate) fn body(&self) -> Option<&str> {
        match &self.read {
            AgentsRead::Body { body, .. } => Some(body),
            AgentsRead::Failed(_) => None,
        }
    }

    pub(crate) const fn refusal(&self) -> Option<ProjectFileRefusal> {
        match &self.read {
            AgentsRead::Failed(refusal) => Some(*refusal),
            AgentsRead::Body { .. } => None,
        }
    }
}
