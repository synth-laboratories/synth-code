//! SYN-6713: Core's read-only `command_result` reads back what one `command_run` job left.
//!
//! `job` is the operation id the started receipt named. Its stream (`command_run::stream_id`)
//! resolves through the bridge registration the settle wrote (`glyph_sources`), never a path the
//! model names; the effect root beside the Glyph directory must hold the launcher's `job.json` for
//! the same operation. The reply carries the state (running, done, failed, timeout, cancelled, in_doubt),
//! exit status, signal and duration from `exit.json`, bounded stdout and stderr tails or one
//! output page from `offset`, and the regular files under the card's
//! write paths created or changed during the job, with exact size and sha256
//! from the supervisor’s retained terminal record. Every returned log byte passes [`redact`]: a command job carries
//! no credentials by name, so known secret shapes (provider keys, tokens, JWTs, private keys,
//! `*_KEY=`/`*TOKEN=`-style assignments) are masked by pattern before Core sees them.
//! The full log stays in the job root (`<state>/research-effects/<operation>/output.log`).
//! External research jobs publish through their registered source and use separate result custody.
use std::{
    io::{self, BufRead, BufReader, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
};

use anyhow::Result;
use engine_core::limits::SCRIPT_RESULT_TAIL_BYTES;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::{
    command_run::STREAM_PREFIX,
    effect_refusal::EffectRefusal,
    script_result::{read_head, read_tail},
    secret_shapes::issued_key,
    tool_registry::{ToolDispatch, ToolRefusalCode, complete, refused_with},
};

pub(crate) mod comparison;
mod recovery;
use recovery::{Output, RecoveryHint};

pub(crate) const TOOL: &str = "command_result";
pub(crate) const DESCRIPTION: &str = "Read the result of a command_run job in this run, by the operation ID or stream of its started receipt. Use it only when the launch omitted a result, after a wake or for missing pages. Returns state (running, done, failed, timeout, cancelled or in_doubt), exit_status, signal, duration_ms, redacted stdout and stderr tails, a recovery_hint for some failures, and a manifest of files under the approved write paths (path, bytes, sha256; files.status says if it is incomplete). For a log page pass stream (null for the default) and offset (0, then next_offset); output holds the page. A running job returns partial state. External research jobs report through their source facts.";
pub(crate) const SCHEMA: &str = r#"{"type":"object","properties":{"job":{"type":"string","description":"The job operation ID or stream from a command_run started receipt in this run."},"offset":{"type":["integer","null"],"minimum":0},"stream":{"enum":["stdout","stderr",null]}},"required":["job","offset","stream"],"additionalProperties":false}"#;

const STAGE: &str = "result";
const RESULT_SCOPE: &str = "command_result reads command_run jobs in this run. External research job results are reported in their registered source facts.";
const JOB_SCHEMA: &str = "synth-code.command-job.v1";
const JOB_BYTES_MAX: u64 = 1_048_576;
const EXIT_RECORD: &str = "exit.json";
/// One output page; a page ends at the last line break inside it when there is one.
pub(crate) const PAGE_BYTES: usize = 65_536;
const REDACTED: &str = "[redacted]";
// Match the existing 64 MiB per-file sandbox limit. Decline a raw view if a legacy
// log is larger, since scanning a prefix for redaction must be bounded.
const LOG_BYTES_MAX: u64 = 64 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    job: String,
    offset: Option<u64>,
    stream: Option<Stream>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Stream {
    Stdout,
    Stderr,
    #[serde(skip_deserializing)]
    Combined,
}

impl Stream {
    fn log(self) -> &'static str {
        match self {
            Self::Stdout => "stdout.log",
            Self::Stderr => "stderr.log",
            Self::Combined => "output.log",
        }
    }

    fn label(self) -> &'static str {
        match self {
            Self::Stdout => "stdout",
            Self::Stderr => "stderr",
            Self::Combined => "combined",
        }
    }
}

/// The launcher's `job.json`: only the fields this reader needs.
#[derive(Deserialize)]
struct Job {
    schema: String,
    operation: String,
    cwd: Option<PathBuf>,
    #[serde(default)]
    writes: Vec<PathBuf>,
    /// Absent on a job an earlier launcher started.
    started_ms: Option<i64>,
}

/// How the supervisor says its command ended (python/synth_code/command_supervisor.py).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Ending {
    Exited,
    Signaled,
    Timeout,
    Cancelled,
    OutputTooLarge,
    /// The host could not start it, so nothing ran.
    NotStarted,
}

#[derive(Deserialize)]
struct Exit {
    ending: Ending,
    status: Option<i64>,
    code: Option<String>,
    duration_ms: u64,
    file_manifest: Option<Value>,
    /// Absent on a job an earlier supervisor ended.
    ended_ms: Option<i64>,
}

/// What a job's records say about it. A job that has not ended is running.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum JobState {
    Running,
    Done,
    Failed,
    Timeout,
    Cancelled,
    /// Its supervisor and command are gone and neither recorded how it ended.
    InDoubt,
}

impl JobState {
    /// The states a settled result can report for an ended job, as `command_result` writes them.
    pub(crate) const ENDED: [Self; 5] = [Self::Done, Self::Failed, Self::Timeout, Self::Cancelled, Self::InDoubt];
}

impl Exit {
    fn state(&self) -> JobState {
        match (self.ending, self.status) {
            (Ending::Exited, Some(0)) => JobState::Done,
            (Ending::Timeout, _) => JobState::Timeout,
            (Ending::Cancelled, _) => JobState::Cancelled,
            (Ending::Exited | Ending::Signaled | Ending::OutputTooLarge | Ending::NotStarted, _) => JobState::Failed,
        }
    }

    fn ended(&self) -> Ended {
        let state = self.state();
        let reason = match (state, &self.code, self.status) {
            (JobState::Done, _, _) => None,
            (_, Some(code), _) => Some(code.clone()),
            (_, None, Some(status)) => Some(format!("command_exit_{status}")),
            (_, None, None) => Some("command_exit_not_recorded".to_owned()),
        };
        Ended { state, reason }
    }
}

/// How an ended job ended, for the parts of the runtime that act on it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Ended {
    pub(crate) state: JobState,
    /// Why, unless it succeeded: `command_exit_3`, `command_timeout`, `command_signal_9`.
    pub(crate) reason: Option<String>,
}

/// What can still arrive on a command job's stream.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum Channel {
    /// Its supervisor or its command is alive, or nothing proves that they are not.
    Open,
    /// Both are gone, and the exit record says how the command ended.
    Closed { ended: Ended, status: Option<i64>, duration_ms: u64 },
    /// Both are gone, and nothing says how the command ended.
    Lost(Doubt),
}

/// Whether a job's command could have acted at some moment, by this host's clock.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Liveness {
    Possible,
    /// Before it started, or after its last possible end.
    Gone,
    /// An earlier launcher or supervisor left no time to compare with.
    NotRecorded,
}

/// How a job ended, and when at the latest.
enum End {
    NotYet,
    /// `by_ms` is absent when an earlier supervisor recorded no time and the bridge has not yet
    /// read the terminal row.
    Recorded { exit: Exit, by_ms: Option<i64> },
    /// The bridge found the supervisor and the command gone, and nothing says how it ended.
    InDoubt { by_ms: i64, doubt: Doubt },
}

/// Why nothing says how an ended command ended.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Doubt {
    /// Its supervisor was killed and recorded no exit.
    WorkerLost,
    /// Its supervisor recorded an exit, and the record cannot be read.
    ExitUnreadable,
}

impl Doubt {
    pub(crate) const fn code(self) -> &'static str {
        match self {
            Self::WorkerLost => "command_worker_lost",
            Self::ExitUnreadable => "command_exit_unreadable",
        }
    }

    const fn hint(self) -> RecoveryHint {
        match self {
            Self::WorkerLost => RecoveryHint::CommandWorkerLost {
                message: "The process that supervised this command stopped without recording an exit, and the command is no longer running. What it changed is unknown. Inspect its declared paths before running it again.",
            },
            Self::ExitUnreadable => RecoveryHint::CommandExitUnreadable {
                message: "The command is no longer running, and the record of how it ended cannot be read. What it changed is unknown. Inspect its declared paths before running it again.",
            },
        }
    }
}

/// What a job's exit record holds now. The supervisor writes it whole, once.
enum Receipt {
    Absent,
    /// It is there and is no exit record: no later read will differ.
    Malformed,
    /// The host refused to read it, which may pass.
    Unavailable,
    Read(Exit),
}

/// One of a run's command jobs: its effect root, the launcher's record and its ending.
pub(crate) struct CommandJob {
    root: PathBuf,
    record: Job,
    end: End,
}

impl CommandJob {
    pub(crate) fn root(&self) -> &Path {
        &self.root
    }

    pub(crate) fn operation(&self) -> &str {
        &self.record.operation
    }

    pub(crate) fn can_write(&self) -> bool {
        !self.record.writes.is_empty()
    }

    pub(crate) fn state(&self) -> JobState {
        match &self.end {
            End::NotYet => JobState::Running,
            End::Recorded { exit, .. } => exit.state(),
            End::InDoubt { .. } => JobState::InDoubt,
        }
    }

    /// Either bound alone can rule a moment out; only both together can admit it.
    pub(crate) fn liveness(&self, at_ms: i64) -> Liveness {
        let ended_before = match self.end {
            End::NotYet => Some(false),
            End::Recorded { by_ms, .. } => by_ms.map(|by_ms| by_ms < at_ms),
            End::InDoubt { by_ms, .. } => Some(by_ms < at_ms),
        };
        let started_after = self.record.started_ms.map(|started_ms| at_ms < started_ms);
        match (started_after, ended_before) {
            (Some(true), _) | (_, Some(true)) => Liveness::Gone,
            (Some(false), Some(false)) => Liveness::Possible,
            (None, _) | (_, None) => Liveness::NotRecorded,
        }
    }

    /// How it ended; `None` while nothing says that it did.
    pub(crate) fn ended(&self) -> Option<Ended> {
        match &self.end {
            End::NotYet => None,
            End::Recorded { exit, .. } => Some(exit.ended()),
            End::InDoubt { doubt, .. } => Some(Ended { state: JobState::InDoubt, reason: Some(doubt.code().to_owned()) }),
        }
    }

    fn exit(&self) -> Option<&Exit> {
        match &self.end {
            End::Recorded { exit, .. } => Some(exit),
            End::NotYet | End::InDoubt { .. } => None,
        }
    }

    fn ending(&self) -> Value {
        match self.end {
            End::NotYet | End::Recorded { .. } => ending(self.exit()),
            End::InDoubt { doubt, .. } => json!({"state": self.state(), "exit_status": null, "signal": null,
                "duration_ms": null, "ending": doubt.code()}),
        }
    }

    fn files(&self) -> Value {
        match self.end {
            End::NotYet | End::Recorded { .. } => files(self.exit()),
            End::InDoubt { doubt, .. } => json!({"status": "unavailable", "reason": doubt.code(), "files": [], "omitted": null}),
        }
    }

    /// `stderr` and `stdout` are the redacted tails that go into the result.
    fn recovery_hint(&self, tx: &Transaction<'_>, stderr: &Value, stdout: &Value) -> Result<Option<RecoveryHint>> {
        if let End::InDoubt { doubt, .. } = self.end {
            return Ok(Some(doubt.hint()));
        }
        // The launcher resolved the writable paths, so compare them with the resolved root.
        let workspace = crate::monitors::store::bound_workspace(tx)?.and_then(|root| root.canonicalize().ok());
        let output = Output { stderr: stderr["text"].as_str(), stdout: stdout["text"].as_str() };
        Ok(recovery::hint(&self.record, self.exit(), &output, workspace.as_deref()))
    }
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum ManifestStatus {
    Complete,
    Incomplete,
}

#[derive(Deserialize, Serialize)]
struct FileManifest {
    status: ManifestStatus,
    reason: Option<String>,
    files: Vec<ManifestFile>,
    omitted: Option<usize>,
}

#[derive(Deserialize, Serialize)]
struct ManifestFile {
    path: String,
    bytes: u64,
    sha256: String,
}

fn files(exit: Option<&Exit>) -> Value {
    if let Some(manifest) = exit
        .and_then(|record| record.file_manifest.as_ref())
        .and_then(|manifest| FileManifest::deserialize(manifest).ok())
    {
        return json!(manifest);
    }
    let reason = if exit.is_none() { "job_running" } else { "manifest_unavailable" };
    json!({"status": "unavailable", "reason": reason, "files": [], "omitted": null})
}

fn refusal(code: ToolRefusalCode, name: &str, cause: String) -> ToolDispatch {
    refused_with(code, EffectRefusal { code: name.to_owned(), stage: STAGE.to_owned(), cause })
}

/// The job `job` names (operation id or stream), or why it is not one of this run's command jobs.
pub(crate) fn command_job(db: &Connection, run: &str, job: &str) -> Result<Result<CommandJob, &'static str>> {
    if job.len() < engine_core::limits::COMMAND_STREAM_PREFIX_CHARS
        || !job.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        return Ok(Err("job_id_invalid"));
    }
    // The started receipt names the job and its `stream`; both find the job (the Craftax
    // rehearsal's Core passed `command-b94d16539446` and was refused `no_job`).
    let stream = if job.starts_with(STREAM_PREFIX) {
        job.to_owned()
    } else {
        crate::command_run::stream_id_for_job(job)
    };
    let endpoint: Option<String> = db
        .query_row("SELECT endpoint FROM glyph_sources WHERE run=? AND stream=?", params![run, stream], |r| r.get(0))
        .optional()?;
    let Some(endpoint) = endpoint else { return Ok(Err("no_job")) };
    let glyph = PathBuf::from(endpoint);
    let Some(root) = glyph.parent().filter(|_| glyph.file_name().is_some_and(|name| name == "glyph")) else {
        return Ok(Err("not_a_command_job"));
    };
    let effects = crate::research_actions::state_directory(db)?.join("research-effects");
    let inside = matches!(
        (root.parent().map(Path::canonicalize), effects.canonicalize()),
        (Some(Ok(parent)), Ok(effects)) if parent == effects
    );
    if !inside {
        return Ok(Err("not_a_command_job"));
    }
    let Ok(bytes) = read_head(&root.join("job.json"), JOB_BYTES_MAX) else { return Ok(Err("not_a_command_job")) };
    let Ok(record) = serde_json::from_slice::<Job>(&bytes) else { return Ok(Err("job_record_invalid")) };
    let named = record.operation == job
        || record.operation.get(..engine_core::limits::COMMAND_STREAM_PREFIX_CHARS)
            .is_some_and(|prefix| job.strip_prefix(STREAM_PREFIX) == Some(prefix));
    if record.schema != JOB_SCHEMA || !named {
        return Ok(Err("job_record_invalid"));
    }
    let closed = crate::glyph_bridge::closed(db, run, &stream)?;
    let end = match (read_exit(root), closed) {
        (Receipt::Read(exit), closed) => {
            End::Recorded { by_ms: exit.ended_ms.or(closed.map(|closed| closed.seen_ms)), exit }
        }
        (Receipt::Absent, Some(closed)) if closed.in_doubt => {
            End::InDoubt { by_ms: closed.seen_ms, doubt: Doubt::WorkerLost }
        }
        (Receipt::Malformed | Receipt::Unavailable, Some(closed)) if closed.in_doubt => {
            End::InDoubt { by_ms: closed.seen_ms, doubt: Doubt::ExitUnreadable }
        }
        (Receipt::Absent | Receipt::Malformed | Receipt::Unavailable, _) => End::NotYet,
    };
    Ok(Ok(CommandJob { root: root.to_path_buf(), record, end }))
}

/// Whether anything can still write to `stream`, and how its command ended when nothing can.
pub(crate) fn channel(db: &Connection, run: &str, stream: &str) -> Result<Channel> {
    if !crate::command_run::is_job_stream(stream) {
        return Ok(Channel::Open);
    }
    let Ok(job) = command_job(db, run, stream)? else { return Ok(Channel::Open) };
    if crate::command_custody::of(&job.root)? != crate::command_custody::Custody::Released {
        return Ok(Channel::Open);
    }
    // A supervisor publishes its exit record before it lets go of its lease, so read it after.
    Ok(match read_exit(&job.root) {
        Receipt::Read(exit) => {
            Channel::Closed { ended: exit.ended(), status: exit.status, duration_ms: exit.duration_ms }
        }
        Receipt::Absent => Channel::Lost(Doubt::WorkerLost),
        Receipt::Malformed => Channel::Lost(Doubt::ExitUnreadable),
        Receipt::Unavailable => Channel::Open,
    })
}

/// Every command job the run launched, or why a launched job's record cannot be read.
pub(crate) fn command_jobs(db: &Connection, run: &str) -> Result<Vec<Result<CommandJob, &'static str>>> {
    let streams = db
        .prepare("SELECT stream FROM glyph_sources WHERE run=? ORDER BY stream")?
        .query_map([run], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    streams.iter().filter(|stream| crate::command_run::is_job_stream(stream))
        .map(|stream| command_job(db, run, stream)).collect()
}

fn read_exit(root: &Path) -> Receipt {
    match read_head(&root.join(EXIT_RECORD), JOB_BYTES_MAX) {
        Ok(bytes) => serde_json::from_slice(&bytes).map_or(Receipt::Malformed, Receipt::Read),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Receipt::Absent,
        Err(_) => Receipt::Unavailable,
    }
}

fn selected_stream(root: &Path, stream: Option<Stream>) -> Stream {
    stream.unwrap_or_else(|| {
        if root.join(Stream::Stdout.log()).is_file() {
            Stream::Stdout
        } else {
            Stream::Combined
        }
    })
}

fn log_final(exit: Option<&Exit>) -> bool {
    exit.is_some_and(|exit| exit.ending == Ending::Exited)
}

/// Owner-only read routing checks the owner channel before calling this.
pub(crate) fn owner_log(
    db: &Connection,
    run: &str,
    job: &str,
    stream: Option<Stream>,
    offset: u64,
) -> Result<Value> {
    let found = match command_job(db, run, job)? {
        Ok(found) => found,
        Err(cause) => {
            return Ok(json!({"job":job, "reason": cause, "text":null}));
        }
    };
    let stream = selected_stream(&found.root, stream);
    let mut output = page(&found.root.join(stream.log()), offset, log_final(found.exit()));
    output["job"] = json!(job);
    output["stream"] = json!(stream.label());
    Ok(output)
}

/// A grade may cite only a command that completed successfully in this run.
pub(crate) fn check_measurement_job(
    tx: &Transaction<'_>,
    run: &str,
    job: &str,
) -> Result<Result<(), &'static str>> {
    let found = match command_job(tx, run, job)? {
        Ok(found) => found,
        Err(cause) => return Ok(Err(cause)),
    };
    Ok(match found.state() {
        JobState::Done => Ok(()),
        JobState::Running => Err("job_exit_unavailable"),
        JobState::Failed | JobState::Timeout | JobState::Cancelled => Err("job_did_not_succeed"),
        JobState::InDoubt => Err("job_ended_in_doubt"),
    })
}

/// `state`, plus exit status, signal and duration, from `exit.json` (absent: running).
fn ending(exit: Option<&Exit>) -> Value {
    let Some(exit) = exit else {
        return json!({"state": JobState::Running, "exit_status": null, "signal": null, "duration_ms": null, "ending": null});
    };
    let signal = match (exit.ending, exit.status) {
        (Ending::Signaled, Some(status)) => json!(-status),
        _ => Value::Null,
    };
    json!({"state": exit.state(), "exit_status": exit.status, "signal": signal, "duration_ms": exit.duration_ms,
           "ending": exit.code.clone().unwrap_or_else(|| "completed".to_owned())})
}

/// Names whose `NAME=value` / `NAME: value` assignment is masked.
fn secret_name(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    ["KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL"].iter().any(|word| upper.contains(word))
}

fn token_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.' | b'/' | b'+' | b'=')
}

/// One line with secret-shaped tokens, `Bearer` credentials and secret assignments masked.
fn redact_line(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut mask_next = false;
    let mut rest = line;
    while !rest.is_empty() {
        let gap = rest.bytes().position(token_byte).unwrap_or(rest.len());
        let separator = &rest[..gap];
        out.push_str(separator);
        if mask_next && !separator.trim().is_empty() && !separator.trim().chars().all(|c| c == ':' || c == '=') {
            mask_next = false;
        }
        rest = &rest[gap..];
        let end = rest.bytes().position(|b| !token_byte(b)).unwrap_or(rest.len());
        let token = &rest[..end];
        rest = &rest[end..];
        if token.is_empty() {
            continue;
        }
        if mask_next {
            out.push_str(REDACTED);
            mask_next = false;
        } else if let Some((name, value)) = token.split_once('=').filter(|(name, _)| secret_name(name)) {
            out.push_str(name);
            out.push('=');
            if value.is_empty() {
                mask_next = true;
            } else {
                out.push_str(REDACTED);
            }
        } else if issued_key(token) || token.split(['/', '=']).any(issued_key) {
            out.push_str(REDACTED);
        } else {
            out.push_str(token);
            let after = rest.trim_start_matches(' ');
            mask_next = token.eq_ignore_ascii_case("bearer") || (secret_name(token) && after.starts_with(':'));
        }
    }
    out
}

fn redact_window(text: &str, mut in_key: bool) -> String {
    let mut out = Vec::new();
    for line in text.split('\n') {
        if line.contains("-----BEGIN") && line.contains("PRIVATE KEY") {
            in_key = true;
        }
        if in_key {
            if line.contains("-----END") {
                in_key = false;
                out.push(REDACTED.to_owned());
            }
            continue;
        }
        let line = crate::secret_shapes::redact(line, REDACTED);
        out.push(redact_line(&crate::secret_fields::redact(&line, REDACTED)));
    }
    if in_key {
        out.push(REDACTED.to_owned());
    }
    out.join("\n")
}

/// A complete output starts outside any multiline secret.
pub(crate) fn redact(text: &str) -> String {
    redact_window(text, false)
}

/// A complete-line offset can be inside a multiline secret. Read its bounded
/// prefix to recover the redaction state before revealing any bytes.
fn redaction_at(path: &Path, offset: u64) -> io::Result<bool> {
    let file = std::fs::File::open(path)?;
    if file.metadata()?.len() > LOG_BYTES_MAX {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "log exceeds redaction limit"));
    }
    let mut prefix = BufReader::new(file).take(offset);
    let mut in_key = false;
    let mut line = Vec::new();
    while prefix.limit() > 0 {
        line.clear();
        if (&mut prefix).take(PAGE_BYTES as u64 + 1).read_until(b'\n', &mut line)? == 0
            || line.len() > PAGE_BYTES
            || line.last() != Some(&b'\n')
        {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "log offset has no complete line boundary"));
        }
        if line.contains(&b'-') {
            let line = String::from_utf8_lossy(&line);
            if line.contains("-----BEGIN") && line.contains("PRIVATE KEY") {
                in_key = true;
            }
            if in_key && line.contains("-----END") {
                in_key = false;
            }
        }
    }
    Ok(in_key)
}

fn tail(path: &Path, finished: bool) -> Value {
    let Ok((window, length)) = read_tail(path, SCRIPT_RESULT_TAIL_BYTES as u64) else {
        return json!({"text": null, "bytes": 0, "truncated": false});
    };
    // Start at a line boundary so a secret is never cut at the window's left edge.
    let start = if length > window.len() as u64 {
        window.iter().position(|b| *b == b'\n').map_or(window.len(), |n| n + 1)
    } else {
        0
    };
    let offset = length - (window.len() - start) as u64;
    let Ok(in_key) = redaction_at(path, offset) else {
        return json!({"text": null, "bytes": length, "truncated": true, "reason": "redaction_unavailable"});
    };
    let visible = &window[start..];
    let cut = if finished {
        visible.len()
    } else {
        visible.iter().rposition(|b| *b == b'\n').map_or(0, |n| n + 1)
    };
    json!({"text": redact_window(&String::from_utf8_lossy(&visible[..cut]), in_key), "bytes": length,
           "truncated": length > cut as u64})
}

/// The page of the log at `offset`: ends at its last line break when one exists, so pages
/// tile the log with no gap or overlap and a secret on one line is never split across pages.
pub(crate) fn page(path: &Path, offset: u64, finished: bool) -> Value {
    let Ok(mut file) = std::fs::File::open(path) else { return json!({"text": null, "offset": offset, "next_offset": null, "bytes": 0}) };
    let length = file.metadata().map_or(0, |m| m.len());
    if offset > length {
        return json!({"text": "", "offset": offset, "next_offset": null, "bytes": length});
    }
    let mut window = Vec::new();
    let Ok(in_key) = redaction_at(path, offset) else {
        return json!({"text": null, "offset": offset, "next_offset": null, "bytes": length, "reason": "redaction_unavailable"});
    };
    if file.seek(SeekFrom::Start(offset)).is_err()
        || file.take((PAGE_BYTES as u64).min(length - offset)).read_to_end(&mut window).is_err()
    {
        return json!({"text": null, "offset": offset, "next_offset": null, "bytes": length});
    }
    let full = window.len() == PAGE_BYTES && offset + (window.len() as u64) < length;
    let cut = if full {
        let Some(last_newline) = window.iter().rposition(|b| *b == b'\n') else {
            return json!({"text": null, "offset": offset, "next_offset": null, "bytes": length, "reason": "redaction_unavailable"});
        };
        last_newline + 1
    } else if finished {
        window.len()
    } else {
        window.iter().rposition(|b| *b == b'\n').map_or(0, |n| n + 1)
    };
    let next = offset + cut as u64;
    json!({"text": redact_window(&String::from_utf8_lossy(&window[..cut]), in_key), "offset": offset,
           "next_offset": if full && next < length { json!(next) } else { Value::Null }, "bytes": length})
}

/// Only the model-facing settled call is enriched. The immutable launch receipt
/// remains valid for reconciliation, and replay reads the original settled output.
pub(crate) fn inline(tx: &Transaction<'_>, run: &str, cause: i64, started: &serde_json::value::RawValue) -> Result<String> {
    let mut receipt: Value = serde_json::from_str(started.get())?;
    let job = receipt["job"].as_str().ok_or_else(|| anyhow::anyhow!("missing command job"))?;
    // A job whose record cannot be read keeps its plain receipt; `command_result` names the cause.
    if let Ok(found) = command_job(tx, run, job)?
        && let Some(result) = ended_result(tx, run, cause, &found)?
    {
        receipt["result"] = result;
    }
    Ok(crate::tool_registry::ToolOutput::Complete {
        output: Some(serde_json::value::to_raw_value(&receipt)?),
    }.encode())
}

/// A command may finish after Core's last read. Record its comparison on exit
/// using the same job identity, output checks and journal key as a tool read.
pub(crate) fn collect_comparison(tx: &Transaction<'_>, run: &str, stream: &str) -> Result<()> {
    let Ok(job) = command_job(tx, run, stream)? else { return Ok(()) };
    if job.state() != JobState::Done {
        return Ok(());
    }
    let Ok(file) = std::fs::symlink_metadata(job.root().join(Stream::Stdout.log())) else { return Ok(()) };
    if !file.is_file() {
        return Ok(());
    }
    let mut receipt = json!({"stdout":{"bytes":file.len()}});
    comparison::attach(tx, run, &job, &mut receipt)
}

/// An ended job's whole bounded result with its grades; `None` while it runs.
pub(crate) fn ended_result(tx: &Transaction<'_>, run: &str, cause: i64, job: &CommandJob) -> Result<Option<Value>> {
    if matches!(job.end, End::NotYet) {
        return Ok(None);
    }
    let mut result = job.ending();
    let stdout = selected_stream(&job.root, None);
    let finished = log_final(job.exit());
    result["stdout"] = tail(&job.root.join(stdout.log()), finished);
    result["stderr"] = tail(&job.root.join(Stream::Stderr.log()), finished);
    result["files"] = job.files();
    result["redaction"] = json!("patterns");
    if let Some(hint) = job.recovery_hint(tx, &result["stderr"], &result["stdout"])? {
        result["recovery_hint"] = json!(hint);
    }
    crate::evaluated_grade::attach(tx, run, cause, job, &mut result)?;
    comparison::attach(tx, run, job, &mut result)?;
    Ok(Some(result))
}

/// `command_result`: core only (dispatch gates it).
pub(crate) fn read(tx: &Transaction<'_>, run: &str, cause: i64, arguments: &str) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(arguments) else {
        return Ok(refusal(ToolRefusalCode::ToolArgumentsInvalid, "command_result_arguments_invalid", "job".to_owned()));
    };
    let found = match command_job(tx, run, &args.job)? {
        Ok(found) => found,
        Err(cause) => {
            return Ok(refusal(
                ToolRefusalCode::CommandResultUnknownJob,
                "command_result_unknown_job",
                format!("{cause}. {RESULT_SCOPE}"),
            ));
        }
    };
    let root = &found.root;
    let finished = log_final(found.exit());
    let stream = selected_stream(root, args.stream);
    let log = root.join(stream.log());
    let mut reply = found.ending();
    reply["job"] = json!(args.job);
    reply["output_stream"] = json!(stream.label());
    reply["output"] = match args.offset {
        Some(offset) => page(&log, offset, finished),
        None => tail(&log, finished),
    };
    if args.offset.is_none() {
        reply["stdout"] = if matches!(stream, Stream::Stdout) {
            reply["output"].clone()
        } else {
            tail(&root.join(Stream::Stdout.log()), finished)
        };
        reply["stderr"] = if matches!(stream, Stream::Stderr) {
            reply["output"].clone()
        } else {
            tail(&root.join(Stream::Stderr.log()), finished)
        };
        if let Some(hint) = found.recovery_hint(tx, &reply["stderr"], &reply["stdout"])? {
            reply["recovery_hint"] = json!(hint);
        }
    }
    if args.offset.is_none() {
        crate::evaluated_grade::attach(tx, run, cause, &found, &mut reply)?;
    }
    if args.offset.is_none() || (args.offset == Some(0) && matches!(stream, Stream::Stdout)) {
        comparison::attach(tx, run, &found, &mut reply)?;
    }
    reply["files"] = found.files();
    reply["redaction"] = json!("patterns");
    complete(&reply)
}

#[cfg(test)]
#[path = "command_result_tests.rs"]
mod tests;
