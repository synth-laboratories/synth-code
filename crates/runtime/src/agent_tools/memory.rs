//! `memory_read`: scoped, read-only retrieval over the user's memory for a side or core step
//! (SYN-6247 Memory v0.1; registered in `LANE_TOOLS`, `// lane:memory`).
//!
//! Sources, closed: `index` (the generated `MEMORY.md`), `pressure` (Pressure records) and
//! `tanha` (adopted Tanha entries, one sub-folder level: `standards/`, `contracts/`, `taste/`).
//! v0.1 reads the user scope of `$SYNTH_CODE_HOME/memory` only; project and checked-in layers
//! stay with the Python packs.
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
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::{LaneTool, once};
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};
use crate::turn_context::memory_index::{self, MEMORY_READ_KIND};

/// Bytes of index text or entry bodies in one result (limits.toml `rust_memory_read_bytes_max`).
const BYTES: usize = engine_core::limits::MEMORY_READ_BYTES_MAX;
/// Entries in one result (shared side-agent read bound, `read_journal_rows_max`).
const ROWS: usize = engine_core::limits::READ_JOURNAL_ROWS_MAX;
const INDEX_FILE: &str = "MEMORY.md";
const SCOPE: &str = "user";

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
    Pressure { revision: Option<String>, entries: Vec<EntryRow>, truncated: bool },
    Tanha { revision: Option<String>, entries: Vec<EntryRow>, truncated: bool },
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
    store: &'static str,
    id: String,
    path: PathBuf,
    bytes: Vec<u8>,
}

/// Whether the latest authorized delivered setting for `pack` in this run enables it.
fn pack_enabled(tx: &Transaction, run: &str, pack: &str) -> Result<bool> {
    crate::pack_activation::is_enabled(tx, run, pack)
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

fn journal(tx: &Transaction, step: &StepContext<'_>, read: &Read, commit: &str) -> Result<()> {
    let sha256 = format!("{:x}", Sha256::digest(&read.bytes));
    let path = read.path.display().to_string();
    let cause: i64 = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [step.run], |r| r.get(0))?;
    append_explicit(
        tx,
        step.run,
        MEMORY_READ_KIND,
        cause,
        ReadFact { role: step.actor, store: read.store, id: &read.id, scope: SCOPE, path: &path, commit, sha256: &sha256 },
        FactMetadata {
            actor: ActorRef::Agent(step.actor),
            cause: CauseRef::Turn(step.turn),
            subject: SubjectId::Turn(step.turn),
            turn: Some(step.turn),
            kind_version: 1,
        },
    )?;
    Ok(())
}

fn read_entries(
    tx: &Transaction,
    step: &StepContext<'_>,
    root: &Path,
    store: &'static str,
    kind: Option<&str>,
    commit: &str,
) -> Result<(Vec<EntryRow>, bool)> {
    let mut parsed = Vec::new();
    for path in store_files(root, store)? {
        let bytes = std::fs::read(&path).with_context(|| format!("memory_entry_unreadable: {}", path.display()))?;
        // A file the core would refuse (`memory_entry_invalid`) is not memory; skip it.
        let Some(front) = std::str::from_utf8(&bytes).ok().and_then(parse_entry) else { continue };
        parsed.push((path, bytes, front));
    }
    let superseded_by = |id: &str| {
        parsed.iter().find(|(_, _, other)| other.supersedes.as_deref() == Some(id)).map(|(_, _, other)| other.id.clone())
    };
    let (mut rows, mut used, mut truncated) = (Vec::new(), 0usize, false);
    for (path, bytes, front) in &parsed {
        if kind.is_some_and(|kind| kind != front.kind) {
            continue;
        }
        let size = front.body.len() + front.title.len();
        if rows.len() == ROWS || used + size > BYTES {
            truncated = true;
            continue;
        }
        used += size;
        let folder = path.parent().filter(|dir| dir != &root.join(store)).and_then(|dir| dir.file_name());
        let key = match folder {
            Some(folder) => format!("{store}/{}/{}", folder.to_string_lossy(), front.id),
            None => format!("{store}/{}", front.id),
        };
        journal(tx, step, &Read { store, id: front.id.clone(), path: path.clone(), bytes: bytes.clone() }, commit)?;
        rows.push(EntryRow {
            key,
            kind: front.kind.clone(),
            title: front.title.clone(),
            tags: front.tags.clone(),
            supersedes: front.supersedes.clone(),
            superseded_by: superseded_by(&front.id),
            body: front.body.clone(),
        });
    }
    Ok((rows, truncated))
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
    once(tx, step, call, |_| {
        let Some(root) = memory_index::memory_root() else {
            return complete(&match args.source {
                Source::Index => Output::Index { revision: None, text: None },
                Source::Pressure => Output::Pressure { revision: None, entries: Vec::new(), truncated: false },
                Source::Tanha => Output::Tanha { revision: None, entries: Vec::new(), truncated: false },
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
                    Ok(bytes) => {
                        let text = String::from_utf8_lossy(&bytes).into_owned();
                        journal(tx, step, &Read { store: "memory", id: "MEMORY".into(), path, bytes }, &commit)?;
                        Output::Index { revision, text: Some(text) }
                    }
                }
            }
            Source::Pressure => {
                let (entries, truncated) = read_entries(tx, step, &root, "pressure", args.kind.as_deref(), &commit)?;
                Output::Pressure { revision, entries, truncated }
            }
            Source::Tanha => {
                let (entries, truncated) = read_entries(tx, step, &root, "tanha", args.kind.as_deref(), &commit)?;
                Output::Tanha { revision, entries, truncated }
            }
        };
        complete(&output)
    })
}

pub(crate) const MEMORY_READ: LaneTool = LaneTool {
    name: "memory_read",
    description: "Read the user's memory, read-only: `index` (MEMORY.md), `pressure` (feedback records: decisions, learnings, mistakes; superseded ones marked) or `tanha` (adopted standards, contracts and taste). Optional `kind` filters entries. Every read is journaled with its revision. Refuses memory_pack_disabled unless the source's pack is enabled.",
    parameters: MEMORY_READ_SCHEMA,
    handler: memory_read,
};

const MEMORY_READ_SCHEMA: &str = r#"{"type":"object","properties":{"source":{"enum":["index","pressure","tanha"]},"kind":{"type":"string"}},"required":["source"],"additionalProperties":false}"#;

#[cfg(test)]
#[path = "memory_tests.rs"]
mod tests;
