//! What a message about a result says of that result: whether a newer one has arrived, and the
//! exact evidence. The message itself is a sentence for people, so the sequences stand beside it.
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::review_handoff::{FINISHED, newer_result};

/// The `agent.message` and `advisor.review.finished` field that names the newer result.
/// Absent while the result is the newest, and in journals from before the field.
pub(crate) const NEWER_RESULT: &str = "newer_result_seq";

/// The words for the recipient. A person reads `Stale` beside the sender's name.
pub(crate) const EARLIER: &str = "an earlier result; a newer one has arrived since the review of it was asked for";

#[derive(Deserialize, Serialize)]
struct Cited {
    source: String,
    seq: i64,
    record: String,
}

/// The facts beside a delivered message. Nothing is written for a message without them.
#[derive(Default, Serialize)]
pub(crate) struct Standing {
    /// The tool that answers this message: only a typed recommendation has one.
    #[serde(skip_serializing_if = "Option::is_none")]
    answer_with: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    about: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    newer_result_seq: Option<i64>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    evidence: Vec<Cited>,
}

/// The turn that wrote the message `event`, or the one that a forwarded message came from.
pub(crate) fn author_turn(tx: &Transaction<'_>, run: &str, event: i64) -> Result<Option<String>> {
    Ok(tx
        .query_row(
            "SELECT f.turn FROM events e JOIN fact_metadata f
               ON f.run=e.run AND f.seq=COALESCE(json_extract(e.payload,'$.forward_message_seq'),e.seq)
             WHERE e.run=? AND e.seq=? AND e.kind='agent.message'",
            params![run, event],
            |row| row.get(0),
        )
        .optional()?
        .flatten())
}

/// The standing of the message `event` now, when its recipient reads it.
pub(crate) fn of(tx: &Transaction<'_>, run: &str, event: i64) -> Result<Standing> {
    let Some(turn) = author_turn(tx, run, event)? else {
        return Ok(Standing::default());
    };
    let newer_result_seq = newer_result(tx, run, &turn)?;
    let review: Option<(Option<String>, bool)> = tx
        .query_row(
            "SELECT json_extract(payload,'$.evidence'),
                json_extract(payload,'$.outcome')='recommend' AND json_extract(payload,'$.recipient')='core'
             FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.message_seq')=?",
            params![run, FINISHED, event],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let (cited, recommends) = review.unwrap_or_default();
    Ok(Standing {
        answer_with: recommends.then_some(crate::handoff_disposition::RESOLVE.name),
        about: newer_result_seq.map(|_| EARLIER),
        newer_result_seq,
        evidence: cited.map(|raw| serde_json::from_str(&raw)).transpose()?.unwrap_or_default(),
    })
}
