//! SYN-6713: Core's read-only `command_result` reads back what one `command_run` job left.
//!
//! `job` is the operation id the started receipt named. Its stream (`command_run::stream_id`)
//! resolves through the bridge registration the settle wrote (`glyph_sources`), never a path the
//! model names; the effect root beside the Glyph directory must hold the launcher's `job.json` for
//! the same operation. The reply carries the state (running, done, failed, timeout, cancelled),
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
    tool_registry::{ToolDispatch, ToolRefusalCode, complete, refused_with},
};

pub(crate) const TOOL: &str = "command_result";
pub(crate) const DESCRIPTION: &str = "Read the result of a command_run job in this run. Pass the job operation ID or stream from its started receipt. External research jobs report through their registered source facts. Returns state (running, done, failed, timeout or cancelled), exit_status, signal and duration_ms, separate bounded stdout and stderr tails with secrets redacted, and a bounded terminal file manifest (path, exact bytes, sha256) under approved write paths. Check files.status for an incomplete or unavailable manifest. For a log page pass stream (stdout, stderr, or null for the default) and offset (0 first, then next_offset for the same stream). The output field contains the selected page. Without stream and offset, output is the stdout tail (combined output for older jobs). A failed command can include a recovery_hint alongside stderr. Use only when the launch omitted a result, after a wake or for missing pages. Running jobs return partial state.";
pub(crate) const SCHEMA: &str = r#"{"type":"object","properties":{"job":{"type":"string","description":"The job operation ID or stream from a command_run started receipt in this run."},"offset":{"type":["integer","null"],"minimum":0},"stream":{"enum":["stdout","stderr",null]}},"required":["job","offset","stream"],"additionalProperties":false}"#;

const STAGE: &str = "result";
const RESULT_SCOPE: &str = "command_result reads command_run jobs in this run. External research job results are reported in their registered source facts.";
const JOB_SCHEMA: &str = "synth-code.command-job.v1";
const JOB_BYTES_MAX: u64 = 1_048_576;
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
}

#[derive(Deserialize)]
struct Exit {
    ending: String,
    status: Option<i64>,
    code: Option<String>,
    duration_ms: u64,
    file_manifest: Option<Value>,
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

/// The job's effect root and record, or why `job` is not one of this run's command jobs.
fn locate(db: &Connection, run: &str, job: &str) -> Result<Result<(PathBuf, Job), &'static str>> {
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
    Ok(Ok((root.to_path_buf(), record)))
}

fn read_exit(root: &Path) -> Option<Exit> {
    read_head(&root.join("exit.json"), JOB_BYTES_MAX)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok())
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
    exit.is_some_and(|exit| exit.ending == "exited")
}

/// Owner-only read routing checks the owner channel before calling this.
pub(crate) fn owner_log(
    db: &Connection,
    run: &str,
    job: &str,
    stream: Option<Stream>,
    offset: u64,
) -> Result<Value> {
    let root = match locate(db, run, job)? {
        Ok((root, _)) => root,
        Err(cause) => {
            return Ok(json!({"job":job, "reason": cause, "text":null}));
        }
    };
    let stream = selected_stream(&root, stream);
    let mut output = page(&root.join(stream.log()), offset, log_final(read_exit(&root).as_ref()));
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
    let root = match locate(tx, run, job)? {
        Ok((root, _)) => root,
        Err(cause) => return Ok(Err(cause)),
    };
    match read_exit(&root) {
        Some(exit) if exit.ending == "exited" && exit.status == Some(0) => Ok(Ok(())),
        Some(_) => Ok(Err("job_did_not_succeed")),
        None => Ok(Err("job_exit_unavailable")),
    }
}

/// `state`, plus exit status, signal and duration, from `exit.json` (absent: running).
fn ending(exit: Option<&Exit>) -> Value {
    let Some(exit) = exit else {
        return json!({"state": "running", "exit_status": null, "signal": null, "duration_ms": null, "ending": null});
    };
    let state = match (exit.ending.as_str(), exit.status) {
        ("exited", Some(0)) => "done",
        ("timeout", _) => "timeout",
        ("cancelled", _) => "cancelled",
        _ => "failed",
    };
    let signal = match (exit.ending.as_str(), exit.status) {
        ("signaled", Some(status)) => json!(-status),
        _ => Value::Null,
    };
    json!({"state": state, "exit_status": exit.status, "signal": signal, "duration_ms": exit.duration_ms,
           "ending": exit.code.clone().unwrap_or_else(|| "completed".to_owned())})
}

#[derive(Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
enum RecoveryHint {
    WritableRootAlreadyExists { message: &'static str },
}

fn recovery_hint(job: &Job, exit: Option<&Exit>, stderr: &Value) -> Option<RecoveryHint> {
    if !exit.is_some_and(|exit| exit.ending == "exited" && exit.status.is_some_and(|status| status > 0)) {
        return None;
    }
    // Terminal stderr is command output. Use it only to match an approved path and advise the caller.
    let line = stderr["text"].as_str()?.lines().rev().find(|line| !line.trim().is_empty())?;
    let quoted = line.strip_prefix("FileExistsError: [Errno 17] File exists: ")?;
    let quote = quoted.chars().next().filter(|quote| matches!(*quote, '\'' | '"'))?;
    let path = quoted.strip_prefix(quote)?.strip_suffix(quote)?;
    if path.is_empty() || path.contains([quote, '\\']) {
        return None;
    }
    let path = Path::new(path);
    let path = if path.is_absolute() {
        path.to_path_buf()
    } else {
        job.cwd.as_ref().filter(|cwd| cwd.is_absolute())?.join(path)
    };
    job.writes.contains(&path).then_some(RecoveryHint::WritableRootAlreadyExists {
        message: "The command reported that a declared writable path already exists. If it requires a new output, use a fresh child path under a dedicated writable parent and leave the child out of writes.",
    })
}

/// Names whose `NAME=value` / `NAME: value` assignment is masked.
fn secret_name(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    ["KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL"].iter().any(|word| upper.contains(word))
}

/// A token shaped like a known credential.
fn secret_token(token: &str) -> bool {
    const PREFIXES: [&str; 12] =
        ["sk-", "sk_live_", "sk_test_", "rk_live_", "ghp_", "gho_", "ghs_", "ghu_", "github_pat_", "xoxb-", "xoxp-", "glpat-"];
    let long = token.len() >= 20;
    (long && PREFIXES.iter().any(|prefix| token.starts_with(prefix)))
        || (token.len() == 20 && (token.starts_with("AKIA") || token.starts_with("ASIA")) && token.bytes().all(|b| b.is_ascii_uppercase() || b.is_ascii_digit()))
        || (token.starts_with("eyJ") && token.matches('.').count() == 2 && long)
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
        } else if secret_token(token) {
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
        out.push(redact_line(line));
    }
    if in_key {
        out.push(REDACTED.to_owned());
    }
    out.join("\n")
}

#[cfg(test)]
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

/// `command_result`: core only (dispatch gates it).
/// A monitor may wait behind a running turn. Read settled facts at reservation,
/// so a late wake sees results consumed after the monitor fired.
pub(crate) fn resume_context(tx: &Transaction<'_>, run: &str, payload: &str) -> Result<Option<Value>> {
    let wake: Value = serde_json::from_str(payload)?;
    let monitor = &wake["trigger"]["monitor"]["monitor"];
    let Some(stream) = monitor["source"]["stream"].as_str() else { return Ok(None) };
    if monitor["source"]["type"] != "glyph" || !stream.starts_with(STREAM_PREFIX) {
        return Ok(None);
    }
    let Ok((root, job)) = locate(tx, run, stream)? else { return Ok(None) };
    let Some(exit) = read_exit(&root) else { return Ok(None) };
    let mut summary = ending(Some(&exit));
    summary["job"] = json!(job.operation);
    // Page reads and earlier running states cannot establish delivery of a terminal result.
    let read: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_step_calls c JOIN turns t ON t.run=c.run AND t.id=c.turn
         WHERE c.run=?1 AND t.role='core' AND c.state='settled' AND (
           (c.name='command_result' AND json_extract(c.arguments,'$.job') IN (?2,?3)
             AND json_extract(c.arguments,'$.offset') IS NULL
             AND json_extract(c.output,'$.output.state') IN ('done','failed','timeout','cancelled'))
           OR (c.name='command_run' AND json_extract(c.output,'$.output.job')=?2
             AND json_extract(c.output,'$.output.result.state') IN ('done','failed','timeout','cancelled'))))",
        params![run, job.operation, stream], |r| r.get(0))?;
    summary["already_read"] = json!(read);
    let (last, latest): (Option<i64>, Option<i64>) = tx.query_row(
        "SELECT max(CASE WHEN json_extract(payload,'$.job')=?3 THEN seq END),max(seq)
         FROM native_domain_events WHERE run=?1 AND kind=?2",
        params![run, crate::surface::native::MEASUREMENT_GRADE, job.operation], |r| Ok((r.get(0)?,r.get(1)?)))?;
    summary["job_grade_seq"] = json!(last);
    // This may be another job's result, for example a baseline before a timeout.
    if let Some(seq) = latest {
        summary["latest_run_progress"] = crate::grade_record::experiment_progress(tx, run, seq)?;
    }
    Ok(Some(summary))
}

/// Background jobs can finish without a later result request. Consume their
/// private grade references on the terminal Glyph row even when Core moved on.
/// The stream prompts a read of the authoritative exit record.
pub(crate) fn record_finished_grades(
    tx: &Transaction<'_>, run: &str, stream: &str, cause: i64,
) -> Result<()> {
    let Ok((root, job)) = locate(tx, run, stream)? else { return Ok(()) };
    let Some(exit) = read_exit(&root) else { return Ok(()) };
    attach_evaluator_grades(tx, run, cause, &root, &job, &exit, &mut ending(Some(&exit)))
}

// A script can exit with an error after its evaluator has committed valid grades.
// In that case only the dedicated reference channel can recover those grades.
fn attach_evaluator_grades(
    tx: &Transaction<'_>, run: &str, cause: i64, root: &Path, job: &Job,
    exit: &Exit, result: &mut Value,
) -> Result<()> {
    if exit.ending != "exited" || !exit.status.is_some_and(|status| status >= 0) {
        return Ok(());
    }
    crate::grade_record::attach(tx, run, cause, root, &job.operation, exit.status == Some(0), result)
}

/// Only the model-facing settled call is enriched. The immutable launch receipt
/// remains valid for reconciliation, and replay reads the original settled output.
pub(crate) fn inline(tx: &Transaction<'_>, run: &str, cause: i64, started: &serde_json::value::RawValue) -> Result<String> {
    let mut receipt: Value = serde_json::from_str(started.get())?;
    let job = receipt["job"].as_str().ok_or_else(|| anyhow::anyhow!("missing command job"))?;
    if let Ok((root, record)) = locate(tx, run, job)? {
        if let Some(exit) = read_exit(&root) {
            let mut result = result_tail(&root, &record, &exit);
            attach_evaluator_grades(tx, run, cause, &root, &record, &exit, &mut result)?;
            receipt["result"] = result;
        }
    }
    Ok(crate::tool_registry::ToolOutput::Complete {
        output: Some(serde_json::value::to_raw_value(&receipt)?),
    }.encode())
}

fn result_tail(root: &Path, job: &Job, exit: &Exit) -> Value {
    let mut result = ending(Some(exit));
    let stdout = selected_stream(root, None);
    let finished = log_final(Some(exit));
    result["stdout"] = tail(&root.join(stdout.log()), finished);
    result["stderr"] = tail(&root.join(Stream::Stderr.log()), finished);
    result["files"] = files(Some(exit));
    result["redaction"] = json!("patterns");
    if let Some(hint) = recovery_hint(job, Some(exit), &result["stderr"]) {
        result["recovery_hint"] = json!(hint);
    }
    result
}

pub(crate) fn read(tx: &Transaction<'_>, run: &str, cause: i64, arguments: &str) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(arguments) else {
        return Ok(refusal(ToolRefusalCode::ToolArgumentsInvalid, "command_result_arguments_invalid", "job".to_owned()));
    };
    let (root, job) = match locate(tx, run, &args.job)? {
        Ok(found) => found,
        Err(cause) => {
            return Ok(refusal(
                ToolRefusalCode::CommandResultUnknownJob,
                "command_result_unknown_job",
                format!("{cause}. {RESULT_SCOPE}"),
            ));
        }
    };
    let exit = read_exit(&root);
    let finished = log_final(exit.as_ref());
    let stream = selected_stream(&root, args.stream);
    let log = root.join(stream.log());
    let mut reply = ending(exit.as_ref());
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
        if let Some(hint) = recovery_hint(&job, exit.as_ref(), &reply["stderr"]) {
            reply["recovery_hint"] = json!(hint);
        }
    }
    if args.offset.is_none()
        && let Some(exit) = exit.as_ref()
    {
        attach_evaluator_grades(tx, run, cause, &root, &job, exit, &mut reply)?;
    }
    reply["files"] = files(exit.as_ref());
    reply["redaction"] = json!("patterns");
    complete(&reply)
}

#[cfg(test)]
#[path = "command_result_tests.rs"]
mod tests;
