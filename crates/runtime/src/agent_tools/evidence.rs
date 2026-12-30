//! `hillclimb_evidence` (SYN-6492): a bounded, read-only reader of the bound Hillclimb run's
//! evidence for side agents (granted to advisor and visualizer by their entries' `tools`).
//!
//! `cite` reads one item and returns the [`EvidenceRef`] to put in a notice; `resolve` re-reads
//! a ref and reports whether its revision still holds ([`EvidenceState`]). Only the run bound in
//! `hillclimb_evidence_scope` is readable: any other run is refused `run_out_of_scope` before a
//! transport is touched, so every transport refuses the same way.
//!
//! Reads go through [`EvidenceTransport`]; the handler uses [`LocalFiles`] over the bound
//! directory, and tests pass their own transport to [`evidence_with`].

use std::path::PathBuf;

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::evidence_ref::{EvidenceRef, EvidenceSource, EvidenceState, Locator, Revision, UnavailableCode, check};
use super::{LaneTool, once};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

/// The Hillclimb run (and its evidence directory) a Synth Code run may read.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS hillclimb_evidence_scope(
    run TEXT PRIMARY KEY REFERENCES runs, hillclimb_run TEXT NOT NULL, directory TEXT NOT NULL);";

/// Largest source one read loads; a larger source is `source_too_large`.
const SOURCE_BYTES: usize = 8 << 20;

/// The bound run: `directory` holds `research_log.jsonl`, `glyph.ndjson` and `receipts.json`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Scope {
    pub(crate) hillclimb_run: String,
    pub(crate) directory: PathBuf,
}

/// Bind `run` to one Hillclimb run's evidence (replaces an earlier binding).
pub(crate) fn bind(tx: &Transaction, run: &str, scope: &Scope) -> Result<()> {
    let directory = scope.directory.to_str().ok_or_else(|| anyhow::anyhow!("evidence_directory_not_utf8"))?;
    tx.execute(
        "INSERT INTO hillclimb_evidence_scope(run,hillclimb_run,directory) VALUES(?,?,?)
         ON CONFLICT(run) DO UPDATE SET hillclimb_run=excluded.hillclimb_run, directory=excluded.directory",
        params![run, scope.hillclimb_run, directory],
    )?;
    Ok(())
}

pub(crate) fn scope(tx: &Transaction, run: &str) -> Result<Option<Scope>> {
    Ok(tx
        .query_row("SELECT hillclimb_run,directory FROM hillclimb_evidence_scope WHERE run=?", [run], |row| {
            Ok(Scope { hillclimb_run: row.get(0)?, directory: PathBuf::from(row.get::<_, String>(1)?) })
        })
        .optional()?)
}

/// Whether every ref names `run`'s bound Hillclimb run. No refs is always in scope.
pub(crate) fn refs_in_scope(tx: &Transaction, run: &str, refs: &[EvidenceRef]) -> Result<bool> {
    if refs.is_empty() {
        return Ok(true);
    }
    let Some(scope) = scope(tx, run)? else { return Ok(false) };
    Ok(refs.iter().all(|reference| reference.run == scope.hillclimb_run))
}

/// One source's bytes as a transport read them.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum SourceRead {
    Bytes(Vec<u8>),
    Absent,
    TooLarge,
}

/// Where evidence bytes come from.
pub(crate) trait EvidenceTransport {
    fn read(&self, scope: &Scope, source: EvidenceSource) -> Result<SourceRead>;
}

/// The bound directory on this machine.
pub(crate) struct LocalFiles;

impl EvidenceTransport for LocalFiles {
    fn read(&self, scope: &Scope, source: EvidenceSource) -> Result<SourceRead> {
        use std::io::Read;
        #[cfg(unix)]
        use std::os::unix::fs::OpenOptionsExt;

        let path = scope.directory.join(source.file());
        let mut options = std::fs::OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC);
        let file = match options.open(&path) {
            Ok(file) => file,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                return Ok(SourceRead::Absent);
            }
            #[cfg(unix)]
            Err(error)
                if matches!(
                    error.raw_os_error(),
                    Some(libc::ELOOP | libc::ENXIO | libc::EISDIR)
                ) =>
            {
                return Ok(SourceRead::Absent);
            }
            Err(error) => return Err(error.into()),
        };
        let meta = file.metadata()?;
        if !meta.file_type().is_file() {
            return Ok(SourceRead::Absent);
        }
        if meta.len() > SOURCE_BYTES as u64 {
            return Ok(SourceRead::TooLarge);
        }
        let mut bytes = Vec::new();
        file.take(SOURCE_BYTES as u64 + 1).read_to_end(&mut bytes)?;
        if bytes.len() > SOURCE_BYTES {
            return Ok(SourceRead::TooLarge);
        }
        Ok(SourceRead::Bytes(bytes))
    }
}

#[derive(Deserialize)]
#[serde(tag = "query", rename_all = "snake_case", deny_unknown_fields)]
enum EvidenceQuery {
    /// One research-log line (1-based).
    CiteLine { line: u64 },
    /// One Glyph trace-stream event by `seq`.
    CiteSeq { seq: u64 },
    /// One GEPA candidate's valset receipt.
    CiteCandidate { candidate: String },
    /// Re-read a ref and report its state.
    Resolve { r#ref: String },
}

#[derive(Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
enum EvidenceOutput {
    /// The item, and the ref that cites it at the revision read.
    Cited { r#ref: String, item: Box<RawValue> },
    /// The ref's state; `item` only when current.
    Resolved {
        r#ref: String,
        #[serde(flatten)]
        state: EvidenceState,
        #[serde(skip_serializing_if = "Option::is_none")]
        item: Option<Box<RawValue>>,
    },
    /// Nothing to cite: the source or item is unavailable.
    Unavailable { source: EvidenceSource, code: UnavailableCode },
}

fn hillclimb_evidence(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    evidence_with(tx, step, call, &LocalFiles)
}

/// The handler over an explicit transport.
pub(crate) fn evidence_with(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    transport: &dyn EvidenceTransport,
) -> Result<ToolDispatch> {
    let Ok(query) = serde_json::from_str::<EvidenceQuery>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let Some(scope) = scope(tx, step.run)? else {
        return Ok(refused(ToolRefusalCode::RunOutOfScope));
    };
    let (source, locator, resolve) = match query {
        EvidenceQuery::CiteLine { line } => (EvidenceSource::ResearchLog, Locator::Line(line), None),
        EvidenceQuery::CiteSeq { seq } => (EvidenceSource::Glyph, Locator::Seq(seq), None),
        EvidenceQuery::CiteCandidate { candidate } => (EvidenceSource::Receipts, Locator::Candidate(candidate), None),
        EvidenceQuery::Resolve { r#ref } => {
            let Ok(reference) = EvidenceRef::parse(&r#ref) else {
                return Ok(refused(ToolRefusalCode::EvidenceRefInvalid));
            };
            // Guard: scope is checked before any transport read.
            if reference.run != scope.hillclimb_run {
                return Ok(refused(ToolRefusalCode::RunOutOfScope));
            }
            (reference.source, reference.locator.clone(), Some(reference))
        }
    };
    once(tx, step, call, |_| {
        let bytes = match transport.read(&scope, source)? {
            SourceRead::Bytes(bytes) => Some(bytes),
            SourceRead::Absent => None,
            SourceRead::TooLarge => {
                return complete(&EvidenceOutput::Unavailable { source, code: UnavailableCode::SourceTooLarge });
            }
        };
        let output = match resolve {
            Some(reference) => {
                let state = check(&reference, bytes.as_deref());
                let span = bytes.as_deref().map(|bytes| span(&reference, bytes));
                let (state, item) = match (state, span.map(|span| item(source, &locator, span)).transpose()?) {
                    (EvidenceState::Current, Some(None)) => {
                        (EvidenceState::Unavailable { code: UnavailableCode::ItemNotFound }, None)
                    }
                    (EvidenceState::Current, Some(Some(item))) => (EvidenceState::Current, Some(item)),
                    (state, _) => (state, None),
                };
                EvidenceOutput::Resolved { r#ref: reference.render(), state, item }
            }
            None => match bytes {
                None => EvidenceOutput::Unavailable { source, code: UnavailableCode::RunEvidenceUnavailable },
                Some(bytes) => match item(source, &locator, &bytes)? {
                    None => EvidenceOutput::Unavailable { source, code: UnavailableCode::ItemNotFound },
                    Some(item) => {
                        let reference = EvidenceRef {
                            run: scope.hillclimb_run.clone(),
                            source,
                            locator,
                            revision: Revision::of(&bytes),
                        };
                        EvidenceOutput::Cited { r#ref: reference.render(), item }
                    }
                },
            },
        };
        complete(&output)
    })
}

/// The bytes a ref vouches for: the cited prefix of an append-only source, else all of it.
fn span<'a>(reference: &EvidenceRef, bytes: &'a [u8]) -> &'a [u8] {
    match reference.source {
        EvidenceSource::Receipts => bytes,
        _ => usize::try_from(reference.revision.bytes).ok().and_then(|end| bytes.get(..end)).unwrap_or(bytes),
    }
}

/// The JSON item `locator` names inside `bytes`, or `None`.
fn item(source: EvidenceSource, locator: &Locator, bytes: &[u8]) -> Result<Option<Box<RawValue>>> {
    let text = std::str::from_utf8(bytes)?;
    let found = match (source, locator) {
        (EvidenceSource::ResearchLog, Locator::Line(line)) => {
            usize::try_from(*line).ok().and_then(|line| text.lines().nth(line.saturating_sub(1))).map(str::to_owned)
        }
        (EvidenceSource::Glyph, Locator::Seq(seq)) => text
            .lines()
            .find(|line| serde_json::from_str::<SeqProbe>(line).is_ok_and(|probe| probe.seq == Some(*seq)))
            .map(str::to_owned),
        (EvidenceSource::Receipts, Locator::Candidate(candidate)) => {
            let document: ReceiptsProbe = serde_json::from_str(text)?;
            document
                .receipts
                .into_iter()
                .find(|receipt| {
                    receipt.callback == VALSET_CALLBACK
                        && receipt.event.get("candidate_idx").is_some_and(|idx| idx.to_string() == *candidate)
                })
                .map(|receipt| serde_json::to_string(&receipt.raw))
                .transpose()?
        }
        _ => None,
    };
    found.map(RawValue::from_string).transpose().map_err(Into::into)
}

/// GEPA's evaluation of a candidate on the validation set: the retained result per candidate.
const VALSET_CALLBACK: &str = "on_valset_evaluated";

#[derive(Deserialize)]
struct SeqProbe {
    seq: Option<u64>,
}

#[derive(Deserialize)]
struct ReceiptsProbe {
    receipts: Vec<ReceiptProbe>,
}

struct ReceiptProbe {
    callback: String,
    event: serde_json::Map<String, serde_json::Value>,
    raw: serde_json::Value,
}

impl<'de> Deserialize<'de> for ReceiptProbe {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let raw = serde_json::Value::deserialize(deserializer)?;
        let callback = raw.get("callback").and_then(|value| value.as_str()).unwrap_or_default().to_owned();
        let event = raw.get("event").and_then(|value| value.as_object()).cloned().unwrap_or_default();
        Ok(Self { callback, event, raw })
    }
}

pub(crate) const HILLCLIMB_EVIDENCE: LaneTool = LaneTool {
    name: "hillclimb_evidence",
    description: "Read-only evidence of the bound Hillclimb run. `cite_line` (research log), `cite_seq` (Glyph stream), `cite_candidate` (GEPA valset receipt) return the item and an `hc://` ref to put in notify_user text; `resolve` re-checks a ref (current, changed, unavailable). Other runs are refused `run_out_of_scope`.",
    parameters: HILLCLIMB_EVIDENCE_SCHEMA,
    handler: hillclimb_evidence,
};

const HILLCLIMB_EVIDENCE_SCHEMA: &str = r#"{"type":"object","properties":{"query":{"enum":["cite_line","cite_seq","cite_candidate","resolve"]},"line":{"type":"integer","minimum":1},"seq":{"type":"integer","minimum":0},"candidate":{"type":"string"},"ref":{"type":"string"}},"required":["query"],"additionalProperties":false}"#;

#[cfg(test)]
#[path = "evidence_tests.rs"]
mod tests;

#[cfg(test)]
#[test]
fn local_evidence_enforces_the_open_file_limit() -> Result<()> {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_nanos();
    let directory =
        std::env::temp_dir().join(format!("local-evidence-{}-{nonce}", std::process::id()));
    std::fs::create_dir(&directory)?;
    let scope = Scope {
        hillclimb_run: "test".to_owned(),
        directory,
    };
    let path = scope.directory.join(EvidenceSource::Glyph.file());
    std::fs::File::create(&path)?.set_len(SOURCE_BYTES as u64 + 1)?;
    assert_eq!(
        LocalFiles.read(&scope, EvidenceSource::Glyph)?,
        SourceRead::TooLarge
    );
    std::fs::write(path, "line")?;
    assert_eq!(
        LocalFiles.read(&scope, EvidenceSource::Glyph)?,
        SourceRead::Bytes(b"line".to_vec())
    );
    std::fs::remove_dir_all(scope.directory)?;
    Ok(())
}
