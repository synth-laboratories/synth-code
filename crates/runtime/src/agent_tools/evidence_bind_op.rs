//! The daemon op `hillclimb.evidence.bind {hillclimb_run, directory}` (SYN-6492): when Synth Code
//! attaches to or follows a Hillclimb run, the client binds that run's evidence directory so
//! `hillclimb_evidence` reads it. A later bind replaces the earlier one (a run switch), and the
//! journaled `hillclimb.evidence.bound` fact names the run it replaced.
use anyhow::Result;
use rusqlite::{Connection, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::path::{Path, PathBuf};

use super::evidence::{self, Scope};
use super::evidence_ref::valid_run;
use crate::domain_refusal::{DomainRefusalCode as Code, ValidationRefusal};
use crate::journal::append_explicit;
use crate::journal_reply::CommandReply;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

/// The journal kind of a binding.
pub(crate) const BOUND_KIND: &str = "hillclimb.evidence.bound";

/// The wire body of `hillclimb.evidence.bind`.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Request {
    pub(crate) hillclimb_run: String,
    pub(crate) directory: PathBuf,
}

/// What a bind did to the run's earlier binding.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Binding {
    /// No run was bound.
    New,
    /// The same run and directory were bound already; nothing changed.
    Unchanged,
    /// A different run or directory was bound and is replaced.
    Replaced,
}

#[derive(Serialize)]
struct Receipt<'a> {
    hillclimb_run: &'a str,
    directory: &'a str,
    binding: Binding,
    #[serde(skip_serializing_if = "Option::is_none")]
    seq: Option<i64>,
}

/// Bind `request` as `run`'s Hillclimb evidence scope.
pub(crate) fn handle(db: &mut Connection, run: &str, request: &Request) -> Result<CommandReply> {
    let tx = db.transaction()?;
    let directory = validated(run, request)?;
    let scope = Scope { hillclimb_run: request.hillclimb_run.clone(), directory: request.directory.clone() };
    let (binding, seq) = bind_journaled(&tx, run, &scope)?;
    tx.commit()?;
    CommandReply::encoded(&Receipt { hillclimb_run: &request.hillclimb_run, directory, binding, seq })
}

/// Upsert the scope and journal the change; an unchanged binding journals nothing.
fn bind_journaled(tx: &Transaction<'_>, run: &str, scope: &Scope) -> Result<(Binding, Option<i64>)> {
    let previous = evidence::scope(tx, run)?;
    let binding = match &previous {
        None => Binding::New,
        Some(existing) if existing == scope => return Ok((Binding::Unchanged, None)),
        Some(_) => Binding::Replaced,
    };
    evidence::bind(tx, run, scope)?;
    let cause: i64 = tx.query_row("SELECT COALESCE(max(seq),0) FROM events WHERE run=?", [run], |r| r.get(0))?;
    let seq = append_explicit(
        tx,
        run,
        BOUND_KIND,
        cause,
        json!({
            "hillclimb_run": scope.hillclimb_run,
            "directory": scope.directory.to_str(),
            "replaced": previous.map(|existing| existing.hillclimb_run),
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("hillclimb_evidence"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok((binding, Some(seq)))
}

/// The run id must be one a ref can carry; the directory absolute, existing and UTF-8.
fn validated<'a>(run: &str, request: &'a Request) -> Result<&'a str> {
    if !valid_run(&request.hillclimb_run) {
        return Err(invalid(run, "hillclimb_run_valid"));
    }
    let directory: &Path = &request.directory;
    if !directory.is_absolute() {
        return Err(invalid(run, "evidence_directory_absolute"));
    }
    if !directory.is_dir() {
        return Err(invalid(run, "evidence_directory_exists"));
    }
    directory.to_str().ok_or_else(|| invalid(run, "evidence_directory_utf8"))
}

fn invalid(run: &str, requirement: &'static str) -> anyhow::Error {
    ValidationRefusal::required(Code::InvalidEvidenceBinding, Some(run), requirement).into()
}
