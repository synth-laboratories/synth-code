//! The typed per-step receipt of the Rust step loop (TEMPER_TOOL_LOOP.md §2, §4).
//!
//! One adapter call answers one step with exactly one `step.receipt` frame.
//! [`admit_step`] checks it against what the loop asked for; the turn receipt
//! is then `{provider, thread:null, steps:[…], messages:<final step messages>}`
//! ([`StepsTurnReceipt`]).
use std::{collections::BTreeMap, fmt};

use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::{
    adapter_frames::{Message, ProviderPayload},
    provider_receipt::{ProviderReceipt, ProviderUsage, Wire, canonical},
    roles::DispatchProvider,
};

/// The only model a step may be served by.
pub(crate) const STEP_MODEL: &str = "inkling-2-mini";

/// One `function_call` the model asked for. `arguments` is the raw JSON object
/// text exactly as Shoal returned it; Rust validates and never rewrites it.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct FunctionCallRequest {
    pub(crate) call_id: String,
    pub(crate) name: String,
    pub(crate) arguments: String,
}

/// Why an accounting field carries no value (`accounting.py` `UnreportedReason`).
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum UnreportedReason {
    NotReportedByShoal,
    InvalidFromShoal,
    LegacyReceiptNull,
    IncludedInChatgptSubscription,
    OnDevice,
    BilledByProvider,
}

/// `accounting.py` `AccountingField`: REPORTED carries a value only; UNREPORTED
/// carries a reason (and, for invalid Shoal values, the JSON type observed).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum AccountingField {
    Reported {
        value: String,
    },
    Unreported {
        reason: UnreportedReason,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        observed_type: Option<String>,
    },
}

/// `accounting.py` `AccountingName`: the two Core accounting identities.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct StepAccounting {
    pub(crate) usage_record: AccountingField,
    pub(crate) funding_source: AccountingField,
}

/// A settled ordinary step that produced no visible output, so that the turn may go on from it.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum StepDisposition {
    CompletedEmpty,
    /// The output limit ended the answer before any text or whole tool call.
    OutputLimit,
}

impl StepDisposition {
    pub(crate) const fn wire_name(self) -> &'static str {
        match self {
            Self::CompletedEmpty => "completed_empty",
            Self::OutputLimit => "output_limit",
        }
    }
}

/// When a step's model wrote, in milliseconds from one origin. The adapter counts from its request
/// line; the transport moves the origin to the step's start ([`StepTiming::since_step_start`]).
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct StepTiming {
    /// The service accepted the request.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) accepted_ms: Option<u64>,
    /// The first and the last piece of reasoning, text or tool arguments.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) first_token_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) last_token_ms: Option<u64>,
    /// The whole answer was there.
    pub(crate) answered_ms: u64,
}

impl StepTiming {
    /// `step_ms`: from the step's start until its receipt came. What the adapter does not account for
    /// passed before its request line: a wait for a slot, an earlier attempt, a process start.
    pub(crate) fn since_step_start(self, step_ms: u64) -> Self {
        let before = step_ms.saturating_sub(self.answered_ms);
        let moved = |at: Option<u64>| at.map(|at| at.saturating_add(before));
        Self {
            accepted_ms: moved(self.accepted_ms),
            first_token_ms: moved(self.first_token_ms),
            last_token_ms: moved(self.last_token_ms),
            answered_ms: self.answered_ms.saturating_add(before),
        }
    }
}

/// The complete `step.receipt` payload (envelope `version`/`kind` stripped).
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct StepReceipt {
    pub(crate) provider: DispatchProvider,
    pub(crate) organization: Option<String>,
    pub(crate) request_idempotency_key: String,
    pub(crate) shoal_receipt_id: Option<String>,
    pub(crate) accounting: StepAccounting,
    pub(crate) pricing: Option<ProviderPayload>,
    pub(crate) model: String,
    pub(crate) checkpoint: Option<String>,
    /// The Shoal response id of this step.
    pub(crate) turn: String,
    pub(crate) step: u32,
    pub(crate) messages: Vec<Message>,
    pub(crate) usage: Option<ProviderUsage>,
    pub(crate) fixture: bool,
    pub(crate) history_verified: bool,
    pub(crate) function_calls: Vec<FunctionCallRequest>,
    /// Only present when the adapter verified an ordinary completed-empty envelope.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) disposition: Option<StepDisposition>,
    /// Which credential a side step presented (SYN-6436 per-role grants). Absent means the
    /// adapter declared no lane: it presents the one shared credential.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) credential_lane: Option<crate::credential_gate::CredentialLaneReport>,
    /// Which credential the run's delegate lane presents (SYN-6436 credlanes): reported on
    /// every role's receipt, like `credential_lane`. Absent means one shared credential.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) delegate_lane: Option<crate::credential_gate::CredentialLaneReport>,
    /// The transport's wait for sibling settles after a refused budget carve (budget402).
    /// Set by the runtime, never by the adapter.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) budget_wait: Option<crate::budget_settle::BudgetSettleWait>,
    /// When the model wrote. Absent from older adapters.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) timing: Option<StepTiming>,
    /// The project memory this step carried (case 12), journaled as `context.selected`.
    /// Absent from older adapters.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) project_context: Option<crate::context_selected::ProjectContext>,
}

impl StepReceipt {
    /// The receipt proves what its disposition says: a measured answer, and nothing that could start a tool.
    pub(crate) fn confirmed_unanswered(&self) -> bool {
        let usage = self.usage.as_ref().and_then(MeasuredUsage::read);
        if self.provider == DispatchProvider::OnDevice {
            return self.confirmed_local_stop(usage);
        }
        let proven = match self.disposition {
            None => false,
            Some(StepDisposition::CompletedEmpty) => {
                self.model == STEP_MODEL && usage.is_some_and(|usage| usage.only_reasoning())
            }
            Some(StepDisposition::OutputLimit) => usage.is_some(),
        };
        proven
            && self.provider == DispatchProvider::Inkling
            && self.messages.is_empty()
            && self.function_calls.is_empty()
            && valid_shoal_response_id(&self.turn)
    }

    /// Only oMLX's measured one-token stop can settle a local empty Core step.
    /// Bind the local response id to this step, including during journal replay.
    fn confirmed_local_stop(&self, usage: Option<MeasuredUsage>) -> bool {
        let key = self.request_idempotency_key.as_str();
        self.disposition == Some(StepDisposition::CompletedEmpty)
            && self.model == "Inkling-2-Mini-UD-Q4_K_M"
            && self.messages.is_empty()
            && self.function_calls.is_empty()
            && self.turn.strip_prefix("on_device_") == Some(key)
            && key.len() == 64
            && key
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
            && self.checkpoint.is_none()
            && self.organization.is_none()
            && self.shoal_receipt_id.is_none()
            && self.pricing.is_none()
            && !self.fixture
            && matches!(
                self.accounting.usage_record,
                AccountingField::Unreported {
                    reason: UnreportedReason::OnDevice,
                    observed_type: None
                }
            )
            && matches!(&self.accounting.funding_source, AccountingField::Reported { value } if value == "local")
            && usage.is_some_and(|usage| {
                usage.input_tokens > 0
                    && usage.output_tokens == 1
                    && usage
                        .output_tokens_details
                        .is_none_or(|details| details.reasoning_tokens <= 1)
            })
    }
}

/// The text-only receipt a faulted step carries as `partial_receipt`. It never
/// reports function calls, so nothing from it can be dispatched.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PartialStepReceipt {
    pub(crate) provider: DispatchProvider,
    pub(crate) turn: String,
    pub(crate) step: Option<u32>,
    pub(crate) messages: Vec<Message>,
    pub(crate) function_calls: Vec<FunctionCallRequest>,
    pub(crate) usage: Option<ProviderUsage>,
    pub(crate) history_verified: bool,
    /// The step's text was for the model only and is left out (`checkpoint_text`).
    #[serde(skip)]
    pub(crate) withheld: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PartialStepFrame {
    version: u64,
    kind: String,
    #[serde(flatten)]
    receipt: PartialStepReceipt,
}

impl PartialStepReceipt {
    /// Read a fault frame's `partial_receipt` (decoded leniently as a legacy
    /// [`ProviderReceipt`]) as a strict partial step receipt.
    pub(crate) fn from_partial(partial: &ProviderReceipt) -> Result<Self, StepRefusal> {
        let bytes = canonical(partial).map_err(|error| StepRefusal::Malformed {
            cause: format!("{error:#}"),
        })?;
        let frame: PartialStepFrame =
            serde_json::from_str(bytes.get()).map_err(|error| StepRefusal::Malformed {
                cause: error.to_string(),
            })?;
        if frame.version != 2 || frame.kind != "step.receipt" {
            return Err(StepRefusal::Malformed {
                cause: format!("partial frame {} v{}", frame.kind, frame.version),
            });
        }
        if !frame.receipt.function_calls.is_empty() {
            return Err(StepRefusal::PartialWithFunctionCalls);
        }
        Ok(frame.receipt)
    }

    /// The text of a finished step that the owner stopped: its calls are left out, so none can be dispatched.
    pub(crate) fn text_of(receipt: StepReceipt) -> Self {
        Self {
            provider: receipt.provider,
            turn: receipt.turn,
            step: Some(receipt.step),
            messages: receipt.messages,
            function_calls: Vec::new(),
            usage: receipt.usage,
            history_verified: receipt.history_verified,
            withheld: false,
        }
    }

    /// Leave the text out: nobody read it. The receipt still proves that the provider answered.
    pub(crate) fn withhold_text(&mut self) {
        self.messages.clear();
        self.withheld = true;
    }

    /// The partial receipt a failed turn keeps: the text the person already read.
    /// `None` when the step had shown none.
    pub(crate) fn turn_receipt(&self) -> Option<ProviderReceipt> {
        (self.withheld || !self.messages.is_empty()).then(|| ProviderReceipt {
            provider: self.provider,
            model: Wire::Absent,
            thread: Wire::Null,
            turn: Wire::Value(self.turn.clone()),
            messages: Wire::Value(self.messages.clone()),
            usage: self.usage.clone().map_or(Wire::Null, Wire::Value),
            session_reusable: Wire::Absent,
            extra: BTreeMap::new(),
        })
    }
}

/// What the loop asked for: the receipt must answer exactly this step.
#[derive(Clone, Debug)]
pub(crate) struct ExpectedStep {
    pub(crate) provider: DispatchProvider,
    pub(crate) model: String,
    pub(crate) step: u32,
    /// `shoal.py` `step_idempotency_key(identity, step)`, journaled at `step.requested`.
    pub(crate) request_idempotency_key: String,
    pub(crate) byte_limit: usize,
    pub(crate) checkpoint_request: bool,
    pub(crate) allow_completed_empty: bool,
    /// The turn's own delegated work is still pending, so an empty step ends it cleanly (09B).
    pub(crate) awaiting_own_work: bool,
}

/// Every reason a step receipt is refused. Closed; each maps to one fault code.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum StepRefusal {
    Malformed { cause: String },
    ProviderMismatch { expected: DispatchProvider, actual: DispatchProvider },
    ModelMismatch { expected: String, actual: String },
    StepMismatch { expected: u32, actual: u32 },
    IdempotencyKeyMismatch,
    MissingTurn,
    EmptyStepOutput,
    InvalidCompletedEmptyReceipt,
    MalformedFunctionCall { index: usize, cause: &'static str },
    DuplicateCallId { index: usize },
    PartialWithFunctionCalls,
    TooLarge { bytes: usize, limit: usize },
}

impl fmt::Display for StepRefusal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Malformed { cause } => write!(f, "step_receipt_malformed: {cause}"),
            Self::ProviderMismatch { expected, actual } => write!(
                f,
                "step_receipt_provider_mismatch: expected {expected:?}, actual {actual:?}"
            ),
            Self::ModelMismatch { expected, actual } => {
                write!(f, "step_receipt_model_mismatch: {expected} required, actual {actual}")
            }
            Self::StepMismatch { expected, actual } => {
                write!(f, "step_receipt_step_mismatch: expected {expected}, actual {actual}")
            }
            Self::IdempotencyKeyMismatch => f.write_str("step_receipt_idempotency_key_mismatch"),
            Self::MissingTurn => f.write_str("missing_provider_turn"),
            Self::EmptyStepOutput => f.write_str("empty_step_output"),
            Self::InvalidCompletedEmptyReceipt => f.write_str("invalid_completed_empty_receipt"),
            Self::MalformedFunctionCall { index, cause } => {
                write!(f, "malformed_function_call: function_calls[{index}] {cause}")
            }
            Self::DuplicateCallId { index } => {
                write!(f, "malformed_function_call: function_calls[{index}] repeats call_id")
            }
            Self::PartialWithFunctionCalls => f.write_str("partial_step_receipt_function_calls"),
            Self::TooLarge { bytes, limit } => {
                write!(f, "adapter_receipt_bytes: limit {limit}, actual {bytes}")
            }
        }
    }
}

impl std::error::Error for StepRefusal {}

/// An admitted step: the receipt plus its canonical (sorted-key) bytes, which
/// are what `step.answered` journals.
#[derive(Clone, Debug)]
pub(crate) struct AdmittedStep {
    pub(crate) receipt: StepReceipt,
    pub(crate) canonical: Box<RawValue>,
}

fn check_call(index: usize, call: &FunctionCallRequest) -> Result<(), StepRefusal> {
    let refuse = |cause| Err(StepRefusal::MalformedFunctionCall { index, cause });
    if call.call_id.is_empty() {
        return refuse("lacks call_id");
    }
    if call.name.is_empty() {
        return refuse("lacks name");
    }
    match serde_json::from_str::<&RawValue>(&call.arguments) {
        Ok(raw) if raw.get().trim_start().starts_with('{') => Ok(()),
        Ok(_) => refuse("arguments are not an object"),
        Err(_) => refuse("arguments are not JSON"),
    }
}

/// Admit one step receipt, or name the first check it fails. Pure: the caller
/// journals `admitted.canonical` as `step.answered` in its own transaction.
/// Order: provider, model, step, idempotency key, turn, calls, output, size.
pub(crate) fn admit_step(
    receipt: StepReceipt,
    expected: &ExpectedStep,
) -> Result<AdmittedStep, StepRefusal> {
    if receipt.provider != expected.provider {
        return Err(StepRefusal::ProviderMismatch {
            expected: expected.provider,
            actual: receipt.provider,
        });
    }
    if receipt.model != expected.model {
        return Err(StepRefusal::ModelMismatch {
            expected: expected.model.clone(),
            actual: receipt.model,
        });
    }
    if receipt.step != expected.step {
        return Err(StepRefusal::StepMismatch {
            expected: expected.step,
            actual: receipt.step,
        });
    }
    if receipt.request_idempotency_key != expected.request_idempotency_key {
        return Err(StepRefusal::IdempotencyKeyMismatch);
    }
    if receipt.turn.is_empty() {
        return Err(StepRefusal::MissingTurn);
    }
    let mut seen = std::collections::BTreeSet::new();
    for (index, call) in receipt.function_calls.iter().enumerate() {
        check_call(index, call)?;
        if !seen.insert(call.call_id.as_str()) {
            return Err(StepRefusal::DuplicateCallId { index });
        }
    }
    if expected.checkpoint_request && !receipt.function_calls.is_empty() {
        return Err(StepRefusal::MalformedFunctionCall { index: 0, cause: "checkpoint requested without tools" });
    }
    let empty = receipt.messages.is_empty() && receipt.function_calls.is_empty();
    if receipt.disposition.is_some() {
        if !expected.allow_completed_empty || expected.checkpoint_request || !receipt.confirmed_unanswered() {
            return Err(StepRefusal::InvalidCompletedEmptyReceipt);
        }
    } else if !expected.checkpoint_request && empty && !expected.awaiting_own_work {
        return Err(StepRefusal::EmptyStepOutput);
    }
    let canonical = canonical(&receipt).map_err(|error| StepRefusal::Malformed {
        cause: format!("{error:#}"),
    })?;
    let bytes = canonical.get().len();
    if bytes > expected.byte_limit {
        return Err(StepRefusal::TooLarge {
            bytes,
            limit: expected.byte_limit,
        });
    }
    Ok(AdmittedStep { receipt, canonical })
}

pub(crate) fn valid_shoal_response_id(id: &str) -> bool {
    id.strip_prefix("resp_").is_some_and(|suffix| {
        (1..=123).contains(&suffix.len())
            && suffix.bytes().all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
    })
}

#[derive(Deserialize)]
struct MeasuredUsage {
    input_tokens: u64,
    output_tokens: u64,
    total_tokens: u64,
    output_tokens_details: Option<OutputTokenDetails>,
}

#[derive(Deserialize)]
struct OutputTokenDetails {
    reasoning_tokens: u64,
}

impl MeasuredUsage {
    /// The usage, when its counts agree with each other.
    fn read(usage: &ProviderUsage) -> Option<Self> {
        let encoded = serde_json::to_string(usage).ok()?;
        serde_json::from_str::<Self>(&encoded)
            .ok()
            .filter(|usage| usage.input_tokens.checked_add(usage.output_tokens) == Some(usage.total_tokens))
    }

    fn only_reasoning(&self) -> bool {
        self.output_tokens_details.as_ref().map_or(0, |details| details.reasoning_tokens) == self.output_tokens
    }
}

/// The persisted turn receipt of a stepped turn (contract §4).
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct StepsTurnReceipt {
    pub(crate) provider: DispatchProvider,
    /// Always explicit `null`: Inkling has no threads.
    pub(crate) thread: Option<String>,
    pub(crate) steps: Vec<StepReceipt>,
    /// The final step's messages.
    pub(crate) messages: Vec<Message>,
}

impl StepsTurnReceipt {
    /// Assemble the turn receipt from admitted steps, in order `0..n`.
    pub(crate) fn assemble(steps: Vec<AdmittedStep>) -> Result<Self, StepRefusal> {
        let steps: Vec<StepReceipt> = steps.into_iter().map(|step| step.receipt).collect();
        for (index, step) in steps.iter().enumerate() {
            let expected = u32::try_from(index).map_err(|_| StepRefusal::Malformed {
                cause: "step count exceeds u32".to_owned(),
            })?;
            if step.step != expected {
                return Err(StepRefusal::StepMismatch {
                    expected,
                    actual: step.step,
                });
            }
        }
        let last = steps.last().ok_or(StepRefusal::EmptyStepOutput)?;
        Ok(Self {
            provider: last.provider,
            thread: None,
            messages: last.messages.clone(),
            steps,
        })
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use anyhow::{Result, ensure};

    use super::*;

    pub(crate) const KEY: &str = "ab12";

    pub(crate) fn wire(step: u32, calls: &str, text: &str) -> String {
        let messages = if text.is_empty() {
            String::new()
        } else {
            format!(
                r#"{{"message_id":"m{step}","index":0,"phase":"final","text":"{text}","stream_final":true}}"#
            )
        };
        format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{KEY}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{messages}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        )
    }

    pub(crate) fn expect(step: u32) -> ExpectedStep {
        ExpectedStep {
            provider: DispatchProvider::Inkling,
            model: STEP_MODEL.to_owned(),
            step,
            request_idempotency_key: KEY.to_owned(),
            byte_limit: 64 * 1024,
            checkpoint_request: false,
            allow_completed_empty: true,
            awaiting_own_work: false,
        }
    }

    fn refusal(wire: &str, step: u32) -> Result<Option<StepRefusal>> {
        let receipt: StepReceipt = serde_json::from_str(wire)?;
        Ok(admit_step(receipt, &expect(step)).err())
    }

    const CALL: &str = r#"{"call_id":"c1","name":"read_file","arguments":"{\"path\":\"a\"}"}"#;

    #[test]
    fn step_receipt_admits_text_and_call_steps() -> Result<()> {
        ensure!(refusal(&wire(0, CALL, ""), 0)?.is_none());
        ensure!(refusal(&wire(1, "", "done"), 1)?.is_none());
        Ok(())
    }

    #[test]
    fn step_receipt_refuses_with_typed_codes() -> Result<()> {
        let cases: [(String, u32, StepRefusal); 6] = [
            (wire(0, "", ""), 0, StepRefusal::EmptyStepOutput),
            (wire(1, CALL, ""), 0, StepRefusal::StepMismatch { expected: 0, actual: 1 }),
            (
                wire(0, &format!("{CALL},{CALL}"), ""),
                0,
                StepRefusal::DuplicateCallId { index: 1 },
            ),
            (
                wire(0, r#"{"call_id":"c","name":"x","arguments":"[1]"}"#, ""),
                0,
                StepRefusal::MalformedFunctionCall { index: 0, cause: "arguments are not an object" },
            ),
            (
                wire(0, r#"{"call_id":"c","name":"x","arguments":"{"}"#, ""),
                0,
                StepRefusal::MalformedFunctionCall { index: 0, cause: "arguments are not JSON" },
            ),
            (
                wire(0, r#"{"call_id":"","name":"x","arguments":"{}"}"#, ""),
                0,
                StepRefusal::MalformedFunctionCall { index: 0, cause: "lacks call_id" },
            ),
        ];
        for (wire, step, want) in cases {
            let got = refusal(&wire, step)?;
            ensure!(got.as_ref() == Some(&want), "{wire}: {got:?}");
        }
        let key = wire(0, CALL, "").replace(KEY, "other");
        ensure!(refusal(&key, 0)? == Some(StepRefusal::IdempotencyKeyMismatch));
        let model = wire(0, CALL, "").replace(r#""model":"inkling-2-mini""#, r#""model":"x""#);
        ensure!(matches!(refusal(&model, 0)?, Some(StepRefusal::ModelMismatch { .. })));
        let tiny = ExpectedStep { byte_limit: 16, ..expect(0) };
        let got = admit_step(serde_json::from_str(&wire(0, CALL, ""))?, &tiny).err();
        ensure!(matches!(got, Some(StepRefusal::TooLarge { .. })), "{got:?}");
        Ok(())
    }

    #[test]
    fn step_receipt_decode_is_strict() {
        for bad in [
            wire(0, CALL, "").replace(r#""fixture":false,"#, r#""fixture":false,"extra":1,"#),
            wire(0, r#"{"call_id":"c","name":"x","arguments":"{}","id":"fc"}"#, ""),
            wire(0, CALL, "").replace(r#""status":"reported","value":"fs_1""#, r#""status":"reported""#),
            wire(0, CALL, "").replace("not_reported_by_shoal", "maybe"),
            wire(0, CALL, "").replace(r#""step":0"#, r#""step":-1"#),
        ] {
            assert!(serde_json::from_str::<StepReceipt>(&bad).is_err(), "{bad}");
        }
        for reason in ["included_in_chatgpt_subscription", "on_device", "billed_by_provider"] {
            let sub = wire(0, CALL, "").replace("not_reported_by_shoal", reason);
            assert!(serde_json::from_str::<StepReceipt>(&sub).is_ok(), "{sub}");
        }
    }

    #[test]
    fn step_receipt_turn_assembly() -> Result<()> {
        let steps = [wire(0, CALL, ""), wire(1, "", "done")]
            .iter()
            .enumerate()
            .map(|(i, w)| {
                let step = u32::try_from(i)?;
                Ok(admit_step(serde_json::from_str(w)?, &expect(step))?)
            })
            .collect::<Result<Vec<_>>>()?;
        let turn = StepsTurnReceipt::assemble(steps)?;
        ensure!(turn.steps.len() == 2);
        let out_of_order = vec![admit_step(serde_json::from_str(&wire(1, "", "x"))?, &expect(1))?];
        ensure!(
            StepsTurnReceipt::assemble(out_of_order).err()
                == Some(StepRefusal::StepMismatch { expected: 0, actual: 1 })
        );
        Ok(())
    }
}
