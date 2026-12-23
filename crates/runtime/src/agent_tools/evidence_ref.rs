//! Evidence citations side agents put in notice text (SYN-6492).
//!
//! One ref names one item of one Hillclimb run's evidence at the revision the agent read:
//!
//! ```text
//! hc://<run>/research_log.jsonl#L<line>@<bytes>:<sha256>   a research-log line (1-based)
//! hc://<run>/glyph.ndjson#seq=<seq>@<bytes>:<sha256>       a Glyph trace-stream event by `seq`
//! hc://<run>/receipts.json#candidate=<id>@<bytes>:<sha256> a GEPA candidate's valset receipt
//! ```
//!
//! The run qualifies the source, the same way Hillclimb's MCP refs do
//! (`<run>/research_log.jsonl#L4`). The revision is the source's size and SHA-256 when it was
//! read. The research log and Glyph stream are append-only: a ref stays [`EvidenceState::Current`]
//! while the cited prefix (`bytes` long) is unchanged, so later appends do not invalidate it.
//! `receipts.json` is one document: any change to it is [`EvidenceState::Changed`].
//!
//! Refs ride inside `agent.notice` text: the journal keeps the text, so a reattached client
//! re-parses the same refs. `python/synth_code/evidence_refs.py` is the client mirror; both
//! parsers run `src/agent_tools/fixtures/evidence_ref_vectors.json`.

use serde::Serialize;
use sha2::{Digest, Sha256};

/// Every ref starts with this scheme.
pub(crate) const SCHEME: &str = "hc://";
/// Bound on a run id or candidate id.
const ID_CHARS: usize = 128;
/// Bound on the refs one notice may carry.
pub(crate) const REFS_PER_NOTICE: usize = 8;

/// Which evidence source a ref names.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum EvidenceSource {
    ResearchLog,
    Glyph,
    Receipts,
}

impl EvidenceSource {
    /// The file name inside the run's evidence directory, also the ref's path segment.
    pub(crate) fn file(self) -> &'static str {
        match self {
            Self::ResearchLog => "research_log.jsonl",
            Self::Glyph => "glyph.ndjson",
            Self::Receipts => "receipts.json",
        }
    }

    fn from_file(file: &str) -> Option<Self> {
        [Self::ResearchLog, Self::Glyph, Self::Receipts].into_iter().find(|source| source.file() == file)
    }

    /// Append-only sources check only the cited prefix.
    fn append_only(self) -> bool {
        !matches!(self, Self::Receipts)
    }
}

/// The exact item inside a source.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", content = "value", rename_all = "snake_case")]
pub(crate) enum Locator {
    /// 1-based research-log line.
    Line(u64),
    /// Glyph trace-stream `seq`.
    Seq(u64),
    /// GEPA `candidate_idx` (decimal) or another candidate id.
    Candidate(String),
}

/// Size and SHA-256 of a source (or, for append-only sources, of the cited prefix).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct Revision {
    pub(crate) bytes: u64,
    pub(crate) sha256: String,
}

impl Revision {
    pub(crate) fn of(content: &[u8]) -> Self {
        Self { bytes: content.len() as u64, sha256: hex(&Sha256::digest(content)) }
    }
}

/// One parsed citation.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct EvidenceRef {
    pub(crate) run: String,
    pub(crate) source: EvidenceSource,
    pub(crate) locator: Locator,
    pub(crate) revision: Revision,
}

/// Why a ref failed to parse. Codes match `evidence_refs.py` `EvidenceRefErrorCode`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum EvidenceRefError {
    /// Not `hc://<run>/<source>#<locator>@<bytes>:<sha256>`.
    RefShapeInvalid,
    /// The run id is empty, too long, or has characters outside `[A-Za-z0-9._:-]`.
    RefRunInvalid,
    /// The source is not `research_log.jsonl`, `glyph.ndjson` or `receipts.json`.
    RefSourceUnknown,
    /// The locator does not fit its source (`L<n>`, `seq=<n>`, `candidate=<id>`).
    RefLocatorInvalid,
    /// The revision is not `<bytes>:<64 lowercase hex>`.
    RefRevisionInvalid,
    /// A notice carries more than [`REFS_PER_NOTICE`] refs.
    RefsTooMany,
}

impl EvidenceRef {
    pub(crate) fn parse(token: &str) -> Result<Self, EvidenceRefError> {
        let rest = token.strip_prefix(SCHEME).ok_or(EvidenceRefError::RefShapeInvalid)?;
        let (target, revision) = rest.rsplit_once('@').ok_or(EvidenceRefError::RefShapeInvalid)?;
        let (path, locator) = target.split_once('#').ok_or(EvidenceRefError::RefShapeInvalid)?;
        let (run, file) = path.split_once('/').ok_or(EvidenceRefError::RefShapeInvalid)?;
        if !valid_run(run) {
            return Err(EvidenceRefError::RefRunInvalid);
        }
        let source = EvidenceSource::from_file(file).ok_or(EvidenceRefError::RefSourceUnknown)?;
        let locator = parse_locator(source, locator).ok_or(EvidenceRefError::RefLocatorInvalid)?;
        let revision = parse_revision(revision).ok_or(EvidenceRefError::RefRevisionInvalid)?;
        Ok(Self { run: run.to_owned(), source, locator, revision })
    }

    /// The canonical text; `parse(render(r)) == r`.
    pub(crate) fn render(&self) -> String {
        let locator = match &self.locator {
            Locator::Line(line) => format!("L{line}"),
            Locator::Seq(seq) => format!("seq={seq}"),
            Locator::Candidate(id) => format!("candidate={id}"),
        };
        format!(
            "{SCHEME}{}/{}#{locator}@{}:{}",
            self.run,
            self.source.file(),
            self.revision.bytes,
            self.revision.sha256
        )
    }
}

/// Whether `run` can qualify a ref: `[A-Za-z0-9._:-]`, 1 to 128 characters. `:` admits the
/// source-qualified ids the experiments follower uses (`gepa-ai:<seed>:<commit>`).
pub(crate) fn valid_run(run: &str) -> bool {
    valid_id(run, |c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | ':' | '-'))
}

fn valid_id(id: &str, allowed: impl Fn(char) -> bool) -> bool {
    !id.is_empty() && id.len() <= ID_CHARS && id.chars().all(allowed)
}

/// A positive decimal without sign or leading zeros.
fn positive(digits: &str) -> Option<u64> {
    if digits.is_empty() || digits.starts_with('0') || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    digits.parse().ok()
}

/// A non-negative decimal without sign or leading zeros (`0` itself allowed).
fn natural(digits: &str) -> Option<u64> {
    if digits == "0" { Some(0) } else { positive(digits) }
}

fn parse_locator(source: EvidenceSource, raw: &str) -> Option<Locator> {
    match source {
        EvidenceSource::ResearchLog => positive(raw.strip_prefix('L')?).map(Locator::Line),
        EvidenceSource::Glyph => natural(raw.strip_prefix("seq=")?).map(Locator::Seq),
        EvidenceSource::Receipts => {
            let id = raw.strip_prefix("candidate=")?;
            valid_id(id, |c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-' | ':'))
                .then(|| Locator::Candidate(id.to_owned()))
        }
    }
}

fn parse_revision(raw: &str) -> Option<Revision> {
    let (bytes, sha256) = raw.split_once(':')?;
    let bytes = natural(bytes)?;
    let hex_ok = sha256.len() == 64 && sha256.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
    hex_ok.then(|| Revision { bytes, sha256: sha256.to_owned() })
}

/// Characters a ref token may contain; anything else ends it.
fn token_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-' | ':' | '/' | '#' | '=' | '@')
}

/// Every ref in `text`, in order. A token that starts with [`SCHEME`] must parse: a notice with
/// a malformed ref is refused, never shown with a dead link. Trailing `.` and `,` end a sentence,
/// not a ref (a revision ends in hex).
pub(crate) fn refs_in(text: &str) -> Result<Vec<EvidenceRef>, EvidenceRefError> {
    let mut refs = Vec::new();
    let mut rest = text;
    while let Some(start) = rest.find(SCHEME) {
        let tail = &rest[start..];
        let end = tail.find(|c: char| !token_char(c)).unwrap_or(tail.len());
        let token = tail[..end].trim_end_matches(['.', ',']);
        refs.push(EvidenceRef::parse(token)?);
        if refs.len() > REFS_PER_NOTICE {
            return Err(EvidenceRefError::RefsTooMany);
        }
        rest = &tail[end..];
    }
    Ok(refs)
}

/// Whether the cited bytes are still what the agent read.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub(crate) enum EvidenceState {
    /// The cited revision (prefix, for append-only sources) is unchanged.
    Current,
    /// The source is gone or shorter than the cited prefix.
    Unavailable { code: UnavailableCode },
    /// The cited bytes changed; `observed` is the current revision of the same span.
    Changed { observed: Revision },
}

/// Why cited evidence cannot be shown.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum UnavailableCode {
    /// No file at the source path (Hillclimb `run_evidence_unavailable`).
    RunEvidenceUnavailable,
    /// The source is shorter than the cited prefix: it was truncated or replaced.
    SourceTruncated,
    /// The revision holds, but the locator names no item inside the cited bytes.
    ItemNotFound,
    /// The source is over the read bound (`evidence.rs` `SOURCE_BYTES`).
    SourceTooLarge,
}

/// Compare `current` (the source's bytes now, `None` when absent) to the cited revision.
pub(crate) fn check(reference: &EvidenceRef, current: Option<&[u8]>) -> EvidenceState {
    let Some(current) = current else {
        return EvidenceState::Unavailable { code: UnavailableCode::RunEvidenceUnavailable };
    };
    let cited = &reference.revision;
    let span = if reference.source.append_only() {
        let Some(prefix) = usize::try_from(cited.bytes).ok().and_then(|bytes| current.get(..bytes)) else {
            return EvidenceState::Unavailable { code: UnavailableCode::SourceTruncated };
        };
        prefix
    } else {
        current
    };
    let observed = Revision::of(span);
    if observed == *cited { EvidenceState::Current } else { EvidenceState::Changed { observed } }
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

#[cfg(test)]
#[path = "evidence_ref_tests.rs"]
mod tests;
