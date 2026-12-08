//! Eval-mode model I/O capture (SYN-6433; `SIM_EVALREF_SIDE_AGENTS_V003.md` §1).
//!
//! With the profile field `trace.capture = "full"`, every step of every role stores the
//! exact request bytes the loop sends and the admitted receipt bytes it journals as
//! content-addressed blobs (`blobs`), referenced from `step_model_io`. Capture only
//! observes: it runs in the same transaction as the step fact it describes and never
//! alters the request, the receipt or the next action. A run's captured bytes are capped
//! (`TRACE_CAPTURE_SCENARIO_BYTES_MAX`); past the cap capture stops with one
//! `trace.capture_capped` fact and the run carries on.
use anyhow::Result;
use engine_core::limits::TRACE_CAPTURE_SCENARIO_BYTES_MAX;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::turn_steps::StepKey;

/// `model_io_capture.state`: whether a run still captures or reached its byte cap.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CaptureState {
    Capturing,
    Capped,
}

impl CaptureState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Capturing => "capturing",
            Self::Capped => "capped",
        }
    }
}

/// Migration step `model_io_v1`. SQLite cannot bind in DDL, so the CHECK renders typed states.
pub(crate) fn initialize(db: &Connection) -> Result<()> {
    let capturing = CaptureState::Capturing.as_str();
    let capped = CaptureState::Capped.as_str();
    db.execute_batch(&format!(
        "
CREATE TABLE IF NOT EXISTS step_model_io(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL CHECK(step >= 0),
    request_sha256 TEXT REFERENCES blobs(sha256),
    response_sha256 TEXT REFERENCES blobs(sha256),
    PRIMARY KEY(run,turn,step)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS model_io_capture(
    run TEXT PRIMARY KEY,
    bytes INTEGER NOT NULL CHECK(bytes >= 0),
    state TEXT NOT NULL CHECK(state IN ('{capturing}','{capped}'))
) WITHOUT ROWID;"
    ))?;
    Ok(())
}

/// The fact capture appends once when a run reaches its byte cap.
pub(crate) const CAPTURE_CAPPED: &str = "trace.capture_capped";

/// Profile `trace.capture`. Absent means `Off`.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum TraceCapture {
    #[default]
    Off,
    Full,
}

/// Profile `trace` section.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct TraceConfig {
    #[serde(default)]
    pub capture: TraceCapture,
}

/// Which side of a step a blob holds.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Body {
    Request,
    Response,
}

impl Body {
    const fn column(self) -> &'static str {
        match self {
            Self::Request => "request_sha256",
            Self::Response => "response_sha256",
        }
    }
}

/// What one capture call did.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Captured {
    /// The run's profile has `trace.capture = off` (or no `trace` section).
    Off,
    /// The body is linked; `charged` is zero when the run already held the same bytes.
    Stored { sha256: String, charged: u64 },
    /// The run is past its byte cap; nothing was stored.
    Capped,
}

#[derive(Serialize)]
struct CappedFact<'a> {
    turn: &'a str,
    step: u32,
    body: Body,
    used_bytes: u64,
    attempted_bytes: u64,
    max_bytes: u64,
}

/// The active profile's capture mode; a run with no profile yet captures nothing.
fn mode(tx: &Transaction<'_>, run: &str) -> Result<TraceCapture> {
    let raw: Option<String> = tx
        .query_row(
            "SELECT config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?;
    let Some(raw) = raw else { return Ok(TraceCapture::Off) };
    let profile = crate::role_migration::profile(&raw)
        .map_err(|error| anyhow::anyhow!("invalid_stored_profile service=runtime stage=model_io run={run} cause={error}"))?;
    Ok(profile.trace.map(|trace| trace.capture).unwrap_or_default())
}

/// Capture one step body under the shipped cap.
pub(crate) fn capture(
    tx: &Transaction<'_>,
    key: &StepKey<'_>,
    cause: i64,
    body: Body,
    bytes: &[u8],
) -> Result<Captured> {
    capture_capped_at(tx, key, cause, body, bytes, TRACE_CAPTURE_SCENARIO_BYTES_MAX)
}

pub(crate) fn capture_capped_at(
    tx: &Transaction<'_>,
    key: &StepKey<'_>,
    cause: i64,
    body: Body,
    bytes: &[u8],
    max_bytes: u64,
) -> Result<Captured> {
    if mode(tx, key.run)? == TraceCapture::Off {
        return Ok(Captured::Off);
    }
    let state: Option<(i64, String)> = tx
        .query_row(
            "SELECT bytes,state FROM model_io_capture WHERE run=?",
            [key.run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    if state.as_ref().is_some_and(|(_, state)| state == CaptureState::Capped.as_str()) {
        return Ok(Captured::Capped);
    }
    let used = u64::try_from(state.map_or(0, |(bytes, _)| bytes))?;
    let sha256 = format!("{:x}", Sha256::digest(bytes));
    let linked: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM run_blobs WHERE run=? AND sha256=?)",
        params![key.run, sha256],
        |row| row.get(0),
    )?;
    let charged = if linked { 0 } else { u64::try_from(bytes.len())? };
    if used.saturating_add(charged) > max_bytes {
        tx.execute(
            "INSERT INTO model_io_capture(run,bytes,state) VALUES(?1,?2,?3)
             ON CONFLICT(run) DO UPDATE SET state=?3",
            params![key.run, i64::try_from(used)?, CaptureState::Capped.as_str()],
        )?;
        append_explicit(
            tx,
            key.run,
            CAPTURE_CAPPED,
            cause,
            CappedFact { turn: key.turn, step: key.step, body, used_bytes: used, attempted_bytes: charged, max_bytes },
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(key.turn),
                subject: SubjectId::Turn(key.turn),
                turn: Some(key.turn),
                kind_version: 1,
            },
        )?;
        return Ok(Captured::Capped);
    }
    crate::blobs::put(tx, key.run, bytes)?;
    tx.execute(
        "INSERT INTO model_io_capture(run,bytes,state) VALUES(?1,?2,?3)
         ON CONFLICT(run) DO UPDATE SET bytes=excluded.bytes",
        params![key.run, i64::try_from(used + charged)?, CaptureState::Capturing.as_str()],
    )?;
    tx.execute(
        "INSERT INTO step_model_io(run,turn,step) VALUES(?,?,?) ON CONFLICT DO NOTHING",
        params![key.run, key.turn, key.step],
    )?;
    tx.execute(
        &format!("UPDATE step_model_io SET {}=? WHERE run=? AND turn=? AND step=?", body.column()),
        params![sha256, key.run, key.turn, key.step],
    )?;
    Ok(Captured::Stored { sha256, charged })
}

#[cfg(test)]
#[path = "model_io/tests.rs"]
mod tests;
