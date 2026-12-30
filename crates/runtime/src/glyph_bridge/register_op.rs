//! The daemon op `glyph.register {stream, path}` (SYN-6431): where a Glyph source enters a
//! run from Python (`source-feed glyph`, Hillclimb's Glyph journal, a research job's Glyph
//! directory), the plugin calls this op so the ticker starts following the file. Unknown
//! (unreadable or relative) paths and duplicate streams are refused typed.
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

use super::{MS_PER_SECOND, Registration};
use crate::domain_refusal::{DomainRefusalCode as Code, ValidationRefusal};
use crate::journal_reply::CommandReply;
use crate::wakes::job_source;
use engine_core::limits::{GLYPH_JOB_WINDOW_SECONDS, MONITOR_NAME_CHARS_MAX};

/// The wire body of `glyph.register`.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Request {
    pub(crate) stream: String,
    pub(crate) path: PathBuf,
}

#[derive(Serialize)]
struct Receipt<'a> {
    stream: &'a str,
    path: &'a str,
    seq: i64,
}

/// Register `request` in `run`; the next ticker pass follows it.
pub(crate) fn handle(db: &mut Connection, run: &str, request: &Request) -> Result<CommandReply> {
    let tx = db.transaction()?;
    let endpoint = validated(run, &request.stream, &request.path)?;
    // The same endpoint is a re-attach (`already_registered`, which a feed treats as followed);
    // another endpoint would silently leave the new producer unfollowed (`path_conflict`).
    match registered_endpoint(&tx, run, &request.stream)? {
        Some(existing) if same_endpoint(&existing, endpoint) => return Err(duplicate(run)),
        Some(_) => return Err(conflict(run)),
        None => (),
    }
    let seq = insert(&tx, run, &request.stream, &request.path, None)?;
    tx.commit()?;
    CommandReply::encoded(&Receipt { stream: &request.stream, path: endpoint, seq })
}

/// Follow a mounted producer's Glyph `path` as `stream` inside the mount's transaction. The
/// mount's own feed may already have registered the same endpoint; that is the same source.
/// The stream bound to any other endpoint refuses `glyph_source_path_conflict`.
pub(crate) fn follow_mounted(tx: &Transaction<'_>, run: &str, stream: &str, path: &Path) -> Result<()> {
    follow(tx, run, stream, path, None)
}

/// lane:scriptlaunch (SYN-6629): follow a launched script's Glyph `path` as its per-launch
/// `stream` with the launch's short metric window. A settle replayed on the lookup path finds
/// the same endpoint and is a no-op; another endpoint refuses `glyph_source_path_conflict`.
pub(crate) fn follow_launched(tx: &Transaction<'_>, run: &str, stream: &str, path: &Path, window_ms: u64) -> Result<()> {
    follow(tx, run, stream, path, Some(window_ms))
}

fn follow(tx: &Transaction<'_>, run: &str, stream: &str, path: &Path, window_ms: Option<u64>) -> Result<()> {
    let endpoint = validated(run, stream, path)?;
    match registered_endpoint(tx, run, stream)? {
        Some(existing) if same_endpoint(&existing, endpoint) => Ok(()),
        Some(_) => Err(conflict(run)),
        None => insert(tx, run, stream, path, window_ms).map(drop),
    }
}

/// One file system entry, whether or not either spelling passes through a symlink.
fn same_endpoint(existing: &str, endpoint: &str) -> bool {
    existing == endpoint
        || matches!((Path::new(existing).canonicalize(), Path::new(endpoint).canonicalize()), (Ok(a), Ok(b)) if a == b)
}

/// The checks every registration passes; the endpoint as UTF-8.
fn validated<'a>(run: &str, stream: &str, path: &'a Path) -> Result<&'a str> {
    if stream.is_empty() || stream.contains('/') || stream.chars().count() > MONITOR_NAME_CHARS_MAX {
        return Err(invalid(run, "glyph_stream_valid"));
    }
    if !path.is_absolute() {
        return Err(invalid(run, "glyph_path_absolute"));
    }
    if !path.exists() {
        return Err(invalid(run, "glyph_path_exists"));
    }
    path.to_str().ok_or_else(|| invalid(run, "glyph_path_utf8"))
}

fn registered_endpoint(tx: &Transaction<'_>, run: &str, stream: &str) -> Result<Option<String>> {
    Ok(tx
        .query_row("SELECT endpoint FROM glyph_sources WHERE run=? AND stream=?", params![run, stream], |r| r.get(0))
        .optional()?)
}

fn insert(tx: &Transaction<'_>, run: &str, stream: &str, path: &Path, window_ms: Option<u64>) -> Result<i64> {
    // A person watches how far a job is.
    let window_ms = window_ms.or_else(|| job_source::is_job(stream).then_some(GLYPH_JOB_WINDOW_SECONDS * MS_PER_SECOND));
    let registration =
        Registration { stream: stream.to_owned(), endpoint: path.to_path_buf(), window_ms, stall_ms: None };
    super::register(tx, run, &registration)
}

fn invalid(run: &str, requirement: &'static str) -> anyhow::Error {
    ValidationRefusal::required(Code::InvalidGlyphRegistration, Some(run), requirement).into()
}

fn conflict(run: &str) -> anyhow::Error {
    ValidationRefusal::required(Code::GlyphSourcePathConflict, Some(run), "glyph_stream_endpoint_unchanged").into()
}

fn duplicate(run: &str) -> anyhow::Error {
    ValidationRefusal::required(Code::GlyphSourceAlreadyRegistered, Some(run), "glyph_stream_unregistered").into()
}
