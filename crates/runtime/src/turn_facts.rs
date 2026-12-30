//! Durable provider facts. Transient adapter text never enters this path.
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::{
    CancelReason, EntityId, Tool as CoreTool, ToolChange, ToolOutcome, Turn, TurnChange,
    TurnOutcome,
};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::provider_receipt::{ProviderReceipt, ProviderUsage, Wire, canonical, encoded_len};

use crate::{
    adapter_frames::{
        Approval, CommandAction, FileChange, FileChangeKind, Message, MessagePhase, Tool,
        ToolOutcome as AdapterToolOutcome, identity,
    },
    blobs::{self, BlobRef},
    budgets::{DIFF_ENTRY_OVERHEAD_BYTES, LIMITS},
    fault::{EngineFault, FaultCode},
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};

pub struct TurnFacts<'a> {
    pub tx: &'a Transaction<'a>,
    pub run: &'a str,
    pub turn: &'a str,
    pub reservation: i64,
    pub provider: &'a str,
    pub role: &'a str,
}

/// One journal pulse update, decoded once where the turn actor hands it to
/// the journal writer. The wire shapes are fixed by the adapter stream:
/// `{"steer":..,"accepted":..}`, `{"approval":{..}}`, or a `kind`-tagged fact.
#[derive(Clone, Debug, Deserialize)]
#[serde(untagged)]
pub(crate) enum PulseUpdate {
    Steering(SteeringAcknowledgement),
    Approval(ApprovalPulse),
    Fact(AdapterFact),
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SteeringAcknowledgement {
    #[serde(rename = "steer")]
    pub operation: String,
    pub accepted: bool,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ApprovalPulse {
    pub approval: Approval,
}

/// Typed refusal for a pulse update whose shape matches no closed variant.
#[derive(Debug)]
pub(crate) enum PulseRefusal {
    Unknown(serde_json::Error),
    Encode(serde_json::Error),
}

impl std::fmt::Display for PulseRefusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Unknown(error) => write!(f, "unknown_pulse_update: {error}"),
            Self::Encode(error) => write!(f, "unencodable_pulse_update: {error}"),
        }
    }
}

impl std::error::Error for PulseRefusal {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Unknown(error) | Self::Encode(error) => Some(error),
        }
    }
}

impl PulseUpdate {
    /// Encode a producer frame and decode it into the closed pulse union.
    /// The encoded bytes are exactly what the producer serializes.
    pub(crate) fn decode(update: &impl Serialize) -> Result<Self, PulseRefusal> {
        let bytes = serde_json::to_vec(update).map_err(PulseRefusal::Encode)?;
        serde_json::from_slice(&bytes).map_err(PulseRefusal::Unknown)
    }
}

#[derive(Clone, Debug, Deserialize)]
#[serde(tag = "kind")]
pub(crate) enum AdapterFact {
    #[serde(rename = "message.completed")]
    MessageCompleted(Message),
    /// The text of a checkpoint step (`checkpoint_text`).
    #[serde(rename = "step.checkpoint_written")]
    CheckpointWritten(Message),
    #[serde(rename = "tool.started")]
    ToolStarted(Tool),
    #[serde(rename = "tool.finished")]
    ToolFinished(Tool),
    #[serde(rename = "reasoning.summary")]
    ReasoningSummary { item: String, text: String },
    #[serde(rename = "file.changed")]
    FileChanged(FileChange),
}

#[derive(Clone, Copy)]
enum ToolFact {
    Started,
    Finished,
}

impl ToolFact {
    const fn kind(self) -> &'static str {
        match self {
            Self::Started => "tool.started",
            Self::Finished => "tool.finished",
        }
    }
}

#[derive(Deserialize)]
struct ToolScope {
    #[serde(rename = "kind")]
    tool_kind: String,
    target: String,
    parent_tool_id: Option<String>,
    actions: Vec<CommandAction>,
}

/// Text kept inline under the inline limit, or moved to a blob above it.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
pub(crate) enum StoredText {
    #[serde(rename = "text")]
    Inline(String),
    #[serde(rename = "text_ref")]
    Stored(BlobRef),
}

/// A receipt message after compaction: `text` or `text_ref`, never both.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
pub(crate) struct StoredMessage {
    pub(crate) message_id: String,
    pub(crate) index: usize,
    pub(crate) phase: MessagePhase,
    #[serde(flatten)]
    pub(crate) text: StoredText,
    pub(crate) stream_final: bool,
}

/// The durable `message.completed` payload.
#[derive(Debug, Deserialize, PartialEq, Eq, Serialize)]
struct CompletedMessageFact {
    #[serde(flatten)]
    message: StoredMessage,
    role: String,
    actor: String,
}

/// The durable `reasoning.summary` payload.
#[derive(Serialize)]
#[serde(tag = "kind", rename = "reasoning.summary")]
struct ReasoningFact {
    item: String,
    #[serde(flatten)]
    text: StoredText,
}

/// The durable `tool.started` / `tool.finished` payload: the adapter tool with
/// `tool_kind` spelled `kind` and the acting role attached.
#[derive(Deserialize, Serialize)]
struct StoredTool {
    tool_id: String,
    #[serde(rename = "kind")]
    tool_kind: String,
    target: String,
    #[serde(default)]
    actions: Vec<CommandAction>,
    #[serde(skip_serializing_if = "Option::is_none")]
    parent_tool_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    outcome: Option<StoredToolOutcome>,
    #[serde(skip_serializing_if = "Option::is_none")]
    exit_code: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    duration_ms: Option<u64>,
    #[serde(default)]
    preview: Vec<String>,
    #[serde(default)]
    omitted_lines: u64,
    #[serde(default)]
    touched: Vec<String>,
    #[serde(default)]
    inferred: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    replaced_by: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    folder: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    path: Option<String>,
    role: String,
}

/// The durable `file.changed` payload: the adapter change with its diff in a blob.
#[derive(Deserialize, Serialize)]
struct StoredFileChange {
    #[serde(skip_serializing_if = "Option::is_none")]
    tool_id: Option<String>,
    path: String,
    change: FileChangeKind,
    #[serde(skip_serializing_if = "Option::is_none")]
    rename_to: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    diff_ref: Option<BlobRef>,
}

/// One entry of the `turn.diff` manifest.
#[derive(Serialize)]
struct DiffEntry {
    #[serde(flatten)]
    change: StoredFileChange,
    seq: u64,
}

#[derive(Serialize)]
struct DiffManifest<'a> {
    version: u8,
    changes: &'a [DiffEntry],
}

/// Failure-only settlement metadata projected onto durable `turn.finished` facts.
pub(crate) struct FailureSettlementFact<'a> {
    pub(crate) upstream_acceptance: crate::turn_settlement::UpstreamAcceptance,
    pub(crate) completed_step_usage: Option<&'a crate::turn_settlement::CompletedStepUsage>,
}

/// The durable `turn.finished` payload.
#[derive(Serialize)]
struct TurnFinished<'a> {
    outcome: Outcome,
    message_ids: Vec<String>,
    role: &'a str,
    provider: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    fault: Option<&'a EngineFault>,
    #[serde(skip_serializing_if = "Option::is_none")]
    upstream_acceptance: Option<crate::turn_settlement::UpstreamAcceptance>,
    #[serde(skip_serializing_if = "Option::is_none")]
    completed_step_usage: Option<&'a crate::turn_settlement::CompletedStepUsage>,
    #[serde(skip_serializing_if = "Option::is_none")]
    receipt_ref: Option<BlobRef>,
    #[serde(skip_serializing_if = "Wire::is_absent")]
    usage: Wire<ProviderUsage>,
    #[serde(skip_serializing_if = "Option::is_none")]
    usage_ref: Option<BlobRef>,
    #[serde(skip_serializing_if = "Option::is_none")]
    edit_ref: Option<&'a BlobRef>,
    /// Calls that were sent again after their answer was lost. `usage` holds only the answers that came.
    #[serde(skip_serializing_if = "Option::is_none")]
    repeated_calls: Option<u32>,
}

/// What `finish` settled: the terminal fact cursor and the compacted receipt.
pub(crate) struct FinishedTurn {
    pub(crate) seq: i64,
    pub(crate) receipt: Option<ProviderReceipt<StoredMessage>>,
}

#[derive(Deserialize)]
struct StoredToolFinish {
    outcome: StoredToolOutcome,
    exit_code: Option<i32>,
    duration_ms: Option<u64>,
    inferred: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(untagged)]
enum StoredToolOutcome {
    Reported(AdapterToolOutcome),
    Inferred(InferredOutcome),
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum InferredOutcome {
    Incomplete,
}

impl TurnFacts<'_> {
    pub(crate) fn adapter_update(&self, fact: AdapterFact) -> Result<()> {
        match fact {
            AdapterFact::MessageCompleted(message) => self.message(&message),
            AdapterFact::CheckpointWritten(message) => self.checkpoint(message),
            AdapterFact::ToolStarted(tool) => self.tool(ToolFact::Started, tool),
            AdapterFact::ToolFinished(tool) => self.tool(ToolFact::Finished, tool),
            AdapterFact::ReasoningSummary { item, text } => {
                ensure!(identity(&item), "invalid_reasoning_identity");
                let text = self.inline_or_store(text)?;
                let fact = ReasoningFact {
                    item: item.clone(),
                    text,
                };
                self.append("reasoning.summary", SubjectId::Message(&item), fact)
            }
            AdapterFact::FileChanged(change) => self.file_changed(change),
        }
    }

    fn file_changed(&self, mut change: FileChange) -> Result<()> {
        ensure!(valid_path(&change.path), "invalid_file_change_path");
        match change.change {
            FileChangeKind::Rename => ensure!(
                change.rename_to.as_deref().is_some_and(
                    |destination| valid_path(destination) && destination != change.path
                ),
                "invalid_file_rename_destination"
            ),
            _ => ensure!(
                change.rename_to.is_none(),
                "unexpected_file_rename_destination"
            ),
        }
        let diff_ref = change
            .diff
            .take()
            .map(|diff| blobs::put(self.tx, self.run, diff.as_bytes()))
            .transpose()?;
        let payload = serde_json::to_value(StoredFileChange {
            tool_id: change.tool_id.clone(),
            path: change.path.clone(),
            change: change.change,
            rename_to: change.rename_to.clone(),
            diff_ref,
        })?;
        let (subject, cause) = if let Some(tool) = change.tool_id.as_deref() {
            ensure!(identity(tool), "invalid_file_change_tool");
            ensure!(
                self.tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND cause=?
                     AND kind='tool.started' AND json_extract(payload,'$.tool_id')=?)",
                    params![self.run, self.reservation, tool],
                    |row| row.get::<_, bool>(0),
                )?,
                "file_change_tool_without_start"
            );
            (SubjectId::Tool(tool), CauseRef::Tool(tool))
        } else {
            (SubjectId::Turn(self.turn), CauseRef::Turn(self.turn))
        };
        append_explicit(
            self.tx,
            self.run,
            "file.changed",
            self.reservation,
            payload,
            FactMetadata {
                actor: ActorRef::Provider(self.provider),
                cause,
                subject,
                turn: Some(self.turn),
                kind_version: 1,
            },
        )?;
        Ok(())
    }

    fn append_diff(&self) -> Result<()> {
        let max_changes = LIMITS.activity_bytes / DIFF_ENTRY_OVERHEAD_BYTES;
        let mut statement = self.tx.prepare(
            "SELECT seq,payload FROM events
             WHERE run=? AND cause=? AND kind='file.changed' ORDER BY seq LIMIT ?",
        )?;
        let query_limit = i64::try_from(max_changes + 1)?;
        let mut rows = statement.query(params![self.run, self.reservation, query_limit])?;
        let mut changes = Vec::new();
        let mut manifest_bytes = br#"{"version":1,"changes":[]}"#.len();
        while let Some(row) = rows.next()? {
            ensure!(
                changes.len() < max_changes,
                "turn_diff_entries_exceed_budget"
            );
            let entry = DiffEntry {
                seq: row.get(0)?,
                change: serde_json::from_str(&row.get::<_, String>(1)?)
                    .context("invalid_stored_file_change")?,
            };
            manifest_bytes += canonical(&entry)?.get().len() + 1;
            ensure!(
                manifest_bytes <= LIMITS.activity_bytes,
                "turn_diff_manifest_exceeds_budget"
            );
            changes.push(entry);
        }
        if changes.is_empty() {
            return Ok(());
        }
        let manifest = canonical(&DiffManifest {
            version: 1,
            changes: &changes,
        })?;
        let bytes = manifest.get().as_bytes();
        debug_assert!(bytes.len() <= manifest_bytes);
        let diff_ref = blobs::put(self.tx, self.run, bytes)?;
        append_explicit(
            self.tx,
            self.run,
            "turn.diff",
            self.reservation,
            json!({"turn": self.turn, "diff_ref": diff_ref}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(self.turn),
                subject: SubjectId::Turn(self.turn),
                turn: Some(self.turn),
                kind_version: 1,
            },
        )?;
        Ok(())
    }

    pub fn message(&self, message: &Message) -> Result<()> {
        ensure!(identity(&message.message_id), "invalid_message_identity");
        // A replayed message that already settled as chat stays chat: `acted` depends on
        // journal state (a later steer) that a replay must not reinterpret.
        if !self.message_completed(&message.message_id)? {
            if let Some(outcome) = crate::side_outcome::side_reply_outcome(
                self.tx, self.run, self.turn, self.role, &message.text,
            )? {
                return self.side_outcome(outcome, message);
            }
        }
        let payload = CompletedMessageFact {
            message: StoredMessage {
                message_id: message.message_id.clone(),
                index: message.index,
                phase: message.phase,
                text: self.inline_or_store(message.text.clone())?,
                stream_final: message.stream_final,
            },
            role: self.role.to_owned(),
            actor: self.role.to_owned(),
        };
        let prior: Option<String> = self
            .tx
            .query_row(
                "SELECT payload FROM events WHERE run=? AND cause=? AND kind='message.completed'
             AND json_extract(payload,'$.message_id')=?",
                params![self.run, self.reservation, message.message_id],
                |row| row.get(0),
            )
            .optional()?;
        if let Some(prior) = prior {
            ensure!(
                serde_json::from_str::<CompletedMessageFact>(&prior)
                    .context("invalid_stored_message")?
                    == payload,
                "message_completion_conflict"
            );
            return Ok(());
        }
        self.append(
            "message.completed",
            SubjectId::Message(&message.message_id),
            payload,
        )?;
        Ok(())
    }

    /// A checkpoint step's text is the agent's note to itself, never chat (`checkpoint_text`).
    fn checkpoint(&self, message: Message) -> Result<()> {
        ensure!(identity(&message.message_id), "invalid_message_identity");
        let step = crate::checkpoint_text::latest_step(self.tx, self.run, self.turn)?
            .context("checkpoint_text_without_checkpoint_step")?;
        // A step that is sent again after a restart answers with the same message.
        let written: bool = self.tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND cause=? AND kind=?
             AND json_extract(payload,'$.message_id')=?)",
            params![self.run, self.reservation, crate::checkpoint_text::CHECKPOINT_WRITTEN, message.message_id],
            |row| row.get(0),
        )?;
        if written {
            return Ok(());
        }
        let subject = SubjectId::Message(&message.message_id);
        let payload = crate::checkpoint_text::CheckpointWrittenFact {
            step,
            role: self.role.to_owned(),
            message_id: message.message_id.clone(),
            index: message.index,
            text: self.inline_or_store(message.text)?,
        };
        self.append(crate::checkpoint_text::CHECKPOINT_WRITTEN, subject, payload)
    }

    fn message_completed(&self, message_id: &str) -> Result<bool> {
        Ok(self.tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND cause=? AND kind='message.completed'
             AND json_extract(payload,'$.message_id')=?)",
            params![self.run, self.reservation, message_id],
            |row| row.get(0),
        )?)
    }

    /// A side agent's bare `ok` (quiet) or post-steer recap (acted) settles as a
    /// `side.outcome` fact, never as chat (SYN-6706).
    fn side_outcome(&self, outcome: crate::side_outcome::SideOutcomeKind, message: &Message) -> Result<()> {
        use crate::side_outcome::{SIDE_OUTCOME_KIND, SideOutcomeFact, SideOutcomeKind};
        let recap = match outcome {
            SideOutcomeKind::Quiet => None,
            SideOutcomeKind::Acted => Some(self.inline_or_store(message.text.clone())?),
        };
        let payload = SideOutcomeFact {
            outcome,
            role: self.role.to_owned(),
            turn: self.turn.to_owned(),
            message_id: message.message_id.clone(),
            index: message.index,
            recap,
        };
        let prior: Option<String> = self
            .tx
            .query_row(
                "SELECT payload FROM events WHERE run=? AND cause=? AND kind=?
             AND json_extract(payload,'$.message_id')=?",
                params![self.run, self.reservation, SIDE_OUTCOME_KIND, message.message_id],
                |row| row.get(0),
            )
            .optional()?;
        if let Some(prior) = prior {
            ensure!(
                serde_json::from_str::<SideOutcomeFact>(&prior)
                    .context("invalid_stored_side_outcome")?
                    == payload,
                "side_outcome_conflict"
            );
            return Ok(());
        }
        self.append(SIDE_OUTCOME_KIND, SubjectId::Turn(self.turn), payload)
    }

    pub(crate) fn finish(
        &self,
        lifecycle: &Turn,
        receipt: Option<&ProviderReceipt>,
        fault: Option<&EngineFault>,
        cancelled: bool,
        edit_ref: Option<&BlobRef>,
        failure_fact: Option<FailureSettlementFact<'_>>,
    ) -> Result<FinishedTurn> {
        // A stop the owner asked for keeps its own reason, whatever was revoked before it.
        let (reason, plugin) = match lifecycle {
            Turn::Stopping { reason, .. } => (*reason, None),
            _ => match crate::plugin_revocation::turn_revoked(self.tx, self.run, self.turn)? {
                Some(package) => (CancelReason::PluginRevoked, Some(package)),
                None => (CancelReason::User, None),
            },
        };
        let outcome = match fault.map(|fault| fault.detail.code) {
            Some(FaultCode::OutputBudgetExceeded) => TurnOutcome::Cancelled {
                reason: CancelReason::Budget,
            },
            Some(FaultCode::DaemonRestarted) => TurnOutcome::Cancelled {
                reason: CancelReason::DaemonRestart,
            },
            Some(FaultCode::Deadline) => TurnOutcome::Cancelled {
                reason: CancelReason::Deadline,
            },
            _ if cancelled => TurnOutcome::Cancelled { reason },
            Some(_) => TurnOutcome::Failed,
            None => TurnOutcome::Completed,
        };
        let next = lifecycle.advance(&TurnChange::Finish { outcome })?;
        let Turn::Finished { outcome } = next else {
            anyhow::bail!("pure_turn_finish_did_not_settle");
        };
        let outcome = match outcome {
            TurnOutcome::Completed => Outcome::Completed,
            TurnOutcome::Failed => Outcome::Failed,
            TurnOutcome::Cancelled { reason: CancelReason::PluginRevoked } => {
                Outcome::Cancelled { reason: CancelReason::PluginRevoked, plugin }
            }
            TurnOutcome::Cancelled { reason } => Outcome::Cancelled { reason, plugin: None },
        };
        if let Some(receipt) = receipt {
            for (index, message) in receipt.messages().iter().enumerate() {
                ensure!(message.index == index, "invalid_message_index");
                self.message(message)?;
            }
        }
        // Crash recovery has no adapter receipt. Already committed messages
        // must still appear in the recovered turn's definitive message list.
        let ids = self
            .tx
            .prepare(
                "SELECT json_extract(payload,'$.message_id') FROM events
             WHERE run=? AND kind='message.completed' AND cause=?
             ORDER BY json_extract(payload,'$.index')",
            )?
            .query_map(params![self.run, self.reservation], |row| {
                row.get::<_, String>(0)
            })?
            .collect::<Result<Vec<_>, _>>()?;
        let (upstream_acceptance, completed_step_usage) = match failure_fact {
            Some(fact) => (Some(fact.upstream_acceptance), fact.completed_step_usage),
            None => (None, None),
        };
        // A count for display: a journal that cannot give it still ends the turn.
        let repeated_calls = crate::step_sends::repeated(self.tx, self.run, self.turn).unwrap_or_else(|error| {
            eprintln!("turn_repeated_calls_unreadable run={} turn={}: {error:#}", self.run, self.turn);
            None
        });
        let mut payload = TurnFinished {
            outcome,
            message_ids: ids,
            role: self.role,
            provider: self.provider,
            fault,
            upstream_acceptance,
            completed_step_usage,
            receipt_ref: None,
            usage: Wire::Absent,
            usage_ref: None,
            edit_ref,
            repeated_calls,
        };
        let compact = receipt
            .map(|receipt| self.compact_receipt(receipt))
            .transpose()?;
        if let Some(compact) = &compact {
            let bytes = canonical(compact)?;
            payload.receipt_ref = Some(blobs::put(self.tx, self.run, bytes.get().as_bytes())?);
            match &compact.usage {
                Wire::Absent => {}
                Wire::Null => payload.usage = Wire::Null,
                Wire::Value(usage) => {
                    let bytes = canonical(usage)?;
                    if bytes.get().len() > LIMITS.inline_text_bytes {
                        payload.usage_ref =
                            Some(blobs::put(self.tx, self.run, bytes.get().as_bytes())?);
                    } else {
                        payload.usage = Wire::Value(usage.clone());
                    }
                }
            }
        }
        self.append_diff()?;
        let seq = append_explicit(
            self.tx,
            self.run,
            "turn.finished",
            self.reservation,
            serde_json::to_value(&payload)?,
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(self.turn),
                subject: SubjectId::Turn(self.turn),
                turn: Some(self.turn),
                kind_version: 1,
            },
        )?;
        Ok(FinishedTurn {
            seq,
            receipt: compact,
        })
    }

    /// Move message text to blobs once the cumulative escaped length of the
    /// texts kept inline would exceed the inline limit.
    fn compact_receipt(&self, receipt: &ProviderReceipt) -> Result<ProviderReceipt<StoredMessage>> {
        let messages = match &receipt.messages {
            Wire::Absent => Wire::Absent,
            Wire::Null => Wire::Null,
            Wire::Value(messages) => {
                let mut inline = 0;
                let mut stored = Vec::with_capacity(messages.len());
                for message in messages {
                    let bytes = encoded_len(&message.text)?;
                    let text = if inline + bytes > LIMITS.inline_text_bytes {
                        StoredText::Stored(blobs::put(
                            self.tx,
                            self.run,
                            message.text.as_bytes(),
                        )?)
                    } else {
                        inline += bytes;
                        StoredText::Inline(message.text.clone())
                    };
                    stored.push(StoredMessage {
                        message_id: message.message_id.clone(),
                        index: message.index,
                        phase: message.phase,
                        text,
                        stream_final: message.stream_final,
                    });
                }
                Wire::Value(stored)
            }
        };
        Ok(ProviderReceipt {
            provider: receipt.provider,
            model: receipt.model.clone(),
            thread: receipt.thread.clone(),
            turn: receipt.turn.clone(),
            messages,
            usage: receipt.usage.clone(),
            session_reusable: receipt.session_reusable.clone(),
            extra: receipt.extra.clone(),
        })
    }

    /// Keep `text` inline when its escaped length fits, otherwise store it.
    pub(crate) fn inline_or_store(&self, text: String) -> Result<StoredText> {
        Ok(if encoded_len(&text)? > LIMITS.inline_text_bytes {
            StoredText::Stored(blobs::put(self.tx, self.run, text.as_bytes())?)
        } else {
            StoredText::Inline(text)
        })
    }

    /// Close every call still open at the turn's end, under the provider its start names: 0.0.6
    /// started every stepped call as `inkling-2-mini`, whatever ran the turn.
    pub fn close_open_tools(&self, cancelled: bool) -> Result<()> {
        let mut statement = self.tx.prepare(
            "SELECT payload,elapsed_ms,opener FROM (
                SELECT e.payload,e.kind,CAST(max(0,(julianday('now')-julianday(t.at))*86400000) AS INTEGER) elapsed_ms,
                    json_extract(f.actor,'$.id') AS opener,
                    row_number() OVER (PARTITION BY json_extract(payload,'$.tool_id') ORDER BY e.seq DESC) AS rank
                FROM events e JOIN event_time t USING(run,seq) LEFT JOIN fact_metadata f USING(run,seq)
                WHERE e.run=? AND e.cause=? AND e.kind IN ('tool.started','tool.finished')
            ) WHERE rank=1 AND kind='tool.started' ORDER BY json_extract(payload,'$.tool_id')",
        )?;
        let open = statement
            .query_map(params![self.run, self.reservation], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, u64>(1)?, row.get::<_, Option<String>>(2)?))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        for (raw, elapsed, opener) in open {
            let prior = CoreTool::Started {
                turn: EntityId(self.turn.to_owned()),
            };
            prior.advance(&ToolChange::Finish {
                outcome: ToolOutcome::Aborted {
                    after_ms: elapsed,
                    inferred: true,
                },
            })?;
            TurnFacts {
                tx: self.tx, run: self.run, turn: self.turn, reservation: self.reservation, role: self.role,
                provider: opener.as_deref().unwrap_or(self.provider),
            }
            .append_inferred_finish(&raw, cancelled)?;
        }
        Ok(())
    }

    fn append_inferred_finish(&self, raw: &str, cancelled: bool) -> Result<()> {
        let mut payload: StoredTool = serde_json::from_str(raw).context("invalid_stored_tool")?;
        payload.outcome = Some(if cancelled {
            StoredToolOutcome::Reported(AdapterToolOutcome::Cancelled)
        } else {
            StoredToolOutcome::Inferred(InferredOutcome::Incomplete)
        });
        payload.inferred = true;
        let id = payload.tool_id.clone();
        self.append(ToolFact::Finished.kind(), SubjectId::Tool(&id), payload)
    }

    fn tool(&self, kind: ToolFact, tool: Tool) -> Result<()> {
        ensure!(
            identity(&tool.tool_id) && identity(&tool.tool_kind),
            "invalid_tool_identity"
        );
        ensure!(
            tool.parent_tool_id.as_deref().is_none_or(identity),
            "invalid_parent_tool_identity"
        );
        ensure!(
            !tool.target.is_empty()
                && tool.target.len() <= 512
                && !tool.target.chars().any(char::is_control),
            "invalid_tool_target"
        );
        ensure!(
            tool.preview.len() <= 8
                && tool.preview.iter().map(String::len).sum::<usize>() <= 2048
                && !tool
                    .preview
                    .iter()
                    .any(|line| line.chars().any(char::is_control)),
            "invalid_tool_preview"
        );
        let prior: Option<(String, String, u64, Option<String>)> = self.tx.query_row(
            "SELECT e.kind,e.payload,CAST(max(0,(julianday('now')-julianday(t.at))*86400000) AS INTEGER),
                    json_extract(f.actor,'$.id')
             FROM events e JOIN event_time t USING(run,seq) LEFT JOIN fact_metadata f USING(run,seq)
             WHERE e.run=? AND e.cause=? AND e.kind IN ('tool.started','tool.finished')
             AND json_extract(e.payload,'$.tool_id')=? ORDER BY e.seq DESC LIMIT 1",
            params![self.run, self.reservation, tool.tool_id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        ).optional()?;
        match kind {
            ToolFact::Started => ensure!(
                prior.is_none()
                    && tool.outcome.is_none()
                    && tool.exit_code.is_none()
                    && tool.duration_ms.is_none()
                    && tool.preview.is_empty()
                    && tool.omitted_lines == 0,
                "invalid_tool_start"
            ),
            ToolFact::Finished => {
                let (prior_kind, payload, elapsed, opener) = prior.context("tool_finish_without_start")?;
                let identity = EntityId(self.turn.to_owned());
                let prior = if prior_kind == ToolFact::Started.kind() {
                    CoreTool::Started { turn: identity }
                } else {
                    CoreTool::Finished {
                        turn: identity,
                        outcome: stored_tool_outcome(serde_json::from_str(&payload)?, elapsed),
                    }
                };
                let outcome = tool.outcome.context("tool_finish_outcome_required")?;
                prior.advance(&ToolChange::Finish {
                    outcome: core_outcome(
                        outcome,
                        tool.exit_code,
                        tool.duration_ms.unwrap_or(elapsed),
                        tool.inferred,
                    ),
                })?;
                let start: ToolScope = serde_json::from_str(&payload)?;
                ensure!(
                    opener.as_deref().is_none_or(|opener| opener == self.provider)
                        && start.tool_kind == tool.tool_kind
                        && start.target == tool.target
                        && start.parent_tool_id == tool.parent_tool_id
                        && start.actions == tool.actions,
                    "tool_finish_scope_conflict"
                );
            }
        }
        self.append_tool_fact(kind, tool)
    }

    fn append_tool_fact(&self, kind: ToolFact, tool: Tool) -> Result<()> {
        let tool_id = tool.tool_id.clone();
        let payload = StoredTool {
            tool_id: tool.tool_id,
            tool_kind: tool.tool_kind,
            target: tool.target,
            actions: tool.actions,
            parent_tool_id: tool.parent_tool_id,
            outcome: tool.outcome.map(StoredToolOutcome::Reported),
            exit_code: tool.exit_code,
            duration_ms: tool.duration_ms,
            preview: tool.preview,
            omitted_lines: tool.omitted_lines,
            touched: tool.touched,
            inferred: tool.inferred,
            replaced_by: tool.replaced_by,
            folder: tool.folder,
            path: tool.path,
            role: self.role.to_owned(),
        };
        self.append(kind.kind(), SubjectId::Tool(&tool_id), payload)
    }

    fn append(&self, kind: &str, subject: SubjectId<'_>, payload: impl Serialize) -> Result<()> {
        append_explicit(
            self.tx,
            self.run,
            kind,
            self.reservation,
            serde_json::to_value(payload)?,
            FactMetadata {
                actor: ActorRef::Provider(self.provider),
                cause: CauseRef::Turn(self.turn),
                subject,
                turn: Some(self.turn),
                kind_version: 1,
            },
        )?;
        Ok(())
    }
}

fn stored_tool_outcome(finish: StoredToolFinish, elapsed: u64) -> ToolOutcome {
    match finish.outcome {
        StoredToolOutcome::Inferred(InferredOutcome::Incomplete) => ToolOutcome::Aborted {
            after_ms: elapsed,
            inferred: true,
        },
        StoredToolOutcome::Reported(outcome) => core_outcome(
            outcome,
            finish.exit_code,
            finish.duration_ms.unwrap_or(elapsed),
            finish.inferred,
        ),
    }
}

fn core_outcome(
    outcome: AdapterToolOutcome,
    exit_code: Option<i32>,
    elapsed: u64,
    inferred: bool,
) -> ToolOutcome {
    match outcome {
        AdapterToolOutcome::Completed => ToolOutcome::Succeeded,
        AdapterToolOutcome::Failed => ToolOutcome::Failed { exit_code },
        AdapterToolOutcome::Declined | AdapterToolOutcome::Superseded | AdapterToolOutcome::Cancelled => ToolOutcome::Aborted {
            after_ms: elapsed,
            inferred,
        },
    }
}

fn valid_path(path: &str) -> bool {
    !path.is_empty() && path.len() <= 4096 && !path.chars().any(char::is_control)
}

/// Read the outcome from a durable `turn.finished` fact.
pub(crate) fn finished_was_cancelled(payload: &str) -> Result<bool> {
    #[derive(Deserialize)]
    struct FinishedOutcome {
        outcome: Outcome,
    }

    let finished: FinishedOutcome = serde_json::from_str(payload)
        .context("turn_finished_outcome_invalid")?;
    Ok(matches!(finished.outcome, Outcome::Cancelled { .. }))
}

/// How a turn ended, as `turn.finished` records it and the owner view repeats it.
#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", tag = "kind")]
pub(crate) enum Outcome {
    Completed,
    Failed,
    Cancelled {
        reason: CancelReason,
        /// The package whose access was revoked. Only with `plugin_revoked`.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        plugin: Option<String>,
    },
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn durable_adapter_facts_require_a_known_kind_and_text() -> Result<()> {
        let valid = serde_json::from_str::<AdapterFact>(
            r#"{"kind":"reasoning.summary","item":"item-1","text":"Working"}"#,
        )?;
        ensure!(
            matches!(valid, AdapterFact::ReasoningSummary { item, text }
                if item == "item-1" && text == "Working"),
            "reasoning_fact_fields_changed"
        );
        for invalid in [
            r#"{"kind":"reasoning.summary","item":"item-1","text":null}"#,
            r#"{"kind":"reasoning.delta","item":"item-1","text":"Working"}"#,
        ] {
            assert!(serde_json::from_str::<AdapterFact>(invalid).is_err());
        }
        Ok(())
    }

    #[test]
    fn inferred_tool_outcome_uses_elapsed_time_and_preserves_wire_spelling() -> Result<()> {
        let stored = serde_json::from_str::<StoredToolFinish>(
            r#"{"outcome":"incomplete","duration_ms":1,"inferred":true}"#,
        )?;
        assert!(matches!(
            stored_tool_outcome(stored, 42),
            ToolOutcome::Aborted {
                after_ms: 42,
                inferred: true
            }
        ));
        assert_eq!(
            serde_json::to_string(&InferredOutcome::Incomplete)?,
            r#""incomplete""#
        );
        Ok(())
    }
}
