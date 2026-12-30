//! SYN-6638: tx-safe native reader and `O_NOFOLLOW` store containment for the cross-session
//! research record (`synth.research-record.v1`).
//!
//! `turn_context::docs::record` executes inside an open SQLite write transaction, so reading the
//! Advisor research-record brief here never spawns a subprocess and never takes a blocking file
//! lock. Path layout, validation invariants, ranking, and brief formatting mirror
//! `python/synth_code/research_record.py` (`default_record_dir`, `_load_state`, `query_record`,
//! and `format_advisor_brief`).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt::Write as _;
use std::fs::{File, Metadata, OpenOptions};
use std::io::{ErrorKind, Read};
#[cfg(unix)]
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::docs::{DocKind, ReadFailure};
use super::memory_index;

const PROJECTS_DIR: &str = "projects";
const RECORD_DIR_NAME: &str = "research-record";
const LOG_FILE: &str = "records.jsonl";
const INDEX_FILE: &str = "index.json";
const LOCK_FILE: &str = "record.lock";
const RECORD_SCHEMA: &str = "synth.research-record.v1";
const INDEX_SCHEMA: &str = "synth.research-record-index.v1";

const MAX_LOG_BYTES: u64 = 16_777_216;
const MAX_INDEX_BYTES: u64 = 8_388_608;
const MAX_ENTRIES: usize = 4_096;
const MAX_CITATIONS: usize = 64;
const MAX_TAGS: usize = 32;
const MAX_ENTITIES: usize = 32;
const DEFAULT_QUERY_RESULTS: usize = 8;
const DEFAULT_QUERY_BYTES: usize = 8_192;
const DEFAULT_BRIEF_BYTES: usize = 4_096;
const SHORT_DIGEST_CHARS: usize = 12;
const SLUG_MAX: usize = 128;
const TITLE_MAX: usize = 256;
const CLAIM_MAX: usize = 8_192;
const REASON_MAX: usize = 1_024;
const REF_MAX: usize = 512;
const REV_MAX: usize = 128;
const IDEM_MAX: usize = 160;
const WEIGHT_ACTIVE: u32 = 4;
const WEIGHT_WALKTHROUGH: u32 = 2;
#[cfg(unix)]
const WORLD_WRITABLE_BIT: u32 = 0o002;

/// Resolved, containment-checked record directory scope for the bound workspace.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ResolvedStore {
    pub(crate) dir: PathBuf,
    pub(crate) project_id: String,
    pub(crate) workspace_dir: PathBuf,
}

/// Typed fail-closed error when resolving, opening, or validating a research-record store.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum StoreErrorKind {
    UnboundWorkspace,
    MemoryRootUnavailable,
    InvalidScope,
    SymlinkRejected,
    NotDirectory,
    NotRegularFile,
    WorldWritable,
    ForeignOwnerUid,
    LockContended,
    Corrupt,
    Io,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct StoreError {
    pub(crate) kind: StoreErrorKind,
    pub(crate) path: Option<String>,
    pub(crate) detail: String,
}

impl StoreError {
    fn new(kind: StoreErrorKind, path: Option<&Path>, detail: impl Into<String>) -> Self {
        Self { kind, path: path.map(|p| p.display().to_string()), detail: detail.into() }
    }

    pub(crate) const fn code(&self) -> &'static str {
        match self.kind {
            StoreErrorKind::UnboundWorkspace => "record_workspace_unbound",
            StoreErrorKind::MemoryRootUnavailable => "record_memory_root_unavailable",
            StoreErrorKind::InvalidScope => "record_scope_invalid",
            StoreErrorKind::SymlinkRejected => "record_symlink_rejected",
            StoreErrorKind::NotDirectory => "record_not_directory",
            StoreErrorKind::NotRegularFile => "record_not_regular_file",
            StoreErrorKind::WorldWritable => "record_world_writable",
            StoreErrorKind::ForeignOwnerUid => "record_foreign_owner_uid",
            StoreErrorKind::LockContended => "record_lock_contended",
            StoreErrorKind::Corrupt => "record_corrupt_log",
            StoreErrorKind::Io => "record_io_error",
        }
    }

    pub(crate) const fn read_failure(&self) -> ReadFailure {
        match self.kind {
            StoreErrorKind::SymlinkRejected => ReadFailure::ResearchRecordSymlinkRejected,
            StoreErrorKind::Corrupt => ReadFailure::ResearchRecordCorrupt,
            StoreErrorKind::UnboundWorkspace
            | StoreErrorKind::MemoryRootUnavailable
            | StoreErrorKind::InvalidScope
            | StoreErrorKind::NotDirectory
            | StoreErrorKind::NotRegularFile
            | StoreErrorKind::WorldWritable
            | StoreErrorKind::ForeignOwnerUid
            | StoreErrorKind::LockContended
            | StoreErrorKind::Io => ReadFailure::ResearchRecordUnreadable,
        }
    }
}

/// What an Advisor turn records for the cross-session research-record brief.
pub(crate) enum SessionBrief {
    /// No memory root, no bound workspace, no store file, or zero active entries selected.
    Absent,
    /// An earlier Advisor turn of this run already snapshotted this exact log/index revision.
    Recorded { path: Option<String>, sha256: Option<String>, state: String },
    /// Fresh Advisor snapshot rendered for the current authoritative research-record revision.
    Read { path: String, body: String },
    /// Store or record contents failed safety or integrity verification; turn runs without it.
    Failed { path: Option<String>, failure: ReadFailure, code: &'static str, detail: String },
}

/// Validates Python `research_record.req_slug` (`^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$`).
pub(crate) fn is_valid_slug(value: &str) -> bool {
    let bytes = value.as_bytes();
    !bytes.is_empty()
        && bytes.len() <= SLUG_MAX
        && bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'))
}

fn is_safe_str(value: &str, max_chars: usize, allow_empty: bool, allow_newlines: bool) -> bool {
    if !allow_empty && value.trim().is_empty() {
        return false;
    }
    if value.chars().count() > max_chars {
        return false;
    }
    !value.chars().any(|ch| {
        let code = ch as u32;
        (code < 32 || code == 127) && !(allow_newlines && matches!(ch, '\n' | '\t'))
    })
}

fn is_valid_utc(value: &str) -> bool {
    let b = value.as_bytes();
    b.len() == 20
        && b[0..4].iter().all(u8::is_ascii_digit)
        && b[4] == b'-'
        && b[5..7].iter().all(u8::is_ascii_digit)
        && b[7] == b'-'
        && b[8..10].iter().all(u8::is_ascii_digit)
        && b[10] == b'T'
        && b[11..13].iter().all(u8::is_ascii_digit)
        && b[13] == b':'
        && b[14..16].iter().all(u8::is_ascii_digit)
        && b[16] == b':'
        && b[17..19].iter().all(u8::is_ascii_digit)
        && b[19] == b'Z'
}

fn is_valid_commit(value: &str) -> bool {
    (7..=64).contains(&value.len()) && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

fn is_valid_artifact_ref(value: &str) -> bool {
    if !is_safe_str(value, REF_MAX, false, false) {
        return false;
    }
    let trimmed = value.trim();
    if trimmed.contains('\\') || trimmed.starts_with('~') || trimmed.starts_with('/') {
        return false;
    }
    let body = trimmed
        .strip_prefix("hc://")
        .or_else(|| trimmed.strip_prefix("glyph://"))
        .unwrap_or(trimmed);
    !body.is_empty()
        && !body.contains("://")
        && body.split('/').all(|segment| !matches!(segment, "" | "." | ".."))
}

fn digest_eq(left: &str, right: &str) -> bool {
    let (a, b) = (left.as_bytes(), right.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b.iter()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

#[cfg(unix)]
fn check_private_meta(meta: &Metadata, path: &Path, expect_dir: bool) -> Result<(), StoreError> {
    if meta.file_type().is_symlink() {
        return Err(StoreError::new(StoreErrorKind::SymlinkRejected, Some(path), "symlink_rejected"));
    }
    if expect_dir && !meta.file_type().is_dir() {
        return Err(StoreError::new(StoreErrorKind::NotDirectory, Some(path), "expected_directory"));
    }
    if !expect_dir && !meta.file_type().is_file() {
        return Err(StoreError::new(StoreErrorKind::NotRegularFile, Some(path), "expected_regular_file"));
    }
    if meta.mode() & WORLD_WRITABLE_BIT != 0 {
        return Err(StoreError::new(StoreErrorKind::WorldWritable, Some(path), "world_writable"));
    }
    // SAFETY: `libc::getuid` reads the process real UID and has no preconditions.
    let current_uid = unsafe { libc::getuid() };
    if meta.uid() != current_uid {
        return Err(StoreError::new(StoreErrorKind::ForeignOwnerUid, Some(path), "foreign_owner_uid"));
    }
    Ok(())
}

#[cfg(not(unix))]
fn check_private_meta(meta: &Metadata, path: &Path, expect_dir: bool) -> Result<(), StoreError> {
    if meta.file_type().is_symlink() {
        return Err(StoreError::new(StoreErrorKind::SymlinkRejected, Some(path), "symlink_rejected"));
    }
    if expect_dir && !meta.file_type().is_dir() {
        return Err(StoreError::new(StoreErrorKind::NotDirectory, Some(path), "expected_directory"));
    }
    if !expect_dir && !meta.file_type().is_file() {
        return Err(StoreError::new(StoreErrorKind::NotRegularFile, Some(path), "expected_regular_file"));
    }
    Ok(())
}

fn open_private_dir(path: &Path) -> Result<Option<File>, StoreError> {
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_symlink() => {
            return Err(StoreError::new(StoreErrorKind::SymlinkRejected, Some(path), "symlink_dir"));
        }
        Ok(_) => {}
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(error) => {
            return Err(StoreError::new(StoreErrorKind::Io, Some(path), format!("lstat:{error}")));
        }
    }
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    options.custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC);
    let file = match options.open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        #[cfg(unix)]
        Err(error) if error.raw_os_error() == Some(libc::ELOOP) => {
            return Err(StoreError::new(StoreErrorKind::SymlinkRejected, Some(path), "open_eloop"));
        }
        #[cfg(unix)]
        Err(error) if error.raw_os_error() == Some(libc::ENOTDIR) => {
            return Err(StoreError::new(StoreErrorKind::NotDirectory, Some(path), "open_enotdir"));
        }
        Err(error) => {
            return Err(StoreError::new(StoreErrorKind::Io, Some(path), format!("open_dir:{error}")));
        }
    };
    let meta = file
        .metadata()
        .map_err(|error| StoreError::new(StoreErrorKind::Io, Some(path), format!("fstat_dir:{error}")))?;
    check_private_meta(&meta, path, true)?;
    Ok(Some(file))
}

fn open_private_file(path: &Path) -> Result<Option<File>, StoreError> {
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_symlink() => {
            return Err(StoreError::new(StoreErrorKind::SymlinkRejected, Some(path), "symlink_file"));
        }
        Ok(_) => {}
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(error) => {
            return Err(StoreError::new(StoreErrorKind::Io, Some(path), format!("lstat:{error}")));
        }
    }
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    options.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK);
    let file = match options.open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        #[cfg(unix)]
        Err(error) if error.raw_os_error() == Some(libc::ELOOP) => {
            return Err(StoreError::new(StoreErrorKind::SymlinkRejected, Some(path), "open_eloop"));
        }
        Err(error) => {
            return Err(StoreError::new(StoreErrorKind::Io, Some(path), format!("open_file:{error}")));
        }
    };
    let meta = file
        .metadata()
        .map_err(|error| StoreError::new(StoreErrorKind::Io, Some(path), format!("fstat_file:{error}")))?;
    check_private_meta(&meta, path, false)?;
    Ok(Some(file))
}

fn read_bounded(path: &Path, file: File, max_bytes: u64) -> Result<Vec<u8>, StoreError> {
    let meta = file
        .metadata()
        .map_err(|error| StoreError::new(StoreErrorKind::Io, Some(path), format!("fstat:{error}")))?;
    if meta.len() > max_bytes {
        return Err(StoreError::new(
            StoreErrorKind::Corrupt,
            Some(path),
            format!("size_exceeds:{max_bytes}"),
        ));
    }
    let mut raw = Vec::new();
    file.take(max_bytes.saturating_add(1))
        .read_to_end(&mut raw)
        .map_err(|error| StoreError::new(StoreErrorKind::Io, Some(path), format!("read:{error}")))?;
    if (raw.len() as u64) > max_bytes {
        return Err(StoreError::new(
            StoreErrorKind::Corrupt,
            Some(path),
            format!("size_exceeds:{max_bytes}"),
        ));
    }
    Ok(raw)
}

#[cfg(unix)]
fn acquire_shared_nonblocking(record_dir: &Path) -> Result<Option<File>, StoreError> {
    use std::os::fd::AsRawFd;
    let lock_path = record_dir.join(LOCK_FILE);
    let Some(file) = open_private_file(&lock_path)? else {
        return Ok(None);
    };
    // SAFETY: `file` owns an open regular file descriptor valid for the duration of this call.
    let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) };
    if rc != 0 {
        let error = std::io::Error::last_os_error();
        let kind = if error.kind() == ErrorKind::WouldBlock {
            StoreErrorKind::LockContended
        } else {
            StoreErrorKind::Io
        };
        return Err(StoreError::new(kind, Some(&lock_path), format!("flock:{error}")));
    }
    Ok(Some(file))
}

#[cfg(not(unix))]
fn acquire_shared_nonblocking(record_dir: &Path) -> Result<Option<File>, StoreError> {
    open_private_file(&record_dir.join(LOCK_FILE))
}

/// Resolve and containment-check `<memory_root>/projects/<repo_key>/research-record` for `db`.
///
/// Every existing component from `memory_root` through `research-record` (and `records.jsonl`,
/// `index.json`, and `record.lock` when present) is verified with `O_NOFOLLOW | O_CLOEXEC`,
/// private ownership, and non-world-writable mode. Returns whether `research-record` already exists.
pub(crate) fn resolve_store(db: &Connection) -> Result<(ResolvedStore, bool), StoreError> {
    let workspace: Option<String> = db
        .query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))
        .optional()
        .map_err(|error| StoreError::new(StoreErrorKind::Io, None, format!("binding_query:{error}")))?;
    let Some(workspace) = workspace.filter(|value| !value.is_empty()) else {
        return Err(StoreError::new(StoreErrorKind::UnboundWorkspace, None, "workspace_not_bound"));
    };
    let workspace_path = Path::new(&workspace);
    let canonical_workspace = std::fs::canonicalize(workspace_path).map_err(|error| {
        let kind = if error.kind() == ErrorKind::NotFound {
            StoreErrorKind::UnboundWorkspace
        } else {
            StoreErrorKind::Io
        };
        StoreError::new(kind, Some(workspace_path), format!("canonicalize_workspace:{error}"))
    })?;
    let repo_key = crate::agent_tools::memory::project_key(&canonical_workspace).map_err(|error| {
        StoreError::new(StoreErrorKind::InvalidScope, Some(&canonical_workspace), error.to_string())
    })?;
    if !is_valid_slug(&repo_key) {
        return Err(StoreError::new(StoreErrorKind::InvalidScope, Some(&canonical_workspace), "invalid_repo_key"));
    }
    let Some(memory_root) = memory_index::memory_root() else {
        return Err(StoreError::new(StoreErrorKind::MemoryRootUnavailable, None, "memory_root_unset"));
    };
    let Some(_root_fd) = open_private_dir(&memory_root)? else {
        let dir = memory_root.join(PROJECTS_DIR).join(&repo_key).join(RECORD_DIR_NAME);
        return Ok((ResolvedStore { dir, project_id: repo_key, workspace_dir: canonical_workspace }, false));
    };
    let canonical_root = std::fs::canonicalize(&memory_root).map_err(|error| {
        StoreError::new(StoreErrorKind::Io, Some(&memory_root), format!("canonicalize_memory_root:{error}"))
    })?;
    let mut current = canonical_root.clone();
    let mut expected = canonical_root.clone();
    let final_dir = canonical_root.join(PROJECTS_DIR).join(&repo_key).join(RECORD_DIR_NAME);
    let mut exists = true;
    for segment in [PROJECTS_DIR, repo_key.as_str(), RECORD_DIR_NAME] {
        current = current.join(segment);
        expected = expected.join(segment);
        if open_private_dir(&current)?.is_none() {
            exists = false;
            break;
        }
        let resolved = std::fs::canonicalize(&current).map_err(|error| {
            StoreError::new(StoreErrorKind::Io, Some(&current), format!("canonicalize_dir:{error}"))
        })?;
        if resolved != expected {
            return Err(StoreError::new(StoreErrorKind::SymlinkRejected, Some(&current), "escaped_memory_root"));
        }
    }
    if !exists {
        return Ok((ResolvedStore { dir: final_dir, project_id: repo_key, workspace_dir: canonical_workspace }, false));
    }
    for filename in [LOG_FILE, INDEX_FILE, LOCK_FILE] {
        let _ = open_private_file(&current.join(filename))?;
    }
    Ok((ResolvedStore { dir: current, project_id: repo_key, workspace_dir: canonical_workspace }, true))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum EntryKind {
    Hypothesis,
    Finding,
    Decision,
    DeadEnd,
    StandardNote,
    Walkthrough,
    Withdrawal,
}

impl EntryKind {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Hypothesis => "hypothesis",
            Self::Finding => "finding",
            Self::Decision => "decision",
            Self::DeadEnd => "dead_end",
            Self::StandardNote => "standard_note",
            Self::Walkthrough => "walkthrough",
            Self::Withdrawal => "withdrawal",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum EvidenceStatus {
    Untested,
    OneRun,
    Paired,
    Replicated,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum SecretKind {
    PrivateKey,
    BearerToken,
    CredentialAssignment,
    ProviderKey,
    GithubToken,
    AwsAccessKey,
    Jwt,
}

/// Fields stay in strict ASCII alphabetical order for Python `json.dumps(sort_keys=True)` parity.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct BuildProvenance {
    commit_sha: Option<String>,
    wheel_sha256: Option<String>,
}

/// Fields stay in strict ASCII alphabetical order for Python `json.dumps(sort_keys=True)` parity.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct RecordCitation {
    artifact_ref: String,
    artifact_sha256: Option<String>,
    excerpt_hash: Option<String>,
    revision: Option<String>,
    run_id: String,
    trial_id: Option<String>,
}

/// Fields stay in strict ASCII alphabetical order for Python `json.dumps(sort_keys=True)` parity.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct StoredEntry {
    author_role: String,
    build: BuildProvenance,
    citations: Vec<RecordCitation>,
    claim: String,
    created_at_utc: String,
    entities: Vec<String>,
    entry_digest_sha256: String,
    entry_id: String,
    evidence_status: Option<EvidenceStatus>,
    idempotency_key: Option<String>,
    kind: EntryKind,
    project_id: String,
    redacted_kinds: Vec<SecretKind>,
    schema: String,
    seq: u64,
    session_id: String,
    supersedes_entry_id: Option<String>,
    tags: Vec<String>,
    target_digest: Option<String>,
    target_entry_id: Option<String>,
    title: String,
    walkthrough_digest_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    walkthrough_document_ref: Option<String>,
    withdrawal_reason: Option<String>,
}

/// Unsigned projection in strict ASCII alphabetical order (`entry_id` and `entry_digest_sha256` omitted).
#[derive(Serialize)]
struct UnsignedEntry<'a> {
    author_role: &'a str,
    build: &'a BuildProvenance,
    citations: &'a [RecordCitation],
    claim: &'a str,
    created_at_utc: &'a str,
    entities: &'a [String],
    evidence_status: Option<EvidenceStatus>,
    idempotency_key: Option<&'a str>,
    kind: EntryKind,
    project_id: &'a str,
    redacted_kinds: &'a [SecretKind],
    schema: &'a str,
    seq: u64,
    session_id: &'a str,
    supersedes_entry_id: Option<&'a str>,
    tags: &'a [String],
    target_digest: Option<&'a str>,
    target_entry_id: Option<&'a str>,
    title: &'a str,
    walkthrough_digest_sha256: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    walkthrough_document_ref: Option<&'a str>,
    withdrawal_reason: Option<&'a str>,
}

/// Query match projection matching Python `QueryMatch.to_dict()` byte accounting.
#[derive(Serialize)]
struct QueryMatchWire<'a> {
    entry: &'a StoredEntry,
    matched_entities: &'static [&'static str],
    matched_runs: &'static [&'static str],
    matched_tags: &'static [&'static str],
    matched_terms: &'static [&'static str],
    score: u32,
    status: &'static str,
    superseded: bool,
    superseded_by: &'a [String],
    withdrawal_reason: Option<&'static str>,
    withdrawn: bool,
    withdrawn_by: Option<&'static str>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct StoredIndex {
    schema: String,
    log_sha256: String,
    entry_count: usize,
    by_id: BTreeMap<String, IndexById>,
    by_digest: BTreeMap<String, String>,
    by_idempotency_key: BTreeMap<String, IndexByIdem>,
    withdrawn_by: BTreeMap<String, String>,
    superseded_by: BTreeMap<String, Vec<String>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct IndexById {
    seq: u64,
    digest_sha256: String,
    kind: EntryKind,
    project_id: String,
    session_id: String,
    created_at_utc: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct IndexByIdem {
    entry_id: String,
    #[expect(dead_code, reason = "validated via serde deny_unknown_fields when reading index.json")]
    idempotency_digest_sha256: String,
}

fn canonical_json_bytes<T: Serialize>(value: &T, path: &Path) -> Result<Vec<u8>, StoreError> {
    let compact = serde_json::to_string(value)
        .map_err(|error| StoreError::new(StoreErrorKind::Corrupt, Some(path), format!("serialize:{error}")))?;
    if compact.is_ascii() {
        return Ok(compact.into_bytes());
    }
    let mut out = String::with_capacity(compact.len());
    let mut units = [0u16; 2];
    for ch in compact.chars() {
        if ch.is_ascii() {
            out.push(ch);
        } else {
            for unit in ch.encode_utf16(&mut units) {
                let _ = write!(out, "\\u{unit:04x}");
            }
        }
    }
    Ok(out.into_bytes())
}

fn validate_entry(mut entry: StoredEntry, expected_seq: u64, path: &Path) -> Result<StoredEntry, StoreError> {
    let corrupt = |detail: &str| StoreError::new(StoreErrorKind::Corrupt, Some(path), detail);
    if entry.schema != RECORD_SCHEMA
        || entry.seq != expected_seq
        || !is_valid_utc(&entry.created_at_utc)
        || !is_valid_slug(&entry.entry_id)
        || !crate::pack_activation::is_hex64(&entry.entry_digest_sha256)
        || !is_valid_slug(&entry.project_id)
        || !is_valid_slug(&entry.session_id)
        || !is_valid_slug(&entry.author_role)
        || !is_safe_str(&entry.title, TITLE_MAX, false, false)
        || !is_safe_str(&entry.claim, CLAIM_MAX, false, true)
        || entry.tags.len() > MAX_TAGS
        || entry.entities.len() > MAX_ENTITIES
        || entry.citations.len() > MAX_CITATIONS
        || !entry.tags.iter().all(|tag| is_valid_slug(tag))
        || !entry.entities.iter().all(|entity| is_valid_slug(entity))
    {
        return Err(corrupt("entry_field_invalid"));
    }
    if let Some(commit) = entry.build.commit_sha.as_deref() {
        if !is_valid_commit(commit) {
            return Err(corrupt("entry_commit_invalid"));
        }
        entry.build.commit_sha = Some(commit.to_ascii_lowercase());
    }
    if entry.build.wheel_sha256.as_deref().is_some_and(|hex| !crate::pack_activation::is_hex64(hex))
        || entry.supersedes_entry_id.as_deref().is_some_and(|slug| !is_valid_slug(slug))
        || entry.target_entry_id.as_deref().is_some_and(|slug| !is_valid_slug(slug))
        || entry.target_digest.as_deref().is_some_and(|hex| !crate::pack_activation::is_hex64(hex))
        || entry.withdrawal_reason.as_deref().is_some_and(|text| !is_safe_str(text, REASON_MAX, false, false))
        || entry.idempotency_key.as_deref().is_some_and(|text| !is_safe_str(text, IDEM_MAX, false, false))
        || entry.walkthrough_digest_sha256.as_deref().is_some_and(|hex| !crate::pack_activation::is_hex64(hex))
    {
        return Err(corrupt("entry_optional_field_invalid"));
    }
    for citation in &mut entry.citations {
        if !is_valid_slug(&citation.run_id)
            || !is_valid_artifact_ref(&citation.artifact_ref)
            || citation.trial_id.as_deref().is_some_and(|slug| !is_valid_slug(slug))
            || citation.revision.as_deref().is_some_and(|text| !is_safe_str(text, REV_MAX, false, false))
            || citation.artifact_sha256.as_deref().is_some_and(|hex| !crate::pack_activation::is_hex64(hex))
            || citation.excerpt_hash.as_deref().is_some_and(|hex| !crate::pack_activation::is_hex64(hex))
        {
            return Err(corrupt("entry_citation_invalid"));
        }
        citation.artifact_ref = citation.artifact_ref.trim().to_owned();
    }
    if let Some(doc_ref) = entry.walkthrough_document_ref.as_deref() {
        let expected = entry
            .walkthrough_digest_sha256
            .as_deref()
            .map(|hex| format!("walkthroughs/{hex}.json"));
        if entry.kind != EntryKind::Walkthrough || expected.as_deref() != Some(doc_ref) {
            return Err(corrupt("entry_walkthrough_doc_ref_invalid"));
        }
    }
    let is_withdrawal = entry.kind == EntryKind::Withdrawal;
    if (!is_withdrawal && entry.citations.is_empty())
        || (is_withdrawal
            && (entry.target_entry_id.is_none()
                || entry.target_digest.is_none()
                || entry.withdrawal_reason.is_none()))
    {
        return Err(corrupt("entry_kind_invariant"));
    }
    let unsigned = UnsignedEntry {
        author_role: &entry.author_role,
        build: &entry.build,
        citations: &entry.citations,
        claim: &entry.claim,
        created_at_utc: &entry.created_at_utc,
        entities: &entry.entities,
        evidence_status: entry.evidence_status,
        idempotency_key: entry.idempotency_key.as_deref(),
        kind: entry.kind,
        project_id: &entry.project_id,
        redacted_kinds: &entry.redacted_kinds,
        schema: &entry.schema,
        seq: entry.seq,
        session_id: &entry.session_id,
        supersedes_entry_id: entry.supersedes_entry_id.as_deref(),
        tags: &entry.tags,
        target_digest: entry.target_digest.as_deref(),
        target_entry_id: entry.target_entry_id.as_deref(),
        title: &entry.title,
        walkthrough_digest_sha256: entry.walkthrough_digest_sha256.as_deref(),
        walkthrough_document_ref: entry.walkthrough_document_ref.as_deref(),
        withdrawal_reason: entry.withdrawal_reason.as_deref(),
    };
    let computed = format!("{:x}", Sha256::digest(canonical_json_bytes(&unsigned, path)?));
    if !digest_eq(&computed, &entry.entry_digest_sha256) {
        return Err(corrupt("entry_digest_mismatch"));
    }
    Ok(entry)
}

fn index_matches_slice(index: &StoredIndex, slice_log: &[u8], entries: &[StoredEntry]) -> bool {
    let slice_sha256 = format!("{:x}", Sha256::digest(slice_log));
    let mut idem_map: HashMap<&str, &str> = HashMap::new();
    let mut withdrawn_by: BTreeMap<String, String> = BTreeMap::new();
    let mut superseded_by: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for entry in entries {
        if let Some(key) = entry.idempotency_key.as_deref() {
            idem_map.insert(key, entry.entry_id.as_str());
        }
        if entry.kind == EntryKind::Withdrawal
            && let Some(target_id) = entry.target_entry_id.as_deref()
        {
            withdrawn_by.insert(target_id.to_owned(), entry.entry_id.clone());
        }
        if let Some(sup_id) = entry.supersedes_entry_id.as_deref() {
            superseded_by.entry(sup_id.to_owned()).or_default().push(entry.entry_id.clone());
        }
    }
    if index.schema != INDEX_SCHEMA
        || !digest_eq(&index.log_sha256, &slice_sha256)
        || index.entry_count != entries.len()
        || index.by_id.len() != entries.len()
        || index.by_digest.len() != entries.len()
        || index.by_idempotency_key.len() != idem_map.len()
        || index.withdrawn_by != withdrawn_by
        || index.superseded_by != superseded_by
    {
        return false;
    }
    for entry in entries {
        let Some(row) = index.by_id.get(&entry.entry_id) else {
            return false;
        };
        if row.seq != entry.seq
            || !digest_eq(&row.digest_sha256, &entry.entry_digest_sha256)
            || row.kind != entry.kind
            || row.project_id != entry.project_id
            || row.session_id != entry.session_id
            || row.created_at_utc != entry.created_at_utc
            || index.by_digest.get(&entry.entry_digest_sha256).map(String::as_str) != Some(entry.entry_id.as_str())
        {
            return false;
        }
    }
    idem_map
        .into_iter()
        .all(|(key, entry_id)| index.by_idempotency_key.get(key).map(|row| row.entry_id.as_str()) == Some(entry_id))
}

fn verify_index_raw(
    index_path: &Path,
    raw_index: Option<&[u8]>,
    raw_log: &[u8],
    line_ends: &[usize],
    entries: &[StoredEntry],
) -> Result<(), StoreError> {
    let Some(raw) = raw_index else {
        return Ok(());
    };
    let index: StoredIndex = serde_json::from_slice(raw)
        .map_err(|_| StoreError::new(StoreErrorKind::Corrupt, Some(index_path), "index_invalid_json"))?;
    if index_matches_slice(&index, raw_log, entries) {
        return Ok(());
    }
    // Accept a derived index lagging on an exact, SHA-256-verified prefix after a split-commit write
    // without mutating disk inside the SQLite turn transaction; writers/readers in Python rebuild it.
    if index.entry_count < entries.len() {
        let prefix_raw = if index.entry_count == 0 {
            &[][..]
        } else {
            &raw_log[..line_ends[index.entry_count - 1]]
        };
        if index_matches_slice(&index, prefix_raw, &entries[..index.entry_count]) {
            return Ok(());
        }
    }
    Err(StoreError::new(StoreErrorKind::Corrupt, Some(index_path), "index_diverged_from_log"))
}

fn format_brief(
    entries: &[&StoredEntry],
    withdrawn_count: usize,
    superseded_count: usize,
    record_revision: usize,
    log_sha256: &str,
    path: &Path,
) -> Result<String, StoreError> {
    let total = entries.len();
    let short_rev = &log_sha256[..log_sha256.len().min(SHORT_DIGEST_CHARS)];
    let header_for = |shown: usize| {
        format!(
            "# Research Record Brief (shown={shown}/{total}, withdrawn_count={withdrawn_count}, superseded_count={superseded_count}, rev={record_revision}:{short_rev})\n"
        )
    };
    let mut rendered = Vec::with_capacity(total);
    for entry in entries {
        let refs = if entry.citations.is_empty() {
            "none".to_owned()
        } else {
            entry
                .citations
                .iter()
                .map(|citation| format!("{}:{}", citation.run_id, citation.artifact_ref))
                .collect::<Vec<_>>()
                .join(", ")
        };
        let commit = entry
            .build
            .commit_sha
            .as_deref()
            .map_or("unverified", |sha| &sha[..sha.len().min(SHORT_DIGEST_CHARS)]);
        let claim = entry.claim.split_whitespace().collect::<Vec<_>>().join(" ");
        rendered.push(format!(
            "- [{} sha256:{} kind:{} session:{} status:active commit:{}] {}: {} (refs: {})\n",
            entry.entry_id,
            &entry.entry_digest_sha256[..SHORT_DIGEST_CHARS],
            entry.kind.as_str(),
            entry.session_id,
            commit,
            entry.title,
            claim,
            refs,
        ));
    }
    let mut chosen = String::new();
    let mut shown = 0usize;
    for (idx, line) in rendered.iter().enumerate() {
        let remaining = rendered.len() - (idx + 1);
        let footer = if remaining > 0 {
            format!("_omitted_entries={remaining} (max_bytes={DEFAULT_BRIEF_BYTES})_\n")
        } else {
            String::new()
        };
        let candidate_len = header_for(idx + 1).len() + chosen.len() + line.len() + footer.len();
        if candidate_len > DEFAULT_BRIEF_BYTES {
            break;
        }
        chosen.push_str(line);
        shown = idx + 1;
    }
    let omitted = rendered.len() - shown;
    let footer = if omitted > 0 {
        format!("_omitted_entries={omitted} (max_bytes={DEFAULT_BRIEF_BYTES})_\n")
    } else {
        String::new()
    };
    let out = format!("{}{chosen}{footer}", header_for(shown));
    if out.len() > DEFAULT_BRIEF_BYTES {
        return Err(StoreError::new(StoreErrorKind::Corrupt, Some(path), "brief_header_exceeds_budget"));
    }
    Ok(out)
}

fn read_brief_from_raw(
    log_path: &Path,
    raw: &[u8],
    index_path: &Path,
    raw_index: Option<&[u8]>,
    log_sha256: &str,
) -> Result<(usize, Option<String>), StoreError> {
    let mut entries = Vec::new();
    let mut line_ends = Vec::new();
    let mut by_id: HashMap<String, String> = HashMap::new();
    let mut by_digest: HashSet<String> = HashSet::new();
    let mut withdrawn_by: BTreeMap<String, String> = BTreeMap::new();
    let mut superseded_by: BTreeMap<String, Vec<String>> = BTreeMap::new();
    if !raw.is_empty() {
        if !raw.ends_with(b"\n") {
            return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "unterminated_jsonl_line"));
        }
        let text = std::str::from_utf8(raw)
            .map_err(|_| StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "invalid_utf8"))?;
        let Some(trimmed) = text.strip_suffix('\n') else {
            return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "unterminated_jsonl_line"));
        };
        let lines: Vec<&str> = trimmed.split('\n').collect();
        if lines.len() > MAX_ENTRIES {
            return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "entry_cap_exceeded"));
        }
        let mut offset = 0usize;
        for (idx, line) in lines.into_iter().enumerate() {
            offset = offset.saturating_add(line.len()).saturating_add(1);
            line_ends.push(offset);
            if line.trim().is_empty() || line.contains('\r') {
                return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "blank_line"));
            }
            let parsed: StoredEntry = serde_json::from_str(line)
                .map_err(|_| StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "invalid_json_entry"))?;
            let entry = validate_entry(parsed, (idx + 1) as u64, log_path)?;
            if by_id.contains_key(&entry.entry_id) || by_digest.contains(&entry.entry_digest_sha256) {
                return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "duplicate_entry_id"));
            }
            if entry.kind == EntryKind::Withdrawal {
                let target_id = entry.target_entry_id.as_deref().unwrap_or_default();
                let target_digest = entry.target_digest.as_deref().unwrap_or_default();
                let Some(stored_digest) = by_id.get(target_id) else {
                    return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "dangling_withdrawal"));
                };
                if !digest_eq(stored_digest, target_digest) {
                    return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "withdrawal_digest_mismatch"));
                }
                withdrawn_by.insert(target_id.to_owned(), entry.entry_id.clone());
            }
            if let Some(sup_id) = entry.supersedes_entry_id.as_deref() {
                if !by_id.contains_key(sup_id) {
                    return Err(StoreError::new(StoreErrorKind::Corrupt, Some(log_path), "dangling_supersedes"));
                }
                superseded_by.entry(sup_id.to_owned()).or_default().push(entry.entry_id.clone());
            }
            by_id.insert(entry.entry_id.clone(), entry.entry_digest_sha256.clone());
            by_digest.insert(entry.entry_digest_sha256.clone());
            entries.push(entry);
        }
    }
    verify_index_raw(index_path, raw_index, raw, &line_ends, &entries)?;
    let record_revision = entries.len();
    let mut withdrawn_count = 0usize;
    let mut superseded_count = 0usize;
    let mut scored: Vec<(u32, &StoredEntry)> = Vec::new();
    for entry in &entries {
        if entry.kind == EntryKind::Withdrawal {
            continue;
        }
        if withdrawn_by.contains_key(&entry.entry_id) {
            withdrawn_count += 1;
            continue;
        }
        if superseded_by.get(&entry.entry_id).is_some_and(|children| !children.is_empty()) {
            superseded_count += 1;
            continue;
        }
        let bonus = if entry.kind == EntryKind::Walkthrough { WEIGHT_WALKTHROUGH } else { 0 };
        scored.push((WEIGHT_ACTIVE + bonus, entry));
    }
    if scored.is_empty() {
        return Ok((record_revision, None));
    }
    scored.sort_by(|(score_a, a), (score_b, b)| {
        score_b
            .cmp(score_a)
            .then_with(|| b.seq.cmp(&a.seq))
            .then_with(|| a.entry_id.cmp(&b.entry_id))
    });
    let mut kept = Vec::new();
    let mut used = 0usize;
    for (score, entry) in scored.into_iter().take(DEFAULT_QUERY_RESULTS) {
        let sup = superseded_by.get(&entry.entry_id).map_or(&[][..], Vec::as_slice);
        let wire = QueryMatchWire {
            entry,
            matched_entities: &[],
            matched_runs: &[],
            matched_tags: &[],
            matched_terms: &[],
            score,
            status: "active",
            superseded: false,
            superseded_by: sup,
            withdrawal_reason: None,
            withdrawn: false,
            withdrawn_by: None,
        };
        let size = canonical_json_bytes(&wire, log_path)?.len();
        if used + size > DEFAULT_QUERY_BYTES {
            break;
        }
        used += size;
        kept.push(entry);
    }
    if kept.is_empty() {
        return Ok((record_revision, None));
    }
    let body = format_brief(&kept, withdrawn_count, superseded_count, record_revision, log_sha256, log_path)?;
    Ok((record_revision, Some(body)))
}

const REVISION_CACHE_SCHEMA: &str = "CREATE TABLE IF NOT EXISTS turn_context_research_record_revs(
    run TEXT NOT NULL,
    path TEXT NOT NULL,
    log_seq INTEGER NOT NULL,
    log_sha256 TEXT NOT NULL,
    index_sha256 TEXT NOT NULL,
    brief_sha256 TEXT,
    state TEXT NOT NULL,
    PRIMARY KEY(run, path, log_sha256, index_sha256)
);";

fn read_store_bytes(record_dir: &Path) -> Result<Option<(PathBuf, Vec<u8>, PathBuf, Option<Vec<u8>>)>, StoreError> {
    let _lock = acquire_shared_nonblocking(record_dir)?;
    let log_path = record_dir.join(LOG_FILE);
    let Some(log_file) = open_private_file(&log_path)? else {
        return Ok(None);
    };
    let raw_log = read_bounded(&log_path, log_file, MAX_LOG_BYTES)?;
    let index_path = record_dir.join(INDEX_FILE);
    let raw_index = match open_private_file(&index_path)? {
        Some(index_file) => Some(read_bounded(&index_path, index_file, MAX_INDEX_BYTES)?),
        None => None,
    };
    let raw_log = committed_lines(raw_log, raw_index.as_deref(), &log_path)?;
    Ok(Some((log_path, raw_log, index_path, raw_index)))
}

/// Only the writer may truncate the file. Here, use the complete bytes the private
/// index commits to, then validate every entry and index mapping as usual.
fn committed_lines(
    mut log: Vec<u8>,
    raw_index: Option<&[u8]>,
    path: &Path,
) -> Result<Vec<u8>, StoreError> {
    if log.is_empty() || log.ends_with(b"\n") {
        return Ok(log);
    }
    let torn = || {
        StoreError::new(
            StoreErrorKind::Corrupt,
            Some(path),
            "unterminated_jsonl_line",
        )
    };
    let index: StoredIndex =
        serde_json::from_slice(raw_index.ok_or_else(torn)?).map_err(|_| torn())?;
    let length = log
        .iter()
        .rposition(|&byte| byte == b'\n')
        .map_or(0, |last| last + 1);
    // A complete value missing only the delimiter may be a real entry. Keep it visible as an error.
    let tail = &log[length..];
    let start = br#"{"author_role":"#;
    if !(tail.starts_with(start) || start.starts_with(tail))
        || !serde_json::from_slice::<&serde_json::value::RawValue>(tail).is_err_and(|error| error.is_eof())
    {
        return Err(torn());
    }
    let prefix = &log[..length];
    if index.schema != INDEX_SCHEMA
        || index.entry_count != prefix.iter().filter(|&&byte| byte == b'\n').count()
        || !digest_eq(&index.log_sha256, &format!("{:x}", Sha256::digest(prefix)))
    {
        return Err(torn());
    }
    log.truncate(length);
    Ok(log)
}

fn failed_brief(error: StoreError) -> SessionBrief {
    SessionBrief::Failed {
        failure: error.read_failure(),
        code: error.code(),
        path: error.path,
        detail: error.detail,
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CacheState {
    Used,
    Absent,
}

impl CacheState {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Used => "used",
            Self::Absent => "absent",
        }
    }
}

/// Resolve and revalidate the Advisor research-record brief against the current durable log revision.
///
/// Historical turns stay immutable in `turn_context_docs`/`blobs`; each new turn (including after a
/// same-run daemon restart) hashes the current `records.jsonl` and `index.json` under a non-blocking
/// shared lock, reusing a recorded blob only when `(run, path, log_sha256, index_sha256)` still match.
pub(crate) fn session_brief(tx: &Transaction, run: &str) -> Result<SessionBrief> {
    let (store, exists) = match resolve_store(tx) {
        Ok(resolved) => resolved,
        Err(error)
            if matches!(
                error.kind,
                StoreErrorKind::UnboundWorkspace | StoreErrorKind::MemoryRootUnavailable
            ) =>
        {
            return Ok(SessionBrief::Absent);
        }
        Err(error) => return Ok(failed_brief(error)),
    };
    if !exists {
        return Ok(SessionBrief::Absent);
    }
    let Some((log_path, raw_log, index_path, raw_index)) = (match read_store_bytes(&store.dir) {
        Ok(snapshot) => snapshot,
        Err(error) => return Ok(failed_brief(error)),
    }) else {
        return Ok(SessionBrief::Absent);
    };
    let log_path_str = log_path.display().to_string();
    let log_sha256 = format!("{:x}", Sha256::digest(&raw_log));
    let index_sha256 = raw_index.as_deref().map_or_else(String::new, |raw| format!("{:x}", Sha256::digest(raw)));
    tx.execute_batch(REVISION_CACHE_SCHEMA)?;
    let cached: Option<(Option<String>, String)> = tx
        .query_row(
            "SELECT brief_sha256, state FROM turn_context_research_record_revs
             WHERE run=?1 AND path=?2 AND log_sha256=?3 AND index_sha256=?4",
            params![run, log_path_str, log_sha256, index_sha256],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let used_state = CacheState::Used.as_str();
    let absent_state = CacheState::Absent.as_str();
    if let Some((brief_sha256, state)) = cached {
        if state == absent_state && brief_sha256.is_none() {
            return Ok(SessionBrief::Absent);
        }
        if state == used_state
            && let Some(sha) = brief_sha256
        {
            let linked: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM turn_context_docs d JOIN blobs b ON b.sha256=d.sha256
                               WHERE d.run=?1 AND d.kind=?2 AND d.sha256=?3 AND d.state=?4)",
                params![run, DocKind::ResearchRecord.as_str(), sha, used_state],
                |row| row.get(0),
            )?;
            if linked {
                return Ok(SessionBrief::Recorded { path: Some(log_path_str), sha256: Some(sha), state });
            }
        }
    }
    Ok(match read_brief_from_raw(&log_path, &raw_log, &index_path, raw_index.as_deref(), &log_sha256) {
        Ok((log_seq, Some(body))) => {
            let brief_sha = format!("{:x}", Sha256::digest(body.as_bytes()));
            tx.execute(
                "INSERT OR REPLACE INTO turn_context_research_record_revs
                 (run, path, log_seq, log_sha256, index_sha256, brief_sha256, state)
                 VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                params![run, log_path_str, log_seq as i64, log_sha256, index_sha256, brief_sha, used_state],
            )?;
            SessionBrief::Read { path: log_path_str, body }
        }
        Ok((log_seq, None)) => {
            tx.execute(
                "INSERT OR REPLACE INTO turn_context_research_record_revs
                 (run, path, log_seq, log_sha256, index_sha256, brief_sha256, state)
                 VALUES(?1, ?2, ?3, ?4, ?5, NULL, ?6)",
                params![run, log_path_str, log_seq as i64, log_sha256, index_sha256, absent_state],
            )?;
            SessionBrief::Absent
        }
        Err(error) => failed_brief(error),
    })
}

#[cfg(test)]
#[test]
fn a_torn_line_needs_an_exact_committed_prefix() -> anyhow::Result<()> {
    let prefix = b"record\n";
    let raw = b"record\n{\"author_role\":\"ad".to_vec();
    let path = Path::new(LOG_FILE);
    let index = serde_json::to_vec(&serde_json::json!({
        "schema": INDEX_SCHEMA,
        "log_sha256": format!("{:x}", Sha256::digest(prefix)),
        "entry_count": 1,
        "by_id": {}, "by_digest": {}, "by_idempotency_key": {},
        "withdrawn_by": {}, "superseded_by": {}
    }))?;
    assert_eq!(
        committed_lines(raw.clone(), Some(&index), path).as_deref(),
        Ok(prefix.as_slice())
    );
    assert!(committed_lines(raw, None, path).is_err());
    assert!(committed_lines(b"other\n{\"author_role\":\"ad".to_vec(), Some(&index), path).is_err());
    assert!(committed_lines(b"record\nother\n{\"author_role\":\"ad".to_vec(), Some(&index), path).is_err());
    for tail in [b"other".as_slice(), br#"{"author_role":"core"}"#, br#"{"author_role":!}"#] {
        let bytes = [prefix.as_slice(), tail].concat();
        assert!(committed_lines(bytes, Some(&index), path).is_err());
    }
    let empty_index = serde_json::to_vec(&serde_json::json!({
        "schema": INDEX_SCHEMA,
        "log_sha256": format!("{:x}", Sha256::digest(b"")),
        "entry_count": 0,
        "by_id": {}, "by_digest": {}, "by_idempotency_key": {},
        "withdrawn_by": {}, "superseded_by": {}
    }))?;
    let first = committed_lines(b"{".to_vec(), Some(&empty_index), path);
    assert_eq!(first.as_deref(), Ok(b"".as_slice()));
    let brief = read_brief_from_raw(path, b"", Path::new(INDEX_FILE), Some(&empty_index), "");
    assert_eq!(brief, Ok((0, None)));
    // Matching the byte boundary does not waive the entry-level and mapping checks.
    assert!(read_brief_from_raw(path, prefix, Path::new(INDEX_FILE), Some(&index), "").is_err());
    Ok(())
}
