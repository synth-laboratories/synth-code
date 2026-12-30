//! The context documents of a stepped turn (SYN-6435 context docs, SYN-6432 inclusion).
//!
//! Which document a role reads is profile data: `[temper.roles.<role>] context_doc` and, for a
//! side agent, `playbook` in `synth-code.toml` (the copy beside the journal wins per
//! key; the shipped copy fills the rest). Rust holds only the mechanism: resolve, record, render.
//!
//! **Resolution order** for a relative doc path: the bound workspace target first (an owner can
//! revise a doc for one workspace; read from disk at turn start, so a revision applies to the next
//! turn, and opened like every other project file, [`crate::project_file`]), then the runtime's shipped pack ([`super::shipped_docs`]): the bodies compiled into the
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
use engine_core::limits::ROLE_DOCUMENT_BYTES_MAX;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::domain_refusal::DomainRefusalCode;
use crate::playbooks::{JournalPlaybooks, PlaybookRefusal, PlaybookSource, ReadAt};
use crate::profile_agents::PromptSource;
use crate::project_file::{self, ProjectFileRefusal};
use crate::project_file_notice;
use crate::step_loop::StepRole;
use crate::turn_context::agents_md::{self, SessionAgents};
use crate::turn_context::memory_index::{self, MemoryRead, SessionIndex};
use crate::turn_context::research_record::{self, SessionBrief};
use crate::turn_context::security_md;
#[cfg(test)]
use crate::step_loop::{SIDE_STEP_INSTRUCTIONS, STEP_INSTRUCTIONS};

/// Migration step `context_v1` (lane:context): the docs each stepped turn used.
pub(crate) const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS turn_context_docs(
    run TEXT NOT NULL, turn TEXT NOT NULL, ord INTEGER NOT NULL, kind TEXT NOT NULL,
    role TEXT NOT NULL, path TEXT, origin TEXT, sha256 TEXT, state TEXT NOT NULL,
    PRIMARY KEY(run,turn,ord));
CREATE INDEX IF NOT EXISTS turn_context_docs_kind_role_path ON turn_context_docs(kind,role,path);";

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
    /// Cross-session Advisor research-record brief, fixed at session start when `memory` is active (SYN-6638).
    ResearchRecord,
    /// A project `AGENTS.md` (workspace dir or an ancestor), core turns only, fixed at session
    /// start (SYN-6628).
    AgentsMd,
    /// A `SECURITY.md` of the person or the project, every role, read again each turn (SUB-1538).
    SecurityMd,
    /// The compact index of shipped guides ([`crate::guides::index`]), core turns only (SYN-6628).
    GuideIndex,
    /// A guide `read_guide` returned in full as a tool result; recorded `read`, never re-rendered
    /// into instructions (SYN-6628).
    Guide,
}

impl DocKind {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::RoleDoc => "role_doc",
            Self::Playbook => "playbook",
            Self::MemoryIndex => "memory_index",
            Self::ResearchRecord => "research_record",
            Self::AgentsMd => "agents_md",
            Self::SecurityMd => "security_md",
            Self::GuideIndex => "guide_index",
            Self::Guide => "guide",
        }
    }

    fn from_storage(raw: &str) -> Result<Self> {
        match raw {
            "role_doc" => Ok(Self::RoleDoc),
            "playbook" => Ok(Self::Playbook),
            "memory_index" => Ok(Self::MemoryIndex),
            "research_record" => Ok(Self::ResearchRecord),
            "agents_md" => Ok(Self::AgentsMd),
            "security_md" => Ok(Self::SecurityMd),
            "guide_index" => Ok(Self::GuideIndex),
            "guide" => Ok(Self::Guide),
            other => anyhow::bail!("turn_context_doc_kind_invalid: {other}"),
        }
    }
}

/// The `origin` column of a `memory_index` doc: the memory folder, not a doc root.
const MEMORY_ORIGIN: &str = "memory";
/// The `origin` column of a `guide_index` or `guide` doc: compiled into the runtime.
pub(crate) const PACK_ORIGIN: &str = "pack";

/// Where a resolved doc was read from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum DocOrigin {
    Workspace,
    Pack,
    /// A journal document revision (`agent.playbook`).
    Journal { revision: i64 },
    /// The agent's own profile entry (`prompt.inline`).
    Profile,
}

impl DocOrigin {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Workspace => "workspace",
            Self::Pack => "pack",
            Self::Journal { .. } => "journal",
            Self::Profile => "profile",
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

/// Why a found file could not be carried into the turn.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ReadFailure {
    /// A project file that was refused, unreadable or not text.
    ProjectFile(ProjectFileRefusal),
    /// A `SECURITY.md` that was refused, too large, unreadable or not text.
    SecurityFile(ProjectFileRefusal),
    /// The research-record store or file path was rejected as a symlink (SYN-6638).
    ResearchRecordSymlinkRejected,
    /// The research-record JSONL log or index failed strict schema/digest checks (SYN-6638).
    ResearchRecordCorrupt,
    /// The research-record store failed permission, ownership, lock, or I/O checks (SYN-6638).
    ResearchRecordUnreadable,
}

impl ReadFailure {
    const fn as_str(self) -> &'static str {
        match self {
            Self::ProjectFile(ProjectFileRefusal::Unreadable) => "agents_md_unreadable",
            Self::ProjectFile(ProjectFileRefusal::NotUtf8) => "agents_md_not_utf8",
            Self::ProjectFile(refusal) | Self::SecurityFile(refusal) => refusal.as_str(),
            Self::ResearchRecordSymlinkRejected => "research_record_symlink_rejected",
            Self::ResearchRecordCorrupt => "research_record_corrupt",
            Self::ResearchRecordUnreadable => "research_record_unreadable",
        }
    }
}

/// `turn_context_docs.state`: the doc was used, or the code of its absence.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum DocState {
    Used,
    /// Used, but only the first bytes up to the kind's cap (an `AGENTS.md` over 32 KiB).
    Truncated,
    /// Delivered once as a tool result (`read_guide`): shown in `/context`, never rendered into
    /// instructions, so its tokens count once, under the conversation.
    Read,
    Missing(MissingReason),
    /// Found but not carried: the turn proceeds without it, and `/context` shows the code.
    Failed(ReadFailure),
}

impl DocState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Used => "used",
            Self::Truncated => "truncated",
            Self::Read => "read",
            Self::Missing(reason) => reason.as_str(),
            Self::Failed(failure) => failure.as_str(),
        }
    }
}

/// One doc lookup: found with its body, or a named absence.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum DocLookup {
    Found { path: String, origin: DocOrigin, body: String },
    Missing { path: Option<String>, reason: MissingReason },
}

impl DocLookup {
    pub(crate) fn path(&self) -> Option<&str> {
        match self {
            Self::Found { path, .. } => Some(path),
            Self::Missing { path, .. } => path.as_deref(),
        }
    }
}

/// A lookup, and why the workspace's own copy was not the one used.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct DocAnswer {
    pub(crate) lookup: DocLookup,
    pub(crate) refused: Option<ProjectFileRefusal>,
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
    /// `context_doc_missing`. A workspace copy that cannot be used is named in `refused` beside
    /// the shipped document, never a silent absence.
    pub(crate) fn lookup(&self, path: Option<&str>) -> DocAnswer {
        let Some(path) = path.filter(|path| !path.trim().is_empty()) else {
            let lookup = DocLookup::Missing { path: None, reason: MissingReason::NotConfigured };
            return DocAnswer { lookup, refused: None };
        };
        let refused = match self.workspace_text(path) {
            Ok(Some(body)) => {
                let lookup = DocLookup::Found { path: path.to_owned(), origin: DocOrigin::Workspace, body };
                return DocAnswer { lookup, refused: None };
            }
            Ok(None) => None,
            Err(refusal) => Some(refusal),
        };
        let lookup = match super::shipped_docs::body(path) {
            Some(body) => DocLookup::Found { path: path.to_owned(), origin: DocOrigin::Pack, body: body.to_owned() },
            None => DocLookup::Missing { path: Some(path.to_owned()), reason: MissingReason::NotFound },
        };
        DocAnswer { lookup, refused }
    }

    fn workspace_text(&self, path: &str) -> Result<Option<String>, ProjectFileRefusal> {
        let path = Path::new(path);
        // The person's own settings may name a file elsewhere; it belongs to the folder it is in.
        let (folder, name) = match (path.is_absolute(), path.parent(), path.file_name(), &self.workspace) {
            (true, Some(folder), Some(name), _) => (folder, Path::new(name)),
            (false, _, _, Some(workspace)) => (workspace.as_path(), path),
            _ => return Ok(None),
        };
        project_file::read_text(folder, name, ROLE_DOCUMENT_BYTES_MAX)
    }
}

/// The seed of `agent`'s playbook: its `[temper.roles.<agent>] playbook` path, resolved through
/// the doc roots (bound workspace target, then the runtime's pack), never the process cwd.
pub(crate) fn playbook_seed(db: &Connection, agent: &str) -> Result<DocAnswer> {
    let settings = RoleTables::of(db)?.settings(agent);
    Ok(DocRoots::of(db)?.lookup(settings.playbook.as_deref()))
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

/// The prompt a profile entry carries inline, for a side agent that names no document. Such an
/// agent has no `[temper.roles.<agent>]` table, so this is the only place its purpose is written.
fn inline_prompt(tx: &Transaction, run: &str, actor: &str) -> Result<Option<DocLookup>> {
    let entry = crate::profile_agents::store::active(tx, run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == actor));
    Ok(match entry.map(|entry| entry.prompt) {
        Some(PromptSource::Inline { text }) => {
            Some(DocLookup::Found { path: format!("profile.agents/{actor}"), origin: DocOrigin::Profile, body: text })
        }
        Some(PromptSource::Document { .. }) | None => None,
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
    /// Why the workspace's own copy was not used.
    pub(crate) refused: Option<ProjectFileRefusal>,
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
    let DocAnswer { lookup, refused } = roots.lookup(settings.context_doc.as_deref());
    let mut docs = vec![ResolvedDoc { kind: DocKind::RoleDoc, role: key.to_owned(), lookup, refused }];
    if role == StepRole::Side {
        docs.push(ResolvedDoc {
            kind: DocKind::Playbook,
            role: key.to_owned(),
            lookup: match inline_prompt(tx, at.run, actor)? {
                Some(prompt) => prompt,
                None => playbook_doc(tx, at, key, settings.playbook.as_deref(), playbooks)?,
            },
            refused: None,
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
    // The checkpoint already contains the complete consented context. In
    // particular, do not implicitly read the research record or memory index.
    if crate::side_angel::owns_turn(tx, run, turn)? || crate::side_angel::manager::owns_turn(tx, run, turn)? {
        return Ok(None);
    }
    // Nothing of the Mac but the package is in the context of a session in a box.
    if crate::agent_box::session::boxed(tx, run)? {
        return Ok(None);
    }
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
    let reader = project_file_notice::Reader { run, turn: Some(turn), cause };
    for (ord, doc) in docs.iter().enumerate() {
        if let (Some(refusal), Some(path)) = (doc.refused, doc.lookup.path()) {
            project_file_notice::record(tx, reader, path, refusal)?;
        }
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
    let mut ord = docs.len() as i64;
    // SUB-1538: every role reads them; the lines that stay on this Mac are not in what is recorded.
    for file in security_md::read(tx, run)? {
        let path = file.path.display().to_string();
        let (sha, state) = match &file.read {
            Ok(split) => (Some(crate::blobs::put(tx, run, split.shared.as_bytes())?.sha256), DocState::Used),
            Err(refusal) => {
                project_file_notice::record(tx, reader, &agents_md::owner_path(&file.path), *refusal)?;
                (None, DocState::Failed(ReadFailure::SecurityFile(*refusal)))
            }
        };
        tx.execute(
            "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,?)",
            params![run, turn, ord, DocKind::SecurityMd.as_str(), docs[0].role, path, file.author.as_str(), sha, state.as_str()],
        )?;
        ord += 1;
    }
    if role == StepRole::Side {
        if docs.first().is_some_and(|doc| doc.role == "advisor") {
            if record_research_record(tx, run, turn, ord)? {
                ord += 1;
            }
            return record_advisor_memory_index(tx, run, turn, ord);
        }
        return Ok(None);
    }
    if role != StepRole::Core {
        return Ok(None);
    }
    let mut insert = |kind: DocKind, path: &str, origin: &str, sha: Option<&str>, state: &str| {
        let row = tx.execute(
            "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,?)",
            params![run, turn, ord, kind.as_str(), "core", path, origin, sha, state],
        );
        ord += 1;
        row
    };
    // SYN-6628: the project's AGENTS.md files, after the role doc, outermost first.
    match agents_md::session_agents(tx, run)? {
        SessionAgents::Recorded(files) => {
            for file in files {
                insert(DocKind::AgentsMd, &file.path, &file.origin, file.sha256.as_deref(), &file.state)?;
            }
        }
        SessionAgents::Read(files) => {
            for file in files {
                let sha = match file.body() {
                    Some(body) => Some(crate::blobs::put(tx, run, body.as_bytes())?.sha256),
                    None => None,
                };
                insert(DocKind::AgentsMd, &file.path, &file.origin, sha.as_deref(), file.state().as_str())?;
                if let Some(refusal) = file.refusal() {
                    project_file_notice::record(tx, reader, &file.origin, refusal)?;
                }
            }
        }
    }
    let used = DocState::Used.as_str();
    let memory = match memory_index::session_index(tx, run)? {
        SessionIndex::Absent => None,
        SessionIndex::Recorded { path, sha256 } => {
            insert(DocKind::MemoryIndex, &path, MEMORY_ORIGIN, Some(&sha256), used)?;
            None
        }
        SessionIndex::Read(index) => {
            let blob = crate::blobs::put(tx, run, index.body.as_bytes())?;
            insert(DocKind::MemoryIndex, &index.path, MEMORY_ORIGIN, Some(&blob.sha256), used)?;
            Some(MemoryRead::of_index(index.path, index.commit, blob.sha256))
        }
    };
    // SYN-6628: the shipped guide index, last, so the model reads what `read_guide` offers
    // and which packs that are off the request may call for.
    let index = crate::blobs::put(tx, run, crate::guides::index(&crate::pack_offer::offerable(tx, run)?).as_bytes())?;
    insert(DocKind::GuideIndex, crate::guides::INDEX_PATH, PACK_ORIGIN, Some(&index.sha256), used)?;
    Ok(memory)
}

/// Record that `read_guide` delivered `guide` to turn `turn` of `run` as a tool result: one
/// `guide` row in state `read` per (turn, path), after the turn's other docs. The body goes to
/// `blobs` so `/context` reports its bytes; `instructions` never renders it.
pub(crate) fn record_guide_read(
    tx: &Transaction,
    run: &str,
    turn: &str,
    role: &str,
    guide: &crate::guides::Guide,
) -> Result<()> {
    let read: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_context_docs WHERE run=?1 AND turn=?2 AND kind=?3 AND path=?4)",
        params![run, turn, DocKind::Guide.as_str(), guide.path],
        |row| row.get(0),
    )?;
    if read {
        return Ok(());
    }
    let blob = crate::blobs::put(tx, run, guide.body.as_bytes())?;
    tx.execute(
        "INSERT INTO turn_context_docs
         SELECT ?1,?2,COALESCE(MAX(ord)+1,0),?3,?4,?5,?6,?7,?8 FROM turn_context_docs WHERE run=?1 AND turn=?2",
        params![
            run,
            turn,
            DocKind::Guide.as_str(),
            role,
            guide.path,
            PACK_ORIGIN,
            blob.sha256,
            DocState::Read.as_str()
        ],
    )?;
    Ok(())
}

/// A recorded `context.docs` fact of a turn.
#[cfg(test)]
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
#[cfg(test)]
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

/// The turn's instructions: the role preamble, then each recorded doc body in order (a
/// `truncated` doc renders the part it recorded). An `AGENTS.md` body opens with a heading naming
/// its file. A turn with no record (started before `context_v1`) gets the preamble alone.
pub(crate) fn instructions(db: &Connection, run: &str, turn: &str, role: StepRole) -> Result<String> {
    if role == StepRole::Side && crate::side_angel::manager::owns_turn(db, run, turn)? {
        return crate::side_angel::manager::instructions(db, run);
    }
    if role == StepRole::Side && crate::side_angel::owns_turn(db, run, turn)? {
        return Ok(crate::side_angel::REVIEW_INSTRUCTIONS.to_owned());
    }
    if let Some(text) = crate::agent_box::session::instructions(db, run)? {
        return Ok(text);
    }
    let mut text = role.instructions().to_owned();
    let mut statement = db.prepare(
        "SELECT d.kind,d.role,d.path,b.body,d.origin FROM turn_context_docs d JOIN blobs b ON b.sha256=d.sha256
         WHERE d.run=?1 AND d.turn=?2 AND d.state IN (?3,?4) ORDER BY d.ord",
    )?;
    let rendered = params![run, turn, DocState::Used.as_str(), DocState::Truncated.as_str()];
    let rows = statement.query_map(rendered, |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?, row.get::<_, Vec<u8>>(3)?, row.get::<_, Option<String>>(4)?))
    })?;
    for row in rows {
        let (kind, role, path, body, origin) = row?;
        let mut body = String::from_utf8(body).context("turn_context_doc_utf8")?;
        let kind = DocKind::from_storage(&kind)?;
        if kind == DocKind::SecurityMd {
            if body.trim().is_empty() {
                continue;
            }
            body = security_md::render(security_md::Author::from_storage(origin.as_deref()), &body);
        }
        let tag = kind.as_str();
        let heading = match kind {
            DocKind::AgentsMd => format!("Project instructions (AGENTS.md at {path}):\n"),
            DocKind::RoleDoc
            | DocKind::Playbook
            | DocKind::MemoryIndex
            | DocKind::ResearchRecord
            | DocKind::SecurityMd
            | DocKind::GuideIndex
            | DocKind::Guide => {
                String::new()
            }
        };
        text.push_str(&format!("\n\n<{tag} role=\"{role}\" path=\"{path}\">\n{heading}{}\n</{tag}>", body.trim_end()));
    }
    Ok(text)
}

fn record_research_record(tx: &Transaction, run: &str, turn: &str, ord: i64) -> Result<bool> {
    let enabled = match crate::agent_tools::memory::memory_enabled(tx, run) {
        Ok(enabled) => enabled,
        Err(error) => {
            let state = DocState::Failed(ReadFailure::ResearchRecordUnreadable).as_str();
            eprintln!("research_record_brief_skipped run={run} code={state} detail={error}");
            tx.execute(
                "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,?)",
                params![run, turn, ord, DocKind::ResearchRecord.as_str(), "advisor", Option::<&str>::None, MEMORY_ORIGIN, Option::<&str>::None, state],
            )?;
            return Ok(true);
        }
    };
    if !enabled {
        return Ok(false);
    }
    let (path, sha, state) = match research_record::session_brief(tx, run)? {
        SessionBrief::Absent => return Ok(false),
        SessionBrief::Recorded { path, sha256, state } => (path, sha256, state),
        SessionBrief::Read { path, body } => {
            let blob = crate::blobs::put(tx, run, body.as_bytes())?;
            (Some(path), Some(blob.sha256), DocState::Used.as_str().to_owned())
        }
        SessionBrief::Failed { path, failure, code, detail } => {
            let state = DocState::Failed(failure).as_str().to_owned();
            let shown_path = path.as_deref().unwrap_or("<unresolved>");
            eprintln!("research_record_brief_skipped run={run} code={code} path={shown_path} detail={detail}");
            (path, None, state)
        }
    };
    tx.execute(
        "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,?)",
        params![run, turn, ord, DocKind::ResearchRecord.as_str(), "advisor", path, MEMORY_ORIGIN, sha, state],
    )?;
    Ok(true)
}

fn record_advisor_memory_index(tx: &Transaction, run: &str, turn: &str, ord: i64) -> Result<Option<MemoryRead>> {
    if !matches!(crate::agent_tools::memory::memory_enabled(tx, run), Ok(true)) {
        return Ok(None);
    }
    let used = DocState::Used.as_str();
    match memory_index::advisor_session_index(tx, run)? {
        SessionIndex::Absent => Ok(None),
        SessionIndex::Recorded { path, sha256 } => {
            tx.execute(
                "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,?)",
                params![run, turn, ord, DocKind::MemoryIndex.as_str(), "advisor", path, MEMORY_ORIGIN, sha256, used],
            )?;
            Ok(None)
        }
        SessionIndex::Read(index) => {
            let blob = crate::blobs::put(tx, run, index.body.as_bytes())?;
            tx.execute(
                "INSERT INTO turn_context_docs VALUES(?,?,?,?,?,?,?,?,?)",
                params![run, turn, ord, DocKind::MemoryIndex.as_str(), "advisor", index.path, MEMORY_ORIGIN, blob.sha256, used],
            )?;
            Ok(Some(MemoryRead::of_index(index.path, index.commit, blob.sha256)))
        }
    }
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod project_file_tests;

#[cfg(test)]
mod security_md_tests;
