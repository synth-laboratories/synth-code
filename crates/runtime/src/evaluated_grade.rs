//! Measurements an evaluator committed to private state while `command_run` jobs ran.
//!
//! The evaluator writes each measurement to `<state>/command-grades/<sha256>`, which no confined
//! command can write. A job's own reference channel (`tmp/grade-refs`, plus stdout once it
//! succeeds) only names records to look up. Every job of the run can read a digest, so a
//! reference never proves who produced the measurement. The producing job is the one that alone
//! could write when the evaluator measured and whose own channel names the record; otherwise the
//! measurement is kept with a typed reason and no job.
//!
//! The Glyph bridge collects references on each pass, so grades survive a failing batch, a lost
//! terminal row, a dead worker and a restart. A result read lists the same facts.
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;

use anyhow::Result;
use engine_core::limits::{GRADE_CHANNEL_BYTES_MAX, GRADE_LISTED_CANDIDATES_MAX, GRADE_RECORD_BYTES_MAX};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::{
    command_result::{CommandJob, JobState, Liveness},
    grade_record::{Measurement, validate_measured},
    run_facts::ActorRef,
    surface::native,
};

const STORE: &str = "command-grades";
const CHANNEL: &str = "tmp/grade-refs";
const REFERENCE_PREFIX: &str = "synth-grade-v1 ";
const DIGEST_CHARS: usize = 64;
const BASELINE: &str = "baseline";

/// The evaluator's record. Its file name is the digest of these bytes, so the time is evidence.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Evaluation {
    run: String,
    /// Absent on a record a 0.0.6 evaluator wrote. Its measurement stands; its producer is unknown.
    captured_ms: Option<i64>,
    measurement: Measurement,
}

/// Why a reference yielded no measurement.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Rejection {
    ReferenceMalformed,
    RecordMissing,
    RecordUnreadable,
    RecordTooLarge,
    DigestMismatch,
    RecordInvalid,
    OtherRun,
    MeasurementInvalid,
}

/// Why a verified measurement names no producing job.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Unattributed {
    /// No job that could write was live when the evaluator measured.
    NoWriterLive,
    /// More than one such job was live.
    SeveralWritersLive,
    /// The only live writer never named this record.
    WriterDidNotReport,
    /// A writing job's record does not say whether it could act then.
    WriterWindowUnknown,
    /// The evaluator did not record when it measured.
    CaptureTimeNotRecorded,
}

#[derive(Debug, PartialEq, Eq)]
enum Producer {
    Job(String),
    Unattributed(Unattributed),
}

/// The journal fact: `grade_record`'s fields plus the record that proves them. `job` is null
/// exactly when `unattributed` says why.
#[derive(Serialize)]
struct Fact<'a> {
    metric: &'a str,
    value: f64,
    higher_is_better: bool,
    seeds: &'a [String],
    candidate: &'a str,
    job: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    unattributed: Option<Unattributed>,
    evaluation_receipt: &'a str,
}

#[derive(Serialize)]
struct Recorded {
    recorded: bool,
    seq: i64,
    metric: String,
    value: f64,
    candidate: String,
    job: Option<String>,
}

#[derive(Serialize)]
struct Rejected {
    code: Rejection,
    #[serde(skip_serializing_if = "Option::is_none")]
    reference: Option<String>,
}

fn load(tx: &Transaction<'_>, run: &str, reference: &str) -> Result<Result<Evaluation, Rejection>> {
    if !well_formed(reference) {
        return Ok(Err(Rejection::ReferenceMalformed));
    }
    let path = crate::research_actions::state_directory(tx)?.join(STORE).join(reference);
    let bytes = match crate::script_result::read_head(&path, GRADE_RECORD_BYTES_MAX + 1) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Err(Rejection::RecordMissing)),
        Err(_) => return Ok(Err(Rejection::RecordUnreadable)),
    };
    if bytes.len() as u64 > GRADE_RECORD_BYTES_MAX {
        return Ok(Err(Rejection::RecordTooLarge));
    }
    if format!("{:x}", Sha256::digest(&bytes)) != reference {
        return Ok(Err(Rejection::DigestMismatch));
    }
    let Ok(record) = serde_json::from_slice::<Evaluation>(&bytes) else {
        return Ok(Err(Rejection::RecordInvalid));
    };
    if record.run != run {
        return Ok(Err(Rejection::OtherRun));
    }
    // An evaluator that names a job would be asserting what only the runtime can establish.
    if !record.measurement.job.is_empty() || validate_measured(&record.measurement).is_err() {
        return Ok(Err(Rejection::MeasurementInvalid));
    }
    Ok(Ok(record))
}

fn well_formed(reference: &str) -> bool {
    reference.len() == DIGEST_CHARS && reference.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Distinct references in the order they first appear.
fn references<'a>(lines: impl Iterator<Item = &'a str>) -> Vec<&'a str> {
    let mut found = Vec::new();
    for reference in lines.filter_map(|line| line.strip_prefix(REFERENCE_PREFIX)) {
        if !found.contains(&reference) {
            found.push(reference);
        }
    }
    found
}

/// What a job reported through its channel, which the job itself owns.
enum Channel {
    Text(String),
    /// The job never wrote one.
    Absent,
    /// Not a regular file, or unreadable.
    Unreadable,
}

impl Channel {
    fn read(root: &Path) -> Self {
        match crate::script_result::read_head(&root.join(CHANNEL), GRADE_CHANNEL_BYTES_MAX) {
            Ok(bytes) => Self::Text(String::from_utf8_lossy(&bytes).into_owned()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Self::Absent,
            Err(_) => Self::Unreadable,
        }
    }

    fn text(&self) -> &str {
        match self {
            Self::Text(text) => text,
            Self::Absent | Self::Unreadable => "",
        }
    }
}

/// Derived from what the launcher, supervisor and evaluator wrote, so the answer does not
/// depend on which job's channel is read first.
fn producer(
    tx: &Transaction<'_>, run: &str, reference: &str, captured_ms: Option<i64>, claimant: &str,
) -> Result<Producer> {
    let Some(captured_ms) = captured_ms else {
        return Ok(Producer::Unattributed(Unattributed::CaptureTimeNotRecorded));
    };
    let mut writer = None;
    for job in crate::command_result::command_jobs(tx, run)? {
        let Ok(job) = job else { return Ok(Producer::Unattributed(Unattributed::WriterWindowUnknown)) };
        if !job.can_write() {
            continue;
        }
        match job.liveness(captured_ms) {
            Liveness::NotRecorded => return Ok(Producer::Unattributed(Unattributed::WriterWindowUnknown)),
            Liveness::Gone => {}
            Liveness::Possible if writer.is_some() => {
                return Ok(Producer::Unattributed(Unattributed::SeveralWritersLive));
            }
            Liveness::Possible => writer = Some(job),
        }
    }
    let Some(writer) = writer else {
        return Ok(Producer::Unattributed(Unattributed::NoWriterLive));
    };
    // The claimant may have reported on stdout; any other job must have used its own channel.
    let reported = writer.operation() == claimant || references(Channel::read(writer.root()).text().lines()).contains(&reference);
    Ok(if reported {
        Producer::Job(writer.operation().to_owned())
    } else {
        Producer::Unattributed(Unattributed::WriterDidNotReport)
    })
}

/// Record one verified evaluation, or return the fact that already carries this measurement.
fn record(
    tx: &Transaction<'_>, run: &str, cause: i64, claimant: &str, reference: &str, evaluation: &Evaluation,
) -> Result<Recorded> {
    let grade = &evaluation.measurement;
    let previous: Option<(i64, Option<String>)> = tx
        .query_row(
            "SELECT seq,json_extract(payload,'$.job') FROM native_domain_events WHERE run=?1 AND kind=?2
             AND json_extract(payload,'$.candidate')=?3 AND json_extract(payload,'$.metric')=?4
             AND json_extract(payload,'$.seeds')=?5 AND json_extract(payload,'$.value')=?6
             AND json_extract(payload,'$.higher_is_better')=?7 ORDER BY seq DESC LIMIT 1",
            params![run, native::MEASUREMENT_GRADE, grade.candidate, grade.metric,
                    serde_json::to_string(&grade.seeds)?, grade.value, grade.higher_is_better],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let (seq, job) = match previous {
        Some(previous) => previous,
        None => {
            let (job, unattributed) = match producer(tx, run, reference, evaluation.captured_ms, claimant)? {
                Producer::Job(job) => (Some(job), None),
                Producer::Unattributed(reason) => (None, Some(reason)),
            };
            let fact = Fact {
                metric: &grade.metric, value: grade.value, higher_is_better: grade.higher_is_better,
                seeds: &grade.seeds, candidate: &grade.candidate, job: job.as_deref(), unattributed,
                evaluation_receipt: reference,
            };
            let seq = native::append(tx, run, native::MEASUREMENT_GRADE, cause, &fact, ActorRef::Engine, None)?;
            crate::advice::measurements::schedule(tx, run, seq, grade)?;
            (seq, job)
        }
    };
    Ok(Recorded { recorded: true, seq, metric: grade.metric.clone(), value: grade.value,
                  candidate: grade.candidate.clone(), job })
}

/// Record what a job's channel gained since the last pass, whatever state the job is in.
/// A record the evaluator has not published yet is picked up by the next result read.
pub(crate) fn collect(tx: &Transaction<'_>, run: &str, stream: &str, cause: i64) -> Result<()> {
    // The launcher's record appears with the job; until then there is nothing to read.
    let Ok(job) = crate::command_result::command_job(tx, run, stream)? else { return Ok(()) };
    let path = job.root().join(CHANNEL);
    let key = path.to_string_lossy().into_owned();
    let offset: i64 = tx
        .query_row("SELECT offset FROM glyph_cursors WHERE run=? AND stream=? AND file=?",
                   params![run, stream, key], |row| row.get(0))
        .optional()?
        .unwrap_or(0);
    let Some((text, next)) = unread(&path, u64::try_from(offset)?) else { return Ok(()) };
    for reference in references(text.lines()) {
        if let Ok(evaluation) = load(tx, run, reference)? {
            record(tx, run, cause, job.operation(), reference, &evaluation)?;
        }
    }
    tx.execute(
        "INSERT INTO glyph_cursors(run,stream,file,offset) VALUES(?,?,?,?)
         ON CONFLICT(run,stream,file) DO UPDATE SET offset=excluded.offset",
        params![run, stream, key, i64::try_from(next)?],
    )?;
    Ok(())
}

/// Complete lines after `offset`, and the offset after them. The command owns this file: it may
/// be absent, a pipe or a link (all read as nothing), or shorter than before (read again).
fn unread(path: &Path, offset: u64) -> Option<(String, u64)> {
    let mut file = crate::script_result::open_regular(path).ok()?;
    let length = file.metadata().ok()?.len();
    let from = if length < offset { 0 } else { offset };
    file.seek(SeekFrom::Start(from)).ok()?;
    let mut window = Vec::new();
    file.take(GRADE_CHANNEL_BYTES_MAX).read_to_end(&mut window).ok()?;
    let complete = match window.iter().rposition(|b| *b == b'\n') {
        Some(newline) => newline + 1,
        // A full window without a line break is no reference: step over it.
        None if window.len() as u64 == GRADE_CHANNEL_BYTES_MAX => window.len(),
        None => 0,
    };
    if complete == 0 && from == offset {
        return None;
    }
    window.truncate(complete);
    Some((String::from_utf8_lossy(&window).into_owned(), from + complete as u64))
}

/// Add an ended job's grades to its result. A failed job's stdout is never read for references:
/// only its channel is, and each reference still has to match an evaluator record.
pub(crate) fn attach(
    tx: &Transaction<'_>, run: &str, cause: i64, job: &CommandJob,
    result: &mut serde_json::Value,
) -> Result<()> {
    let stdout = match job.state() {
        JobState::Running => return Ok(()),
        JobState::Done => result["stdout"]["text"].as_str().unwrap_or_default().to_owned(),
        JobState::Failed | JobState::Timeout | JobState::Cancelled | JobState::InDoubt => String::new(),
    };
    let channel = Channel::read(job.root());
    if matches!(channel, Channel::Unreadable) {
        result["grade_channel"] = "unreadable".into();
    }
    let (mut listed, mut rejected, mut omitted, mut latest) = (Vec::new(), Vec::new(), 0_usize, None);
    let mut candidates = 0;
    for reference in references(channel.text().lines().chain(stdout.lines())) {
        let evaluation = match load(tx, run, reference)? {
            Ok(evaluation) => evaluation,
            Err(code) => {
                if rejected.len() < GRADE_LISTED_CANDIDATES_MAX {
                    rejected.push(Rejected { code, reference: well_formed(reference).then(|| reference.to_owned()) });
                }
                continue;
            }
        };
        let recorded = record(tx, run, cause, job.operation(), reference, &evaluation)?;
        latest = latest.max(Some(recorded.seq));
        let candidate = recorded.candidate != BASELINE;
        if candidate && candidates == GRADE_LISTED_CANDIDATES_MAX {
            omitted += 1;
        } else {
            candidates += usize::from(candidate);
            listed.push(recorded);
        }
    }
    if let Some(seq) = latest {
        result["experiment_progress"] = crate::grade_record::experiment_progress(tx, run, seq)?;
        result["grades"] = serde_json::to_value(&listed)?;
    }
    if omitted > 0 {
        result["grades_omitted"] = omitted.into();
    }
    if !rejected.is_empty() {
        result["grades_rejected"] = serde_json::to_value(&rejected)?;
    }
    Ok(())
}

#[cfg(test)]
#[path = "evaluated_grade_tests.rs"]
mod tests;
