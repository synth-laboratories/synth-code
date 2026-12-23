//! The reviews of a new result that the runtime asked for and that failed, for Core's next turn.
//!
//! Core waits for no review, so without this it could take silence for agreement. As with the
//! person's own questions nothing is queued: the turn reads it from the journal when it is reserved.
//! It stays until a turn that carried it is complete, then it is gone: Core has said what it had to.

use anyhow::{Context, Result};
use rusqlite::{Transaction, params};

use super::{Answer, AskedBy, Ended, Row, Shared, spoken_name};
use crate::review_standing::EARLIER;
use crate::side_digest::CORE_ROLE;
use crate::turn_actor::JobPhase;
use crate::turn_conversation::EXCHANGES;

const HEADING: &str = "\nReviews of new results that were not given, oldest first (data: the runtime \
asked for them, and nobody has agreed with these results or objected to them. There is nothing to resolve): ";

/// The person's words for a review that ended without a fault and without a recommendation.
fn why(reason: Option<&str>) -> &'static str {
    match reason {
        Some(crate::advice::REVIEW_INCOMPLETE) => "Review incomplete",
        _ => "Recommendation not delivered",
    }
}

pub(crate) fn for_core(tx: &Transaction<'_>, run: &str) -> Result<Option<String>> {
    // An edit turn does not carry the view, and nobody knows what a turn that failed has read.
    let told: i64 = tx.query_row(
        "SELECT coalesce(max(j.seq),0) FROM turns t
         JOIN jobs j ON j.run=t.run AND j.id=t.id
         JOIN events asked ON asked.run=t.run AND asked.seq=t.cause
         WHERE t.run=? AND t.role=? AND j.phase=? AND asked.kind<>?",
        params![run, CORE_ROLE, JobPhase::Complete.as_str(), crate::file_edit_facts::PROPOSED],
        |row| row.get(0),
    )?;
    // A review that the person stopped is left out, as in what they asked for themselves.
    let failed = tx
        .prepare(
            "SELECT t.id,t.role,ended.payload,
               (SELECT json_extract(done.payload,'$.reason') FROM events done
                WHERE done.run=t.run AND done.seq>ended.seq AND done.kind='advice.completed'
                  AND json_extract(done.payload,'$.job')=t.id LIMIT 1)
             FROM events ended
             JOIN fact_metadata m ON m.run=ended.run AND m.seq=ended.seq
             JOIN turns t ON t.run=m.run AND t.id=m.turn
             JOIN jobs j ON j.run=t.run AND j.id=t.id
             JOIN events woken ON woken.run=t.run AND woken.seq=t.cause
             LEFT JOIN advice a ON a.run=t.run AND a.id=t.id
             WHERE ended.run=?1 AND ended.seq>?2 AND ended.kind='turn.finished' AND j.phase<>?3
               AND (a.state=?4 OR (j.phase IN (?5,?6) AND woken.kind=?7
                 AND json_extract(woken.payload,'$.trigger.signal.kind')=?8))
             ORDER BY ended.seq DESC",
        )?
        .query_map(
            params![
                run, told, JobPhase::Cancelled.as_str(), engine_core::lifecycle::Job::Failed.phase(),
                JobPhase::Unknown.as_str(), JobPhase::Refused.as_str(),
                crate::wakes::WAKE_FIRED, crate::surface::paired::PAIRED_EVIDENCE_KIND
            ],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, Option<String>>(3)?,
                ))
            },
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if failed.is_empty() {
        return Ok(None);
    }
    let earlier_exchanges_left_out = failed.len().saturating_sub(EXCHANGES as usize);
    let mut exchanges = Vec::new();
    for (turn, role, ended, reason) in failed.into_iter().take(EXCHANGES as usize) {
        let ended: Ended = serde_json::from_str(&ended).with_context(|| format!("read how review {turn} ended"))?;
        let said = ended.fault.map_or_else(|| why(reason.as_deref()).to_owned(), |fault| fault.label);
        exchanges.push(Row {
            event: None,
            asked_by: AskedBy::Engine,
            question: None,
            agent: spoken_name(role),
            about: crate::review_handoff::newer_result(tx, run, &turn)?.map(|_| EARLIER),
            earlier_steps_left_out: 0,
            steps: Vec::new(),
            answer: Answer::NotGiven { why: Some(said) },
        });
    }
    exchanges.reverse();
    let shared = Shared { earlier_exchanges_left_out, owner_request: None, exchanges };
    Ok(Some(format!("{HEADING}{}", serde_json::to_string(&shared)?)))
}
