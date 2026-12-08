//! The context documents of a stepped turn (SYN-6435 context docs, SYN-6432 inclusion).
//!
//! Which document a role reads is profile data: `[temper.roles.<role>] context_doc` and, for a
//! side agent, `playbook` in `synth-code.toml` (the workspace copy beside the journal wins per
//! key; the shipped copy fills the rest). Rust holds only the mechanism: resolve, record, render.
//!
//! **Resolution order** for a relative doc path: the bound workspace target first (an owner can
//! revise a doc for one workspace; read from disk at turn start, so a revision applies to the next
//! turn), then the runtime's shipped pack ([`super::shipped_docs`]): the bodies compiled into the
//! runtime, so an installed runtime never reads the build checkout (SYN-6435).
//!
//! **Revisions.** `step_turn_started` records each doc the turn used (role, path, origin, content
//! sha256, body in `blobs`) in `turn_context_docs` (migration `context_v1`). A doc that resolves
//! nowhere is recorded as the named absence `context_doc_missing`; it fails the turn only when the
//! profile sets `context_doc_required`. A side agent's playbook is the current journal revision
//! of its `agent.playbook` document ([`crate::playbooks::PlaybookSource`]), seeded on first use
//! from its configured `playbook` path through the same roots; the turn records that revision
//! in `turn_context_playbooks` (migration `playbook2_v1`). The request builder renders the *recorded* bodies, so a
//! parked turn rebuilt after restart sends byte-identical requests even if the file changed.
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::domain_refusal::DomainRefusalCode;
use crate::playbooks::{JournalPlaybooks, PlaybookRefusal, PlaybookSource, ReadAt};
use crate::step_loop::StepRole;
use crate::turn_context::memory_index::{self, MemoryRead, SessionIndex};
#[cfg(test)]
use crate::step_loop::{SIDE_STEP_INSTRUCTIONS, STEP_INSTRUCTIONS};

/// Migration step `context_v1` (lane:context): the docs each stepped turn used.
pub(crate) const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS turn_context_docs(
    run TEXT NOT NULL, turn TEXT NOT NULL, ord INTEGER NOT NULL, kind TEXT NOT NULL,
    role TEXT NOT NULL, path TEXT, origin TEXT, sha256 TEXT, state TEXT NOT NULL,
    PRIMARY KEY(run,turn,ord));";

/// Migration step `playbook2_v1` (lane:playbook2): the playbook revision a turn used.
pub(crate) const PLAYBOOK_SCHEMA: &str = "CREATE TABLE IF NOT EXISTS turn_context_playbooks(
    run TEXT NOT NULL, turn TEXT NOT NULL, agent TEXT NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(run,turn));";

const SHIPPED_POLICY: &str = include_str!("../../synth-code.toml");

/// What a context document is to the turn.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum DocKind {
    /// The role's ambient-runtime and responsibilities doc (`context_doc`).
    RoleDoc,
    /// A side agent's living heuristics doc (`playbook`).
    Playbook,
    /// The Memory v0.1 index (`MEMORY.md`), core turns only, fixed at session start (SYN-6247).
    MemoryIndex,
}

impl DocKind {
    const fn as_str(self) -> &'static str {
        match self {
            Self::RoleDoc => "role_doc",
            Self::Playbook => "playbook",
            Self::MemoryIndex => "memory_index",
        }
    }

    fn from_storage(raw: &str) -> Result<Self> {
        match raw {
            "role_doc" => Ok(Self::RoleDoc),
            "playbook" => Ok(Self::Playbook),
            "memory_index" => Ok(Self::MemoryIndex),
            other => anyhow::bail!("turn_context_doc_kind_invalid: {other}"),
        }
    }
}

/// The `origin` column of a `memory_index` doc: the memory folder, not a doc root.
const MEMORY_ORIGIN: &str = "memory";

/// Where a resolved doc was read from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum DocOrigin {
    Workspace,
    Pack,
    /// A journal document revision (`agent.playbook`).
    Journal { revision: i64 },
}

impl DocOrigin {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Workspace => "workspace",
            Self::Pack => "pack",
            Self::Journal { .. } => "journal",
        }
    }
}

/// Why a doc is absent from the turn.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum MissingReason {
    /// The role has no such key in `[temper.roles.<role>]`.
    NotConfigured,
    /// The configured path resolves in no root.
    NotFound,
    /// The actor has a playbook setting but is no agent of the applied set.
    AgentUnknown,
}

impl MissingReason {
    const fn as_str(self) -> &'static str {
        match self {
            Self::NotConfigured => "context_doc_not_configured",
            Self::NotFound => "context_doc_missing",
            Self::AgentUnknown => "playbook_agent_unknown",
        }
    }
}

/// `turn_context_docs.state`: the doc was used, or the code of its absence.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum DocState {
    Used,
    Missing(MissingReason),
}

impl DocState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Used => "used",
            Self::Missing(reason) => reason.as_str(),
        }
    }
}

/// One doc lookup: found with its body, or a named absence.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum DocLookup {
    Found { path: String, origin: DocOrigin, body: String },
    Missing { path: Option<String>, reason: MissingReason },
}

/// The roots a relative doc path resolves against: the bound workspace target on disk, then the
/// shipped pack compiled into the runtime.
pub(crate) struct DocRoots {
    workspace: Option<PathBuf>,
}

impl DocRoots {
    /// Workspace target (when bound), then the shipped pack.
    pub(crate) fn of(db: &Connection) -> Result<Self> {
        let target: Option<String> =
            db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
        Ok(Self { workspace: target.map(PathBuf::from) })
    }

    /// The workspace copy of `path`, else the shipped one, else the named absence
    /// `context_doc_missing`. Only a missing workspace file falls through; any other read
    /// failure (permissions, invalid UTF-8) is an error, never a silent absence.
    pub(crate) fn lookup(&self, path: Option<&str>) -> Result<DocLookup> {
        let Some(path) = path.filter(|path| !path.trim().is_empty()) else {
            return Ok(DocLookup::Missing { path: None, reason: MissingReason::NotConfigured });
        };
        if let Some(root) = &self.workspace {
            let file = root.join(path);
            match std::fs::read_to_string(&file) {
                Ok(body) => return Ok(DocLookup::Found { path: path.to_owned(), origin: DocOrigin::Workspace, body }),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                Err(error) => return Err(error).with_context(|| format!("context_doc_unreadable: {}", file.display())),
            }
        }
        Ok(match super::shipped_docs::body(path) {
            Some(body) => DocLookup::Found { path: path.to_owned(), origin: DocOrigin::Pack, body: body.to_owned() },
            None => DocLookup::Missing { path: Some(path.to_owned()), reason: MissingReason::NotFound },
        })
    }
}

/// The seed of `agent`'s playbook: its `[temper.roles.<agent>] playbook` path, resolved through
/// the doc roots (bound workspace target, then the runtime's pack), never the process cwd.
pub(crate) fn playbook_seed(db: &Connection, agent: &str) -> Result<DocLookup> {
    let settings = RoleTables::of(db)?.settings(agent);
    DocRoots::of(db)?.lookup(settings.playbook.as_deref())
}

/// The current playbook revision of side agent `agent` as a doc lookup.
fn playbook_doc(
    tx: &Transaction,
    at: ReadAt<'_>,
    agent: &str,
    configured: Option<&str>,
    playbooks: &dyn PlaybookSource,
) -> Result<DocLookup> {
    if configured.is_none_or(|path| path.trim().is_empty()) {
        return Ok(DocLookup::Missing { path: None, reason: MissingReason::NotConfigured });
    }
    let path = Some(crate::playbooks::store::document_id(agent));
    Ok(match playbooks.current(tx, at, agent)? {
        Ok(playbook) => DocLookup::Found {
            path: crate::playbooks::store::document_id(agent),
            origin: DocOrigin::Journal { revision: playbook.revision },
            body: playbook.body,
        },
        Err(PlaybookRefusal::AgentUnknown) => DocLookup::Missing { path, reason: MissingReason::AgentUnknown },
        Err(PlaybookRefusal::SeedMissing) => DocLookup::Missing { path, reason: MissingReason::NotFound },
        Err(other) => anyhow::bail!("playbook_read_refused agent={agent}: {other}"),
    })
}

#[derive(Deserialize)]
struct Policy {
    temper: Temper,
}

#[derive(Deserialize)]
struct Temper {
    #[serde(default)]
    roles: BTreeMap<String, RoleDocs>,
}

/// The doc keys of `[temper.roles.<role>]`; other keys belong to other readers.
#[derive(Deserialize, Default, Clone)]
struct RoleDocs {
    context_doc: Option<String>,
    playbook: Option<String>,
    context_doc_required: Option<bool>,
    /// Stepped actors that read this role's docs under another name (profile data, e.g. the
    /// legacy `side` actor of a paired-grade Advisor turn). An exact role table wins.
    actors: Option<Vec<String>>,
}

impl RoleDocs {
    /// `self` per key, `fallback` for the keys `self` leaves out.
    fn or(self, fallback: Self) -> Self {
        Self {
            context_doc: self.context_doc.or(fallback.context_doc),
            playbook: self.playbook.or(fallback.playbook),
            context_doc_required: self.context_doc_required.or(fallback.context_doc_required),
            actors: self.actors.or(fallback.actors),
        }
    }
}

/// The shipped and workspace (`synth-code.toml` beside the journal) role tables.
struct RoleTables {
    shipped: BTreeMap<String, RoleDocs>,
    workspace: BTreeMap<String, RoleDocs>,
}

impl RoleTables {
    fn of(db: &Connection) -> Result<Self> {
        let shipped: Policy = toml::from_str(SHIPPED_POLICY).context("invalid_context_doc_policy")?;
        let file = db.path().and_then(|p| Path::new(p).parent()).map(|dir| dir.join("synth-code.toml"));
        let workspace = match file.map(std::fs::read_to_string) {
            Some(Ok(raw)) => toml::from_str::<Policy>(&raw).context("invalid_context_doc_policy")?.temper.roles,
            Some(Err(error)) if error.kind() == std::io::ErrorKind::NotFound => BTreeMap::new(),
            Some(Err(error)) => return Err(error.into()),
            None => BTreeMap::new(),
        };
        Ok(Self { shipped: shipped.temper.roles, workspace })
    }

    /// The effective settings of role table `name`: workspace per key, shipped for the rest.
    fn settings(&self, name: &str) -> RoleDocs {
        let workspace = self.workspace.get(name).cloned().unwrap_or_default();
        workspace.or(self.shipped.get(name).cloned().unwrap_or_default())
    }

    /// The role table `actor` reads: its own table when one exists, else the first role whose
    /// effective `actors` names it, else `actor` itself (which records a named absence).
    fn table_of<'a>(&'a self, actor: &'a str) -> &'a str {
        if self.workspace.contains_key(actor) || self.shipped.contains_key(actor) {
            return actor;
        }
        self.shipped
            .keys()
            .chain(self.workspace.keys())
            .find(|name| self.settings(name).actors.is_some_and(|actors| actors.iter().any(|a| a == actor)))
            .map_or(actor, String::as_str)
    }
}

/// The `[temper.roles.<key>]` a stepped actor reads: core, every delegate as `subagent`, and a
/// side agent under its own profile name.
pub(crate) fn role_key(role: StepRole, actor: &str) -> &str {
    match role {
        StepRole::Core => "core",
        StepRole::Delegate => "subagent",
        StepRole::Side => actor,
    }
}

/// One doc the turn resolved, as recorded.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ResolvedDoc {
    pub(crate) kind: DocKind,
    pub(crate) role: String,
    pub(crate) lookup: DocLookup,
}

/// The typed context documents of a turn of `actor` stepped as `role`.
pub(crate) fn resolve(
    tx: &Transaction,
    at: ReadAt<'_>,
    role: StepRole,
    actor: &str,
    playbooks: &dyn PlaybookSource,
) -> Result<Vec<ResolvedDoc>> {
    let tables = RoleTables::of(tx)?;
    let key = tables.table_of(role_key(role, actor));
    let settings = tables.settings(key);
    let roots = DocRoots::of(tx)?;
    let mut docs = vec![ResolvedDoc {
        kind: DocKind::RoleDoc,
        role: key.to_owned(),
        lookup: roots.lookup(settings.context_doc.as_deref())?,
    }];
    if role == StepRole::Side {
        docs.push(ResolvedDoc {
            kind: DocKind::Playbook,
            role: key.to_owned(),
            lookup: playbook_doc(tx, at, key, settings.playbook.as_deref(), playbooks)?,
        });
    }
    let required = settings.context_doc_required.unwrap_or(false);
    if required && matches!(docs[0].lookup, DocLookup::Missing { .. }) {
        return Err(DomainRefusalCode::ContextDocMissing.required(None, "context_doc_required").into());
    }
    Ok(docs)
}

/// Record the docs of turn `turn` once (a restarted turn keeps its first record). Returns the
/// memory read to journal when this turn is the run's first to read `MEMORY.md`.
pub(crate) fn record(tx: &Transaction, run: &str, turn: &str) -> Result<Option<MemoryRead>> {
    let recorded: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_context_docs WHERE run=? AND turn=?)",
        params![run, turn],
        |row| row.get(0),
    )?;
    if recorded {
        return Ok(None);
    }
    let (actor, cause): (String, i64) = tx
        .query_row("SELECT role,cause FROM turns WHERE run=? AND id=?", params![run, turn], |row| {
            Ok((row.get(0)?, row.get(1)?))
        })
        .with_context(|| format!("turn_context_missing_turn: {run}/{turn}"))?;
    let role = crate::step_surface::run_step_role(tx, run, &actor)?;
    let at = ReadAt { run, cause, turn: Some(turn) };
    let docs = resolve(tx, at, role, &actor, &JournalPlaybooks)?;
    for (ord, doc) in docs.iter().enumerate() {
        let (path, origin, sha, state) = match &doc.lookup {
            DocLookup::Found { path, origin, body } => {
                if let DocOrigin::Journal { revision } = origin {
                    tx.execute(
                        "INSERT INTO turn_context_playbooks VALUES(?,?,?,?)",
                        params![run, turn, doc.role, revision],
                    )?;
                }
                let blob = crate::blobs::put(tx, run, body.as_bytes())?;
                (Some(path.as_str()), Some(origin.as_str()), Some(blob.sha256), DocState::Used)
            }
            DocLookup::Missing { path, reason } => (path.as_deref(), None, None, DocState::Missing(*reason)),
        };
        tx.execute(
            "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,?)",
            params![run, turn, ord as i64, doc.kind.as_str(), doc.role, path, origin, sha, state.as_str()],
        )?;
    }
    if role != StepRole::Core {
        return Ok(None);
    }
    let insert = |path: &str, sha: &str| {
        tx.execute(
            "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,'used')",
            params![run, turn, docs.len() as i64, DocKind::MemoryIndex.as_str(), "core", path, MEMORY_ORIGIN, sha],
        )
    };
    Ok(match memory_index::session_index(tx, run)? {
        SessionIndex::Absent => None,
        SessionIndex::Recorded { path, sha256 } => {
            insert(&path, &sha256)?;
            None
        }
        SessionIndex::Read(index) => {
            let blob = crate::blobs::put(tx, run, index.body.as_bytes())?;
            insert(&index.path, &blob.sha256)?;
            Some(MemoryRead::of_index(index.path, index.commit, blob.sha256))
        }
    })
}

/// A recorded `context.docs` fact of a turn.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct RecordedDoc {
    pub(crate) kind: DocKind,
    pub(crate) role: String,
    pub(crate) path: Option<String>,
    pub(crate) sha256: Option<String>,
    /// `used`, or the absence code (`context_doc_missing`, `context_doc_not_configured`).
    pub(crate) state: String,
    /// The `agent.playbook` revision a playbook doc used; `None` for files and absences.
    pub(crate) revision: Option<i64>,
}

/// The recorded docs of a turn, in context order.
pub(crate) fn recorded(db: &Connection, run: &str, turn: &str) -> Result<Vec<RecordedDoc>> {
    let mut statement = db.prepare(
        "SELECT d.kind,d.role,d.path,d.sha256,d.state,p.revision FROM turn_context_docs d
         LEFT JOIN turn_context_playbooks p ON p.run=d.run AND p.turn=d.turn AND d.kind='playbook' AND d.state=?3
         WHERE d.run=?1 AND d.turn=?2 ORDER BY d.ord",
    )?;
    let rows = statement.query_map(params![run, turn, DocState::Used.as_str()], |row| {
        Ok((row.get::<_, String>(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?))
    })?;
    rows.map(|row| {
        let (kind, role, path, sha256, state, revision) = row?;
        Ok(RecordedDoc { kind: DocKind::from_storage(&kind)?, role, path, sha256, state, revision })
    })
    .collect()
}

/// The turn's instructions: the role preamble, then each recorded doc body in order.
/// A turn with no record (started before `context_v1`) gets the preamble alone.
pub(crate) fn instructions(db: &Connection, run: &str, turn: &str, role: StepRole) -> Result<String> {
    let mut text = role.instructions().to_owned();
    let mut statement = db.prepare(
        "SELECT d.kind,d.role,d.path,b.body FROM turn_context_docs d JOIN blobs b ON b.sha256=d.sha256
         WHERE d.run=?1 AND d.turn=?2 AND d.state=?3 ORDER BY d.ord",
    )?;
    let rows = statement.query_map(params![run, turn, DocState::Used.as_str()], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?, row.get::<_, Vec<u8>>(3)?))
    })?;
    for row in rows {
        let (kind, role, path, body) = row?;
        let body = String::from_utf8(body).context("turn_context_doc_utf8")?;
        let tag = DocKind::from_storage(&kind)?.as_str();
        text.push_str(&format!("\n\n<{tag} role=\"{role}\" path=\"{path}\">\n{}\n</{tag}>", body.trim_end()));
    }
    Ok(text)
}

#[cfg(test)]
mod tests;
