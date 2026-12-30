//! The summary a checkpoint step writes is the agent's note to itself, not an answer.
//!
//! When a long turn's context fills up, one step asks the model for a checkpoint
//! (`step_context`). The steps after it start from that text. The person is never shown it as a
//! reply: it does not stream, and it settles as a `step.checkpoint_written` fact, never as
//! `message.completed`. A client draws one quiet row for it and opens the text on request.
//!
//! Journals written before this carry the text as a message. [`STEP_COLUMN`] finds the step it
//! answered, by the message id in the step's own receipt, and [`project`] reads the event as
//! the fact it would be today. The stored journal does not change.

use std::collections::BTreeMap;

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::history_contract::{HistoryChange, WireValue};
use crate::turn_facts::StoredText;

/// The journal kind of a checkpoint step's text.
pub(crate) const CHECKPOINT_WRITTEN: &str = "step.checkpoint_written";

/// What the live row says while the checkpoint is written.
pub(crate) const WRITING_LABEL: &str = "Summarising context…";

/// Why a step was sent.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) enum StepPurpose {
    /// The turn's own work: its text is for the person.
    #[default]
    Work,
    /// A context checkpoint: its text is for the model's next steps.
    Checkpoint,
}

impl StepPurpose {
    pub(crate) const fn of(checkpoint_request: bool) -> Self {
        if checkpoint_request { Self::Checkpoint } else { Self::Work }
    }
}

/// The durable `step.checkpoint_written` payload.
#[derive(Debug, Deserialize, PartialEq, Eq, Serialize)]
pub(crate) struct CheckpointWrittenFact {
    pub(crate) step: u32,
    pub(crate) role: String,
    pub(crate) message_id: String,
    pub(crate) index: usize,
    #[serde(flatten)]
    pub(crate) text: StoredText,
}

/// The turn's latest checkpoint step.
pub(crate) fn latest_step(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<u32>> {
    Ok(tx
        .query_row(
            "SELECT step FROM turn_step_context WHERE run=? AND turn=? AND checkpoint_request=1
             ORDER BY step DESC LIMIT 1",
            params![run, turn],
            |row| row.get(0),
        )
        .optional()?)
}

/// The checkpoint step whose text a `message.completed` row `e` (metadata `f`) carries; NULL for
/// every other event.
pub(crate) const STEP_COLUMN: &str = "CASE WHEN e.kind='message.completed' THEN (
        SELECT c.step FROM turn_step_context c JOIN turn_steps s USING(run,turn,step),
             json_each(s.receipt,'$.messages') said
        WHERE c.run=e.run AND c.turn=f.turn AND c.checkpoint_request=1
          AND json_extract(said.value,'$.message_id')=json_extract(e.payload,'$.message_id')
        LIMIT 1) END AS checkpoint_step";

/// Read an older journal's checkpoint message as the fact it would be today.
pub(crate) fn project(
    step: u32,
    kind: &mut String,
    payload: &mut BTreeMap<String, WireValue>,
    change: &mut Option<HistoryChange>,
) -> Result<()> {
    CHECKPOINT_WRITTEN.clone_into(kind);
    payload.retain(|field, _| matches!(field.as_str(), "role" | "message_id" | "index" | "text" | "text_ref"));
    payload.insert("step".to_owned(), serde_json::from_str(&step.to_string())?);
    if let Some(change) = change {
        change.upsert = None;
    }
    Ok(())
}
