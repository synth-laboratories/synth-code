//! Settling, parking and resuming stepped turns (TEMPER_TOOL_LOOP.md §1, §3).
//!
//! The turn router drives a stepped turn with `step_loop::drive_cancellable` and
//! maps its outcome here: `Finished` settles the turn with its `steps[]` receipt,
//! `AwaitingApproval` parks the job (`JobPhase::AwaitingApproval`, which restart
//! recovery leaves alone), and an approval wake resumes the parked turn from the
//! journal. Nothing here redispatches a settled effect: a resumed turn re-reads
//! every settled call output from `turn_step_calls`.

use std::{
    future::Future,
    pin::Pin,
    sync::atomic::{AtomicBool, Ordering},
};

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::value::RawValue;
use tokio::sync::watch;

use crate::{
    adapter_stream::AdapterStream,
    step_surface::{ChannelSink, StepSurface},
    fault::{EngineFault, FaultCode, FaultIds, Stage},
    step_loop::{OwnedStepTurn, StepJournal, StepLoopOutcome, StepTransport, drive_cancellable},
    step_receipt::StepsTurnReceipt,
    step_wake::StepTurnWaker,
    tool_registry::ToolRegistry,
    turn_actor::{JobPhase, TurnMsg},
    turn_steps::CallState,
    worker::AdapterOutcome,
};

/// Settle a finished stepped turn; returns the `turns.result` bytes.
pub(crate) async fn settle_steps<J: StepJournal>(
    journal: &J,
    run: &str,
    turn: &str,
    receipt: StepsTurnReceipt,
) -> Result<Box<RawValue>> {
    let (run, turn) = (run.to_owned(), turn.to_owned());
    journal
        .transact(move |db| {
            crate::turn_settlement::finish_steps(db, &run, &turn, &receipt).map(|settled| settled.into_raw())
        })
        .await
}

/// Reply to the requester of a turn that parked on approvals: the turn is
/// `awaiting_approval`, not settled, and these effects await a decision.
#[derive(Debug, serde::Serialize)]
pub(crate) struct AwaitingApprovalReceipt {
    pub(crate) status: AwaitingApprovalStatus,
    pub(crate) run: String,
    pub(crate) turn: String,
    pub(crate) effect_ids: Vec<String>,
}

/// The single wire status of an [`AwaitingApprovalReceipt`].
#[derive(Debug, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AwaitingApprovalStatus {
    AwaitingApproval,
}

/// What parking found.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum StepPark {
    /// The job is `awaiting_approval`; an approval/deny commit wakes it.
    Parked,
    /// Every awaited call settled (or the job left `running`) before the park
    /// committed: the wake already fired, so the caller drives again now.
    DriveAgain,
}

/// Park a stepped turn on the approvals `effect_ids` await. The approval surface
/// is the `effect.proposed` fact the tool dispatch already appended, so parking
/// adds no second fact. The park is conditional on a call still awaiting
/// approval in the same transaction, so a decision that committed first is
/// never lost.
pub(crate) async fn park_step_turn<J: StepJournal>(
    journal: &J,
    run: &str,
    turn: &str,
    effect_ids: Vec<String>,
) -> Result<StepPark> {
    let (run, turn) = (run.to_owned(), turn.to_owned());
    journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let mut awaiting = 0_usize;
            for effect_id in &effect_ids {
                let open: bool = tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM turn_step_calls
                     WHERE run=?1 AND turn=?2 AND effect_id=?3 AND state=?4)",
                    params![run, turn, effect_id, CallState::AwaitingApproval.as_str()],
                    |row| row.get(0),
                )?;
                awaiting += usize::from(open);
            }
            if awaiting == 0 {
                return Ok(StepPark::DriveAgain);
            }
            let parked = tx.execute(
                "UPDATE jobs SET phase=?3 WHERE run=?1 AND id=?2 AND phase=?4",
                params![run, turn, JobPhase::AwaitingApproval.as_str(), JobPhase::Running.as_str()],
            )?;
            tx.commit()?;
            Ok(if parked == 1 { StepPark::Parked } else { StepPark::DriveAgain })
        })
        .await
}

/// Rebuilds the owned step turn of a parked job from the journal (turns row,
/// profile/role, cause). Supplied by the turn router, which owns how a dispatch
/// becomes a `StepTurn`; it must re-derive the original bytes exactly, or the
/// next step send is refused as `step_request_drift`.
pub(crate) type RebuildStepTurn = fn(&Connection, &str, &str) -> Result<OwnedStepTurn>;

/// Builds a fresh transport for each step of a resumed turn around the step's
/// surface sink.
pub(crate) type StepTransportFn<T> = dyn Fn(&OwnedStepTurn, ChannelSink) -> Result<T> + Send + Sync;

/// One step's surface forwarding, resolving to the stream it advanced.
pub(crate) type ForwardFuture<'a> = Pin<Box<dyn Future<Output = Result<AdapterStream>> + Send + 'a>>;

/// Where a resumed turn's step frames go: the node's live turn surface in
/// production, so a resumed turn streams exactly like a dispatched one.
pub(crate) trait ResumeSurface: Send + Sync {
    fn begin(&self, run: &str, turn: &str, after: u64) -> Result<()>;
    fn forward<'a>(&'a self, run: &'a str, turn: &'a str, surface: StepSurface) -> ForwardFuture<'a>;
    fn end(&self, run: &str, turn: &str) -> Result<()>;
}

/// How a woken turn is driven: rebuild, tools, the transport factory and the
/// live surface its steps stream to.
pub(crate) struct StepResume<T> {
    pub(crate) rebuild: RebuildStepTurn,
    pub(crate) registry: ToolRegistry,
    pub(crate) transport: Box<StepTransportFn<T>>,
    pub(crate) surface: Box<dyn ResumeSurface>,
}

/// Where a resume stopped.
#[derive(Debug)]
#[cfg_attr(not(test), expect(dead_code, reason = "payloads are read by tests; the waker only logs failures"))]
pub(crate) enum StepResumed {
    /// The job was not parked (a duplicate wake, or already settled): no-op.
    NotParked,
    Settled(Box<RawValue>),
    Parked,
    Cancelled { denied_effect_ids: Vec<String> },
    /// The transport factory or the drive failed after the turn left
    /// `awaiting_approval`; the turn settled failed with a typed fault.
    Failed,
}

/// Typed refusal from the resume transport factory: the node has no provider
/// interpreter to start the adapter with.
#[derive(Debug)]
pub(crate) struct ProviderInterpreterRequired;

impl std::fmt::Display for ProviderInterpreterRequired {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("provider_interpreter_required: SYNTH_CODE_PROVIDER_PYTHON is not set")
    }
}

impl std::error::Error for ProviderInterpreterRequired {}

/// How a failed resume ends: a transport fault keeps its code and its shown text.
fn resume_failure(run: &str, turn: &str, error: anyhow::Error) -> AdapterOutcome {
    if crate::turn_actor::core_dispatch_fault("engine", &error, FaultIds::turn(run, turn)).is_none()
        && let Some(transport) = error.downcast_ref::<crate::step_transport::StepTransportError>()
    {
        return transport.turn_failure("engine", Stage::Settlement, FaultIds::turn(run, turn));
    }
    AdapterOutcome::failure(resume_fault(run, turn, error))
}

/// The typed fault for a failed resume without a transport fault: a factory
/// refusal is `AdapterStart`, an engine fault passes through.
fn resume_fault(run: &str, turn: &str, error: anyhow::Error) -> EngineFault {
    let ids = FaultIds::turn(run, turn);
    if let Some(fault) = crate::turn_actor::core_dispatch_fault("engine", &error, ids.clone()) {
        return fault;
    }
    if let Some(policy) = crate::messaging::policy_config_fault(&error, ids.clone()) {
        return policy;
    }
    if error.downcast_ref::<ProviderInterpreterRequired>().is_some() {
        return EngineFault::new("engine", Stage::Settlement, FaultCode::AdapterStart, format!("{error:#}"), ids);
    }
    error.downcast::<EngineFault>().unwrap_or_else(|error| {
        EngineFault::new("engine", Stage::Settlement, FaultCode::AdapterTransport, format!("{error:#}"), ids)
    })
}

/// Settle a resumed turn whose transport factory or drive failed.
async fn settle_resume_failed<J: StepJournal>(journal: &J, run: &str, turn: &str, error: anyhow::Error) -> Result<()> {
    let outcome = resume_failure(run, turn, error);
    let (run, turn) = (run.to_owned(), turn.to_owned());
    journal
        .transact(move |db| {
            crate::turn_settlement::finish(db, &run, &turn, outcome).map(drop)
        })
        .await
}

/// Continue a parked stepped turn. The `awaiting_approval → running` move is a
/// compare-and-set. Claim, first start and rebuild share a transaction, so a
/// rebuild failure leaves the turn parked without a partial start.
#[cfg(test)]
pub(crate) async fn resume_step_turn<J: StepJournal, T: StepTransport>(
    journal: &J,
    resume: &StepResume<T>,
    run: &str,
    turn: &str,
    cancelled: &(dyn Fn() -> bool + Sync),
) -> Result<StepResumed> {
    resume_step_turn_with_controls(journal, resume, run, turn, cancelled, None).await
}

/// Continue a parked stepped turn while observing turn/run control commits (`Command::Cancel`,
/// `Command::End { cancel: true }`, `Command::Close { cancel: true }`) and wiring each step's
/// [`crate::step_transport::StepCancel`] handle.
pub(crate) async fn resume_step_turn_with_controls<J: StepJournal, T: StepTransport>(
    journal: &J,
    resume: &StepResume<T>,
    run: &str,
    turn: &str,
    cancelled: &(dyn Fn() -> bool + Sync),
    mut controls: Option<watch::Receiver<TurnMsg>>,
) -> Result<StepResumed> {
    let owned = loop {
        if cancelled() {
            return Ok(StepResumed::NotParked);
        }
        match claim_resume(journal, resume.rebuild, run, turn).await? {
            ResumeClaim::NotParked => return Ok(StepResumed::NotParked),
            ResumeClaim::AtCapacity => {
                if let Some(rx) = controls.as_mut() {
                    tokio::select! {
                        _ = tokio::time::sleep(RESUME_CAPACITY_POLL) => {}
                        changed = rx.changed() => {
                            if changed.is_err() {
                                controls = None;
                            }
                        }
                    }
                } else {
                    tokio::time::sleep(RESUME_CAPACITY_POLL).await;
                }
            }
            ResumeClaim::Moved(owned) => break owned,
        }
    };
    match drive_resumed(journal, resume, &owned, run, turn, cancelled, controls).await {
        Ok(resumed) => Ok(resumed),
        Err(error) => {
            // The turn is `running` now: a failed resume settles it with a typed
            // fault instead of leaving it running with no driver.
            settle_resume_failed(journal, run, turn, error).await?;
            Ok(StepResumed::Failed)
        }
    }
}

/// How often a resume waiting on worker capacity rechecks.
const RESUME_CAPACITY_POLL: std::time::Duration = std::time::Duration::from_millis(250);

/// What the resume compare-and-set found.
enum ResumeClaim {
    NotParked,
    /// Every worker slot is taken; the turn stays parked until one frees.
    AtCapacity,
    Moved(OwnedStepTurn),
}

/// Move a parked turn to `running` if it is still parked and a worker slot is
/// free. The claim, any first start and the rebuild commit together.
async fn claim_resume<J: StepJournal>(
    journal: &J,
    rebuild: RebuildStepTurn,
    run: &str,
    turn: &str,
) -> Result<ResumeClaim> {
    let (owned_run, owned_turn) = (run.to_owned(), turn.to_owned());
    journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let phase: Option<String> = tx
                .query_row(
                    "SELECT phase FROM jobs WHERE run=? AND id=?",
                    params![owned_run, owned_turn],
                    |row| row.get(0),
                )
                .optional()?;
            if phase.as_deref() != Some(JobPhase::AwaitingApproval.as_str()) {
                return Ok(ResumeClaim::NotParked);
            }
            let slot_class = crate::roles::turn_slot_class(&tx, &owned_run, &owned_turn)?;
            let base_limits = crate::temper_config::load(&tx)?.limits();
            let worker_limit = crate::capacity::effective_worker_limits(&tx, base_limits)?.worker_limit_for(slot_class);
            let active_workers: u32 = tx.query_row(
                &format!(
                    "SELECT count(*) FROM jobs WHERE phase IN ({})",
                    crate::turn_lifecycle::WORKER_JOB_PHASES_SQL
                ),
                [],
                |row| row.get(0),
            )?;
            if active_workers >= worker_limit {
                return Ok(ResumeClaim::AtCapacity);
            }
            let moved = tx.execute(
                "UPDATE jobs SET phase=?3 WHERE run=?1 AND id=?2 AND phase=?4",
                params![
                    owned_run,
                    owned_turn,
                    JobPhase::Running.as_str(),
                    JobPhase::AwaitingApproval.as_str()
                ],
            )?;
            if moved != 1 {
                return Ok(ResumeClaim::NotParked);
            }
            // A crash before the first start leaves no pinned role documents.
            // Record them before rendering even the first recovered request.
            if crate::turn_settlement::needs_step_start(&tx, &owned_run, &owned_turn)? {
                // Preserve the rebuild diagnostic before start reads the reservation.
                tx.query_row(
                    "SELECT 1 FROM turns WHERE run=? AND id=?",
                    params![owned_run, owned_turn], |_| Ok(()),
                ).optional()?.with_context(|| {
                    format!("step_turn_rebuild_missing_turn: {owned_run}/{owned_turn}")
                })?;
                crate::turn_settlement::start_step_in(&tx, &owned_run, &owned_turn)?;
            }
            let owned = rebuild(&tx, &owned_run, &owned_turn)?;
            tx.commit()?;
            Ok(ResumeClaim::Moved(owned))
        })
        .await
}

async fn job_is_running<J: StepJournal>(journal: &J, run: &str, turn: &str) -> Result<bool> {
    let (owned_run, owned_turn) = (run.to_owned(), turn.to_owned());
    journal
        .transact(move |db| {
            let phase: Option<String> = db
                .query_row(
                    "SELECT phase FROM jobs WHERE run=?1 AND id=?2",
                    params![owned_run, owned_turn],
                    |row| row.get(0),
                )
                .optional()?;
            Ok(phase.as_deref().is_none_or(|phase| phase == JobPhase::Running.as_str()))
        })
        .await
}

/// Drive a resumed turn until it settles, parks again or is cancelled, with its
/// live surface open from the reservation for the whole drive.
async fn drive_resumed<J: StepJournal, T: StepTransport>(
    journal: &J,
    resume: &StepResume<T>,
    owned: &OwnedStepTurn,
    run: &str,
    turn: &str,
    cancelled: &(dyn Fn() -> bool + Sync),
    controls: Option<watch::Receiver<TurnMsg>>,
) -> Result<StepResumed> {
    let after = u64::try_from(owned.view().cause).context("step_turn_negative_reservation")?;
    resume.surface.begin(run, turn, after)?;
    let driven = Box::pin(drive_resumed_steps(journal, resume, owned, run, turn, after, cancelled, controls)).await;
    let ended = resume.surface.end(run, turn);
    match driven {
        Ok(resumed) => {
            if let Err(error) = ended {
                eprintln!("step_resume_surface_end_failed: {run}/{turn}: {error:#}");
            }
            Ok(resumed)
        }
        Err(error) => {
            if let Err(end_error) = ended {
                eprintln!("step_resume_surface_end_failed: {run}/{turn}: {end_error:#}");
            }
            Err(error)
        }
    }
}

/// Explicit fixed upper bound on re-drive iterations in [`drive_resumed_steps`] when
/// `park_step_turn` repeatedly returns `StepPark::DriveAgain` instead of parking or settling.
const DRIVE_RESUMED_STEPS_MAX: usize = engine_core::limits::DRIVE_RESUMED_STEPS_MAX;

#[allow(clippy::too_many_arguments)]
async fn drive_resumed_steps<J: StepJournal, T: StepTransport>(
    journal: &J,
    resume: &StepResume<T>,
    owned: &OwnedStepTurn,
    run: &str,
    turn: &str,
    after: u64,
    cancelled: &(dyn Fn() -> bool + Sync),
    mut controls: Option<watch::Receiver<TurnMsg>>,
) -> Result<StepResumed> {
    let cancel_flag = AtomicBool::new(false);
    let mut stream = AdapterStream::default();
    stream.after = after;
    let mut watching = controls.is_some();
    for _ in 0..DRIVE_RESUMED_STEPS_MAX {
        let (sink, surface) = crate::step_surface::channel(stream);
        let transport = (resume.transport)(owned, sink)?;
        let step_cancel = transport.step_cancel();
        if cancelled() || cancel_flag.load(Ordering::Acquire) || !job_is_running(journal, run, turn).await? {
            cancel_flag.store(true, Ordering::Release);
            if let Some(cancel) = &step_cancel {
                cancel.cancel();
            }
        }
        let view = owned.view();
        let check = || cancelled() || cancel_flag.load(Ordering::Acquire);
        // The transport (and with it the sink) drops when its step ends, which
        // closes the channel and ends forwarding.
        let drive = async {
            let mut transport = transport;
            drive_cancellable(journal, &resume.registry, &view, &mut transport, &check).await
        };
        let work = async { tokio::join!(drive, resume.surface.forward(run, turn, surface)) };
        tokio::pin!(work);
        let (outcome, forwarded) = loop {
            tokio::select! {
                done = &mut work => break done,
                changed = async {
                    match controls.as_mut() {
                        Some(rx) => rx.changed().await,
                        None => std::future::pending().await,
                    }
                }, if watching => {
                    if changed.is_err() {
                        watching = false;
                        continue;
                    }
                    if !job_is_running(journal, run, turn).await? {
                        cancel_flag.store(true, Ordering::Release);
                        if let Some(cancel) = &step_cancel {
                            cancel.cancel();
                        }
                    }
                }
            }
        };
        stream = forwarded?;
        match outcome? {
            StepLoopOutcome::Finished(receipt) => {
                return settle_steps(journal, run, turn, receipt).await.map(StepResumed::Settled);
            }
            StepLoopOutcome::AwaitingApproval { effect_ids } => {
                if park_step_turn(journal, run, turn, effect_ids).await? == StepPark::Parked {
                    return Ok(StepResumed::Parked);
                }
            }
            StepLoopOutcome::Cancelled { denied_effect_ids } => {
                settle_cancelled(journal, run, turn).await?;
                return Ok(StepResumed::Cancelled { denied_effect_ids });
            }
        }
    }
    anyhow::bail!(
        "step_resume_iteration_limit_exceeded: run={run} turn={turn} max={DRIVE_RESUMED_STEPS_MAX}"
    );
}

/// Settle a stepped turn the owner cancelled between steps.
pub(crate) async fn settle_cancelled<J: StepJournal>(journal: &J, run: &str, turn: &str) -> Result<Box<RawValue>> {
    let (run, turn) = (run.to_owned(), turn.to_owned());
    journal
        .transact(move |db| {
            let fault = EngineFault::new(
                "engine",
                Stage::Settlement,
                FaultCode::CancelRequested,
                "operator cancelled the stepped turn between steps",
                FaultIds::turn(&run, &turn),
            );
            crate::turn_settlement::finish(db, &run, &turn, AdapterOutcome::failure(fault))
                .map(|settled| settled.into_raw())
        })
        .await
}

/// A boxed resume of one woken turn.
pub(crate) type ResumeTask = Pin<Box<dyn Future<Output = ()> + Send>>;

/// The node's waker: spawns the resume on the runtime captured at install, since
/// `wake` runs on the journal writer thread, outside any runtime context.
pub(crate) struct RuntimeStepWaker {
    handle: tokio::runtime::Handle,
    resume: Box<dyn Fn(String, String) -> ResumeTask + Send + Sync>,
}

impl RuntimeStepWaker {
    /// Capture the current runtime. Call from inside it (node start).
    pub(crate) fn current(resume: Box<dyn Fn(String, String) -> ResumeTask + Send + Sync>) -> Self {
        Self { handle: tokio::runtime::Handle::current(), resume }
    }
}

impl StepTurnWaker for RuntimeStepWaker {
    fn wake(&self, run: &str, turn: &str) {
        drop(self.handle.spawn((self.resume)(run.to_owned(), turn.to_owned())));
    }
}

/// The node's live turn surface for resumed turns: the same `AdapterStream`
/// path, live retries a dispatched stepped turn uses.
pub(crate) struct LiveResumeSurface {
    pub(crate) journal: crate::journal_actor::Journal,
    pub(crate) live: crate::turn_live::LiveRetries,
}

impl ResumeSurface for LiveResumeSurface {
    fn begin(&self, run: &str, turn: &str, after: u64) -> Result<()> {
        self.live.begin(run, turn, after)
    }

    fn forward<'a>(&'a self, run: &'a str, turn: &'a str, surface: StepSurface) -> ForwardFuture<'a> {
        Box::pin(async move {
            let (run_id, turn_id) = (run.to_owned(), turn.to_owned());
            let provider = self
                .journal
                .transact(move |db| {
                    let raw: String = db.query_row(
                        "SELECT provider FROM jobs WHERE run=? AND id=?",
                        rusqlite::params![run_id, turn_id],
                        |row| row.get(0),
                    )?;
                    crate::roles::DispatchProvider::from_assignment(&raw)
                })
                .await?;
            let handle = crate::turn_actor::Turn::stepped(&self.journal, &self.live, run, turn, provider);
            surface.forward(&handle).await
        })
    }

    fn end(&self, run: &str, turn: &str) -> Result<()> {
        self.live.end(run, turn)
    }
}

/// Called after each woken turn's resume returns: a resumed turn commits outside
/// the run supervisor's turn actors, so the node wakes its claim loop to admit
/// the work the resume scheduled (delegated subagents, the parent's wake).
pub(crate) type AfterResume = Box<dyn Fn() + Send + Sync>;

/// Install the process-wide step waker at node start, resuming woken turns on
/// `journal`, registering each resumed turn with `runs` for live cancellation,
/// and streaming their steps to the node's live surface.
pub(crate) fn install_node_waker(
    journal: crate::journal_actor::Journal,
    custody: std::path::PathBuf,
    live: crate::turn_live::LiveRetries,
    runs: crate::run_supervisor::RunSupervisors,
    after_resume: AfterResume,
) -> Result<()> {
    let after_resume = std::sync::Arc::new(after_resume);
    let dispatch_journal = journal.clone();
    let resume = std::sync::Arc::new(StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::with_terminals(journal.surfaces().terminals.clone()),
        transport: Box::new(move |owned: &OwnedStepTurn, sink: ChannelSink| {
            let program = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON")
                .ok_or(ProviderInterpreterRequired)?;
            let view = owned.view();
            Ok(crate::step_transport::AdapterStepTransport::new(
                program,
                custody.clone(),
                format!("{}-{}", view.run, view.turn),
                sink,
            )
            .with_provider(view.provider)
            .with_dispatch_journal(dispatch_journal.clone(), view.run.to_owned())
            .with_ready_adapter())
        }),
        surface: Box::new(LiveResumeSurface { journal: journal.clone(), live }),
    });
    crate::step_wake::install(Box::new(RuntimeStepWaker::current(Box::new(move |run, turn| {
        let journal = journal.clone();
        let resume = std::sync::Arc::clone(&resume);
        let runs = runs.clone();
        let after_resume = std::sync::Arc::clone(&after_resume);
        Box::pin(async move {
            let (controls, _route) = runs.register_resumed(&run, &turn);
            Box::pin(resume_woken_with_controls(
                &journal,
                &resume,
                &run,
                &turn,
                &**after_resume,
                Some(controls),
            ))
            .await;
        })
    }))))
}

/// One woken turn's resume as the node waker runs it: resume, log a failure, then
/// always wake the claim loop so the work the resume committed is admitted.
#[cfg(test)]
pub(crate) async fn resume_woken<J: StepJournal, T: StepTransport>(
    journal: &J,
    resume: &StepResume<T>,
    run: &str,
    turn: &str,
    after_resume: &(dyn Fn() + Send + Sync),
) {
    resume_woken_with_controls(journal, resume, run, turn, after_resume, None).await;
}

/// One woken turn's resume with live control-commit notifications for cancellation.
pub(crate) async fn resume_woken_with_controls<J: StepJournal, T: StepTransport>(
    journal: &J,
    resume: &StepResume<T>,
    run: &str,
    turn: &str,
    after_resume: &(dyn Fn() + Send + Sync),
    controls: Option<watch::Receiver<TurnMsg>>,
) {
    if let Err(error) = resume_step_turn_with_controls(journal, resume, run, turn, &|| false, controls).await {
        eprintln!("step_turn_resume_failed: {run}/{turn}: {error:#}");
    }
    after_resume();
}

/// Test surface: drains each step's events in adapter order, recording them.
#[cfg(test)]
#[derive(Default)]
pub(crate) struct DrainSurface {
    pub(crate) events: std::sync::Mutex<Vec<crate::step_transport::StepEvent>>,
}

#[cfg(test)]
impl ResumeSurface for DrainSurface {
    fn begin(&self, _run: &str, _turn: &str, _after: u64) -> Result<()> {
        Ok(())
    }

    fn forward<'a>(&'a self, _run: &'a str, _turn: &'a str, surface: StepSurface) -> ForwardFuture<'a> {
        Box::pin(async move {
            let (stream, events) = surface.drain().await;
            self.events.lock().map_err(|_| anyhow::anyhow!("test_surface_poisoned"))?.extend(events);
            Ok(stream)
        })
    }

    fn end(&self, _run: &str, _turn: &str) -> Result<()> {
        Ok(())
    }
}

#[cfg(test)]
#[path = "step_settle_tests.rs"]
mod tests;
