//! lane:scriptlaunch (SYN-6629): Core's read-only `script_result` reads back what one
//! `script_launch` job left, by the stream its started receipt named.
//!
//! The stream resolves through the bridge registration the launch's settle wrote
//! (`glyph_sources`), never a path the model names: its endpoint is `<state>/research-effects/
//! <operation>/glyph`, and the effect root beside it must hold the launcher's `job.json` for the
//! same stream. The reply carries the run's lifecycle, reason and final measurement values from
//! its Glyph rows, a bounded stdout/stderr tail, and the files under the launch's output
//! directory (bounded UTF-8 text; binary files listed only). Every approved credential value is
//! re-resolved by name and source from `job.json` and redacted from every string returned; when
//! a value cannot be resolved, text is withheld rather than returned unredacted, because the
//! reply is journaled.
use std::{
    collections::BTreeMap,
    ffi::{CStr, CString},
    fs::File,
    io::{Read, Seek, SeekFrom},
    os::{fd::AsRawFd, unix::fs::OpenOptionsExt},
    path::{Path, PathBuf},
};

use anyhow::Result;
use engine_core::limits::{
    SCRIPT_RESULT_FILES_MAX, SCRIPT_RESULT_FILE_TEXT_BYTES, SCRIPT_RESULT_GLYPH_BYTES_MAX, SCRIPT_RESULT_TAIL_BYTES,
    SCRIPT_RESULT_TEXT_BYTES_TOTAL,
};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::{
    effect_refusal::EffectRefusal,
    tool_registry::{ToolDispatch, ToolRefusalCode, complete, refused_with},
};

pub(crate) const TOOL: &str = "script_result";
pub(crate) const DESCRIPTION: &str = "Read what a script_launch job left, by the stream its started receipt named. Returns state (running or ended), the run's lifecycle, reason and detail, its final measurement values, a bounded stdout/stderr tail, and the files the script wrote under SYNTH_CODE_OUTPUT_DIR (UTF-8 text content bounded; binary files listed only). Approved credential values are redacted. Read directly for short jobs or after a background wake. Running jobs return partial state.";
pub(crate) const SCHEMA: &str =
    r#"{"type":"object","properties":{"stream":{"type":"string"}},"required":["stream"],"additionalProperties":false}"#;

const STAGE: &str = "result";
const JOB_SCHEMA: &str = "synth-code.script-job.v2";
const JOB_BYTES_MAX: u64 = 1_048_576;
/// The supervisor's receipt, written after the run's last row (python/synth_code/script_supervisor.py).
pub(crate) const EXIT_RECORD: &str = "exit.json";
const REDACTED: &[u8] = b"[redacted]";
const TERMINAL: [&str; 4] = ["completed", "failed", "in_doubt", "cancelled"];
/// Directory entries one reply visits under the output directory (files and directories).
const ENTRIES_VISITED_MAX: usize = 4_096;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    stream: String,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Source {
    Env,
    Dotenv { path: PathBuf },
}

#[derive(Deserialize)]
struct JobCredential {
    name: String,
    source: Source,
}

/// The launcher's `job.json`: only the fields this reader needs.
#[derive(Deserialize)]
struct Job {
    schema: String,
    stream: String,
    run_id: String,
    credentials: Vec<JobCredential>,
}

fn unknown(stream: &str, cause: &str) -> ToolDispatch {
    refused_with(
        ToolRefusalCode::ScriptResultUnknownStream,
        EffectRefusal {
            code: "script_result_unknown_stream".to_owned(),
            stage: STAGE.to_owned(),
            cause: format!("{stream}: {cause}"),
        },
    )
}

/// The first `maximum` bytes of `path`; a symlink is refused (ELOOP), a FIFO never blocks.
fn open_nofollow(path: &Path) -> std::io::Result<File> {
    std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK).open(path)
}

/// Never blocks on a pipe and never follows a link: the job may own the path.
pub(crate) fn open_regular(path: &Path) -> std::io::Result<File> {
    let file = open_nofollow(path)?;
    if !file.metadata()?.is_file() {
        return Err(std::io::ErrorKind::InvalidInput.into());
    }
    Ok(file)
}

pub(crate) fn read_head(path: &Path, maximum: u64) -> std::io::Result<Vec<u8>> {
    let file = open_regular(path)?;
    let mut data = Vec::new();
    file.take(maximum).read_to_end(&mut data)?;
    Ok(data)
}

/// The last `maximum` bytes of `path` and the file's full length.
pub(crate) fn read_tail(path: &Path, maximum: u64) -> std::io::Result<(Vec<u8>, u64)> {
    let mut file = open_nofollow(path)?;
    let length = file.metadata()?.len();
    file.seek(SeekFrom::Start(length.saturating_sub(maximum)))?;
    let mut data = Vec::new();
    file.take(maximum).read_to_end(&mut data)?;
    Ok((data, length))
}

/// The job's effect root and launcher record, or why the stream is not a script launch's.
fn locate(tx: &Transaction<'_>, run: &str, stream: &str) -> Result<Result<(PathBuf, Job), &'static str>> {
    let endpoint: Option<String> = tx
        .query_row("SELECT endpoint FROM glyph_sources WHERE run=? AND stream=?", params![run, stream], |r| r.get(0))
        .optional()?;
    let Some(endpoint) = endpoint else { return Ok(Err("no_stream")) };
    let glyph = PathBuf::from(endpoint);
    let Some(root) = glyph.parent().filter(|_| glyph.file_name().is_some_and(|name| name == "glyph")) else {
        return Ok(Err("not_a_script_launch"));
    };
    let effects = crate::research_actions::state_directory(tx)?.join("research-effects");
    let inside = matches!(
        (root.parent().map(Path::canonicalize), effects.canonicalize()),
        (Some(Ok(parent)), Ok(effects)) if parent == effects
    );
    if !inside {
        return Ok(Err("not_a_script_launch"));
    }
    let Ok(bytes) = read_head(&root.join("job.json"), JOB_BYTES_MAX) else { return Ok(Err("not_a_script_launch")) };
    let Ok(job) = serde_json::from_slice::<Job>(&bytes) else { return Ok(Err("job_record_invalid")) };
    if job.schema != JOB_SCHEMA || job.stream != stream {
        return Ok(Err("job_record_invalid"));
    }
    Ok(Ok((root.to_path_buf(), job)))
}

/// Each variable a dotenv file defines with its value, unquoted as the launcher does
/// (`script_launch._parse_dotenv`), so redaction matches the value the script received.
fn dotenv_values(path: &Path) -> Option<BTreeMap<String, String>> {
    let data = read_head(path, engine_core::limits::SCRIPT_LAUNCH_DOTENV_BYTES_MAX as u64).ok()?;
    let mut values = BTreeMap::new();
    for line in String::from_utf8_lossy(&data).lines() {
        let line = line.trim_start();
        if line.starts_with('#') {
            continue;
        }
        let line = line.strip_prefix("export").filter(|rest| rest.starts_with(char::is_whitespace)).map_or(line, str::trim_start);
        let Some((name, value)) = line.split_once('=') else { continue };
        let name = name.trim_end();
        let mut bytes = name.bytes();
        let valid = bytes.next().is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
            && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_');
        if !valid {
            continue;
        }
        let value = value.trim();
        let quoted = value.len() >= 2
            && (value.starts_with('"') && value.ends_with('"') || value.starts_with('\'') && value.ends_with('\''));
        let value = if quoted { &value[1..value.len() - 1] } else { value };
        values.insert(name.to_owned(), value.to_owned());
    }
    Some(values)
}

/// Every approved credential value, or None when one cannot be resolved (text is then withheld).
fn secrets(job: &Job) -> Option<Vec<Vec<u8>>> {
    let mut files: BTreeMap<&Path, Option<BTreeMap<String, String>>> = BTreeMap::new();
    let mut values = Vec::new();
    for credential in &job.credentials {
        let value = match &credential.source {
            Source::Env => std::env::var(&credential.name).ok(),
            Source::Dotenv { path } => files
                .entry(path)
                .or_insert_with(|| dotenv_values(path))
                .as_ref()
                .and_then(|values| values.get(&credential.name).cloned()),
        };
        values.push(value.filter(|value| !value.is_empty())?.into_bytes());
    }
    Some(values)
}

/// `bytes[keep]` with every whole secret occurrence anywhere in `bytes` replaced by a marker.
/// Callers read past `keep` by the longest secret, so a secret straddling the cut still matches.
fn masked(bytes: &[u8], keep: std::ops::Range<usize>, secrets: &[Vec<u8>]) -> Vec<u8> {
    let mut hidden = vec![false; bytes.len()];
    for secret in secrets.iter().filter(|secret| !secret.is_empty()) {
        let mut at = 0;
        while at + secret.len() <= bytes.len() {
            if bytes[at..at + secret.len()] == secret[..] {
                hidden[at..at + secret.len()].fill(true);
                at += secret.len();
            } else {
                at += 1;
            }
        }
    }
    let mut out = Vec::with_capacity(keep.len());
    let mut at = keep.start;
    while at < keep.end.min(bytes.len()) {
        if hidden[at] {
            out.extend_from_slice(REDACTED);
            while at < bytes.len() && hidden[at] {
                at += 1;
            }
        } else {
            out.push(bytes[at]);
            at += 1;
        }
    }
    out
}

fn overlap(secrets: &[Vec<u8>]) -> usize {
    secrets.iter().map(Vec::len).max().unwrap_or(0)
}

fn log_tail(path: &Path, secrets: Option<&[Vec<u8>]>) -> Value {
    let Some(secrets) = secrets else { return json!({"text": null, "withheld": "redaction_unavailable"}) };
    let extra = overlap(secrets);
    let Ok((window, length)) = read_tail(path, (SCRIPT_RESULT_TAIL_BYTES + extra) as u64) else {
        return json!({"text": null, "bytes": 0});
    };
    let start = window.len().saturating_sub(SCRIPT_RESULT_TAIL_BYTES);
    let text = masked(&window, start..window.len(), secrets);
    json!({"text": String::from_utf8_lossy(&text), "bytes": length,
           "truncated": length > SCRIPT_RESULT_TAIL_BYTES as u64})
}

/// UTF-8 text unless it holds a NUL or an invalid sequence (a sequence cut at the end is text).
pub(crate) fn utf8_text(bytes: &[u8]) -> bool {
    !bytes.contains(&0)
        && match std::str::from_utf8(bytes) {
            Ok(_) => true,
            Err(error) => error.error_len().is_none(),
        }
}

/// Duplicate `fd` with `FD_CLOEXEC` preserved atomically so concurrent subprocess spawns
/// never inherit the directory descriptor.
fn dup_cloexec(fd: libc::c_int) -> libc::c_int {
    // SAFETY: `F_DUPFD_CLOEXEC` takes a single `c_int` lower bound (`0`) and returns a new
    // close-on-exec descriptor (or -1 on error).
    unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 0) }
}

/// The entry names of an open directory, read through the descriptor (never a path a running
/// script could swap for a symlink).
fn entry_names(directory: &File) -> Vec<CString> {
    let fd = dup_cloexec(directory.as_raw_fd());
    if fd < 0 {
        return Vec::new();
    }
    // SAFETY: fd is a valid descriptor this function owns.
    let stream = unsafe { libc::fdopendir(fd) };
    if stream.is_null() {
        // SAFETY: fdopendir failed, so fd is still ours to close.
        unsafe { libc::close(fd) };
        return Vec::new();
    }
    let mut names = Vec::new();
    while names.len() < ENTRIES_VISITED_MAX {
        // SAFETY: stream is a live DIR*; readdir returns null at the end or on error.
        let entry = unsafe { libc::readdir(stream) };
        if entry.is_null() {
            break;
        }
        // SAFETY: d_name is a nul-terminated array inside the entry readdir returned.
        let name = unsafe { CStr::from_ptr((*entry).d_name.as_ptr()) };
        if name.to_bytes() != b"." && name.to_bytes() != b".." {
            names.push(name.to_owned());
        }
    }
    // SAFETY: stream came from fdopendir and is closed once (closing the dup'd fd).
    unsafe { libc::closedir(stream) };
    names
}

/// Every regular file under the output directory, opened by descriptor with O_NOFOLLOW and
/// O_NONBLOCK: a symlink a running script plants (or swaps in) is never followed, and a FIFO
/// never blocks the daemon.
pub(crate) fn output_entries(root: &Path) -> (Vec<(String, File)>, usize) {
    let Ok(top) = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(root)
    else {
        return (Vec::new(), 0);
    };
    let (mut files, mut visited) = (Vec::new(), 0);
    let mut pending = vec![(String::new(), top)];
    while let Some((prefix, directory)) = pending.pop() {
        for name in entry_names(&directory) {
            visited += 1;
            if visited > ENTRIES_VISITED_MAX {
                return (files, visited);
            }
            let Ok(opened) = crate::files::open_at(&directory, &name, libc::O_RDONLY | libc::O_NONBLOCK) else { continue };
            let Ok(metadata) = opened.metadata() else { continue };
            let relative = format!("{prefix}{}", name.to_string_lossy());
            if metadata.is_dir() {
                pending.push((format!("{relative}/"), opened));
            } else if metadata.is_file() {
                files.push((relative, opened));
            }
        }
    }
    (files, visited)
}

fn output_files(root: &Path, secrets: Option<&[Vec<u8>]>) -> Value {
    let (mut entries, _) = output_entries(root);
    entries.sort_by(|left, right| left.0.cmp(&right.0));
    let omitted = entries.len().saturating_sub(SCRIPT_RESULT_FILES_MAX);
    let extra = secrets.map_or(0, overlap);
    let mut budget = SCRIPT_RESULT_TEXT_BYTES_TOTAL;
    let files: Vec<Value> = entries
        .into_iter()
        .take(SCRIPT_RESULT_FILES_MAX)
        .map(|(relative, opened)| {
            let length = opened.metadata().map_or(0, |metadata| metadata.len());
            let mut file = json!({"path": relative, "bytes": length});
            let mut head = Vec::new();
            if opened.take((SCRIPT_RESULT_FILE_TEXT_BYTES + extra) as u64).read_to_end(&mut head).is_err() {
                return file;
            }
            let shown = head.len().min(SCRIPT_RESULT_FILE_TEXT_BYTES);
            if !utf8_text(&head[..shown]) {
                file["binary"] = json!(true);
            } else if let Some(secrets) = secrets {
                if shown <= budget {
                    budget -= shown;
                    file["text"] = json!(String::from_utf8_lossy(&masked(&head, 0..shown, secrets)));
                    file["truncated"] = json!(length > shown as u64);
                } else {
                    file["withheld"] = json!("text_budget");
                }
            } else {
                file["withheld"] = json!("redaction_unavailable");
            }
            file
        })
        .collect();
    json!({"files": files, "omitted": omitted})
}

/// The run's lifecycle (a failure outranks `completed`, as the bridge reads it), reason, detail,
/// latest running phase, finalize, and the last value of each measurement.
fn glyph_state(glyph: &Path, run: &str) -> Value {
    let mut files: Vec<PathBuf> = std::fs::read_dir(glyph.join("producers"))
        .into_iter()
        .flatten()
        .flatten()
        .flat_map(|producer| std::fs::read_dir(producer.path()).into_iter().flatten().flatten())
        .map(|entry| entry.path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "ndjson"))
        .collect();
    files.sort();
    let mut budget = SCRIPT_RESULT_GLYPH_BYTES_MAX as u64;
    let (mut terminal, mut phase, mut finalized, mut truncated) = (None::<Map<String, Value>>, None, false, false);
    let mut measurements = Map::new();
    for path in files {
        let Ok(data) = read_head(&path, budget) else { continue };
        budget = budget.saturating_sub(data.len() as u64);
        truncated |= budget == 0;
        for line in data.split(|b| *b == b'\n') {
            let Ok(row) = serde_json::from_slice::<Value>(line) else { continue };
            if row["run_id"] != run {
                continue;
            }
            let kind = row["kind"].as_str().unwrap_or_default();
            let body = &row["body"];
            if kind == "measurement" && body["subject_id"] == run {
                if let (Some(name), Some(value)) = (body["name"].as_str(), body["value"]["value"].as_f64()) {
                    measurements.insert(name.to_owned(), json!(value));
                }
            } else if row["subject"] == run && kind == "finalize" {
                finalized = true;
            } else if row["subject"] == run && kind.ends_with(":progress") {
                let lifecycle = body["lifecycle"].as_str().unwrap_or_default();
                if TERMINAL.contains(&lifecycle) {
                    let outranked = terminal.as_ref().is_some_and(|t| t["lifecycle"] != "completed" && lifecycle == "completed");
                    if !outranked {
                        let mut state = Map::new();
                        for key in ["lifecycle", "reason", "detail"] {
                            state.insert(key.to_owned(), body.get(key).cloned().unwrap_or(Value::Null));
                        }
                        terminal = Some(state);
                    }
                } else if lifecycle == "running" {
                    phase = body.get("phase").cloned().or(phase);
                }
            }
        }
        if truncated {
            break;
        }
    }
    let mut state = terminal.unwrap_or_else(|| {
        let mut running = Map::new();
        running.insert("lifecycle".to_owned(), if phase.is_some() || !measurements.is_empty() { json!("running") } else { Value::Null });
        running.insert("reason".to_owned(), Value::Null);
        running.insert("detail".to_owned(), Value::Null);
        running
    });
    state.insert("phase".to_owned(), phase.unwrap_or(Value::Null));
    state.insert("finalized".to_owned(), json!(finalized));
    state.insert("measurements".to_owned(), Value::Object(measurements));
    state.insert("glyph_truncated".to_owned(), json!(truncated));
    Value::Object(state)
}

/// Redact every string (and object key) in `value`; with no secrets, withhold detail text.
fn redact_value(value: &mut Value, secrets: &[Vec<u8>]) {
    match value {
        Value::String(text) => {
            let bytes = text.as_bytes();
            if secrets.iter().any(|secret| !secret.is_empty() && bytes.windows(secret.len()).any(|w| w == &secret[..])) {
                *text = String::from_utf8_lossy(&masked(bytes, 0..bytes.len(), secrets)).into_owned();
            }
        }
        Value::Array(items) => items.iter_mut().for_each(|item| redact_value(item, secrets)),
        Value::Object(map) => {
            let entries = std::mem::take(map);
            for (key, mut item) in entries {
                redact_value(&mut item, secrets);
                let mut key = Value::String(key);
                redact_value(&mut key, secrets);
                map.insert(key.as_str().unwrap_or_default().to_owned(), item);
            }
        }
        _ => {}
    }
}

/// `script_result`: core only, beta only (dispatch gates both).
pub(crate) fn read(tx: &Transaction<'_>, run: &str, arguments: &str) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(arguments) else {
        return Ok(refused_with(
            ToolRefusalCode::ToolArgumentsInvalid,
            EffectRefusal { code: "script_result_arguments_invalid".to_owned(), stage: STAGE.to_owned(), cause: "stream".to_owned() },
        ));
    };
    let (root, job) = match locate(tx, run, &args.stream)? {
        Ok(found) => found,
        Err(cause) => return Ok(unknown(&args.stream, cause)),
    };
    let secrets = secrets(&job);
    let exit: Option<Value> = read_head(&root.join(EXIT_RECORD), JOB_BYTES_MAX)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok());
    let mut reply = json!({
        "stream": args.stream,
        "run_id": job.run_id,
        "state": if exit.is_some() { "ended" } else { "running" },
        "exit": exit,
        "run": glyph_state(&root.join("glyph"), &job.run_id),
        "stdout": log_tail(&root.join("stdout.log"), secrets.as_deref()),
        "stderr": log_tail(&root.join("stderr.log"), secrets.as_deref()),
        "outputs": output_files(&root.join("output"), secrets.as_deref()),
        "redaction": if secrets.is_some() { "applied" } else { "unavailable" },
    });
    match &secrets {
        Some(secrets) => redact_value(&mut reply, secrets),
        None => reply["run"]["detail"] = json!({"withheld": "redaction_unavailable"}),
    }
    complete(&reply)
}

#[cfg(test)]
mod cloexec_tests {
    use super::*;

    #[test]
    fn dup_cloexec_preserves_fd_cloexec_and_entry_names_reads_directory() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("script-result-cloexec-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir)?;
        std::fs::write(dir.join("out.txt"), "ok")?;

        let opened = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&dir)?;
        let dup_fd = dup_cloexec(opened.as_raw_fd());
        assert!(dup_fd >= 0);
        // SAFETY: `dup_fd` is a valid open descriptor owned by this test.
        let flags = unsafe { libc::fcntl(dup_fd, libc::F_GETFD) };
        // SAFETY: close the test descriptor once.
        unsafe { libc::close(dup_fd) };
        assert!(flags >= 0);
        assert_ne!(flags & libc::FD_CLOEXEC, 0, "FD_CLOEXEC must be set atomically");

        let names = entry_names(&opened);
        assert_eq!(names, vec![CString::new("out.txt")?]);

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
