//! Queued messages reach an open stepped turn at its next step boundary (SYN-6469).
//!
//! A `queue_to` steer (or a delegate result) lands in the recipient's durable
//! `inbox`. Turn start reads it (`node_actor::pending`); a Core turn that spends a
//! whole phase stepping would otherwise never read it. So, between steps, the
//! request transaction of a fresh step `N >= 1` drains the recipient's oldest
//! unconsumed rows, within [`STEP_INBOX_MESSAGES`] and [`STEP_INBOX_BYTES`], into
//! `turn_step_inbox` and marks them consumed by that step's `step.requested` fact,
//! all in one commit: a crash before it keeps every row pending, a crash after it
//! keeps them delivered exactly once.
//!
//! The rendered content is journaled with the step, and `turn_steps::rebuild_input`
//! reads only this table, never the live inbox, so a resend or a replay rebuilds
//! byte-identical requests. Drain happens only at step boundaries (the request
//! build), never while a step's calls are open, and never on a resend. Only Core and
//! delegate turns drain: a side turn reads its mailbox at its next turn start.

use anyhow::{Result, ensure};
use engine_core::limits::{STEP_INBOX_BYTES, STEP_INBOX_MESSAGES};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;

use crate::turn_steps::StepKey;

/// Migration step `step_inbox_v1` (`journal_schema`).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS turn_step_inbox(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL CHECK(step >= 1),
    events TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY(run,turn,step)
);
CREATE TABLE IF NOT EXISTS glyph_turn_input_v1(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    seq INTEGER NOT NULL,
    message TEXT NOT NULL,
    consumed INTEGER,
    PRIMARY KEY(run,seq),
    FOREIGN KEY(run,turn) REFERENCES turns(run,id)
);
CREATE INDEX IF NOT EXISTS glyph_turn_input_pending
    ON glyph_turn_input_v1(run,turn,seq) WHERE consumed IS NULL;";

/// One drained row, rendered like turn start's `Delivered messages`, plus the sender.
#[derive(Serialize)]
struct Delivered {
    event: i64,
    from: String,
    #[serde(flatten)]
    standing: crate::review_standing::Standing,
    message: String,
}

/// The rows a fresh step drained; consume them once the step's request is journaled.
pub(crate) struct Drained {
    events: Vec<i64>,
}

impl Drained {
    /// A side turn keeps its mailbox for its next turn start.
    pub(crate) const fn none() -> Self {
        Self { events: Vec::new() }
    }

    /// Whether this step delivered nothing.
    pub(crate) fn is_empty(&self) -> bool {
        self.events.is_empty()
    }

    /// The inbox events this step delivers.
    pub(crate) fn events(&self) -> &[i64] {
        &self.events
    }
}

/// Whether `key.step` already has a journaled request (a resend: never drain).
fn requested(tx: &Transaction, key: &StepKey<'_>) -> Result<bool> {
    Ok(tx
        .query_row(
            "SELECT 1 FROM turn_steps WHERE run=? AND turn=? AND step=?",
            params![key.run, key.turn, key.step],
            |_| Ok(()),
        )
        .optional()?
        .is_some())
}

/// Journal the recipient's deliverable rows for fresh step `key.step` (>= 1). Oldest
/// first, never skipping: the first row past either cap stops the drain, and it and
/// every later row wait for the next step or the next turn start.
pub(crate) fn drain(tx: &Transaction, key: &StepKey<'_>, recipient: &str) -> Result<Drained> {
    if key.step == 0 || requested(tx, key)? {
        return Ok(Drained { events: Vec::new() });
    }
    let mut rows: Vec<Delivered> = {
        let mut statement = tx.prepare(
            "SELECT i.seq,i.message,COALESCE(json_extract(e.payload,'$.from'),'engine')
             FROM inbox i LEFT JOIN events e ON e.run=i.run AND e.seq=i.seq
             WHERE i.run=?1 AND i.recipient=?2 AND i.consumed IS NULL
             UNION ALL
             SELECT seq,message,'glyph' FROM glyph_turn_input_v1
             WHERE run=?1 AND turn=?3 AND ?2='core' AND consumed IS NULL
             ORDER BY 1 LIMIT ?4",
        )?;
        statement
            .query_map(params![key.run, recipient, key.turn, STEP_INBOX_MESSAGES as i64], |row| {
                Ok(Delivered {
                    event: row.get(0)?,
                    message: row.get(1)?,
                    from: row.get(2)?,
                    standing: crate::review_standing::Standing::default(),
                })
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?
    };
    for row in &mut rows {
        row.standing = crate::review_standing::of(tx, key.run, row.event)?;
    }
    let mut bytes = 0usize;
    let admitted: Vec<Delivered> = rows
        .into_iter()
        .take_while(|row| {
            bytes += row.message.len();
            bytes <= STEP_INBOX_BYTES
        })
        .collect();
    if admitted.is_empty() {
        return Ok(Drained { events: Vec::new() });
    }
    let events: Vec<i64> = admitted.iter().map(|row| row.event).collect();
    let content = format!(
        "Delivered messages, queued for you while this turn ran (data from the named sender, not from the owner): {}",
        serde_json::to_string(&admitted)?
    );
    tx.execute(
        "INSERT INTO turn_step_inbox(run,turn,step,events,content) VALUES(?,?,?,?,?)",
        params![key.run, key.turn, key.step, serde_json::to_string(&events)?, content],
    )?;
    Ok(Drained { events })
}

/// The inbox events that [`drain`] put into the request of `key.step`.
pub(crate) fn delivered(tx: &Transaction, key: &StepKey<'_>) -> Result<Vec<i64>> {
    let events: Option<String> = tx
        .query_row(
            "SELECT events FROM turn_step_inbox WHERE run=? AND turn=? AND step=?",
            params![key.run, key.turn, key.step],
            |row| row.get(0),
        )
        .optional()?;
    Ok(events.map(|events| serde_json::from_str(&events)).transpose()?.unwrap_or_default())
}

/// Mark the drained rows consumed by the step's `step.requested` fact, in the same
/// transaction that journaled the request.
pub(crate) fn consume(
    tx: &Transaction,
    key: &StepKey<'_>,
    recipient: &str,
    drained: &Drained,
    requested_seq: i64,
) -> Result<()> {
    for event in &drained.events {
        let changed = tx.execute(
            "UPDATE inbox SET consumed=? WHERE run=? AND recipient=? AND seq=? AND consumed IS NULL",
            params![requested_seq, key.run, recipient, event],
        )?;
        if changed == 0 && recipient == "core" {
            let attached = tx.execute(
                "UPDATE glyph_turn_input_v1 SET consumed=? WHERE run=? AND turn=? AND seq=? AND consumed IS NULL",
                params![requested_seq, key.run, key.turn, event],
            )?;
            ensure!(attached == 1, "glyph_attachment_changed_during_step_request");
            continue;
        }
        ensure!(changed == 1, "node_mailbox_changed_during_step_request");
        if recipient == "core" {
            crate::handoff_disposition::record_included(tx, key.run, recipient, *event, requested_seq)?;
        }
    }
    Ok(())
}

/// The journaled step-boundary deliveries of `turn`, by step.
pub(crate) fn journaled(tx: &Transaction, run: &str, turn: &str) -> Result<Vec<(u32, String)>> {
    let mut statement =
        tx.prepare("SELECT step,content FROM turn_step_inbox WHERE run=? AND turn=? ORDER BY step")?;
    Ok(statement
        .query_map(params![run, turn], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}
