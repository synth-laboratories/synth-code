//! The daemon op `memory.read.record` (SYN-6247 Memory v0.1): a pack (Pressure, Tanha, research
//! logs) that read a memory entry for a turn reports it here, and the run journals one
//! `memory.read.recorded` fact with the entry's store, id, scope, path, memory commit and body
//! sha256. The request is closed (`deny_unknown_fields`) and validated; an unknown run is refused
//! `unknown_run` before dispatch, any malformed field `invalid_memory_read`.
use std::path::PathBuf;

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};

use crate::domain_refusal::{DomainRefusalCode as Code, ValidationRefusal};
use crate::journal::append_explicit;
use crate::journal_reply::CommandReply;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::turn_context::memory_index::{MEMORY_READ_KIND, memory_root};

const SLUG_CHARS_MAX: usize = 128;
const COMMIT_HEX: [usize; 2] = [40, 64];
const SHA256_HEX: usize = 64;

/// Where the entry resolved from; mirrors Python `synth_code.memory.Scope`.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum MemoryScope {
    User,
    CheckedIn,
    Project,
}

/// The wire body of `memory.read.record`.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Request {
    /// The plugin that read it (`pressure`, `tanha`, `research`); the fact's actor.
    pub(crate) plugin: String,
    pub(crate) store: String,
    pub(crate) id: String,
    pub(crate) scope: MemoryScope,
    pub(crate) path: PathBuf,
    /// The memory repo commit of the entry; absent only for checked-in entries.
    pub(crate) commit: Option<String>,
    pub(crate) sha256: String,
    /// The turn the read fed, when there is one.
    pub(crate) turn: Option<String>,
}

#[derive(Serialize)]
struct Fact<'a> {
    plugin: &'a str,
    store: &'a str,
    id: &'a str,
    scope: MemoryScope,
    path: &'a str,
    commit: &'a str,
    sha256: &'a str,
}

#[derive(Serialize)]
struct Receipt {
    seq: i64,
}

fn slug(value: &str) -> bool {
    let mut chars = value.chars();
    chars.next().is_some_and(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
        && value.len() <= SLUG_CHARS_MAX
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | '-' | '.' | '/'))
        && !value.contains("..")
}

fn lower_hex(value: &str, lengths: &[usize]) -> bool {
    lengths.contains(&value.len()) && value.chars().all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c))
}

fn invalid(run: &str, requirement: &'static str) -> anyhow::Error {
    ValidationRefusal::required(Code::InvalidMemoryRead, Some(run), requirement).into()
}

/// Validate `request` and journal it in `run`; returns the fact's seq.
pub(crate) fn handle(db: &mut Connection, run: &str, request: &Request) -> Result<CommandReply> {
    let check = |ok: bool, requirement| if ok { Ok(()) } else { Err(invalid(run, requirement)) };
    check(slug(&request.plugin) && !request.plugin.contains('/'), "memory_read_plugin_slug")?;
    check(slug(&request.store) && !request.store.contains('/'), "memory_read_store_slug")?;
    check(slug(&request.id), "memory_read_id_slug")?;
    check(request.path.is_absolute(), "memory_read_path_absolute")?;
    let path = request.path.to_str().ok_or_else(|| invalid(run, "memory_read_path_utf8"))?;
    match (request.scope, request.commit.as_deref()) {
        (MemoryScope::CheckedIn, None) => {}
        (MemoryScope::CheckedIn, Some(_)) => return Err(invalid(run, "memory_read_checked_in_has_no_commit")),
        (_, Some(commit)) => check(lower_hex(commit, &COMMIT_HEX), "memory_read_commit_hex")?,
        (_, None) => return Err(invalid(run, "memory_read_commit_present")),
    }
    check(lower_hex(&request.sha256, &[SHA256_HEX]), "memory_read_sha256_hex")?;
    let tx = db.transaction()?;
    if let Some(turn) = &request.turn {
        let exists: bool =
            tx.query_row("SELECT EXISTS(SELECT 1 FROM turns WHERE run=? AND id=?)", params![run, turn], |r| r.get(0))?;
        check(exists, "memory_read_turn_exists")?;
    }
    let cause: i64 = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [run], |r| r.get(0))?;
    let fact = Fact {
        plugin: &request.plugin,
        store: &request.store,
        id: &request.id,
        scope: request.scope,
        path,
        commit: request.commit.as_deref().unwrap_or_default(),
        sha256: &request.sha256,
    };
    let seq = append_explicit(
        &tx,
        run,
        MEMORY_READ_KIND,
        cause,
        &fact,
        FactMetadata {
            actor: ActorRef::Plugin(&request.plugin),
            cause: request.turn.as_deref().map_or(CauseRef::System("memory_read"), CauseRef::Turn),
            subject: SubjectId::Run(run),
            turn: request.turn.as_deref(),
            kind_version: 1,
        },
    )?;
    if request.scope == MemoryScope::User && let Some(root) = memory_root() {
        let workspace: Option<String> =
            tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
        let projects = crate::memory_origin::projects_of(&root, workspace.as_deref(), &request.sha256);
        crate::read_projects::note(&tx, run, projects)?;
    }
    tx.commit()?;
    CommandReply::encoded(&Receipt { seq })
}
