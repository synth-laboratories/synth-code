//! One adapter process per Inkling step (TEMPER_TOOL_LOOP.md §2).
//!
//! `AdapterStepTransport` spawns `python -I -m synth_code.provider` under the
//! same process-group custody as every provider process, writes one `kind:"step"` request
//! line, forwards streaming frames to a caller-supplied [`StepSink`], and returns
//! the terminal `step.receipt`. Every other ending is a typed
//! [`StepTransportError`]; the adapter's process group is released on every path.

use std::{
    ffi::OsString,
    fmt,
    path::PathBuf,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use anyhow::Result;
use serde_json::value::RawValue;
use tokio::{
    io::{AsyncBufRead, AsyncBufReadExt, AsyncWriteExt},
    sync::watch,
    time,
};

use crate::{
    adapter_frames::{Message, MessagePhase, RetryProgress, StepFrame},
    budgets::LIMITS,
    fault::{FaultCode, ProviderFault},
    provider_session::ProviderSession,
    step_loop::StepTransport,
    step_receipt::{PartialStepReceipt, StepReceipt, StepRefusal},
};

const REQUEST_WRITE_TIMEOUT: Duration = Duration::from_secs(2);

/// A streaming step frame, forwarded to the surface in adapter order.
#[derive(Clone, Debug)]
pub(crate) enum StepEvent {
    MessageDelta {
        message_id: String,
        phase: MessagePhase,
        offset: usize,
        text: String,
    },
    MessageCompleted(Message),
    ReasoningDelta {
        item: String,
        offset: usize,
        text: String,
    },
    ReasoningSummary {
        item: String,
        text: String,
    },
    Progress {
        label: String,
    },
    Retrying {
        fault: ProviderFault,
        progress: RetryProgress,
    },
}

/// Where streaming frames go. A sink error ends the step as `Surface`.
pub(crate) trait StepSink {
    fn event(&mut self, event: StepEvent) -> Result<()>;
}

impl<F: FnMut(StepEvent) -> Result<()>> StepSink for F {
    fn event(&mut self, event: StepEvent) -> Result<()> {
        self(event)
    }
}

/// Cancels the in-flight step: the adapter's process group is killed.
#[derive(Clone)]
pub(crate) struct StepCancel(watch::Sender<bool>);

impl StepCancel {
    pub(crate) fn new() -> Self {
        Self(watch::Sender::new(false))
    }

    pub(crate) fn cancel(&self) {
        self.0.send_replace(true);
    }

    fn subscribe(&self) -> watch::Receiver<bool> {
        self.0.subscribe()
    }
}

/// Every way a step ends without an admitted `step.receipt`. Closed.
#[derive(Debug)]
pub(crate) enum StepTransportError {
    Start { cause: String },
    Write { cause: String },
    /// The adapter's `fault` frame, with its text-only partial receipt.
    Fault {
        fault: ProviderFault,
        #[cfg_attr(not(test), expect(dead_code, reason = "partial text is surfaced through deltas; tests pin the decode"))]
        partial: Option<PartialStepReceipt>,
    },
    /// A `fault` frame whose partial receipt is itself refused.
    PartialRefused { fault: ProviderFault, refusal: StepRefusal },
    Budget { budget: &'static str, limit: usize, actual: usize },
    Protocol { cause: String },
    /// The adapter requested a retired native agent tool.
    AgentToolNotAvailable,
    Surface { cause: String },
    IdleTimeout { seconds: u64 },
    Cancelled,
    Exited { status: String },
    Incomplete,
    IdempotencyKeyMismatch { expected: String, actual: String },
}

impl StepTransportError {
    pub(crate) const fn fault_code(&self) -> FaultCode {
        match self {
            Self::Start { .. } => FaultCode::AdapterStart,
            Self::Write { .. } => FaultCode::AdapterTransport,
            Self::Fault { fault, .. } | Self::PartialRefused { fault, .. } => fault.code,
            Self::Budget { .. } => FaultCode::OutputBudgetExceeded,
            Self::Protocol { .. } | Self::IdempotencyKeyMismatch { .. } | Self::Surface { .. } => {
                FaultCode::AdapterProtocol
            }
            Self::AgentToolNotAvailable => FaultCode::AgentToolNotAvailable,
            Self::IdleTimeout { .. } => FaultCode::Deadline,
            Self::Cancelled => FaultCode::CancelRequested,
            Self::Exited { .. } => FaultCode::AdapterExited,
            Self::Incomplete => FaultCode::Incomplete,
        }
    }
}

impl fmt::Display for StepTransportError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Start { cause } => write!(f, "step_adapter_start: {cause}"),
            Self::Write { cause } => write!(f, "step_adapter_write: {cause}"),
            Self::Fault { fault, .. } => write!(f, "step_fault: {}", fault.cause),
            Self::PartialRefused { fault, refusal } => {
                write!(f, "step_fault: {}; partial receipt refused: {refusal}", fault.cause)
            }
            Self::Budget { budget, limit, actual } => {
                write!(f, "{budget}: limit {limit}, actual {actual}")
            }
            Self::Protocol { cause } => write!(f, "step_adapter_protocol: {cause}"),
            Self::AgentToolNotAvailable => f.write_str(
                "agent_tool_not_available: adapter requested a native agent tool; native agent tools are retired",
            ),
            Self::Surface { cause } => write!(f, "step_surface: {cause}"),
            Self::IdleTimeout { seconds } => write!(f, "step_adapter_idle: no frame in {seconds}s"),
            Self::Cancelled => f.write_str("step_cancelled"),
            Self::Exited { status } => write!(f, "step_adapter_exited: {status}"),
            Self::Incomplete => f.write_str("step_adapter_incomplete: no terminal step.receipt"),
            Self::IdempotencyKeyMismatch { expected, actual } => write!(
                f,
                "step_receipt_idempotency_key_mismatch: expected {expected}, actual {actual}"
            ),
        }
    }
}

impl std::error::Error for StepTransportError {}

/// Spawns one adapter per step; see the module docs.
pub(crate) struct AdapterStepTransport<S> {
    program: OsString,
    /// The custody directory (`<state>/pgids`); stderr logs go to `<state>/adapters`.
    custody: PathBuf,
    label: String,
    idle: Duration,
    cancel: StepCancel,
    sink: S,
}

impl<S: StepSink> AdapterStepTransport<S> {
    /// `program` is the provider Python (`SYNTH_CODE_PROVIDER_PYTHON`); `label`
    /// names stderr logs (`<run>-<turn>`).
    pub(crate) fn new(program: OsString, custody: PathBuf, label: String, sink: S) -> Self {
        Self {
            program,
            custody,
            label,
            idle: Duration::from_secs(LIMITS.adapter_timeout_seconds),
            cancel: StepCancel::new(),
            sink,
        }
    }

    #[must_use]
    #[cfg(test)]
    pub(crate) const fn with_idle(mut self, idle: Duration) -> Self {
        self.idle = idle;
        self
    }

    /// A handle that kills the in-flight step's process group.
    pub(crate) fn cancel_handle(&self) -> StepCancel {
        self.cancel.clone()
    }

    async fn run(
        &mut self,
        request: &RawValue,
        idempotency_key: &str,
    ) -> Result<StepReceipt, StepTransportError> {
        let mut cancelled = self.cancel.subscribe();
        if *cancelled.borrow_and_update() {
            return Err(StepTransportError::Cancelled);
        }
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |elapsed| elapsed.as_nanos());
        let log = format!("adapters/{}-step-{nanos}.stderr", self.label);
        let mut session = ProviderSession::spawn_step(&self.program, &self.custody, log)
            .map_err(|error| StepTransportError::Start { cause: format!("{error:#}") })?;
        let ended = self
            .exchange(&mut session, &mut cancelled, request, idempotency_key)
            .await;
        let closed = session.close().await;
        match (ended, closed) {
            (Ok(receipt), Ok(())) => Ok(receipt),
            (Ok(_), Err(error)) => Err(StepTransportError::Exited { status: format!("{error:#}") }),
            (Err(error), _) => Err(error),
        }
    }

    async fn exchange(
        &mut self,
        session: &mut ProviderSession,
        cancelled: &mut watch::Receiver<bool>,
        request: &RawValue,
        idempotency_key: &str,
    ) -> Result<StepReceipt, StepTransportError> {
        // Raw JSON in a tool schema can retain physical newlines. The adapter
        // reads one NDJSON line, so normalize the full envelope before framing it.
        let framed = crate::provider_receipt::canonical(&request)
            .map_err(|error| StepTransportError::Protocol { cause: format!("step_request_frame: {error}") })?;
        let mut line = Vec::with_capacity(framed.get().len() + 1);
        line.extend_from_slice(framed.get().as_bytes());
        line.push(b'\n');
        time::timeout(REQUEST_WRITE_TIMEOUT, session.input.write_all(&line))
            .await
            .map_err(|_| StepTransportError::Write { cause: "stdin write timed out".to_owned() })?
            .map_err(|error| StepTransportError::Write { cause: error.to_string() })?;
        let mut reader = StepReader::default();
        loop {
            let frame = tokio::select! {
                biased;
                changed = cancelled.changed() => {
                    if changed.is_err() || *cancelled.borrow() {
                        return Err(StepTransportError::Cancelled);
                    }
                    continue;
                }
                () = time::sleep(self.idle) => {
                    return Err(StepTransportError::IdleTimeout { seconds: self.idle.as_secs() });
                }
                frame = reader.next(&mut session.output) => frame?,
            };
            let Some(frame) = frame else {
                let status = session
                    .child
                    .wait()
                    .await
                    .map_err(|error| StepTransportError::Exited { status: error.to_string() })?;
                return Err(if status.success() {
                    StepTransportError::Incomplete
                } else {
                    StepTransportError::Exited { status: status.to_string() }
                });
            };
            let event = match frame {
                StepFrame::StepReceipt(receipt) => {
                    if receipt.request_idempotency_key != idempotency_key {
                        return Err(StepTransportError::IdempotencyKeyMismatch {
                            expected: idempotency_key.to_owned(),
                            actual: receipt.request_idempotency_key,
                        });
                    }
                    return Ok(receipt);
                }
                StepFrame::Fault { fault, partial_receipt } => {
                    let partial = match partial_receipt.as_ref().map(PartialStepReceipt::from_partial) {
                        None => None,
                        Some(Ok(partial)) => Some(partial),
                        Some(Err(refusal)) => {
                            return Err(StepTransportError::PartialRefused { fault, refusal });
                        }
                    };
                    return Err(StepTransportError::Fault { fault, partial });
                }
                StepFrame::MessageDelta { message_id, phase, offset, text } => {
                    StepEvent::MessageDelta { message_id, phase, offset, text }
                }
                StepFrame::MessageCompleted(message) => StepEvent::MessageCompleted(message),
                StepFrame::ReasoningDelta { item, offset, text } => {
                    StepEvent::ReasoningDelta { item, offset, text }
                }
                StepFrame::ReasoningSummary { item, text } => StepEvent::ReasoningSummary { item, text },
                StepFrame::Progress { label } => StepEvent::Progress { label },
                StepFrame::AgentTool { .. } => return Err(StepTransportError::AgentToolNotAvailable),
                StepFrame::Retrying { fault, progress } => {
                    if !fault.retryable {
                        return Err(StepTransportError::Protocol {
                            cause: "retry_notification_without_retry_authority".to_owned(),
                        });
                    }
                    StepEvent::Retrying { fault, progress }
                }
            };
            self.sink
                .event(event)
                .map_err(|error| StepTransportError::Surface { cause: format!("{error:#}") })?;
        }
    }
}

impl<S: StepSink> StepTransport for AdapterStepTransport<S> {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        Ok(self.run(request, idempotency_key).await?)
    }
}

/// Line framing under the shared adapter budgets. The pending line lives
/// outside the read future so a cancelled select loses no bytes.
#[derive(Default)]
struct StepReader {
    line: Vec<u8>,
    output_bytes: usize,
}

impl StepReader {
    async fn next(
        &mut self,
        output: &mut (impl AsyncBufRead + Unpin),
    ) -> Result<Option<StepFrame>, StepTransportError> {
        loop {
            let bytes = output
                .fill_buf()
                .await
                .map_err(|error| StepTransportError::Protocol { cause: error.to_string() })?;
            if bytes.is_empty() {
                if !self.line.is_empty() {
                    return Err(StepTransportError::Protocol {
                        cause: "truncated_step_frame".to_owned(),
                    });
                }
                return Ok(None);
            }
            let newline = bytes.iter().position(|byte| *byte == b'\n');
            let length = newline.map_or(bytes.len(), |position| position + 1);
            self.output_bytes += length;
            if self.output_bytes > LIMITS.adapter_stdout_bytes {
                return Err(StepTransportError::Budget {
                    budget: "adapter_stdout_bytes",
                    limit: LIMITS.adapter_stdout_bytes,
                    actual: self.output_bytes,
                });
            }
            let actual = self.line.len() + length;
            if actual > LIMITS.adapter_line_bytes {
                return Err(StepTransportError::Budget {
                    budget: "adapter_line_bytes",
                    limit: LIMITS.adapter_line_bytes,
                    actual,
                });
            }
            self.line.extend_from_slice(&bytes[..length]);
            output.consume(length);
            if newline.is_some() {
                let frame = StepFrame::decode(&self.line)
                    .map_err(|error| StepTransportError::Protocol { cause: format!("{error:#}") })?;
                self.line.clear();
                return Ok(Some(frame));
            }
        }
    }
}

#[cfg(test)]
#[path = "step_transport_tests.rs"]
mod tests;
