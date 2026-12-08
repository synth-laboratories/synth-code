//! SYN-6247 Memory v0.1: the generated `MEMORY.md` index, injected at session start.
//!
//! The Python memory core (`python/synth_code/memory/`) owns the memory folder, a git repo at
//! `$SYNTH_CODE_HOME/memory` (default `~/.synth-code/memory`). Rust only reads its index.
//!
//! **Session start.** The first core turn of a run reads `MEMORY.md` from disk, records its body
//! as a `memory_index` context doc, and the caller journals one `memory.read.recorded` fact with
//! the path, the memory repo's HEAD commit and the body sha256. Every later core turn of the run
//! reuses that recorded body, so the index is fixed for the session and the prompt stays stable.
//! No memory folder (memory is off by default) records nothing: there is no index to read.
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;

/// Journal kind of a memory read that fed a turn (Python: `synth_code.memory.MEMORY_READ_KIND`).
pub(crate) const MEMORY_READ_KIND: &str = "memory.read.recorded";
/// The Synth Code home override: a location, not a behaviour switch.
#[cfg(not(test))]
const HOME_ENV: &str = "SYNTH_CODE_HOME";
#[cfg(not(test))]
const DEFAULT_HOME: &str = ".synth-code";
#[cfg(not(test))]
const MEMORY_DIR: &str = "memory";
const INDEX_FILE: &str = "MEMORY.md";
/// The index is not an entry of any store; it is the memory core's own document.
const INDEX_STORE: &str = "memory";
const INDEX_ID: &str = "MEMORY";
const INDEX_SCOPE: &str = "user";

/// Payload of `memory.read.recorded`; field-for-field `MemoryReadPayload` in Python, plus the sha.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct MemoryRead {
    pub(crate) store: &'static str,
    pub(crate) id: &'static str,
    pub(crate) scope: &'static str,
    pub(crate) path: String,
    /// Empty when the memory repo has no commit yet (the Python payload uses the same form).
    pub(crate) commit: String,
    pub(crate) sha256: String,
}

/// The index file as read at session start.
pub(crate) struct IndexRead {
    pub(crate) path: String,
    pub(crate) body: String,
    pub(crate) commit: Option<String>,
}

#[cfg(not(test))]
pub(crate) fn memory_root() -> Option<PathBuf> {
    let home = match std::env::var_os(HOME_ENV) {
        Some(home) => PathBuf::from(home),
        None => PathBuf::from(std::env::var_os("HOME")?).join(DEFAULT_HOME),
    };
    Some(home.join(MEMORY_DIR))
}

#[cfg(test)]
thread_local! {
    /// Tests point the memory root at a temp dir; the developer's real memory never leaks in.
    pub(crate) static TEST_ROOT: std::cell::RefCell<Option<PathBuf>> = const { std::cell::RefCell::new(None) };
}

#[cfg(test)]
pub(crate) fn memory_root() -> Option<PathBuf> {
    TEST_ROOT.with(|root| root.borrow().clone())
}

/// The commit HEAD names, read from the git dir without running git (loose ref, then packed-refs).
pub(crate) fn head_commit(root: &Path) -> Result<Option<String>> {
    let git = root.join(".git");
    let head = match std::fs::read_to_string(git.join("HEAD")) {
        Ok(head) => head,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error).context("memory_head_unreadable"),
    };
    let Some(reference) = head.trim().strip_prefix("ref: ") else {
        return Ok(Some(head.trim().to_owned()));
    };
    match std::fs::read_to_string(git.join(reference)) {
        Ok(commit) => return Ok(Some(commit.trim().to_owned())),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => return Err(error).context("memory_ref_unreadable"),
    }
    let packed = match std::fs::read_to_string(git.join("packed-refs")) {
        Ok(packed) => packed,
        // An unborn branch: the repo exists but has no commit yet.
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error).context("memory_packed_refs_unreadable"),
    };
    Ok(packed
        .lines()
        .filter_map(|line| line.split_once(' '))
        .find(|(_, name)| *name == reference)
        .map(|(commit, _)| commit.to_owned()))
}

/// Read `MEMORY.md` now; `None` when memory has never been written.
fn read_index() -> Result<Option<IndexRead>> {
    let Some(root) = memory_root() else { return Ok(None) };
    let file = root.join(INDEX_FILE);
    let body = match std::fs::read_to_string(&file) {
        Ok(body) => body,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error).with_context(|| format!("memory_index_unreadable: {}", file.display())),
    };
    Ok(Some(IndexRead { path: file.display().to_string(), body, commit: head_commit(&root)? }))
}

/// What a core turn does with the memory index.
pub(crate) enum SessionIndex {
    /// No memory folder or no index: nothing is injected.
    Absent,
    /// An earlier turn of this run read it: reuse that recorded body (path, blob sha256).
    Recorded { path: String, sha256: String },
    /// This is the run's first read: inject and journal it.
    Read(IndexRead),
}

pub(crate) fn session_index(tx: &Transaction, run: &str) -> Result<SessionIndex> {
    let recorded: Option<(String, String)> = tx
        .query_row(
            "SELECT path,sha256 FROM turn_context_docs WHERE run=?1 AND kind='memory_index' AND state=?2
             ORDER BY rowid LIMIT 1",
            params![run, super::docs::DocState::Used.as_str()],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    if let Some((path, sha256)) = recorded {
        return Ok(SessionIndex::Recorded { path, sha256 });
    }
    Ok(read_index()?.map_or(SessionIndex::Absent, SessionIndex::Read))
}

impl MemoryRead {
    pub(crate) fn of_index(path: String, commit: Option<String>, sha256: String) -> Self {
        Self { store: INDEX_STORE, id: INDEX_ID, scope: INDEX_SCOPE, path, commit: commit.unwrap_or_default(), sha256 }
    }
}
