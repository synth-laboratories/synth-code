//! Decode and validate the adapter response protocol at the trust boundary.
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
#[cfg(test)]
use serde_json::json;

use crate::fault::ProviderFault;

const RETRY_AT_BYTES_MAX: usize = 64;

/// Observed wait state carried on an adapter `retrying` progress frame.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RetryState {
    AdmissionBackoff,
    UpstreamThrottle,
}

/// Provider-owned retry counters and optional backoff deadline. Legacy adapters may omit them.
#[derive(Clone, Debug, Default, Deserialize)]
pub struct RetryProgress {
    pub(crate) attempt: Option<std::num::NonZeroU32>,
    pub(crate) limit: Option<std::num::NonZeroU32>,
    #[serde(default)]
    pub(crate) state: Option<RetryState>,
    #[serde(default)]
    pub(crate) retry_after_seconds: Option<f64>,
    #[serde(default)]
    pub(crate) retry_at: Option<String>,
}

impl RetryProgress {
    pub(crate) fn validate(&self) -> Result<()> {
        if let (Some(attempt), Some(limit)) = (self.attempt, self.limit) {
            ensure!(attempt <= limit, "retry_attempt_exceeds_limit");
        }
        if let Some(delay) = self.retry_after_seconds {
            ensure!(delay.is_finite() && delay >= 0.0, "invalid_retry_after_seconds");
        }
        if let Some(retry_at) = &self.retry_at {
            ensure!(
                !retry_at.is_empty()
                    && retry_at.len() <= RETRY_AT_BYTES_MAX
                    && !retry_at.chars().any(char::is_control),
                "invalid_retry_at"
            );
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum MessagePhase {
    /// Said on the way, before the step's tool calls.
    Commentary,
    /// The answer. Streamed text has this phase until its step ends without a call.
    Final,
}

impl MessagePhase {
    /// Whether a message that streamed as `live` may complete in this phase.
    pub(crate) fn settles(self, live: Self) -> bool {
        self == live || (live == Self::Final && self == Self::Commentary)
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Message {
    pub message_id: String,
    pub index: usize,
    pub phase: MessagePhase,
    pub text: String,
    pub stream_final: bool,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolOutcome {
    Completed,
    Failed,
    Declined,
    Superseded,
    Cancelled,
}

/// The provider adapter projects these safe display descriptors from commandActions.
#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CommandAction {
    #[serde(rename = "type", skip_serializing_if = "Option::is_none")]
    pub action_type: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub command: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub query: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Tool {
    pub tool_id: String,
    pub tool_kind: String,
    pub target: String,
    #[serde(default)]
    pub actions: Vec<CommandAction>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub parent_tool_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub outcome: Option<ToolOutcome>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub exit_code: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub duration_ms: Option<u64>,
    #[serde(default)]
    pub preview: Vec<String>,
    #[serde(default)]
    pub omitted_lines: u64,
    #[serde(default)]
    pub touched: Vec<String>,
    #[serde(default)]
    pub inferred: bool,
    /// 07B: the newer proposal that replaced this call's proposal (not an owner's denial).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub replaced_by: Option<String>,
    /// The folder outside the project that a refused call of Core needed, to show and nothing more.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub folder: Option<String>,
    /// The workspace file a replaced proposal targeted, when the target names only the tool.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum FileChangeKind {
    #[serde(alias = "create")]
    Add,
    #[serde(alias = "update")]
    Modify,
    Delete,
    Rename,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct FileChange {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_id: Option<String>,
    pub path: String,
    pub change: FileChangeKind,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub diff: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rename_to: Option<String>,
}

/// Provider-specific data that crosses the adapter protocol without a shared schema.
#[derive(Clone, Debug)]
pub struct ProviderPayload(
    #[expect(
        clippy::disallowed_types,
        reason = "store opaque provider protocol data"
    )]
    serde_json::Value,
);

impl<'de> Deserialize<'de> for ProviderPayload {
    #[expect(
        clippy::disallowed_types,
        reason = "decode provider-specific JSON at the adapter boundary"
    )]
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_json::Value::deserialize(deserializer).map(Self)
    }
}

impl Serialize for ProviderPayload {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        self.0.serialize(serializer)
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Approval {
    #[serde(skip_serializing)]
    pub source: Option<String>,
    pub request: u64,
    pub method: String,
    pub params: ProviderPayload,
    pub params_bytes: usize,
    pub supported: bool,
}

impl Approval {
    pub fn control_payload(self) -> Result<Self> {
        ensure!(
            self.source
                .as_deref()
                .is_none_or(|source| source == "provider"),
            "unsupported_approval_source"
        );
        Ok(self)
    }
}

#[derive(Deserialize)]
#[serde(tag = "kind")]
pub enum AdapterFrame {
    #[serde(rename = "session.ready")]
    SessionReady { reservation: u64 },
    #[serde(rename = "message.delta")]
    MessageDelta {
        message_id: String,
        phase: MessagePhase,
        offset: usize,
        text: String,
    },
    #[serde(rename = "message.completed")]
    MessageCompleted(Message),
    #[serde(rename = "reasoning.delta")]
    ReasoningDelta {
        item: String,
        offset: usize,
        text: String,
    },
    #[serde(rename = "reasoning.summary")]
    ReasoningSummary { item: String, text: String },
    #[serde(rename = "tool.started")]
    ToolStarted(Tool),
    #[serde(rename = "tool.finished")]
    ToolFinished(Tool),
    #[serde(rename = "tool.output")]
    ToolOutput {
        tool_id: String,
        offset: usize,
        chunk: String,
    },
    #[serde(rename = "file.changed")]
    FileChanged(FileChange),
    #[serde(rename = "turn.progress")]
    Progress { label: String },
    #[serde(rename = "retrying", alias = "turn.retrying")]
    Retrying {
        fault: ProviderFault,
        #[serde(flatten)]
        progress: RetryProgress,
    },
    #[serde(rename = "approval.requested")]
    Approval(Approval),
    #[serde(rename = "steer.ack")]
    SteerAcknowledged { operation: String, accepted: bool },
    #[serde(rename = "agent_tool.requested")]
    /// Native agent tools were retired with the provider that offered them;
    /// the frame is still recognised so it refuses with a typed code.
    AgentTool {
        #[serde(rename = "agent_tool")]
        _agent_tool: serde::de::IgnoredAny,
    },
    #[serde(rename = "fault")]
    Fault {
        fault: ProviderFault,
        partial_receipt: Option<crate::provider_receipt::ProviderReceipt>,
    },
    #[serde(rename = "receipt")]
    Receipt(crate::provider_receipt::ProviderReceipt),
}

#[derive(Deserialize)]
struct AdapterEnvelope {
    version: u64,
    #[serde(flatten)]
    frame: AdapterFrame,
}

impl AdapterFrame {
    pub fn decode(payload: &[u8]) -> Result<Self> {
        let envelope: AdapterEnvelope =
            serde_json::from_slice(payload).context("invalid_adapter_frame")?;
        ensure!(envelope.version == 2, "adapter_response_version_required");
        Ok(envelope.frame)
    }
}

/// The step protocol's response frames (TEMPER_TOOL_LOOP.md §2): streaming
/// frames, then one terminal `step.receipt` or `fault`. The adapter never runs
/// a tool, so `tool.*`, `file.changed`, `approval.requested`, `steer.ack` and
/// `session.ready` are refused here as `invalid_step_frame`. A retired
/// `agent_tool.requested` decodes so the transport refuses it with its typed
/// `agent_tool_not_available` code.
#[derive(Deserialize)]
#[serde(tag = "kind")]
pub(crate) enum StepFrame {
    #[serde(rename = "message.delta")]
    MessageDelta {
        message_id: String,
        phase: MessagePhase,
        offset: usize,
        text: String,
    },
    #[serde(rename = "message.completed")]
    MessageCompleted(Message),
    #[serde(rename = "reasoning.delta")]
    ReasoningDelta {
        item: String,
        offset: usize,
        text: String,
    },
    #[serde(rename = "reasoning.summary")]
    ReasoningSummary { item: String, text: String },
    #[serde(rename = "shoal.accepted")]
    ShoalAccepted { response_id: String },
    #[serde(rename = "turn.progress")]
    Progress { label: String },
    #[serde(rename = "retrying", alias = "turn.retrying")]
    Retrying {
        fault: ProviderFault,
        #[serde(flatten)]
        progress: RetryProgress,
    },
    /// A step fault; `cause` is prefixed by its typed step code
    /// (`malformed_function_call`, `empty_step_output`, …). A partial receipt
    /// is text only; read it with `PartialStepReceipt::from_partial`.
    #[serde(rename = "fault")]
    Fault {
        fault: ProviderFault,
        partial_receipt: Option<crate::provider_receipt::ProviderReceipt>,
    },
    #[serde(rename = "step.receipt")]
    StepReceipt(crate::step_receipt::StepReceipt),
    /// Native agent tools are retired; recognised only to refuse it typed.
    #[serde(rename = "agent_tool.requested")]
    AgentTool {
        #[serde(rename = "agent_tool")]
        _agent_tool: serde::de::IgnoredAny,
    },
}

#[derive(Deserialize)]
struct StepEnvelope {
    version: u64,
    #[serde(flatten)]
    frame: StepFrame,
}

impl StepFrame {
    /// Decode one step-protocol line. A frame outside the step protocol, a
    /// wrong version, or a malformed `step.receipt` is `invalid_step_frame`.
    pub(crate) fn decode(payload: &[u8]) -> Result<Self> {
        let envelope: StepEnvelope =
            serde_json::from_slice(payload).context("invalid_step_frame")?;
        ensure!(envelope.version == 2, "adapter_response_version_required");
        Ok(envelope.frame)
    }
}

pub fn identity(value: &str) -> bool {
    !value.is_empty() && value.len() <= 192 && !value.chars().any(char::is_control)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn adapter_frames_require_typed_versioned_responses() {
        assert!(
            AdapterFrame::decode(br#"{"version":1,"kind":"turn.progress","label":"work"}"#)
                .is_err()
        );
        assert!(AdapterFrame::decode(br#"{"version":2,"kind":"unknown"}"#).is_err());
        assert!(AdapterFrame::decode(br#"{"version":2,"kind":"message.delta","message_id":"answer","phase":"final","offset":-1,"text":"bad"}"#).is_err());
        assert!(matches!(
            AdapterFrame::decode(br#"{"version":2,"kind":"message.delta","message_id":"answer","phase":"final","offset":0,"text":"ok"}"#),
            Ok(AdapterFrame::MessageDelta { offset: 0, phase: MessagePhase::Final, .. })
        ));
        assert!(matches!(
            AdapterFrame::decode(br#"{"version":2,"kind":"message.completed","message_id":"answer","index":0,"phase":"final","text":"ok","stream_final":true}"#),
            Ok(AdapterFrame::MessageCompleted(Message { index: 0, stream_final: true, .. }))
        ));
    }

    #[test]
    fn envelope_keeps_only_the_provider_receipt_payload_including_legacy_receipts() -> Result<()> {
        let decoded = AdapterFrame::decode(
            br#"{"version":2,"kind":"receipt","provider":"codex","thread":"t",
                 "turn":"one","messages":[],"custom":{"reported":true}}"#,
        )?;
        let AdapterFrame::Receipt(receipt) = decoded else {
            anyhow::bail!("expected_provider_receipt");
        };
        assert_eq!(
            json!(receipt),
            json!({"provider":"codex","thread":"t","turn":"one","messages":[],
                   "custom":{"reported":true}})
        );
        assert!(AdapterFrame::decode(br#"{"kind":"receipt","provider":"codex"}"#).is_err());
        Ok(())
    }

    #[test]
    fn provider_approval_retains_its_control_contract() -> Result<()> {
        let decoded = AdapterFrame::decode(
            br#"{
            "version":2,"kind":"approval.requested","source":"provider","request":7,
            "method":"item/tool/requestUserInput","params":{},"params_bytes":2,"supported":true
        }"#,
        )?;
        let AdapterFrame::Approval(approval) = decoded else {
            anyhow::bail!("expected_provider_approval");
        };
        assert_eq!(
            serde_json::to_value(approval.control_payload()?)?,
            json!({
                "request":7, "method":"item/tool/requestUserInput", "params":{}, "params_bytes":2, "supported":true
            })
        );
        Ok(())
    }

    #[test]
    fn adapter_frames_step_protocol_refuses_codex_only_frames() {
        assert!(StepFrame::decode(br#"{"version":2,"kind":"session.ready","reservation":1}"#).is_err());
        assert!(StepFrame::decode(br#"{"version":2,"kind":"receipt","provider":"codex"}"#).is_err());
        assert!(StepFrame::decode(br#"{"version":3,"kind":"turn.progress","label":"x"}"#).is_err());
        assert!(matches!(
            StepFrame::decode(br#"{"version":2,"kind":"agent_tool.requested","agent_tool":{"operation":"delegate"}}"#),
            Ok(StepFrame::AgentTool { .. })
        ));
        assert!(matches!(
            StepFrame::decode(br#"{"version":2,"kind":"turn.progress","label":"x"}"#),
            Ok(StepFrame::Progress { .. })
        ));
    }
}
