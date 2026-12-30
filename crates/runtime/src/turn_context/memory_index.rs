//! SYN-6247 Memory v0.1: the generated `MEMORY.md` index, injected at session start.
//!
//! The Python memory core (`python/synth_code/memory/`) owns the memory folder, a git repo at
//! `$SYNTH_CODE_HOME/memory` (default `~/.synth-code/memory`). Rust only reads its index.
//!
//! **Session start.** The first core or advisor turn of a run reads `MEMORY.md` from disk, records
//! its body as a `memory_index` context doc, and the caller journals one `memory.read.recorded`
//! fact with the path, the memory repo's HEAD commit and the body sha256. Every later core or
//! advisor turn of the run reuses that recorded body, so owner-recorded `memory record` entries
//! stay visible across both roles without drifting mid-session.
//! No memory folder records nothing: there is no index to read.
//!
//! Rows of entries from a project that does not allow it here are left out ([`crate::memory_origin`]), so the recorded body
//! and its sha256 are what the turn was given, not the file.
use std::fs::File;
use std::io::Read;
use std::os::unix::fs::OpenOptionsExt;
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

const HEAD_BYTES_MAX: usize = engine_core::limits::HEAD_BYTES_MAX;
const PACKED_REFS_BYTES_MAX: usize = engine_core::limits::PACKED_REFS_BYTES_MAX;

fn valid_git_ref_path(reference: &str) -> bool {
    if !reference.starts_with("refs/")
        || reference.contains("..")
        || reference.contains('\0')
        || reference.contains('\\')
    {
        return false;
    }
    let mut segments = reference.split('/');
    if segments.next() != Some("refs") {
        return false;
    }
    let mut has_leaf = false;
    for segment in segments {
        if segment.is_empty() || segment == "." || segment == ".." {
            return false;
        }
        has_leaf = true;
    }
    has_leaf
        && Path::new(reference)
            .components()
            .all(|component| matches!(component, std::path::Component::Normal(_)))
}

/// The caller supplies a fixed leaf or a validated ref. Open every component without
/// following symlinks, relative to the same Git directory for the entire lookup.
fn open_git_file(git: &File, name: &str) -> std::io::Result<File> {
    let mut dir = git.try_clone()?;
    let mut parts = name.split('/').peekable();
    while let Some(part) = parts.next() {
        if matches!(part, "" | "." | "..") {
            return Err(std::io::ErrorKind::InvalidData.into());
        }
        let leaf = std::ffi::CString::new(part).map_err(|_| std::io::ErrorKind::InvalidData)?;
        let flags = libc::O_RDONLY | libc::O_NONBLOCK;
        if parts.peek().is_none() {
            return crate::files::open_at(&dir, &leaf, flags);
        }
        dir = crate::files::open_at(&dir, &leaf, flags | libc::O_DIRECTORY)?;
    }
    Err(std::io::ErrorKind::InvalidData.into())
}

fn read_git_file(
    git: &File,
    name: &str,
    max_bytes: usize,
    label: &'static str,
) -> Result<Option<String>> {
    let file = match open_git_file(git, name) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error).context(label),
    };
    let meta = file.metadata().context(label)?;
    anyhow::ensure!(meta.file_type().is_file(), "{label}");
    let limit = max_bytes as u64;
    anyhow::ensure!(meta.len() <= limit, "{label}");
    let mut bytes = Vec::new();
    file.take(limit + 1)
        .read_to_end(&mut bytes)
        .context(label)?;
    anyhow::ensure!(bytes.len() <= max_bytes, "{label}");
    String::from_utf8(bytes).map(Some).context(label)
}

/// The commit HEAD names, read from the git dir without running git (loose ref, then packed-refs).
pub(crate) fn head_commit(root: &Path) -> Result<Option<String>> {
    let git = match File::options()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(root.join(".git"))
    {
        Ok(dir) => dir,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error).context("memory_head_unreadable"),
    };
    let Some(head) = read_git_file(&git, "HEAD", HEAD_BYTES_MAX, "memory_head_unreadable")? else {
        return Ok(None);
    };
    let Some(reference) = head.trim().strip_prefix("ref: ") else {
        return Ok(Some(head.trim().to_owned()));
    };
    anyhow::ensure!(valid_git_ref_path(reference), "memory_ref_invalid");
    if let Some(commit) = read_git_file(&git, reference, HEAD_BYTES_MAX, "memory_ref_unreadable")? {
        return Ok(Some(commit.trim().to_owned()));
    }
    // An unborn branch: the repo exists but has no commit yet.
    let Some(packed) = read_git_file(
        &git,
        "packed-refs",
        PACKED_REFS_BYTES_MAX,
        "memory_packed_refs_unreadable",
    )?
    else {
        return Ok(None);
    };
    Ok(packed
        .lines()
        .filter_map(|line| line.split_once(' '))
        .find(|(_, name)| *name == reference)
        .map(|(commit, _)| commit.to_owned()))
}

/// Previous generated indexes could contain the last checkout's project entries.
pub(crate) fn legacy_shared_index(bytes: &[u8]) -> bool {
    bytes.starts_with(b"# Memory index\n\nGenerated by Synth Code;")
}

/// Read `MEMORY.md` now; `None` when memory has never been written.
fn read_index(tx: &Transaction, run: &str) -> Result<Option<IndexRead>> {
    let Some(root) = memory_root() else { return Ok(None) };
    let file = root.join(INDEX_FILE);
    let body = match std::fs::read_to_string(&file) {
        Ok(body) => body,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error).with_context(|| format!("memory_index_unreadable: {}", file.display())),
    };
    if legacy_shared_index(body.as_bytes()) { return Ok(None); }
    let workspace: Option<String> =
        tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    let reader = crate::memory_origin::Reader::new(&root, workspace.as_deref(), crate::route_access::of_run(tx, run)?);
    let body = reader.index(&root, &body);
    reader.report(tx, run, None)?;
    crate::read_projects::note(tx, run, reader.projects())?;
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
    Ok(read_index(tx, run)?.map_or(SessionIndex::Absent, SessionIndex::Read))
}

/// Read the session-pinned `MEMORY.md` index for Advisor turns so entries recorded via
/// `memory record` are shared with Core. Blank indexes resolve to `SessionIndex::Absent`.
pub(crate) fn advisor_session_index(tx: &Transaction, run: &str) -> Result<SessionIndex> {
    match session_index(tx, run)? {
        SessionIndex::Read(index) if index.body.trim().is_empty() => Ok(SessionIndex::Absent),
        other => Ok(other),
    }
}

impl MemoryRead {
    pub(crate) fn of_index(path: String, commit: Option<String>, sha256: String) -> Self {
        Self { store: INDEX_STORE, id: INDEX_ID, scope: INDEX_SCOPE, path, commit: commit.unwrap_or_default(), sha256 }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct TempRoot(PathBuf);

    impl TempRoot {
        fn new(label: &str) -> Result<Self> {
            let path = std::env::temp_dir().join(format!(
                "memory-index-{label}-{}-{}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)?
                    .as_nanos()
            ));
            std::fs::create_dir_all(path.join(".git/refs/heads"))?;
            Ok(Self(path))
        }
    }

    impl Drop for TempRoot {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn head_uses_only_bounded_local_refs() -> Result<()> {
        use std::fs;
        use std::os::unix::fs::symlink;

        let dir = TempRoot::new("bounded")?;
        let git = dir.0.join(".git");
        let head = git.join("HEAD");
        let loose = git.join("refs/heads/main");
        fs::write(&head, "a".repeat(HEAD_BYTES_MAX))?;
        assert_eq!(head_commit(&dir.0)?, Some("a".repeat(HEAD_BYTES_MAX)));
        fs::write(&head, "ref: refs/../main\n")?;
        assert!(head_commit(&dir.0).is_err());
        fs::write(&head, "ref: refs/heads/main\n")?;
        fs::write(&loose, "a".repeat(HEAD_BYTES_MAX + 1))?;
        assert!(head_commit(&dir.0).is_err());
        fs::remove_file(&loose)?;
        assert_eq!(head_commit(&dir.0)?, None);
        let packed = git.join("packed-refs");
        fs::write(&packed, "abc refs/heads/main\n")?;
        assert_eq!(head_commit(&dir.0)?.as_deref(), Some("abc"));
        fs::write(&packed, "a".repeat(PACKED_REFS_BYTES_MAX + 1))?;
        assert!(head_commit(&dir.0).is_err());

        fs::remove_file(packed)?;
        fs::write(&loose, "abc\n")?;
        fs::rename(git.join("refs"), dir.0.join("elsewhere"))?;
        symlink("../elsewhere", git.join("refs"))?;
        assert!(head_commit(&dir.0).is_err());
        fs::write(&head, "abc\n")?;
        fs::rename(&git, dir.0.join("moved"))?;
        symlink("moved", &git)?;
        assert!(head_commit(&dir.0).is_err());
        Ok(())
    }

    #[test]
    fn head_commit_validates_refs_and_bounds_reads() -> Result<()> {
        for good in ["refs/heads/main", "refs/heads/feature/sub"] {
            assert!(valid_git_ref_path(good), "{good}");
        }
        for bad in [
            "../HEAD",
            "refs/../config",
            "/etc/passwd",
            "refs/",
            "refs/heads/bad\0ref",
            "refs//main",
            "refs/./main",
            "HEAD",
        ] {
            assert!(!valid_git_ref_path(bad), "{bad}");
        }

        let dir = TempRoot::new("head-ref")?;
        let git = dir.0.join(".git");
        std::fs::write(git.join("HEAD"), "ref: refs/heads/main\n")?;
        std::fs::write(git.join("refs/heads/main"), "deadbeef\n")?;
        assert_eq!(head_commit(&dir.0)?, Some("deadbeef".to_owned()));

        std::fs::write(git.join("HEAD"), "ref: ../outside\n")?;
        assert!(head_commit(&dir.0).is_err());

        std::fs::write(git.join("HEAD"), "ref: /etc/passwd\n")?;
        assert!(head_commit(&dir.0).is_err());

        std::fs::write(git.join("HEAD"), "a".repeat(HEAD_BYTES_MAX + 1))?;
        assert!(head_commit(&dir.0).is_err());
        Ok(())
    }
}
