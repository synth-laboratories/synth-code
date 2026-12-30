//! Per-turn adapter ingestion and receipt reconciliation.
use std::collections::{BTreeMap, BTreeSet};

use anyhow::{Context, Result, ensure};
use serde::Serialize;
use serde_json::json;

use crate::{
    adapter_frames::{AdapterFrame, FileChange, Message, MessagePhase, Tool, identity},
    checkpoint_text::{StepPurpose, WRITING_LABEL},
    budgets::{DIFF_ENTRY_OVERHEAD_BYTES, LIMITS, charge_bytes},
    fault::{EngineFault, FaultCode, FaultIds},
    provider_receipt::{ProviderReceipt, Wire},
    receipt_admission::{ExpectedReceipt, admit},
    roles::DispatchProvider,
    turn_actor::Turn,
    turn_live::{Stream, StreamKey, Update},
    worker::AdapterOutcome,
};

#[derive(Debug)]
struct OpenMessage {
    id: String,
    phase: MessagePhase,
    text: String,
}

#[derive(Default)]
pub struct AdapterStream {
    pub after: u64,
    open: Vec<OpenMessage>,
    completed: Vec<Message>,
    /// `completed.len()` when the current step began. A stepped turn shares one stream
    /// across its steps, and every step's provider response numbers its messages from 0
    /// (`StepEvent::StepStarted`); a whole-turn adapter never moves it off 0.
    step_base: usize,
    /// What the current step was sent for: a checkpoint's text is journaled, never shown live.
    purpose: StepPurpose,
    stream_offsets: BTreeMap<StreamKey, usize>,
    text_bytes: usize,
    output_bytes: usize,
    activity_bytes: usize,
    latest_progress: Option<String>,
}

/// Native agent tools are retired: an adapter that still asks for one fails
/// its turn with the typed `agent_tool_not_available` fault (not a generic
/// protocol fault); the worker then releases the adapter's process group.
fn agent_tool_refused(turn: &Turn<'_>) -> anyhow::Error {
    turn.fault(
        FaultCode::AgentToolNotAvailable,
        "adapter requested a native agent tool; native agent tools are retired",
    )
    .into()
}

pub enum Effect {
    Continue,
    ClaimControls,
    Terminal(Box<AdapterOutcome>),
}

#[derive(Serialize)]
#[serde(tag = "kind")]
enum JournalFact<'a> {
    #[serde(rename = "message.completed")]
    MessageCompleted(&'a Message),
    #[serde(rename = "step.checkpoint_written")]
    CheckpointWritten(&'a Message),
    #[serde(rename = "reasoning.summary")]
    ReasoningSummary {
        item: &'a str,
        #[serde(skip_serializing_if = "Option::is_none")]
        text: Option<&'a str>,
    },
    #[serde(rename = "tool.started")]
    ToolStarted(&'a Tool),
    #[serde(rename = "tool.finished")]
    ToolFinished(&'a Tool),
    #[serde(rename = "file.changed")]
    FileChanged(&'a FileChange),
}

impl AdapterStream {
    pub async fn apply(&mut self, turn: &Turn<'_>, frame: AdapterFrame) -> Result<Effect> {
        match frame {
            AdapterFrame::SessionReady { .. } => anyhow::bail!("unexpected_session_ready"),
            AdapterFrame::MessageDelta {
                message_id,
                phase,
                offset,
                text,
            } => {
                self.message_delta(turn, message_id, phase, offset, &text)?;
            }
            AdapterFrame::MessageCompleted(message) => {
                self.complete_message(turn, message).await?;
            }
            AdapterFrame::ReasoningDelta { item, offset, text } => {
                self.output(turn, &Stream::Reasoning { id: item }, offset, &text)?;
            }
            AdapterFrame::ToolOutput {
                tool_id,
                offset,
                chunk,
            } => {
                self.output(turn, &Stream::Tool { id: tool_id }, offset, &chunk)?;
            }
            AdapterFrame::ReasoningSummary { item, text } => {
                let header = JournalFact::ReasoningSummary {
                    item: &item,
                    text: None,
                };
                let charged = self.reserve_text(turn, &header, text.len())?;
                self.after = turn
                    .persist_update(JournalFact::ReasoningSummary {
                        item: &item,
                        text: Some(&text),
                    })
                    .await?;
                self.output_bytes = charged;
            }
            AdapterFrame::ToolStarted(tool) => {
                self.persist_fact(turn, JournalFact::ToolStarted(&tool))
                    .await?;
            }
            AdapterFrame::ToolFinished(tool) => {
                self.persist_fact(turn, JournalFact::ToolFinished(&tool))
                    .await?;
            }
            AdapterFrame::FileChanged(mut change) => {
                let diff = change.diff.take();
                // Reserve room for the durable event cursor and blob reference in
                // the terminal manifest as well as the incoming change metadata.
                self.account_activity(turn, DIFF_ENTRY_OVERHEAD_BYTES)?;
                let charged = self.reserve_text(
                    turn,
                    &JournalFact::FileChanged(&change),
                    diff.as_ref().map_or(0, String::len),
                )?;
                change.diff = diff;
                self.after = turn
                    .persist_update(JournalFact::FileChanged(&change))
                    .await?;
                self.output_bytes = charged;
            }
            AdapterFrame::Progress { label } => {
                ensure!(
                    !label.is_empty() && label.len() <= 512 && !label.chars().any(char::is_control),
                    "invalid_progress_label"
                );
                // A checkpoint keeps its own label to its end.
                if self.purpose == StepPurpose::Work && self.latest_progress.as_ref() != Some(&label) {
                    self.publish(turn, Update::Progress { label: &label })?;
                    self.latest_progress = Some(label);
                }
            }
            AdapterFrame::Retrying { fault, progress } => {
                ensure!(
                    fault.retryable,
                    "retry_notification_without_retry_authority"
                );
                let fault = EngineFault::from_provider(
                    turn.service,
                    fault,
                    FaultIds::turn(turn.run, turn.id),
                );
                progress.validate()?;
                self.publish(turn, Update::Retrying { fault: &fault, progress })?;
            }
            AdapterFrame::Approval(approval) => {
                self.after = turn
                    .persist_update(json!({"approval": approval.control_payload()?}))
                    .await?;
                return Ok(Effect::ClaimControls);
            }
            AdapterFrame::SteerAcknowledged {
                operation,
                accepted,
            } => {
                self.after = turn
                    .persist_update(json!({"steer": operation,"accepted":accepted}))
                    .await?;
                return Ok(Effect::ClaimControls);
            }
            AdapterFrame::AgentTool { .. } => return Err(agent_tool_refused(turn)),
            AdapterFrame::Fault {
                fault,
                partial_receipt,
            } => {
                let fault = EngineFault::from_provider(
                    turn.service,
                    fault,
                    FaultIds::turn(turn.run, turn.id),
                );
                let partial = partial_receipt
                    .map(|receipt| self.receipt(turn, receipt, false))
                    .transpose()?;
                return Ok(Effect::Terminal(Box::new(AdapterOutcome::Failed { fault, partial })));
            }
            AdapterFrame::Receipt(receipt) => {
                let receipt = self.receipt(turn, receipt, true)?;
                return Ok(Effect::Terminal(Box::new(AdapterOutcome::Complete(receipt))));
            }
        }
        Ok(Effect::Continue)
    }

    /// A new step of a stepped turn begins: its provider response numbers its messages
    /// from 0 again. Message ids stay unique across the whole turn.
    pub(crate) fn begin_step(&mut self, turn: &Turn<'_>, purpose: StepPurpose) -> Result<()> {
        self.step_base = self.completed.len();
        self.purpose = purpose;
        if purpose == StepPurpose::Checkpoint {
            self.publish(turn, Update::Progress { label: WRITING_LABEL })?;
            self.latest_progress = Some(WRITING_LABEL.to_owned());
        }
        Ok(())
    }

    pub fn preserve_partial(&self, turn: &Turn<'_>, mut outcome: AdapterOutcome) -> AdapterOutcome {
        if let AdapterOutcome::Failed { partial, .. } = &mut outcome {
            let prior = partial.take();
            // A validated receipt can include settled messages and their full
            // text. It must also preserve every open message witnessed live.
            *partial = prior.or_else(|| self.partial_receipt(turn));
        }
        outcome
    }

    fn partial_receipt(&self, turn: &Turn<'_>) -> Option<ProviderReceipt> {
        let mut messages = self.completed.clone();
        for open in &self.open {
            if messages.iter().any(|message| message.message_id == open.id) {
                continue;
            }
            messages.push(Message {
                message_id: open.id.clone(),
                index: messages.len(),
                phase: open.phase,
                text: open.text.clone(),
                stream_final: false,
            });
        }
        (!messages.is_empty()).then(|| ProviderReceipt {
            provider: turn.provider,
            model: Wire::Absent,
            thread: Wire::Null,
            turn: Wire::Value(turn.id.to_owned()),
            messages: Wire::Value(messages),
            usage: Wire::Absent,
            session_reusable: Wire::Absent,
            extra: BTreeMap::new(),
        })
    }

    fn message_delta(
        &mut self,
        turn: &Turn<'_>,
        id: String,
        phase: MessagePhase,
        offset: usize,
        text: &str,
    ) -> Result<()> {
        ensure!(identity(&id) && !text.is_empty(), "invalid_message_delta");
        ensure!(
            !self
                .completed
                .iter()
                .any(|message| message.message_id == id),
            "message_delta_after_completion"
        );
        let charge = charge_bytes(self.text_bytes, text.len(), LIMITS.text_bytes);
        let accepted = accepted_text(text, charge.accepted);
        if !self.open.iter().any(|open| open.id == id) {
            ensure!(offset == 0, "initial_message_delta_offset");
            // Bound metadata even for one-byte deltas with distinct IDs.
            self.account_activity(turn, id.len() + 128)?;
            self.open.push(OpenMessage {
                id: id.clone(),
                phase,
                text: String::new(),
            });
        }
        let open = self
            .open
            .iter_mut()
            .find(|open| open.id == id)
            .context("missing_open_message")?;
        ensure!(
            open.phase == phase && open.text.len() == offset,
            "message_delta_offset_or_phase"
        );
        open.text.push_str(accepted);
        self.text_bytes += accepted.len();
        if self.purpose == StepPurpose::Work {
            self.publish_chunks(turn, &Stream::Message { id, phase }, offset, accepted)?;
        }
        ensure!(
            accepted.len() == text.len(),
            budget_fault(turn, "text_bytes", LIMITS.text_bytes, charge.attempted)
        );
        Ok(())
    }

    fn output(
        &mut self,
        turn: &Turn<'_>,
        stream: &Stream,
        offset: usize,
        text: &str,
    ) -> Result<()> {
        ensure!(
            identity(stream.id()) && !text.is_empty(),
            "invalid_output_delta"
        );
        let key = stream.key();
        if !self.stream_offsets.contains_key(&key) {
            self.account_activity(turn, stream.id().len() + 128)?;
        }
        let expected = self.stream_offsets.entry(key).or_default();
        ensure!(*expected == offset, "output_delta_offset");
        let charge = charge_bytes(self.output_bytes, text.len(), LIMITS.output_bytes);
        let accepted = accepted_text(text, charge.accepted);
        *expected += accepted.len();
        self.output_bytes += accepted.len();
        self.publish_chunks(turn, stream, offset, accepted)?;
        ensure!(
            accepted.len() == text.len(),
            budget_fault(turn, "output_bytes", LIMITS.output_bytes, charge.attempted)
        );
        Ok(())
    }

    async fn complete_message(&mut self, turn: &Turn<'_>, message: Message) -> Result<()> {
        if let Some(previous) = self
            .completed
            .iter()
            .find(|prior| prior.message_id == message.message_id)
        {
            ensure!(*previous == message, "message_completion_conflict");
            return Ok(());
        }
        let expected = self.completed.len() - self.step_base;
        ensure!(
            identity(&message.message_id),
            "invalid_message_completion_identity: message id {:?} is not a valid identity",
            message.message_id
        );
        ensure!(
            message.index == expected,
            "invalid_message_completion_identity: message {} has index {}, expected {expected} \
             ({} completed in this turn, {} before this step)",
            message.message_id,
            message.index,
            self.completed.len(),
            self.step_base
        );
        self.check_prefix(&message)?;
        let existing = self
            .open
            .iter()
            .find(|open| open.id == message.message_id)
            .map_or(0, |open| open.text.len());
        let additional = message.text.len() - existing;
        let charge = charge_bytes(self.text_bytes, additional, LIMITS.text_bytes);
        ensure!(
            charge.accepted == additional,
            budget_fault(turn, "text_bytes", LIMITS.text_bytes, charge.attempted)
        );
        self.account_activity(turn, message.message_id.len() + 128)?;
        self.after = turn
            .persist_update(match self.purpose {
                StepPurpose::Work => JournalFact::MessageCompleted(&message),
                StepPurpose::Checkpoint => JournalFact::CheckpointWritten(&message),
            })
            .await?;
        self.text_bytes = charge.attempted;
        self.open.retain(|open| open.id != message.message_id);
        self.completed.push(message);
        Ok(())
    }

    fn receipt(
        &self,
        turn: &Turn<'_>,
        receipt: ProviderReceipt,
        complete: bool,
    ) -> Result<ProviderReceipt> {
        admit(
            &receipt,
            &ExpectedReceipt {
                provider: turn.provider,
                byte_limit: LIMITS.adapter_receipt_bytes,
            },
        )
        .map_err(|refusal| turn.fault(refusal.fault_code(), refusal.to_string()))?;
        if receipt.provider == DispatchProvider::Swarms {
            // The dispatch receipt is a lifecycle record and has no message stream.
            return Ok(receipt);
        }
        let messages = receipt.messages();
        if complete {
            ensure!(
                messages.iter().any(|message| !message.text.is_empty()),
                "missing_provider_messages"
            );
        }
        let text_bytes = messages
            .iter()
            .map(|message| message.text.len())
            .sum::<usize>();
        ensure!(
            text_bytes <= LIMITS.text_bytes,
            budget_fault(turn, "text_bytes", LIMITS.text_bytes, text_bytes)
        );
        let mut ids = BTreeSet::new();
        for (index, message) in messages.iter().enumerate() {
            ensure!(
                message.index == index
                    && identity(&message.message_id)
                    && ids.insert(&message.message_id),
                "invalid_receipt_message_identity"
            );
            if let Some(previous) = self.completed.get(index) {
                ensure!(previous == message, "receipt_completed_message_conflict");
            }
            self.check_prefix(message)?;
        }
        ensure!(
            messages.len() >= self.completed.len(),
            "receipt_missing_completed_message"
        );
        ensure!(
            self.open.iter().all(|open| ids.contains(&open.id)),
            "receipt_missing_live_message"
        );
        Ok(receipt)
    }

    fn check_prefix(&self, message: &Message) -> Result<()> {
        if let Some(open) = self.open.iter().find(|open| open.id == message.message_id) {
            ensure!(
                message.phase.settles(open.phase) && message.text.starts_with(&open.text),
                "receipt_conflicts_with_live_prefix"
            );
            ensure!(
                !message.stream_final || message.text == open.text,
                "stream_final_text_mismatch"
            );
        }
        Ok(())
    }

    fn reserve_text(
        &mut self,
        turn: &Turn<'_>,
        header: &JournalFact<'_>,
        bytes: usize,
    ) -> Result<usize> {
        self.account_activity(turn, serde_json::to_vec(header)?.len())?;
        let charge = charge_bytes(self.output_bytes, bytes, LIMITS.output_bytes);
        ensure!(
            charge.accepted == bytes,
            budget_fault(turn, "output_bytes", LIMITS.output_bytes, charge.attempted)
        );
        Ok(charge.attempted)
    }

    async fn persist_fact(&mut self, turn: &Turn<'_>, frame: JournalFact<'_>) -> Result<()> {
        self.account_activity(turn, serde_json::to_vec(&frame)?.len())?;
        self.after = turn.persist_update(frame).await?;
        Ok(())
    }

    fn account_activity(&mut self, turn: &Turn<'_>, bytes: usize) -> Result<()> {
        let charge = charge_bytes(self.activity_bytes, bytes, LIMITS.activity_bytes);
        ensure!(
            charge.accepted == bytes,
            budget_fault(
                turn,
                "activity_bytes",
                LIMITS.activity_bytes,
                charge.attempted
            )
        );
        self.activity_bytes = charge.attempted;
        Ok(())
    }

    fn publish_chunks(
        &self,
        turn: &Turn<'_>,
        stream: &Stream,
        mut offset: usize,
        mut text: &str,
    ) -> Result<()> {
        while !text.is_empty() {
            let chunk = accepted_text(text, LIMITS.live_delta_bytes);
            self.publish(
                turn,
                Update::Chunk {
                    stream,
                    offset,
                    text: chunk,
                },
            )?;
            offset += chunk.len();
            text = &text[chunk.len()..];
        }
        Ok(())
    }

    fn publish(&self, turn: &Turn<'_>, frame: Update<'_>) -> Result<()> {
        turn.live.publish(turn.run, turn.id, self.after, frame)
    }
}

pub fn budget_fault(turn: &Turn<'_>, channel: &str, limit: usize, actual: usize) -> EngineFault {
    turn.fault(
        FaultCode::OutputBudgetExceeded,
        format!("{channel}: limit {limit}, actual {actual}"),
    )
}

fn accepted_text(text: &str, bytes: usize) -> &str {
    let mut boundary = text.len().min(bytes);
    while !text.is_char_boundary(boundary) {
        boundary -= 1;
    }
    &text[..boundary]
}

#[cfg(test)]
mod agent_tool_tests {
    use crate::adapter_frames::AdapterFrame;

    #[test]
    fn retired_agent_tool_frame_decodes_to_a_typed_refusal() -> anyhow::Result<()> {
        let frame = AdapterFrame::decode(
            br#"{"version":2,"kind":"agent_tool.requested","agent_tool":{"operation":"e","name":"set_workflow_status","arguments":{}}}"#,
        )?;
        assert!(matches!(frame, AdapterFrame::AgentTool { .. }));
        assert_eq!(
            crate::fault::FaultCode::AgentToolNotAvailable.name(),
            "agent_tool_not_available"
        );
        Ok(())
    }
}
