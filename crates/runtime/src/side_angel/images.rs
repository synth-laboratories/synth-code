//! Whether the bound Advisor is shown a pinned PNG, and the request part that shows it.
//! The decision is journaled with the read and the bytes stay in the run's blob store, so a
//! rebuilt request carries the picture that was first sent.
use super::*;
use crate::budgets::LIMITS;
use crate::call_output::CallOutput;
use crate::model_catalog::{ImageInput, image_input};

/// Base64 adds a third, so half the adapter's request line of PNG bytes leaves a third of the
/// line for instructions and text.
pub(super) fn turn_bytes_max() -> u64 {
    (LIMITS.adapter_line_bytes / 2) as u64
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "state", rename_all = "snake_case")]
pub(super) enum Shown {
    Attached,
    NotViewed { reason: NotViewed },
}

impl Shown {
    /// The stored `state` of [`Shown::Attached`].
    const ATTACHED: &'static str = "attached";
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(super) enum NotViewed {
    ProviderTextOnly,
    ModelTextOnly,
    ModelInputsUnreported,
    ModelUnlisted,
    TurnImageBytesExhausted,
}

pub(super) fn decide(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    b: &Binding,
    bytes: usize,
) -> Result<Shown> {
    let reason = match image_input(tx, run, &b.provider, &b.model)? {
        ImageInput::Accepted => {
            let sent: u64 = tx.query_row(
                "SELECT COALESCE(SUM(json_extract(evidence,'$.bytes')),0) FROM angel_reads
                 WHERE run=? AND turn=? AND json_extract(evidence,'$.image.state')=?",
                params![run, turn, Shown::ATTACHED],
                |row| row.get(0),
            )?;
            if sent.saturating_add(bytes as u64) <= turn_bytes_max() {
                return Ok(Shown::Attached);
            }
            NotViewed::TurnImageBytesExhausted
        }
        ImageInput::ProviderTextOnly => NotViewed::ProviderTextOnly,
        ImageInput::ModelTextOnly => NotViewed::ModelTextOnly,
        ImageInput::ModelInputsUnreported => NotViewed::ModelInputsUnreported,
        ImageInput::ModelUnlisted => NotViewed::ModelUnlisted,
    };
    Ok(Shown::NotViewed { reason })
}

/// The fields of a settled `advisor_read` this module acts on; the others stay in the text.
#[derive(Deserialize)]
struct Settled {
    output: Option<Read>,
}

#[derive(Deserialize)]
struct Read {
    reference: Option<Reference>,
}

#[derive(Deserialize)]
struct Reference {
    sha256: String,
    bytes: u64,
    image: Option<Shown>,
}

/// The next request's payload for a settled call: its text, with the picture when it was attached.
pub(crate) fn call_output(
    tx: &Transaction<'_>,
    run: &str,
    tool: &str,
    text: String,
) -> Result<CallOutput> {
    if tool != super::evidence::READ {
        return Ok(CallOutput::Text(text));
    }
    let settled: Settled = serde_json::from_str(&text).context("advisor_read_output_invalid")?;
    match settled.output.and_then(|read| read.reference) {
        Some(Reference {
            sha256,
            bytes,
            image: Some(Shown::Attached),
        }) => {
            let png = crate::blobs::body(tx, run, &sha256, bytes, turn_bytes_max())?;
            Ok(CallOutput::with_png(text, &png))
        }
        Some(_) | None => Ok(CallOutput::Text(text)),
    }
}
