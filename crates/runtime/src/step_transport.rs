//! One adapter process per Inkling step (TEMPER_TOOL_LOOP.md §2).
//!
//! `AdapterStepTransport` spawns `python -I -m synth_code.provider` under the
//! same process-group custody as every provider process, writes one `kind:"step"` request
//! line, forwards streaming frames to a caller-supplied [`StepSink`], and returns
//! the terminal `step.receipt`. Every other ending is a typed
//! [`StepTransportError`]; the adapter's process group is released on every path.

use std::{
    collections::BTreeSet,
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

use crate::project_rules::Label;
use crate::step_sends::StepSends;
use crate::{
    adapter_frames::{Message, MessagePhase, RetryProgress, StepFrame},
    budgets::LIMITS,
    checkpoint_text::StepPurpose,
    credential_gate::{Priority, SplitLane},
    fault::{EngineFault, FaultCode, FaultIds, ProviderFault, Stage},
    journal_actor::Journal,
    provider_session::{Ahead, ProviderSession, StepProcess},
    ready_adapter,
    step_loop::{StepJournal, StepRole, StepTransport},
    step_receipt::{PartialStepReceipt, StepReceipt, StepRefusal},
    worker::AdapterOutcome,
};

const STOP_REPLY_TIMEOUT: Duration = Duration::from_secs(engine_core::limits::STEP_STOP_REPLY_SECONDS);
const CREDENTIAL_QUEUE_NOTICE_DELAY: Duration = Duration::from_millis(250);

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
    /// One step's provider call begins (once per `send`, never per admission re-send):
    /// its messages are numbered from 0 again.
    StepStarted { purpose: StepPurpose },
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

    pub(crate) fn subscribe(&self) -> watch::Receiver<bool> {
        self.0.subscribe()
    }
}

/// Every way a step ends without an admitted `step.receipt`. Closed.
#[derive(Debug)]
pub(crate) enum StepTransportError {
    Start { cause: String },
    /// Another call held this credential's one in-flight slot for the whole wait
    /// (`credential_gate`); nothing was sent. Retryable.
    CredentialBusy(crate::credential_gate::CredentialWaitExpired),
    Write { cause: String },
    /// The adapter's `fault` frame, with its text-only partial receipt.
    Fault {
        fault: ProviderFault,
        partial: Option<PartialStepReceipt>,
        output_observed: bool,
    },
    /// A `fault` frame whose partial receipt is itself refused.
    PartialRefused { fault: ProviderFault, refusal: StepRefusal },
    Budget { budget: &'static str, limit: usize, actual: usize },
    /// Shoal refused the budget carve again after the step waited for sibling settles
    /// (budget402): final, with the wait as a typed fact.
    BudgetSettleRefused {
        fault: ProviderFault,
        wait: crate::budget_settle::BudgetSettleWait,
        end: crate::budget_settle::SettleEnd,
    },
    /// Upstream kept returning a single-flight hold past `PROVIDER_SINGLE_FLIGHT_REQUEUE_MAX`
    /// collisions while siblings were in flight (SYN-6598).
    SingleFlightExhausted {
        fault: ProviderFault,
        requeues: u32,
    },
    Protocol { cause: String },
    /// The adapter requested a retired native agent tool.
    AgentToolNotAvailable,
    Surface { cause: String },
    IdleTimeout { seconds: u64 },
    /// The owner stopped the step. `partial` is the text that the ChatGPT route had already sent.
    Cancelled { partial: Option<PartialStepReceipt> },
    ShoalCancellationUnknown { response_id: Option<String> },
    /// The owner stopped a Shoal step whose adapter had sent no model call yet: nothing ran, nothing is charged.
    StoppedBeforeSending,
    Exited { status: String },
    Incomplete,
    IdempotencyKeyMismatch { expected: String, actual: String },
}

impl StepTransportError {
    pub(crate) const fn fault_code(&self) -> FaultCode {
        match self {
            Self::Start { .. } => FaultCode::AdapterStart,
            Self::CredentialBusy(_) => FaultCode::QueueDeadlineExceeded,
            Self::Write { .. } => FaultCode::AdapterTransport,
            Self::Fault { fault, .. }
            | Self::PartialRefused { fault, .. }
            | Self::BudgetSettleRefused { fault, .. }
            | Self::SingleFlightExhausted { fault, .. } => fault.code,
            Self::Budget { .. } => FaultCode::OutputBudgetExceeded,
            Self::Protocol { .. } | Self::IdempotencyKeyMismatch { .. } | Self::Surface { .. } => {
                FaultCode::AdapterProtocol
            }
            Self::AgentToolNotAvailable => FaultCode::AgentToolNotAvailable,
            Self::IdleTimeout { .. } => FaultCode::Deadline,
            Self::Cancelled { .. } | Self::ShoalCancellationUnknown { .. } | Self::StoppedBeforeSending => FaultCode::CancelRequested,
            Self::Exited { .. } => FaultCode::AdapterExited,
            Self::Incomplete => FaultCode::Incomplete,
        }
    }

    /// Whether a later attempt may pass: a credential wait, or an adapter fault the
    /// adapter itself marked retryable.
    pub(crate) const fn retryable(&self) -> bool {
        match self {
            Self::CredentialBusy(_) => true,
            Self::Fault { fault, .. }
            | Self::PartialRefused { fault, .. }
            | Self::SingleFlightExhausted { fault, .. } => fault.retryable,
            _ => false,
        }
    }

    /// How a turn ends on this error: its typed fault and the text it had already shown.
    pub(crate) fn turn_failure(&self, service: &str, stage: Stage, ids: FaultIds) -> AdapterOutcome {
        let partial = match self {
            Self::Fault { partial: Some(partial), .. } | Self::Cancelled { partial: Some(partial) } => {
                partial.turn_receipt()
            }
            _ => None,
        };
        AdapterOutcome::Failed { fault: self.engine_fault(service, stage, ids), partial }
    }

    pub(crate) fn engine_fault(&self, service: &str, stage: Stage, ids: FaultIds) -> EngineFault {
        if let Self::Fault { fault, .. }
        | Self::PartialRefused { fault, .. }
        | Self::SingleFlightExhausted { fault, .. } = self
        {
            let mut detail = fault.clone();
            if fault.code != FaultCode::CancelRequested {
                detail.cause = self.to_string();
            }
            let mut result = EngineFault::from_provider(service, detail, ids);
            if service == "on-device"
                && fault.code == FaultCode::QueueDeadlineExceeded
                && matches!(fault.stage, Stage::Admission)
                && fault.cause == "on_device_busy"
                && fault.upstream_status.is_none()
                && fault.shoal_response_id.is_none()
            {
                result.label = "Local model busy · wait expired".into();
                result.detail.retryable = true;
            }
            if fault.code == FaultCode::CancelRequested {
                result.in_doubt = !matches!(fault.cause.as_str(), "shoal_cancel_confirmed" | "shoal_cancel_already_finished");
            }
            return result;
        }
        // We never started the adapter. The next attempt is safe and has no upstream acceptance in doubt.
        if let Self::CredentialBusy(expired) = self {
            let mut fault = EngineFault::new(service, Stage::Admission, self.fault_code(), expired.to_string(), ids);
            let subject = if service == "on-device" { "Local model busy" } else { "Provider slot busy" };
            fault.label = format!("{subject} · waited {} s", expired.waited.as_secs()).into();
            fault.detail.retryable = true;
            return fault;
        }
        let mut fault = EngineFault::new(service, stage, self.fault_code(), self.to_string(), ids);
        fault.detail.retryable = self.retryable();
        if let Self::ShoalCancellationUnknown { response_id } = self {
            fault.detail.shoal_response_id = response_id.clone();
            fault.in_doubt = true;
        }
        fault
    }
}

impl fmt::Display for StepTransportError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Start { cause } => write!(f, "step_adapter_start: {cause}"),
            Self::CredentialBusy(expired) => write!(f, "{expired}"),
            Self::Write { cause } => write!(f, "step_adapter_write: {cause}"),
            Self::Fault { fault, .. } => write!(f, "step_fault: {}", fault.cause),
            Self::PartialRefused { fault, refusal } => {
                write!(f, "step_fault: {}; partial receipt refused: {refusal}", fault.cause)
            }
            Self::Budget { budget, limit, actual } => {
                write!(f, "{budget}: limit {limit}, actual {actual}")
            }
            Self::BudgetSettleRefused { fault, wait, end } => write!(
                f,
                "step_fault: {}; budget.wait_for_settle {end}: {} refusals, {} re-sends over {}ms",
                fault.cause, wait.refusals, wait.resends, wait.waited_ms
            ),
            Self::SingleFlightExhausted { fault, requeues } => write!(
                f,
                "step_fault: {}; single_flight_requeue_exhausted: {requeues} collisions",
                fault.cause
            ),
            Self::Protocol { cause } => write!(f, "step_adapter_protocol: {cause}"),
            Self::AgentToolNotAvailable => f.write_str(
                "agent_tool_not_available: adapter requested a native agent tool; native agent tools are retired",
            ),
            Self::Surface { cause } => write!(f, "step_surface: {cause}"),
            Self::IdleTimeout { seconds } => write!(f, "step_adapter_idle: no frame in {seconds}s"),
            Self::Cancelled { .. } | Self::StoppedBeforeSending => f.write_str("step_cancelled"),
            Self::ShoalCancellationUnknown { .. } => f.write_str("shoal_cancel_unconfirmed"),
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

/// Stamp transport-only hints (`budget_resend`, `fail_fast_single_flight`, `started_by`, `session_label`, `this_mac_only`, `read_projects`, `lab_package`) on the
/// adapter step frame without mutating the journaled semantic step fields (`shoal.py` `step_body`
/// excludes them from the `/v1/responses` payload, so replays remain byte-identical).
fn with_transport_hints(
    request: &RawValue,
    budget_resend: Option<u32>,
    fail_fast_single_flight: bool,
    started_by: Option<&str>,
    session_label: Label,
    this_mac_only: &[String],
    read_projects: &BTreeSet<PathBuf>,
    lab_package: Option<&str>,
) -> Result<Box<RawValue>, String> {
    let base = match budget_resend {
        Some(resend) => Some(crate::budget_settle::with_budget_resend(request, resend)?),
        None => None,
    };
    let current = base.as_deref().unwrap_or(request);
    if !fail_fast_single_flight && started_by.is_none() && session_label == Label::Public && this_mac_only.is_empty() && read_projects.is_empty() && lab_package.is_none() {
        return Ok(current.to_owned());
    }
    let mut frame: std::collections::BTreeMap<String, Box<RawValue>> =
        serde_json::from_str(current.get()).map_err(|error| format!("step_request_frame: {error}"))?;
    if fail_fast_single_flight {
        let flag = RawValue::from_string("true".to_owned())
            .map_err(|error| format!("fail_fast_single_flight: {error}"))?;
        frame.insert("fail_fast_single_flight".to_owned(), flag);
    }
    if let Some(turn) = started_by {
        let turn = serde_json::value::to_raw_value(turn).map_err(|error| format!("started_by: {error}"))?;
        frame.insert("started_by".to_owned(), turn);
    }
    if session_label > Label::Public {
        let label = serde_json::value::to_raw_value(&session_label).map_err(|error| format!("session_label: {error}"))?;
        frame.insert("session_label".to_owned(), label);
    }
    if !this_mac_only.is_empty() {
        let lines = serde_json::value::to_raw_value(this_mac_only).map_err(|error| format!("this_mac_only: {error}"))?;
        frame.insert("this_mac_only".to_owned(), lines);
    }
    if !read_projects.is_empty() {
        let projects = serde_json::value::to_raw_value(read_projects).map_err(|error| format!("read_projects: {error}"))?;
        frame.insert("read_projects".to_owned(), projects);
    }
    if let Some(digest) = lab_package {
        let digest = serde_json::value::to_raw_value(digest).map_err(|error| format!("lab_package: {error}"))?;
        frame.insert("lab_package".to_owned(), digest);
    }
    serde_json::value::to_raw_value(&frame).map_err(|error| format!("step_request_frame: {error}"))
}

/// The adapter's typed report of a Gateway refusal at call admission (`dependency_unavailable`
/// at `call_admission`): admission stage, retryable, nothing dispatched. No other fault is
/// re-sent here.
fn gateway_admission_refused(fault: &ProviderFault) -> bool {
    matches!(fault.stage, crate::fault::Stage::Admission)
        && fault.code == FaultCode::ProviderUnavailable
        && fault.retryable
        && fault.shoal_response_id.is_none()
}

/// How a step whose answer was lost is sent once more.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Again {
    /// The connection broke. The service finds its answer, or the running call, by the step's key.
    SameKey,
    /// The service itself lost the answer: under the same key it would only say so again.
    FreshKey,
}

/// Whether FAULT lost the answer of a model call, so that the call may be repeated. The model's
/// tool calls run only after the answer is in the journal, so a lost answer ran none.
fn answer_lost(fault: &ProviderFault) -> Option<Again> {
    match fault.code {
        FaultCode::AnswerLost => Some(Again::FreshKey),
        FaultCode::ProviderDisconnected | FaultCode::ResponseStreamDisconnected | FaultCode::HttpConnectionFailed => {
            Some(Again::SameKey)
        }
        _ => None,
    }
}

/// Whether ENDED is known to have run no model: a refusal, or an adapter that did not start.
fn reached_no_model(ended: &Result<StepReceipt, StepTransportError>) -> bool {
    match ended {
        Err(StepTransportError::Start { .. } | StepTransportError::StoppedBeforeSending) => true,
        Err(StepTransportError::Fault { fault, partial: None, output_observed: false }) => {
            fault.shoal_response_id.is_none() && answer_lost(fault).is_none()
        }
        _ => false,
    }
}

/// A step that was sent as often as the bound allows, before a restart, and has no answer.
fn sends_used_up() -> ProviderFault {
    ProviderFault {
        code: FaultCode::AnswerLost,
        stage: Stage::Adapter,
        retryable: false,
        upstream_status: None,
        shoal_response_id: None,
        cause: "step_sends_used_up: a restart found the step sent as often as allowed, without an answer".to_owned(),
        said: None,
    }
}

/// Spawns one adapter per step; see the module docs.
pub(crate) struct AdapterStepTransport<S> {
    program: OsString,
    /// The custody directory (`<state>/pgids`); stderr logs go to `<state>/adapters`.
    custody: PathBuf,
    label: String,
    idle: Duration,
    /// Longest wait for the adapter to take the request from its standard input.
    request_write: Duration,
    /// Pause before re-sending a step the Gateway refused at call admission.
    admission_backoff: Duration,
    /// Longest total wait for sibling settles after a refused budget carve (budget402).
    budget_settle_wait: Duration,
    /// Whether the current attempt forwarded model output; such an attempt is never re-sent.
    streamed: bool,
    cancel: StepCancel,
    priority: Priority,
    /// The step's role: its permit lane (core, side or delegate) once the adapter confirms it.
    role: StepRole,
    provider: crate::roles::DispatchProvider,
    /// Concurrent calls one Inkling credential (lane) admits. Shoal admits one open turn per
    /// conversation, not per session token, and carves each call's maximum cost from the grant's
    /// hold under the wallet lock, so distinct turns may overlap without passing the cap.
    inkling_max_in_flight: usize,
    /// Upper bound on single-flight collision re-queues for one step (SYN-6598).
    single_flight_requeue_max: u32,
    dispatch_journal: Option<(Journal, String)>,
    core_model: Option<String>,
    /// The turn that started this one, whose Synth account it shares (`turn_account.py`).
    started_by: Option<String>,
    session_label: Label,
    this_mac_only: Vec<String>,
    read_projects: BTreeSet<PathBuf>,
    /// The package that the person approved for this session (`agent_box::approved`).
    lab_package: Option<String>,
    purpose: StepPurpose,
    /// Whether steps use the runtime's started adapter (`ready_adapter`).
    ready: bool,
    /// Whether the step was sent before the current attempt, which may have run.
    asked_before: bool,
    /// Whether the current attempt's adapter sent any frame; one that did is never replaced.
    heard: bool,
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
            request_write: Duration::from_secs(engine_core::limits::PROVIDER_REQUEST_WRITE_TIMEOUT_SECONDS),
            admission_backoff: Duration::from_secs(engine_core::limits::PROVIDER_GATEWAY_ADMISSION_BACKOFF_SECONDS),
            budget_settle_wait: Duration::from_secs(engine_core::limits::PROVIDER_BUDGET_SETTLE_WAIT_SECONDS),
            streamed: false,
            cancel: StepCancel::new(),
            priority: Priority::Foreground,
            role: StepRole::Core,
            provider: crate::roles::DispatchProvider::Inkling,
            inkling_max_in_flight: engine_core::limits::PROVIDER_CREDENTIAL_INKLING_MAX_IN_FLIGHT,
            single_flight_requeue_max: engine_core::limits::PROVIDER_SINGLE_FLIGHT_REQUEUE_MAX,
            dispatch_journal: None,
            core_model: None,
            started_by: None,
            session_label: Label::Public,
            this_mac_only: Vec::new(),
            read_projects: BTreeSet::new(),
            lab_package: None,
            purpose: StepPurpose::Work,
            ready: false,
            asked_before: false,
            heard: false,
            sink,
        }
    }

    #[must_use]
    pub(crate) const fn with_provider(mut self, provider: crate::roles::DispatchProvider) -> Self {
        self.provider = provider;
        self
    }

    #[must_use]
    pub(crate) fn with_dispatch_journal(mut self, journal: Journal, run: String) -> Self {
        self.dispatch_journal = Some((journal, run));
        self
    }

    /// Take the runtime's started adapter for each step, and have the next one started.
    #[must_use]
    pub(crate) const fn with_ready_adapter(mut self) -> Self {
        self.ready = true;
        self
    }

    /// Models a server that admits one call per credential (a saturated lane).
    #[must_use]
    #[cfg(test)]
    pub(crate) const fn with_inkling_max_in_flight(mut self, max_in_flight: usize) -> Self {
        self.inkling_max_in_flight = max_in_flight;
        self
    }

    #[must_use]
    #[cfg(test)]
    pub(crate) const fn with_idle(mut self, idle: Duration) -> Self {
        self.idle = idle;
        self
    }

    #[must_use]
    #[cfg(test)]
    pub(crate) const fn with_request_write(mut self, wait: Duration) -> Self {
        self.request_write = wait;
        self
    }

    #[must_use]
    #[cfg(test)]
    pub(crate) const fn with_admission_backoff(mut self, backoff: Duration) -> Self {
        self.admission_backoff = backoff;
        self
    }

    #[must_use]
    #[cfg(test)]
    pub(crate) const fn with_budget_settle_wait(mut self, wait: Duration) -> Self {
        self.budget_settle_wait = wait;
        self
    }

    #[must_use]
    #[cfg(test)]
    pub(crate) const fn with_single_flight_requeue_max(mut self, max: u32) -> Self {
        self.single_flight_requeue_max = max;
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
    ) -> Result<StepReceipt> {
        let step_began = time::Instant::now();
        let mut cancelled = self.cancel.subscribe();
        if *cancelled.borrow_and_update() {
            return Err(StepTransportError::Cancelled { partial: None }.into());
        }
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |elapsed| elapsed.as_nanos());
        let log = format!("adapters/{}-step-{nanos}.stderr", self.label);
        // Bounded in-flight calls per credential: key on program + provider so distinct
        // subscription credentials (Synth vs ChatGPT Codex) never serialize each other.
        // Inkling admits `inkling_max_in_flight` calls per credential lane (core, side and
        // delegate lanes split when the adapter reports their own grants); ChatGPT subscription
        // allows concurrent calls.
        // All local models share the engine, including requests made through different adapters.
        let credential = match self.provider {
            crate::roles::DispatchProvider::OnDevice => self.provider.id().to_owned(),
            _ => format!("{}:{}", self.program.to_string_lossy(), self.provider.id()),
        };
        let max_in_flight = match self.provider {
            crate::roles::DispatchProvider::OnDevice => {
                engine_core::limits::PROVIDER_CREDENTIAL_ON_DEVICE_MAX_IN_FLIGHT
            }
            crate::roles::DispatchProvider::ChatGptSubscription
            | crate::roles::DispatchProvider::MorphSubscription
            | crate::roles::DispatchProvider::ReflectionSubscription => {
                engine_core::limits::PROVIDER_CREDENTIAL_CODEX_MAX_IN_FLIGHT
            }
            crate::roles::DispatchProvider::Inkling => self.inkling_max_in_flight,
            crate::roles::DispatchProvider::Retired | crate::roles::DispatchProvider::Swarms => 1,
        };
        let gate = &*crate::credential_gate::STEP_CREDENTIALS;
        // A Gateway refusal at call admission dispatched nothing: re-send with the same key,
        // releasing the credential permit before retry backoff so queued agents are never
        // blocked during sleep.
        let attempts = match self.priority {
            Priority::Foreground => engine_core::limits::PROVIDER_GATEWAY_ADMISSION_ATTEMPTS,
            Priority::Side => engine_core::limits::PROVIDER_GATEWAY_ADMISSION_SIDE_ATTEMPTS,
        };
        // Local Inkling has one permit for all roles. A cold prompt can outlast the short
        // side wait. Use Inkling's bounded stall and wall deadlines without adding concurrency.
        let inkling_deadline = matches!(
            self.provider, crate::roles::DispatchProvider::Inkling | crate::roles::DispatchProvider::OnDevice
        ).then(|| {
            time::Instant::now() + Duration::from_secs(engine_core::limits::PROVIDER_CREDENTIAL_INKLING_WAIT_SECONDS)
        });
        let mut attempt = 1;
        let mut started = false;
        // budget402: set once a carve is refused with siblings in flight.
        let mut settle: Option<(crate::budget_settle::BudgetSettleWait, time::Instant)> = None;
        let mut single_flight_requeues: u32 = 0;
        let mut asked = StepSends::of(self.dispatch_journal.clone(), idempotency_key, self.provider);
        let mut fresh_key = false;
        let mut sends: u32 = 0;
        loop {
            let lane = gate.lane_key(&credential, self.role);
            let admission = gate.admit_before(&lane, self.priority, max_in_flight, inkling_deadline);
            tokio::pin!(admission);
            let (admitted, waited) = tokio::select! {
                biased;
                _ = cancelled.changed() => return Err(StepTransportError::Cancelled { partial: None }.into()),
                admitted = &mut admission => (admitted, false),
                () = time::sleep(CREDENTIAL_QUEUE_NOTICE_DELAY) => {
                    let notice = match self.provider {
                        crate::roles::DispatchProvider::OnDevice => "Waiting for the local model…",
                        _ => "Waiting for an available provider slot…",
                    };
                    self.admission_progress(notice)?;
                    let admitted = tokio::select! {
                        biased;
                        _ = cancelled.changed() => return Err(StepTransportError::Cancelled { partial: None }.into()),
                        admitted = &mut admission => admitted,
                    };
                    (admitted, true)
                }
            };
            let permit = admitted.map_err(StepTransportError::CredentialBusy)?;
            if let (Some((journal, run)), Some(model)) = (&self.dispatch_journal, &self.core_model) {
                let (run, model, provider) = (run.clone(), model.clone(), self.provider.id());
                let observed = crate::core_eligibility::recheck(provider, &model).await;
                // Admission is serialized with local policy updates. Each retry earns a new
                // admission after waiting for its permit. The journal is free during handoff.
                let admission = journal.transact(move |db| {
                    if let Some(refusal) = crate::model_catalog::core_refusal(db, &run, provider, &model)?
                        .or_else(|| observed.and_then(|denial| denial.refusal(&run, provider, &model)))
                    {
                        return Err(refusal.into());
                    }
                    Ok(())
                }).await;
                if let Err(error) = admission {
                    permit.release_unsettled();
                    return Err(error);
                }
                if *cancelled.borrow_and_update() {
                    permit.release_unsettled();
                    return Err(StepTransportError::Cancelled { partial: None }.into());
                }
            }
            if !started {
                self.sink
                    .event(StepEvent::StepStarted { purpose: self.purpose })
                    .map_err(|error| StepTransportError::Surface { cause: format!("{error:#}") })?;
                started = true;
            }
            if waited {
                self.admission_progress("Sending provider request…")?;
            }
            let refused = match asked.begin(fresh_key).await {
                Ok(true) => None,
                Ok(false) => {
                    Some(StepTransportError::Fault { fault: sends_used_up(), partial: None, output_observed: false }.into())
                }
                Err(error) => Some(error),
            };
            if let Some(refused) = refused {
                permit.release_unsettled();
                return Err(refused);
            }
            fresh_key = false;
            self.asked_before = asked.sends() > 1;
            if self.asked_before {
                self.admission_progress(&format!("Asked {} times", asked.sends()))?;
            }
            // Each adapter gets its own stderr log (the log is created exclusively).
            sends += 1;
            let attempt_log = if sends == 1 { log.clone() } else { format!("{log}.attempt-{sends}") };
            let mut watch = permit.settle_watch();
            self.streamed = false;
            // A budget re-send and a lost answer carry their count, so the adapter sends a fresh key (budget402).
            // When siblings are already in flight on the same credential lane, tell the adapter
            // to fail fast on single-flight holds instead of retrying ~60 s in-process (SYN-6598).
            let resends = asked.fresh_keys() + settle.as_ref().map_or(0, |(wait, _)| wait.resends);
            let budget_resend = (resends > 0).then_some(resends);
            let decorated = if budget_resend.is_some() || permit.has_siblings() || self.started_by.is_some()
                || self.session_label > Label::Public || !self.this_mac_only.is_empty() || !self.read_projects.is_empty() || self.lab_package.is_some() {
                Some(
                    with_transport_hints(request, budget_resend, permit.has_siblings(), self.started_by.as_deref(), self.session_label, &self.this_mac_only, &self.read_projects, self.lab_package.as_deref())
                        .map_err(|cause| StepTransportError::Protocol { cause })?,
                )
            } else {
                None
            };
            let sent = decorated.as_deref().unwrap_or(request);
            let outcome = self.attempt(&attempt_log, &mut cancelled, sent, idempotency_key).await;
            let carve_refused = matches!(
                &outcome,
                Err(StepTransportError::Fault { fault, partial: None, output_observed: false })
                    if !self.streamed
                        && fault.shoal_response_id.is_none()
                        && crate::budget_settle::budget_carve_refused(fault)
            );
            // starve (F5) + SYN-6598: an upstream single-flight hold while siblings are in flight
            // lowers the credential to the upstream's concurrency; the step re-queues at the gate
            // under a hard per-step bound.
            let held_by_siblings = matches!(
                &outcome,
                Err(StepTransportError::Fault { fault, partial: None, output_observed: false })
                    if !self.streamed
                        && fault.shoal_response_id.is_none()
                        && crate::credential_gate::single_flight_hold(fault)
            ) && permit.lower_to_siblings();
            if reached_no_model(&outcome) {
                asked.take_back().await?;
            }
            let new_capacity = if held_by_siblings { Some(permit.current_capacity()) } else { None };
            if carve_refused || held_by_siblings {
                permit.release_unsettled();
            } else {
                permit.release_settled();
            }
            if held_by_siblings {
                single_flight_requeues = single_flight_requeues.saturating_add(1);
                if single_flight_requeues > self.single_flight_requeue_max {
                    if let Err(StepTransportError::Fault { fault, .. }) = outcome {
                        eprintln!(
                            "step_single_flight_requeue_exhausted key={idempotency_key} requeues={single_flight_requeues} max={} cause={}",
                            self.single_flight_requeue_max, fault.cause
                        );
                        return Err(StepTransportError::SingleFlightExhausted {
                            fault,
                            requeues: single_flight_requeues,
                        }.into());
                    }
                }
                eprintln!(
                    "step_single_flight_requeue key={idempotency_key} requeue={single_flight_requeues}/{} capacity={}: the upstream admits fewer calls than were in flight",
                    self.single_flight_requeue_max,
                    new_capacity.unwrap_or(1),
                );
                continue;
            }
            let outcome = match outcome {
                Err(StepTransportError::Fault { fault, .. }) if carve_refused => {
                    match self.await_settle(&mut settle, &mut watch, &mut cancelled, fault, idempotency_key).await? {
                        Some(ended) => ended,
                        None => continue,
                    }
                }
                outcome => outcome,
            };
            match outcome {
                Ok(mut receipt) => {
                    receipt.timing = receipt.timing.map(|timing| timing.since_step_start(elapsed_ms(step_began)));
                    // Only the runtime reports the wait; an adapter-set value is replaced.
                    receipt.budget_wait = settle.take().map(|(mut wait, began)| {
                        wait.waited_ms = elapsed_ms(began);
                        wait
                    });
                    // Only Synth's Shoal route mints a staging side grant; any other
                    // provider (the ChatGPT/Codex subscription) keeps one lane.
                    if self.provider == crate::roles::DispatchProvider::Inkling {
                        gate.record_lane(&credential, SplitLane::Side, receipt.credential_lane.as_ref());
                        gate.record_lane(&credential, SplitLane::Delegate, receipt.delegate_lane.as_ref());
                    }
                    return Ok(receipt);
                }
                Err(StepTransportError::Fault { fault, partial: None, output_observed: false })
                    if !self.streamed && attempt < attempts && gateway_admission_refused(&fault) => {
                    eprintln!("step_gateway_admission_retry key={idempotency_key} attempt={attempt}/{attempts}: {}", fault.cause);
                    attempt += 1;
                    tokio::select! {
                        biased;
                        _ = cancelled.changed() => return Err(StepTransportError::Cancelled { partial: None }.into()),
                        () = time::sleep(self.admission_backoff) => {}
                    }
                }
                // Nothing was shown and nothing ran. A side step keeps its one call: its budget was
                // reserved for one, and a lost answer may have been charged.
                Err(StepTransportError::Fault { fault, partial: None, output_observed: false })
                    if !self.streamed
                        && attempt < attempts
                        && !asked.used_up()
                        && self.priority == Priority::Foreground
                        && let Some(again) = answer_lost(&fault) =>
                {
                    eprintln!("step_answer_lost_retry key={idempotency_key} attempt={attempt}/{attempts}: {}", fault.cause);
                    attempt += 1;
                    fresh_key = again == Again::FreshKey;
                    self.admission_progress("Answer lost · asking again")?;
                    tokio::select! {
                        biased;
                        _ = cancelled.changed() => return Err(StepTransportError::Cancelled { partial: None }.into()),
                        () = time::sleep(self.admission_backoff) => {}
                    }
                }
                // The bound is used up: one state, whichever way the last answer was lost.
                Err(StepTransportError::Fault { mut fault, partial: None, output_observed: false })
                    if !self.streamed && self.priority == Priority::Foreground && answer_lost(&fault).is_some() =>
                {
                    fault.code = FaultCode::AnswerLost;
                    fault.retryable = false;
                    return Err(StepTransportError::Fault { fault, partial: None, output_observed: false }.into());
                }
                ended => return ended.map_err(anyhow::Error::from),
            }
        }
    }

    /// A refused budget carve (budget402): wait for one sibling call on the credential to
    /// settle, then `Ok(None)` re-sends. With no sibling in flight and no settle since the
    /// send, or once the bounded wait runs out, the refusal is final (`Ok(Some(..))`).
    async fn await_settle(
        &self,
        settle: &mut Option<(crate::budget_settle::BudgetSettleWait, time::Instant)>,
        watch: &mut crate::credential_gate::SettleWatch,
        cancelled: &mut watch::Receiver<bool>,
        fault: ProviderFault,
        idempotency_key: &str,
    ) -> Result<Option<Result<StepReceipt, StepTransportError>>, StepTransportError> {
        use crate::budget_settle::{BudgetSettleWait, SettleEnd};
        let mut settled = watch.take_settle();
        if !settled && settle.is_none() && watch.siblings_in_flight() == 0 {
            // Nothing else held the grant: the refusal is final, as before budget402.
            return Ok(Some(Err(StepTransportError::Fault { fault, partial: None, output_observed: false })));
        }
        let (mut wait, began) = settle.take().unwrap_or_else(|| (BudgetSettleWait::new(), time::Instant::now()));
        wait.refusals += 1;
        let deadline = began + self.budget_settle_wait;
        if settled && time::Instant::now() >= deadline {
            settled = false;
        }
        let end = if settled {
            None
        } else if time::Instant::now() >= deadline {
            Some(SettleEnd::WaitExpired)
        } else if watch.siblings_in_flight() == 0 {
            Some(SettleEnd::NoSiblings)
        } else {
            eprintln!(
                "step_budget_wait_for_settle key={idempotency_key} siblings={}",
                watch.siblings_in_flight()
            );
            tokio::select! {
                biased;
                _ = cancelled.changed() => return Err(StepTransportError::Cancelled { partial: None }),
                () = time::sleep_until(deadline) => Some(SettleEnd::WaitExpired),
                () = watch.next_settle() => None,
            }
        };
        if let Some(end) = end {
            wait.waited_ms = elapsed_ms(began);
            return Ok(Some(Err(StepTransportError::BudgetSettleRefused { fault, wait, end })));
        }
        wait.resends += 1;
        *settle = Some((wait, began));
        Ok(None)
    }

    /// One adapter process for the step. A started one that ends before its first frame is replaced once by a
    /// new process under the same idempotency key.
    async fn attempt(
        &mut self,
        log: &str,
        cancelled: &mut watch::Receiver<bool>,
        request: &RawValue,
        idempotency_key: &str,
    ) -> Result<StepReceipt, StepTransportError> {
        let started = if self.ready { ready_adapter::take(&self.program, &self.custody) } else { None };
        if self.ready {
            ready_adapter::prepare(&self.program, &self.custody, Ahead::after(request));
        }
        if let Some(process) = started {
            let ended = self.attempt_on(process, log.to_owned(), cancelled, request, idempotency_key).await;
            match ended {
                Err(StepTransportError::Write { .. } | StepTransportError::Exited { .. } | StepTransportError::Incomplete)
                    if !self.heard =>
                {
                    eprintln!("step_ready_adapter_replaced key={idempotency_key}: it ended before its first frame");
                }
                ended => return ended,
            }
            let process = self.start_adapter()?;
            return self.attempt_on(process, format!("{log}.replaced"), cancelled, request, idempotency_key).await;
        }
        let process = self.start_adapter()?;
        self.attempt_on(process, log.to_owned(), cancelled, request, idempotency_key).await
    }

    fn start_adapter(&self) -> Result<StepProcess, StepTransportError> {
        StepProcess::start(&self.program, &self.custody, Ahead::Modules)
            .map_err(|error| StepTransportError::Start { cause: format!("{error:#}") })
    }

    async fn attempt_on(
        &mut self,
        process: StepProcess,
        log: String,
        cancelled: &mut watch::Receiver<bool>,
        request: &RawValue,
        idempotency_key: &str,
    ) -> Result<StepReceipt, StepTransportError> {
        self.heard = false;
        let mut session = ProviderSession::of_step(process, &self.custody, log)
            .map_err(|error| StepTransportError::Start { cause: format!("{error:#}") })?;
        let ended = self
            .exchange(&mut session, cancelled, request, idempotency_key)
            .await;
        let closed = session.close().await;
        match (ended, closed) {
            (Ok(receipt), Ok(())) => Ok(receipt),
            (Ok(_), Err(error)) => Err(StepTransportError::Exited { status: format!("{error:#}") }),
            (Err(error), _) => Err(error),
        }
    }

    fn admission_progress(&mut self, label: &str) -> Result<(), StepTransportError> {
        self.sink
            .event(StepEvent::Progress { label: label.to_owned() })
            .map_err(|error| StepTransportError::Surface { cause: format!("{error:#}") })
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
        // The part of the line that the pipe cannot hold waits until the adapter's Python has
        // started and reads. An adapter that exits closes the pipe and ends the write at once.
        // The newline is the last byte, so a write that did not finish dispatched nothing.
        let written = tokio::select! {
            biased;
            _ = cancelled.changed() => return Err(StepTransportError::Cancelled { partial: None }),
            written = time::timeout(self.request_write, session.input.write_all(&line)) => written,
        };
        written
            .map_err(|_| StepTransportError::Write {
                cause: format!(
                    "the adapter did not read its {} byte request within {}ms",
                    line.len(),
                    self.request_write.as_millis()
                ),
            })?
            .map_err(|error| StepTransportError::Write { cause: error.to_string() })?;
        let mut reader = StepReader::default();
        let mut accepted_response = None;
        loop {
            let frame = tokio::select! {
                biased;
                changed = cancelled.changed() => {
                    if changed.is_err() || *cancelled.borrow() {
                        return Err(match accepted_response {
                            Some(response_id) => cancel_shoal(session, &mut reader, response_id).await,
                            None if self.provider == crate::roles::DispatchProvider::Inkling =>
                                stop_unaccepted(session, &mut reader, self.asked_before).await,
                            None => stop_chatgpt(session, &mut reader, self.streamed).await,
                        });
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
            self.heard = true;
            let event = match frame {
                StepFrame::ShoalAccepted { response_id } => {
                    if self.provider != crate::roles::DispatchProvider::Inkling
                        || accepted_response.is_some()
                        || !crate::step_receipt::valid_shoal_response_id(&response_id)
                    {
                        return Err(StepTransportError::Protocol {
                            cause: "invalid_shoal_acceptance_identity".to_owned(),
                        });
                    }
                    accepted_response = Some(response_id);
                    continue;
                }
                StepFrame::StepReceipt(receipt) => {
                    if receipt.disposition.is_some()
                        && accepted_response.as_deref().is_some_and(|id| id != receipt.turn.as_str())
                    {
                        return Err(StepTransportError::Protocol {
                            cause: "completed_empty_shoal_response_id_mismatch".to_owned(),
                        });
                    }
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
                    return Err(StepTransportError::Fault {
                        fault,
                        partial,
                        output_observed: self.streamed,
                    });
                }
                StepFrame::MessageDelta { message_id, phase, offset, text } => {
                    self.streamed = true;
                    StepEvent::MessageDelta { message_id, phase, offset, text }
                }
                StepFrame::MessageCompleted(message) => {
                    self.streamed = true;
                    StepEvent::MessageCompleted(message)
                }
                StepFrame::ReasoningDelta { item, offset, text } => {
                    self.streamed = true;
                    StepEvent::ReasoningDelta { item, offset, text }
                }
                StepFrame::ReasoningSummary { item, text } => {
                    self.streamed = true;
                    StepEvent::ReasoningSummary { item, text }
                }
                StepFrame::Progress { label } => StepEvent::Progress { label },
                StepFrame::AgentTool { .. } => return Err(StepTransportError::AgentToolNotAvailable),
                StepFrame::Retrying { fault, progress } => {
                    if !fault.retryable {
                        return Err(StepTransportError::Protocol {
                            cause: "retry_notification_without_retry_authority".to_owned(),
                        });
                    }
                    if progress.state == Some(crate::adapter_frames::RetryState::UpstreamThrottle) {
                        accepted_response = None;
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

/// Ask the adapter to stop its response. It answers with one last fault frame.
fn interrupt(session: &ProviderSession) -> bool {
    // SAFETY: the positive PID belongs to this unreaped, per-step adapter child.
    i32::try_from(session.pid).is_ok_and(|pid| pid > 1 && unsafe { libc::kill(pid, libc::SIGUSR1) } == 0)
}

/// Stop a step of the ChatGPT route. Nothing has to be cancelled at the service: closing the connection
/// ends the answer. The adapter only hands over the text that had come, if any had.
async fn stop_chatgpt(session: &mut ProviderSession, reader: &mut StepReader, streamed: bool) -> StepTransportError {
    if !streamed || !interrupt(session) {
        return StepTransportError::Cancelled { partial: None };
    }
    let ended = time::timeout(STOP_REPLY_TIMEOUT, async {
        loop {
            match reader.next(&mut session.output).await? {
                Some(StepFrame::Fault { partial_receipt, .. }) => {
                    return Ok(partial_receipt.as_ref().map(PartialStepReceipt::from_partial));
                }
                // The answer ended before the stop reached the adapter. Its calls are not run.
                Some(StepFrame::StepReceipt(receipt)) => return Ok(Some(Ok(PartialStepReceipt::text_of(receipt)))),
                Some(_) => {}
                None => return Ok::<_, StepTransportError>(None),
            }
        }
    })
    .await;
    let partial = match ended {
        Ok(Ok(Some(Ok(partial)))) => Some(partial),
        Ok(Ok(None)) => None,
        Ok(Ok(Some(Err(refusal)))) => {
            eprintln!("step_stop_partial_refused: {refusal}");
            None
        }
        Ok(Err(error)) => {
            eprintln!("step_stop_reply_unreadable: {error}");
            None
        }
        Err(_) => {
            eprintln!("step_stop_reply_timeout seconds={}", STOP_REPLY_TIMEOUT.as_secs());
            None
        }
    };
    StepTransportError::Cancelled { partial }
}

/// The cause with which `shoal.py` ends a step that was stopped before its model call.
const STOPPED_BEFORE_SENDING: &str = "step_stopped_before_sending";

/// Stop a Shoal step that has no accepted response. Only the adapter knows whether its call is on the way.
async fn stop_unaccepted(session: &mut ProviderSession, reader: &mut StepReader, asked_before: bool) -> StepTransportError {
    let mut accepted = None;
    if interrupt(session) {
        let last = time::timeout(STOP_REPLY_TIMEOUT, async {
            while let Ok(Some(frame)) = reader.next(&mut session.output).await {
                match frame {
                    StepFrame::Fault { fault, .. } => return Some(fault),
                    StepFrame::ShoalAccepted { response_id } if crate::step_receipt::valid_shoal_response_id(&response_id) => {
                        accepted = Some(response_id);
                    }
                    StepFrame::StepReceipt(_) => break,
                    _ => {}
                }
            }
            None
        })
        .await;
        if let Ok(Some(fault)) = last
            && fault.code == FaultCode::CancelRequested
            && fault.cause == STOPPED_BEFORE_SENDING
            && accepted.is_none()
            && !asked_before
        {
            return StepTransportError::StoppedBeforeSending;
        }
    }
    StepTransportError::ShoalCancellationUnknown { response_id: accepted }
}

async fn cancel_shoal(
    session: &mut ProviderSession,
    reader: &mut StepReader,
    response_id: String,
) -> StepTransportError {
    if interrupt(session) {
        let result = time::timeout(STOP_REPLY_TIMEOUT, async {
            while let Ok(Some(frame)) = reader.next(&mut session.output).await {
                match frame {
                    StepFrame::Fault { fault, partial_receipt } => return Some((fault, partial_receipt)),
                    StepFrame::StepReceipt(_) | StepFrame::ShoalAccepted { .. } | StepFrame::Retrying { .. } => break,
                    _ => {}
                }
            }
            None
        }).await;
        if let Ok(Some((fault, partial_receipt))) = result
            && fault.code == FaultCode::CancelRequested
            && fault.shoal_response_id.as_deref() == Some(response_id.as_str())
        {
            let partial = match partial_receipt.as_ref().map(PartialStepReceipt::from_partial) {
                None => None,
                Some(Ok(partial)) => Some(partial),
                Some(Err(refusal)) => return StepTransportError::PartialRefused { fault, refusal },
            };
            return StepTransportError::Fault { fault, partial, output_observed: true };
        }
    }
    StepTransportError::ShoalCancellationUnknown { response_id: Some(response_id) }
}

impl<S: StepSink> StepTransport for AdapterStepTransport<S> {
    fn set_role(&mut self, role: StepRole) {
        self.role = role;
        self.priority = match role {
            StepRole::Core | StepRole::Delegate => Priority::Foreground,
            StepRole::Side => Priority::Side,
        };
    }

    fn set_core_model(&mut self, model: Option<&str>) {
        self.core_model = model.map(str::to_owned);
    }

    fn set_started_by(&mut self, turn: Option<String>) {
        self.started_by = turn;
    }

    fn set_session_label(&mut self, label: Label) {
        self.session_label = label;
    }

    fn set_this_mac_only(&mut self, lines: Vec<String>) {
        self.this_mac_only = lines;
    }

    fn set_read_projects(&mut self, projects: BTreeSet<PathBuf>) {
        self.read_projects = projects;
    }

    fn set_lab_package(&mut self, digest: Option<String>) {
        self.lab_package = digest;
    }

    fn set_purpose(&mut self, purpose: StepPurpose) {
        self.purpose = purpose;
    }

    fn step_cancel(&self) -> Option<StepCancel> {
        Some(self.cancel_handle())
    }

    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let sent = self.run(request, idempotency_key).await;
        match self.purpose {
            StepPurpose::Work => sent,
            StepPurpose::Checkpoint => sent.map_err(without_partial_text),
        }
    }
}

/// A checkpoint that stopped halfway was never shown, so the ended turn keeps none of its text.
/// The partial receipt stays: it proves that the provider had the request.
fn without_partial_text(error: anyhow::Error) -> anyhow::Error {
    match error.downcast::<StepTransportError>() {
        Ok(mut error) => {
            if let StepTransportError::Fault { partial: Some(partial), .. }
            | StepTransportError::Cancelled { partial: Some(partial) } = &mut error
            {
                partial.withhold_text();
            }
            error.into()
        }
        Err(error) => error,
    }
}

fn elapsed_ms(began: time::Instant) -> u64 {
    u64::try_from(began.elapsed().as_millis()).unwrap_or(u64::MAX)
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
