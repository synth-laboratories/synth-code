//! `memory_read`: scoped, read-only retrieval over the user's memory for a side or core step
//! (SYN-6247 Memory v0.1; registered in `LANE_TOOLS`, `// lane:memory`).
//!
//! Sources, closed: `index` (the generated `MEMORY.md`), `pressure` (Pressure records) and
//! `tanha` (adopted Tanha entries, one sub-folder level: `standards/`, `contracts/`, `taste/`).
//! Tanha resolves project, checked-in and user entries for the journal-bound checkout.
//!
//! Authority: a source is readable only while its pack is enabled in this run, by the same
//! rule the owner CLI uses (the latest delivered owner `pack-setting-*` proposal for
//! `synth-plugin-<pack>.json`; disable wins). `index` needs either pack. Otherwise the call
//! refuses `memory_pack_disabled`.
//!
//! Every file the result carries is journaled as one `memory.read.recorded` fact with the
//! calling role, path, memory HEAD commit and the file's sha256, caused by the turn. The call
//! runs through [`super::once`]: a replay returns its first answer and journals nothing again.
//! Entries past `limits.rust_memory_read_bytes_max` are dropped, not journaled, and the result
//! says `truncated`.
use std::collections::BTreeMap;
use std::num::NonZeroUsize;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::{LaneTool, once};
use crate::journal::append_explicit;
use crate::memory_origin;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};
use crate::project_file::{self, ProjectFileRefusal};
use crate::project_file_notice;
use crate::turn_context::memory_index::{self, MEMORY_READ_KIND};

/// Bytes of index text or entry bodies in one result (limits.toml `rust_memory_read_bytes_max`).
const BYTES: usize = engine_core::limits::MEMORY_READ_BYTES_MAX;
/// Entries in one result (shared side-agent read bound, `read_journal_rows_max`).
const ROWS: usize = engine_core::limits::READ_JOURNAL_ROWS_MAX;
const INDEX_FILE: &str = "MEMORY.md";
const SCOPE: &str = "user";
const CHECKED_IN: &str = "checked_in";
/// `memory_entry_bytes_max` in limits.toml, which the Python memory core writes under.
const ENTRY_BYTES_MAX: usize = engine_core::limits::MEMORY_ENTRY_BYTES_MAX;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Source {
    Index,
    Pressure,
    Tanha,
}

impl Source {
    fn packs(self) -> &'static [&'static str] {
        match self {
            Self::Index => &["pressure", "tanha"],
            Self::Pressure => &["pressure"],
            Self::Tanha => &["tanha"],
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    source: Source,
    /// Entry `kind` filter (`decision`, `standard`, ...); not allowed with `index`.
    kind: Option<String>,
}

#[derive(Serialize)]
struct EntryRow {
    id: String,
    sha256: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    read_receipt_seq: Option<i64>,
    scope: &'static str,
    key: String,
    kind: String,
    title: String,
    tags: Vec<String>,
    supersedes: Option<String>,
    /// Set when another entry of the same store names this one in `supersedes`.
    superseded_by: Option<String>,
    body: String,
}

#[derive(Serialize)]
#[serde(tag = "source", rename_all = "snake_case")]
enum Output {
    Index { revision: Option<String>, text: Option<String> },
    Pressure {
        revision: Option<String>,
        entries: Vec<EntryRow>,
        truncated: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        from_stricter_projects_not_shown: Option<NonZeroUsize>,
    },
    Tanha {
        revision: Option<String>,
        entries: Vec<EntryRow>,
        truncated: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        from_stricter_projects_not_shown: Option<NonZeroUsize>,
    },
}

/// Payload of a tool read; the session-start index fact plus the calling role.
#[derive(Serialize)]
struct ReadFact<'a> {
    role: &'a str,
    store: &'a str,
    id: &'a str,
    scope: &'static str,
    path: &'a str,
    commit: &'a str,
    sha256: &'a str,
}

/// One file read from disk, before it is admitted to the result.
struct Read {
    scope: &'static str,
    store: &'static str,
    id: String,
    path: PathBuf,
    bytes: Vec<u8>,
}

/// Whether the latest authorized delivered setting for `pack` in this run enables it.
fn pack_enabled(tx: &Transaction, run: &str, pack: &str) -> Result<bool> {
    crate::pack_activation::is_enabled(tx, run, pack)
}

/// Whether the release `memory` feature is enabled for `run`: the edition ships the memory packs
/// (`release:memory` in `edition::PUBLIC_BUNDLED_PACKS`) and at least one of `pressure` or
/// `tanha` is active for `run` (matches `memory_read` on `Source::Index`).
pub(crate) fn memory_enabled(db: &Connection, run: &str) -> Result<bool> {
    Ok(crate::pack_activation::is_enabled(db, run, "pressure")?
        || crate::pack_activation::is_enabled(db, run, "tanha")?)
}

/// Front matter of an entry file: the closed key set of `synth_code.memory.entry`.
struct Front {
    id: String,
    kind: String,
    title: String,
    tags: Vec<String>,
    supersedes: Option<String>,
    body: String,
}

fn parse_entry(text: &str) -> Option<Front> {
    let rest = text.strip_prefix("---\n")?;
    let (head, body) = rest.split_once("\n---\n").or_else(|| rest.strip_suffix("\n---").map(|h| (h, "")))?;
    let (mut id, mut kind, mut title, mut tags, mut supersedes) = (None, None, None, Vec::new(), None);
    for line in head.lines() {
        let (key, value) = line.split_once(':')?;
        let value = value.trim().trim_matches('"').to_owned();
        match key.trim() {
            "id" => id = Some(value),
            "kind" => kind = Some(value),
            "title" => title = Some(value),
            "supersedes" => supersedes = Some(value),
            "tags" => {
                let inner = value.trim_start_matches('[').trim_end_matches(']');
                tags = inner.split(',').map(|t| t.trim().trim_matches('"').to_owned()).filter(|t| !t.is_empty()).collect();
            }
            _ => return None,
        }
    }
    Some(Front { id: id?, kind: kind?, title: title?, tags, supersedes, body: body.trim_start_matches('\n').to_owned() })
}

/// `<root>/<store>/*.md`, then each sub-folder one level down; sorted for a stable result.
fn store_files(root: &Path, store: &str) -> Result<Vec<PathBuf>> {
    fn markdown(dir: &Path) -> Result<(Vec<PathBuf>, Vec<PathBuf>)> {
        let (mut files, mut dirs) = (Vec::new(), Vec::new());
        let entries = match std::fs::read_dir(dir) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok((files, dirs)),
            Err(error) => return Err(error).with_context(|| format!("memory_store_unreadable: {}", dir.display())),
        };
        for entry in entries {
            let entry = entry?;
            let kind = entry.file_type()?;
            let path = entry.path();
            if kind.is_dir() {
                dirs.push(path);
            } else if kind.is_file() && path.extension().is_some_and(|e| e == "md") {
                files.push(path);
            }
        }
        files.sort();
        dirs.sort();
        Ok((files, dirs))
    }
    let (mut files, dirs) = markdown(&root.join(store))?;
    for dir in dirs {
        files.extend(markdown(&dir)?.0);
    }
    Ok(files)
}

/// Identity of the turn consuming an entry, during reservation or a tool step.
struct Reader<'a> {
    run: &'a str,
    turn: &'a str,
    actor: &'a str,
}

fn journal(tx: &Transaction, reader: &Reader<'_>, read: &Read, commit: &str) -> Result<(String, i64)> {
    let sha256 = format!("{:x}", Sha256::digest(&read.bytes));
    let path = read.path.display().to_string();
    let cause: i64 = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [reader.run], |r| r.get(0))?;
    let seq = append_explicit(
        tx,
        reader.run,
        MEMORY_READ_KIND,
        cause,
        ReadFact { role: reader.actor, store: read.store, id: &read.id, scope: read.scope, path: &path, commit, sha256: &sha256 },
        FactMetadata {
            actor: ActorRef::Agent(reader.actor),
            cause: CauseRef::Turn(reader.turn),
            subject: SubjectId::Turn(reader.turn),
            turn: Some(reader.turn),
            kind_version: 1,
        },
    )?;
    Ok((sha256, seq))
}

/// Match Python RepoKey.for_repo on the canonical workspace path stored in the daemon journal.
pub(crate) fn project_key(workspace: &Path) -> Result<String> {
    let path = workspace.to_str().context("memory_workspace_utf8")?;
    let name = workspace.file_name().and_then(|name| name.to_str()).unwrap_or("").to_lowercase();
    let mut base = String::new();
    let mut invalid = false;
    for ch in name.chars() {
        if ch.is_ascii_lowercase() || ch.is_ascii_digit() || matches!(ch, '_' | '-') {
            base.push(ch);
            invalid = false;
        } else if !invalid {
            base.push('-');
            invalid = true;
        }
    }
    let base = base.trim_matches('-');
    let digest = format!("{:x}", Sha256::digest(path.as_bytes()));
    Ok(format!("{}-{}", if base.is_empty() { "repo" } else { base }, &digest[..12]))
}

fn resolved_files(tx: &Transaction, root: &Path, store: &str)
    -> Result<BTreeMap<PathBuf, (&'static str, PathBuf)>>
{
    let canonical_root = match root.canonicalize() {
        Ok(path) => path,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => root.to_owned(),
        Err(error) => return Err(error.into()),
    };
    let mut layers = vec![(SCOPE, canonical_root.clone())];
    if store == "tanha" {
        if let Some(workspace) = bound_workspace(tx)? {
            let project = project_key(Path::new(&workspace))?;
            layers.push((CHECKED_IN, Path::new(&workspace).join(".synth-code")));
            layers.push(("project", canonical_root.join("projects").join(project)));
        }
    }
    let mut winners = BTreeMap::new();
    for (scope, layer) in layers {
        let directory = layer.join(store);
        if !directory.is_dir() {
            continue;
        }
        if directory.canonicalize()? != directory {
            continue;
        }
        for path in store_files(&layer, store)? {
            let relative = path.strip_prefix(&directory)?.to_owned();
            winners.insert(relative, (scope, path));
        }
    }
    Ok(winners)
}

fn bound_workspace(tx: &Transaction) -> Result<Option<String>> {
    Ok(tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?)
}

/// An entry the opened folder brought along is a project file, not the person's own memory.
fn checked_in_bytes(workspace: &Path, path: &Path) -> Result<Option<Vec<u8>>, ProjectFileRefusal> {
    match project_file::read_head(workspace, path, ENTRY_BYTES_MAX)? {
        Some(bytes) if bytes.len() > ENTRY_BYTES_MAX => Err(ProjectFileRefusal::TooLarge),
        bytes => Ok(bytes),
    }
}

fn report_refused(tx: &Transaction, reader: &Reader<'_>, name: &Path, refusal: ProjectFileRefusal) -> Result<()> {
    let cause = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [reader.run], |row| row.get(0))?;
    let reader = project_file_notice::Reader { run: reader.run, turn: Some(reader.turn), cause };
    project_file_notice::record(tx, reader, &name.display().to_string(), refusal)
}

/// The entries of one store that this project's turns may show.
struct Entries {
    rows: Vec<EntryRow>,
    truncated: bool,
    /// Entries left out because they come from a project that does not allow it here.
    withheld: usize,
}

fn read_entries(
    tx: &Transaction,
    run: &str,
    reader: Option<&Reader<'_>>,
    root: &Path,
    store: &'static str,
    kind: Option<&str>,
    commit: &str,
) -> Result<Entries> {
    let mut parsed = Vec::new();
    let bound = bound_workspace(tx)?;
    let origin = memory_origin::Reader::new(root, bound.as_deref(), crate::route_access::of_run(tx, run)?);
    let workspace = bound.unwrap_or_default();
    for (relative, (scope, path)) in resolved_files(tx, root, store)? {
        let bytes = if scope == CHECKED_IN {
            match checked_in_bytes(Path::new(&workspace), &path) {
                Ok(Some(bytes)) => bytes,
                Ok(None) => continue,
                Err(refusal) => {
                    if let Some(reader) = reader {
                        report_refused(tx, reader, &relative, refusal)?;
                    }
                    continue;
                }
            }
        } else {
            std::fs::read(&path).with_context(|| format!("memory_entry_unreadable: {}", path.display()))?
        };
        // A file the core would refuse (`memory_entry_invalid`) is not memory; skip it.
        let Some(front) = std::str::from_utf8(&bytes).ok().and_then(parse_entry) else { continue };
        if store == "tanha" {
            let mut statuses = front.tags.iter().filter_map(|tag| tag.strip_prefix("status."));
            if statuses.next() != Some("adopted") || statuses.next().is_some() {
                continue;
            }
        }
        if path.file_stem().and_then(|stem| stem.to_str()) == Some(front.id.as_str()) {
            parsed.push((relative, scope, path, bytes, front));
        }
    }
    let superseded_by = |entry: &Front| {
        parsed.iter().find(|(_, _, _, _, other)| {
            (store != "tanha" || other.kind == entry.kind) && other.supersedes.as_deref() == Some(&entry.id)
        }).map(|(_, scope, _, bytes, other)| {
            if may_show(&origin, scope, bytes) { other.id.clone() } else { memory_origin::WITHHELD.to_owned() }
        })
    };
    let (mut rows, mut used, mut truncated, mut withheld) = (Vec::new(), 0usize, false, 0usize);
    for (relative, scope, path, bytes, front) in &parsed {
        if kind.is_some_and(|kind| kind != front.kind) {
            continue;
        }
        let successor = superseded_by(front);
        if store == "tanha" && successor.is_some() {
            continue;
        }
        if !may_show(&origin, scope, bytes) {
            origin.withhold(&format!("{store}/{}", relative.with_extension("").display()), bytes);
            withheld += 1;
            continue;
        }
        let size = front.body.len() + front.title.len();
        if rows.len() == ROWS || used + size > BYTES {
            truncated = true;
            continue;
        }
        used += size;
        if *scope == SCOPE {
            origin.show(bytes);
        }
        let folder = relative.parent().and_then(Path::file_name);
        let key = match folder {
            Some(folder) => format!("{store}/{}/{}", folder.to_string_lossy(), front.id),
            None => format!("{store}/{}", front.id),
        };
        let revision = if *scope == CHECKED_IN { "" } else { commit };
        let (sha256, read_receipt_seq) = match reader {
            Some(reader) => {
                let (digest, seq) = journal(tx, reader, &Read { scope, store, id: front.id.clone(),
                    path: path.clone(), bytes: bytes.clone() }, revision)?;
                (digest, Some(seq))
            }
            None => (format!("{:x}", Sha256::digest(bytes)), None),
        };
        rows.push(EntryRow {
            id: front.id.clone(),
            sha256,
            read_receipt_seq,
            scope,
            key,
            kind: front.kind.clone(),
            title: front.title.clone(),
            tags: front.tags.clone(),
            supersedes: front.supersedes.clone(),
            superseded_by: successor,
            body: front.body.clone(),
        });
    }
    if let Some(reader) = reader {
        origin.report(tx, run, Some(reader.turn))?;
    }
    crate::read_projects::note(tx, run, origin.projects())?;
    Ok(Entries { rows, truncated, withheld })
}

/// Only an entry of the shared scope can come from another project.
fn may_show(origin: &memory_origin::Reader, scope: &str, bytes: &[u8]) -> bool {
    scope != SCOPE || origin.may_read(bytes)
}

/// Resolve approved standards afresh inside the grade reservation transaction. Replay of
/// an existing reservation reuses its context blob and records no additional reads.
pub(crate) struct ReviewStandards {
    pub snapshot: String,
    pub empty: bool,
}

pub(crate) const STANDARD_SNAPSHOT: &str = "memory.standard.snapshot";

#[derive(Serialize)]
struct StandardSnapshot<'a> {
    schema_version: u8,
    scope: Option<String>,
    revision: Option<&'a str>,
    entries_digest: String,
    empty: bool,
    truncated: bool,
}

fn standards_digest(entries: &[EntryRow]) -> Result<String> {
    let keys: Vec<_> = entries.iter().map(|entry| (&entry.key, entry.scope, &entry.sha256)).collect();
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(&keys)?)))
}

pub(crate) fn standard_snapshot_current(tx: &Transaction, run: &str, digest: &str) -> Result<bool> {
    if !pack_enabled(tx, run, "tanha")? {
        return Ok(false);
    }
    let Some(root) = memory_index::memory_root() else { return Ok(false) };
    let found = read_entries(tx, run, None, &root, "tanha", Some("standard"), "")?;
    Ok(!found.truncated && standards_digest(&found.rows)? == digest)
}

pub(crate) fn standard_dependency_current(
    tx: &Transaction, run: &str, scope: &str, id: &str, digest: &str,
) -> Result<bool> {
    if !pack_enabled(tx, run, "tanha")? {
        return Ok(false);
    }
    let Some(root) = memory_index::memory_root() else { return Ok(false) };
    let entries = read_entries(tx, run, None, &root, "tanha", Some("standard"), "")?.rows;
    let mut matches = entries.iter().filter(|entry| entry.scope == scope && entry.key.rsplit('/').next() == Some(id));
    Ok(matches.next().is_some_and(|entry| entry.sha256 == digest) && matches.next().is_none())
}

pub(crate) fn grade_standards(tx: &Transaction, run: &str, turn: &str, actor: &str) -> Result<Option<ReviewStandards>> {
    if !pack_enabled(tx, run, "tanha")?
        || !super::side_tools(tx, run, actor)?.iter().any(|name| name == "memory_read")
    {
        return Ok(None);
    }
    let Some(root) = memory_index::memory_root() else { return Ok(None) };
    let revision = memory_index::head_commit(&root)?;
    let reader = Reader { run, turn, actor };
    let Entries { rows: entries, truncated, withheld } = read_entries(tx, run, Some(&reader), &root, "tanha", Some("standard"),
                                            revision.as_deref().unwrap_or_default())?;
    let empty = entries.is_empty() && !truncated;
    if super::side_tools(tx, run, actor)?.iter().any(|name| name == "finish_review") {
        let scope = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
        let cause = tx.query_row("SELECT MAX(seq) FROM events WHERE run=?", [run], |row| row.get(0))?;
        append_explicit(tx, run, STANDARD_SNAPSHOT, cause, StandardSnapshot {
            schema_version: 1, scope, revision: revision.as_deref(), entries_digest: standards_digest(&entries)?, empty, truncated,
        }, FactMetadata {
            actor: ActorRef::Agent(actor), cause: CauseRef::Turn(turn), subject: SubjectId::Turn(turn),
            turn: Some(turn), kind_version: 1,
        })?;
    }
    let snapshot = serde_json::to_string(&Output::Tanha { revision, entries, truncated, from_stricter_projects_not_shown: NonZeroUsize::new(withheld) })?;
    Ok(Some(ReviewStandards { snapshot, empty }))
}

fn memory_read(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if args.source == Source::Index && args.kind.is_some() {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let mut enabled = false;
    for pack in args.source.packs() {
        enabled |= pack_enabled(tx, step.run, pack)?;
    }
    if !enabled {
        return Ok(refused(ToolRefusalCode::MemoryPackDisabled));
    }
    let reader = Reader { run: step.run, turn: step.turn, actor: step.actor };
    once(tx, step, call, |_| {
        let Some(root) = memory_index::memory_root() else {
            return complete(&match args.source {
                Source::Index => Output::Index { revision: None, text: None },
                Source::Pressure => Output::Pressure { revision: None, entries: Vec::new(), truncated: false, from_stricter_projects_not_shown: None },
                Source::Tanha => Output::Tanha { revision: None, entries: Vec::new(), truncated: false, from_stricter_projects_not_shown: None },
            });
        };
        let revision = memory_index::head_commit(&root)?;
        let commit = revision.clone().unwrap_or_default();
        let output = match args.source {
            Source::Index => {
                let path = root.join(INDEX_FILE);
                match std::fs::read(&path) {
                    Err(error) if error.kind() == std::io::ErrorKind::NotFound => Output::Index { revision, text: None },
                    Err(error) => return Err(error).with_context(|| format!("memory_index_unreadable: {}", path.display())),
                    // The index is bounded at write (`memory_index_bytes_max`), well under BYTES.
                    Ok(bytes) if memory_index::legacy_shared_index(&bytes) => Output::Index { revision, text: None },
                    Ok(bytes) => {
                        let text = String::from_utf8_lossy(&bytes);
                        let origin = memory_origin::Reader::new(
                            &root, bound_workspace(tx)?.as_deref(), crate::route_access::of_run(tx, step.run)?);
                        let text = origin.index(&root, &text);
                        origin.report(tx, step.run, Some(step.turn))?;
                        crate::read_projects::note(tx, step.run, origin.projects())?;
                        journal(tx, &reader, &Read { scope: SCOPE, store: "memory", id: "MEMORY".into(), path, bytes }, &commit)?;
                        Output::Index { revision, text: Some(text) }
                    }
                }
            }
            Source::Pressure => {
                let Entries { rows: entries, truncated, withheld } =
                    read_entries(tx, step.run, Some(&reader), &root, "pressure", args.kind.as_deref(), &commit)?;
                Output::Pressure { revision, entries, truncated, from_stricter_projects_not_shown: NonZeroUsize::new(withheld) }
            }
            Source::Tanha => {
                let Entries { rows: entries, truncated, withheld } =
                    read_entries(tx, step.run, Some(&reader), &root, "tanha", args.kind.as_deref(), &commit)?;
                Output::Tanha { revision, entries, truncated, from_stricter_projects_not_shown: NonZeroUsize::new(withheld) }
            }
        };
        complete(&output)
    })
}

pub(crate) const MEMORY_READ: LaneTool = LaneTool {
    name: "memory_read",
    description: "Read the user's memory, read-only: `index` (MEMORY.md), `pressure` (feedback records: decisions, learnings, mistakes; superseded ones marked) or `tanha` (adopted standards, contracts and taste). Optional `kind` filters entries. For a Tanha citation use the entry's read_receipt_seq and id. Refuses memory_pack_disabled unless the source's pack is enabled.",
    parameters: MEMORY_READ_SCHEMA,
    handler: memory_read,
};

const MEMORY_READ_SCHEMA: &str = r#"{"type":"object","properties":{"source":{"enum":["index","pressure","tanha"]},"kind":{"type":"string"}},"required":["source"],"additionalProperties":false}"#;

#[cfg(test)]
#[path = "memory_tests.rs"]
mod tests;
