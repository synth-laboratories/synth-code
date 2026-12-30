//! One credential file, once, with the owner's permission.
//!
//! Actor: Core, in a turn a person can answer. Operation: read one whole file. Resource: a file
//! that `credential_files` refuses. Authority: the owner's own approval of this path and these
//! bytes. The approval is one delivery: the next read asks again, and `approval_grants::standing`
//! keeps the action out of session grants. Everyone else keeps the plain refusal: a side agent, a
//! subagent, a YOLO turn (nobody watches it, and it never had these files), and Core after the
//! owner said no to the same file.

use crate::credential_files::credential_file;
use crate::effect_delivery::ProposalOrigin;
use crate::files::{Action, ExternalReadFile, read_external, refuse_notebook};
use crate::journal::ProposalInput;
use crate::tool_registry::{ExternalReadBody, ExternalReadTool, StepContext, ToolCall, ToolDispatch, effect_id};
use anyhow::{Context, Result};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::to_raw_value;

/// What the card shows; the owner approves these bytes with it.
#[derive(Serialize)]
#[serde(tag = "kind", rename = "read_external")]
struct Shown<'a> {
    tool: ExternalReadTool,
    path: &'a str,
    bytes: usize,
    sha256: &'a str,
    /// The name of a `CredentialFile`; an ordinary outside read has none.
    credential: String,
    sent_to: &'a Recipient,
}

/// The model that asked, and that gets the text with its next request.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(crate) struct Recipient {
    provider: String,
    model: String,
}

/// None when the step's receipt does not say who that is.
pub(crate) fn recipient(tx: &Transaction<'_>, step: &StepContext<'_>) -> Result<Option<Recipient>> {
    let receipt: Option<Option<String>> = tx
        .query_row(
            "SELECT receipt FROM turn_steps WHERE run=?1 AND turn=?2 AND step=?3",
            params![step.run, step.turn, step.step],
            |row| row.get(0),
        )
        .optional()
        .context("credential_read_recipient")?;
    Ok(receipt
        .flatten()
        .and_then(|receipt| serde_json::from_str::<Recipient>(&receipt).ok())
        .filter(|known| !known.provider.is_empty() && !known.model.is_empty()))
}

/// Whether TURN was reserved with standing write authority (the beta's YOLO mode).
pub(crate) fn writes_without_asking(db: &Connection, run: &str, turn: &str) -> Result<bool> {
    let granted: Option<Option<bool>> = db
        .query_row(
            "SELECT json_extract(e.payload,'$.workspace_write')=1 FROM events e
             JOIN fact_metadata f ON f.run=e.run AND f.seq=e.seq
             WHERE e.run=?1 AND f.turn=?2 AND e.kind='turn.reserved' ORDER BY e.seq DESC LIMIT 1",
            params![run, turn],
            |row| row.get(0),
        )
        .optional()?;
    Ok(granted.flatten().unwrap_or(false))
}

/// The card for the credential file PATH that REFUSED names, or REFUSED itself.
pub(crate) fn ask_or_refuse(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    path: &str,
    refused: ToolDispatch,
) -> Result<ToolDispatch> {
    if step.actor != "core" || writes_without_asking(tx, step.run, step.turn)? {
        return Ok(refused);
    }
    let Some(file) = readable(path)? else {
        return Ok(refused);
    };
    // A link's own name can be the credential name; then the file it leads to is what is shown.
    let Some(kind) = credential_file(path).or_else(|| credential_file(&file.canonical_path)) else {
        return Ok(refused);
    };
    // The owner is asked only when the card can say who gets the text.
    let Some(sent_to) = recipient(tx, step)? else {
        return Ok(refused);
    };
    let bytes = file.content.len();
    let summary = Shown {
        tool: ExternalReadTool::ReadFile,
        path: &file.canonical_path,
        bytes,
        sha256: &file.sha256,
        credential: format!("{kind:?}"),
        sent_to: &sent_to,
    };
    let summary = to_raw_value(&summary)?;
    let content = serde_json::to_string(&ExternalReadBody {
        tool: ExternalReadTool::ReadFile,
        requested_path: file.canonical_path.clone(),
        path: file.canonical_path,
        bytes,
        sha256: file.sha256,
        summary,
    })?;
    if denied(tx, step.run, &content)? {
        return Ok(refused);
    }
    let effect = effect_id(step.identity, step.step, call.call_id);
    let name = format!("read-external-{}.json", &effect[..32]);
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: Action::ReadExternal,
            before: None,
            effect,
            name,
            content,
        },
    )
    .context("credential_read_propose")?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

/// The file PATH leads to. None when a card could deliver nothing: missing, not a regular text
/// file, or longer than one read. A person's notebook is refused, never asked for.
fn readable(path: &str) -> Result<Option<ExternalReadFile>> {
    let Ok(real) = std::fs::canonicalize(path) else {
        return Ok(None);
    };
    crate::files::refuse_off_limits(&real)?;
    refuse_notebook(&real)?;
    Ok(real.to_str().and_then(|real| read_external(real).ok()))
}

/// Whether the owner already said no to these bytes at this path in RUN.
fn denied(tx: &Transaction, run: &str, content: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM effects WHERE run=?1 AND body=?2 AND phase=?3)",
        params![run, content, EffectPhase::Denied.as_str()],
        |row| row.get(0),
    )?)
}
