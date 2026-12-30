use crate::journal_reply::CommandReply;
use crate::{
    advice, effect_delivery, effect_worker,
    fault::{EngineFault, FaultCode, FaultIds, Stage},
    journal::{self, Command, Request},
    reader_pool::ReaderPool,
    turn_settlement,
    worker::AdapterOutcome,
};
use anyhow::{Context, Result};
use rusqlite::{Connection, TransactionBehavior};
use std::{
    collections::{HashMap, VecDeque},
    path::Path,
    time::Duration,
};
use tokio::{
    sync::{mpsc, oneshot, watch},
    task::{JoinHandle, spawn_blocking},
    time::timeout,
};

const JOURNAL_TIMEOUT: Duration = Duration::from_secs(8);
pub(crate) const JOURNAL_RETRY: Duration = Duration::from_millis(250);
const WRITER_MAILBOX: usize = 128;
const MAX_BATCH: usize = 32;

#[derive(Debug)]
pub(crate) enum Dispatch {
    Request(Request),
    AdapterStarted {
        run: String,
        id: String,
        pgid: u32,
    },
    Pulse {
        run: String,
        id: String,
        update: Option<crate::turn_facts::PulseUpdate>,
    },
    /// A steer claimed by a stepped turn, refused and kept as next-turn input.
    StepSteerRefused {
        run: String,
        id: String,
        operation: String,
        message: String,
    },
    Finish {
        run: String,
        id: String,
        outcome: AdapterOutcome,
    },
}
type ReplySender = oneshot::Sender<Result<CommandReply>>;

enum JournalMessage {
    Append(Box<Request>, ReplySender),
    Command(Box<Dispatch>, ReplySender),
    Claim(oneshot::Sender<Result<Option<advice::jobs::Claim>>>),
    /// One ticker pass over the wake journal at driver-observed time (ms).
    TickWakes(i64, oneshot::Sender<Result<crate::wakes::Pass>>),
    /// A blocking effect worker finished one order's external steps.
    Observed(Box<effect_worker::Observed>, ReplySender),
    /// A blocking effect worker asks for one fenced transition between external steps.
    Checkpoint(Box<effect_delivery::Checkpoint>, AckSender),
    /// One short step-loop phase run on the writer connection; the closure owns its
    /// reply sender, so the writer never sees the phase's result type.
    Transact(StepPhase),
    /// Drain prior messages, run `PRAGMA wal_checkpoint(TRUNCATE)`, and exit `write_loop`
    /// so `Connection::drop` executes `sqlite3_close()` before process exit.
    Shutdown(oneshot::Sender<Result<(i64, i64, i64)>>),
}

/// A type-erased `StepJournal::transact` phase. The mutex only makes the message
/// `Sync` (send errors carry it into `anyhow`); the writer takes it by value once.
type StepPhaseFn = Box<dyn FnOnce(&mut Connection) -> bool + Send>;
struct StepPhase(std::sync::Mutex<StepPhaseFn>);

type AckSender = std::sync::mpsc::SyncSender<Result<effect_delivery::Ack>>;

/// An order whose worker thread could not start; the caller still owns it and its reply.
struct Unstarted {
    order: effect_worker::Order,
    reply: ReplySender,
    cause: std::io::Error,
}

/// Effect commands are serialised per run: at most one order per run is outside the
/// writer, and later effect commands for that run wait here in arrival order.
struct EffectLanes {
    busy: HashMap<String, VecDeque<(Request, ReplySender)>>,
    results: mpsc::WeakSender<JournalMessage>,
}

impl EffectLanes {
    fn new(results: mpsc::WeakSender<JournalMessage>) -> Self {
        Self {
            busy: HashMap::new(),
            results,
        }
    }

    fn admit(&mut self, request: Request, reply: ReplySender) -> Option<(Request, ReplySender)> {
        match self.busy.get_mut(&request.run) {
            Some(queue) if queue.len() >= WRITER_MAILBOX => {
                let fault = EngineFault::new(
                    "journal",
                    Stage::Journal,
                    FaultCode::EffectWorkerUnavailable,
                    format!("effect_queue_full: {WRITER_MAILBOX} commands of this run wait for one that still runs"),
                    FaultIds { run: Some(request.run.clone()), turn: None },
                );
                let _ = reply.send(Err(fault.into()));
                None
            }
            Some(queue) => {
                queue.push_back((request, reply));
                None
            }
            None => Some((request, reply)),
        }
    }

    fn dispatch(
        &mut self,
        order: effect_worker::Order,
        reply: ReplySender,
    ) -> std::result::Result<(), Box<Unstarted>> {
        let run = order.run().to_owned();
        let results = self.results.clone();
        // The job crosses a channel so a failed spawn leaves the order with the writer.
        let (jobs, inbox) = std::sync::mpsc::sync_channel::<(effect_worker::Order, ReplySender)>(1);
        let spawned = std::thread::Builder::new()
            .name("effect-worker".into())
            .spawn(move || {
                let Ok((order, reply)) = inbox.recv() else {
                    return;
                };
                let post_results = results.clone();
                let post: crate::agent_box::agent_run::core_tools::WriterPost =
                    std::sync::Arc::new(move |work| {
                        if let Some(writer) = post_results.upgrade() {
                            let phase = StepPhase(std::sync::Mutex::new(work));
                            let _ = writer.blocking_send(JournalMessage::Transact(phase));
                        }
                    });
                let observed = crate::agent_box::agent_run::core_tools::with_writer_post(post, || {
                    order.perform(&mut |checkpoint| checkpoint_on_writer(&results, checkpoint))
                });
                // The writer keeps a strong sender until shutdown; an order finishing
                // after shutdown is recovered from its committed Dispatching state.
                let delivered = results.upgrade().is_some_and(|writer| {
                    writer
                        .blocking_send(JournalMessage::Observed(Box::new(observed), reply))
                        .is_ok()
                });
                if !delivered {
                    eprintln!("effect_observation_undelivered: journal writer stopped");
                }
            });
        match spawned {
            Ok(_) => {
                if let Err(std::sync::mpsc::SendError((order, reply))) = jobs.send((order, reply)) {
                    return Err(Box::new(Unstarted {
                        order,
                        reply,
                        cause: std::io::Error::other("effect_worker_exited_before_job"),
                    }));
                }
                self.busy.entry(run).or_default();
                Ok(())
            }
            Err(cause) => {
                // The closure, and with it the receiver, is gone; the job never left.
                Err(Box::new(Unstarted {
                    order,
                    reply,
                    cause,
                }))
            }
        }
    }

    fn release(&mut self, run: &str) -> Option<(Request, ReplySender)> {
        let queue = self.busy.get_mut(run)?;
        let next = queue.pop_front();
        if next.is_none() {
            self.busy.remove(run);
        }
        next
    }
}

impl JournalMessage {
    fn command(action: Dispatch, reply: ReplySender) -> Self {
        match action {
            Dispatch::Request(request) if journal::is_batchable(&request) => {
                Self::Append(Box::new(request), reply)
            }
            other => Self::Command(Box::new(other), reply),
        }
    }
}

// Hints coalesce in a single slot. The journal page is the source of cursors and events.
#[derive(Clone)]
pub(crate) struct CommitHints(watch::Sender<()>);

impl Default for CommitHints {
    fn default() -> Self {
        Self(watch::channel(()).0)
    }
}

impl CommitHints {
    pub(crate) fn publish(&self) {
        self.0.send_replace(());
    }

    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn subscribe(&self) -> watch::Receiver<()> {
        self.0.subscribe()
    }
}

#[derive(Clone)]
pub(crate) struct Journal {
    writer: mpsc::Sender<JournalMessage>,
    readers: ReaderPool,
    surfaces: crate::surface::Feed,
}

impl Journal {
    pub(crate) fn start(
        connection: Connection,
        directory: &Path,
        hints: CommitHints,
    ) -> Result<(Self, JoinHandle<()>)> {
        let readers = ReaderPool::open(directory)?;
        let (writer, mailbox) = mpsc::channel(WRITER_MAILBOX);
        let surfaces = crate::surface::Feed::default();
        let writer_surfaces = surfaces.clone();
        let lanes = EffectLanes::new(writer.downgrade());
        let task = spawn_blocking(move || {
            write_loop(connection, mailbox, hints, writer_surfaces, lanes);
        });
        Ok((
            Self {
                writer,
                readers,
                surfaces,
            },
            task,
        ))
    }

    pub(crate) fn surfaces(&self) -> &crate::surface::Feed {
        &self.surfaces
    }

    /// Close all read-pool connections, drain already-queued writer work, truncate the WAL,
    /// and join the writer thread so SQLite closes cleanly before process exit.
    pub(crate) async fn shutdown_and_checkpoint(&self, writer_task: &mut JoinHandle<()>) {
        let _ = timeout(Duration::from_secs(2), self.readers.close()).await;
        self.readers.close_immediate();
        let (reply, result) = oneshot::channel();
        if self.writer.send(JournalMessage::Shutdown(reply)).await.is_ok() {
            match result.await {
                Ok(Ok((busy, log_frames, checkpointed))) => {
                    if busy != 0 {
                        eprintln!(
                            "journal_shutdown_wal_checkpoint_busy busy={busy} log={log_frames} checkpointed={checkpointed}"
                        );
                    }
                }
                Ok(Err(error)) => {
                    eprintln!("journal_shutdown_wal_checkpoint_failed: {error:#}");
                }
                Err(error) => {
                    eprintln!("journal_shutdown_wal_checkpoint_unanswered: {error}");
                }
            }
        }
        if let Err(error) = writer_task.await {
            eprintln!("journal_writer_join_failed: {error}");
        }
    }
}

fn write_loop(
    mut db: Connection,
    mut mailbox: mpsc::Receiver<JournalMessage>,
    hints: CommitHints,
    surfaces: crate::surface::Feed,
    mut lanes: EffectLanes,
) {
    let mut next = None;
    let mut announced_views = match crate::surface::committed_revisions(&db) {
        Ok(revisions) => revisions,
        Err(error) => {
            eprintln!("initial_view_revision_unavailable: {error:#}");
            std::collections::BTreeMap::new()
        }
    };
    while let Some(message) = next.take().or_else(|| mailbox.blocking_recv()) {
        let before = db.total_changes();
        let mut announce = |db: &Connection, success: bool| {
            // Turns a superseding proposal settled: wake them only once the proposal committed.
            let superseded = crate::effect_delivery::supersede::take_wakes();
            if success {
                superseded.into_iter().for_each(crate::step_wake::WakeTurn::wake);
            }
            if db.total_changes() == before {
                return;
            }
            // 07B: a refused approval commits its own fact (`effect.approval.refused`), and its row
            // waited for the next unrelated commit. A hint after a rollback only re-reads the page.
            hints.publish();
            if !success {
                return;
            }
            match crate::surface::committed_revisions(db) {
                Ok(revisions) => {
                    for (run, revision) in revisions {
                        if announced_views.get(&run).copied() == Some(revision) {
                            continue;
                        }
                        match surfaces.view_changed(&run, revision) {
                            Ok(()) => {
                                announced_views.insert(run, revision);
                            }
                            Err(error) => {
                                eprintln!("committed_view_notification_fault: {error:#}");
                            }
                        }
                    }
                }
                Err(error) => eprintln!("committed_view_notification_fault: {error:#}"),
            }
        };
        match message {
            JournalMessage::Append(request, reply) => {
                let mut batch = vec![(*request, reply)];
                while batch.len() < MAX_BATCH {
                    match mailbox.try_recv() {
                        Ok(JournalMessage::Append(request, reply)) => batch.push((*request, reply)),
                        Ok(other) => {
                            next = Some(other);
                            break;
                        }
                        Err(_) => break,
                    }
                }
                write_batch(&mut db, batch, &hints);
            }
            JournalMessage::Command(action, reply) => match *action {
                Dispatch::Request(request) if journal::is_effect(&request) => {
                    if let Some((request, reply)) = lanes.admit(request, reply) {
                        begin_effect(&mut db, request, reply, &hints, &mut lanes, &mut announce);
                    }
                }
                action => {
                    let result = apply(&mut db, action, &surfaces);
                    announce(&db, result.is_ok());
                    deliver(reply, result);
                }
            },
            JournalMessage::Observed(observed, reply) => {
                let run = observed.run().to_owned();
                let result = observed.settle(&mut db, &|| hints.publish());
                announce(&db, result.is_ok());
                deliver(reply, result);
                // Admit queued effect commands for this run until one leaves the writer.
                while let Some((request, reply)) = lanes.release(&run) {
                    if begin_effect(&mut db, request, reply, &hints, &mut lanes, &mut announce) {
                        break;
                    }
                }
            }
            JournalMessage::Checkpoint(checkpoint, ack) => {
                let result = checkpoint.commit(&mut db, &|| hints.publish());
                announce(&db, result.is_ok());
                if ack.send(result).is_err() {
                    eprintln!("effect_checkpoint_receiver_closed");
                }
            }
            JournalMessage::Transact(phase) => {
                let success = match phase.0.into_inner() {
                    Ok(work) => work(&mut db),
                    Err(_) => {
                        eprintln!("step_phase_poisoned");
                        false
                    }
                };
                announce(&db, success);
            }
            JournalMessage::TickWakes(observed_ms, reply) => {
                let result = tick_wakes_writer(&mut db, observed_ms);
                announce(&db, result.is_ok());
                deliver(reply, result);
            }
            JournalMessage::Claim(reply) => {
                let result = claim_next(&mut db);
                announce(&db, result.is_ok());
                deliver(reply, result);
            }
            JournalMessage::Shutdown(reply) => {
                deliver(reply, checkpoint_truncate(&db));
                break;
            }
        }
    }
}

fn checkpoint_truncate(db: &Connection) -> Result<(i64, i64, i64)> {
    // Only called while closing. Leave time to join this writer even with an external reader.
    db.busy_timeout(Duration::from_millis(500))?;
    let checkpoint = |sql: &str| {
        db.query_row(sql, [], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })
    };
    let (busy, frames, done) = checkpoint("PRAGMA wal_checkpoint(TRUNCATE)")?;
    if busy == 0 {
        return Ok((busy, frames, done));
    }
    let (_, frames, done) = checkpoint("PRAGMA wal_checkpoint(PASSIVE)")?;
    Ok((busy, frames, done))
}

/// Worker side: sends one checkpoint to the writer and waits for its answer. The strong
/// writer handle is dropped before waiting so shutdown is never held by a worker.
fn checkpoint_on_writer(
    results: &mpsc::WeakSender<JournalMessage>,
    checkpoint: effect_delivery::Checkpoint,
) -> Result<effect_delivery::Ack> {
    let (ack, answer) = std::sync::mpsc::sync_channel(1);
    let sent = results.upgrade().is_some_and(|writer| {
        writer
            .blocking_send(JournalMessage::Checkpoint(Box::new(checkpoint), ack))
            .is_ok()
    });
    anyhow::ensure!(sent, "effect_checkpoint_undelivered: journal writer stopped");
    answer
        .recv()
        .map_err(|_| anyhow::anyhow!("effect_checkpoint_unanswered: journal writer stopped"))?
}

/// Returns true when an order left the writer and the run's lane is now busy.
fn begin_effect(
    db: &mut Connection,
    request: Request,
    reply: ReplySender,
    hints: &CommitHints,
    lanes: &mut EffectLanes,
    announce: &mut impl FnMut(&Connection, bool),
) -> bool {
    let step = journal::begin_effect(db, request, || hints.publish());
    announce(db, step.is_ok());
    match step {
        Ok(effect_worker::Step::Perform(order)) => match lanes.dispatch(order, reply) {
            Ok(()) => true,
            Err(unstarted) => {
                let Unstarted {
                    order,
                    reply,
                    cause,
                } = *unstarted;
                let run = order.run().to_owned();
                eprintln!("effect_worker_spawn_failed run={run} error={cause}");
                let fault = EngineFault::new(
                    "journal",
                    Stage::Journal,
                    FaultCode::EffectWorkerUnavailable,
                    cause.to_string(),
                    FaultIds {
                        run: Some(run),
                        turn: None,
                    },
                );
                let result = order.refuse_unperformed(db, fault.into(), &|| hints.publish());
                announce(db, result.is_ok());
                deliver(reply, result);
                false
            }
        },
        Ok(effect_worker::Step::Settled(receipt)) => {
            deliver(reply, Ok(*receipt));
            false
        }
        Err(error) => {
            deliver(reply, Err(error));
            false
        }
    }
}

fn write_batch(
    db: &mut Connection,
    batch: Vec<(Request, oneshot::Sender<Result<CommandReply>>)>,
    hints: &CommitHints,
) {
    let (requests, replies): (Vec<_>, Vec<_>) = batch
        .into_iter()
        .map(|(request, reply)| {
            let ids = FaultIds {
                run: Some(request.run.clone()),
                turn: None,
            };
            (request, (reply, ids))
        })
        .unzip();

    match commit_batch(db, requests) {
        Ok((results, changed)) => {
            if changed {
                hints.publish();
            }
            for ((reply, _), result) in replies.into_iter().zip(results) {
                deliver(
                    reply,
                    result.map(CommandReply::from),
                );
            }
        }
        Err(error) => {
            let retryable = journal_contention(&error);
            let uncertain = journal_uncertain(&error);
            let cause = format!("{error:#}");
            for (reply, ids) in replies {
                deliver(
                    reply,
                    Err(journal_fault(&cause, retryable || uncertain, uncertain, ids).into()),
                );
            }
        }
    }
}

fn commit_batch(
    db: &mut Connection,
    requests: Vec<Request>,
) -> Result<(Vec<Result<journal::AppendReceipt>>, bool)> {
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let mut changed = false;
    let mut results = Vec::with_capacity(requests.len());
    for request in requests {
        tx.execute("SAVEPOINT journal_request", [])?;
        let before = tx.total_changes();
        let result = journal::append_request(&tx, request);
        if let Err(error) = &result {
            tx.execute("ROLLBACK TO journal_request", [])
                .with_context(|| {
                    format!("journal request failed before savepoint rollback: {error:#}")
                })?;
        } else {
            changed |= tx.total_changes() > before;
        }
        tx.execute("RELEASE journal_request", [])?;
        results.push(result);
    }
    // SQLite WAL synchronous=FULL flushes the entire ordered group here.
    tx.commit()?;
    Ok((results, changed))
}

fn apply(
    db: &mut Connection,
    action: Dispatch,
    surfaces: &crate::surface::Feed,
) -> Result<CommandReply> {
    match action {
        Dispatch::AdapterStarted { run, id, pgid } => {
            turn_settlement::adapter_started(db, &run, &id, pgid)
        }
        Dispatch::Request(request) => {
            journal::apply_writer(db, request, surfaces)
        }
        Dispatch::Pulse { run, id, update } => {
            turn_settlement::update(db, &run, &id, update)
        }
        Dispatch::StepSteerRefused { run, id, operation, message } => {
            crate::step_steering::refuse(db, &run, &id, &operation, &message)
        }
        Dispatch::Finish { run, id, outcome } => {
            Ok(CommandReply::Encoded(turn_settlement::finish(db, &run, &id, outcome)?.into_raw()))
        }
    }
}

fn tick_wakes_writer(db: &mut Connection, observed_ms: i64) -> Result<crate::wakes::Pass> {
    let tx = db.transaction()?;
    let pass = crate::wakes::ticker::journal_pass(&tx, observed_ms)?;
    tx.commit()?;
    Ok(pass)
}

fn claim_next(db: &mut Connection) -> Result<Option<advice::jobs::Claim>> {
    if let Some(input) = crate::input_queue::claim(db)? {
        return Ok(Some(input));
    }
    if let Some(module) = crate::composition::claim(db)? {
        return Ok(Some(module));
    }
    advice::delivery::window_deadline(db)
}

fn deliver<T>(reply: oneshot::Sender<Result<T>>, result: Result<T>) {
    if reply.send(result).is_err() {
        eprintln!("journal_reply_receiver_closed");
    }
}

fn journal_fault(
    cause: impl Into<String>,
    retryable: bool,
    in_doubt: bool,
    ids: FaultIds,
) -> EngineFault {
    let code = if retryable {
        FaultCode::JournalUnavailable
    } else {
        FaultCode::JournalFailed
    };
    let mut fault = EngineFault::new("journal", Stage::Journal, code, cause, ids);
    fault.in_doubt = in_doubt;
    fault
}

pub(crate) fn journal_contention(error: &anyhow::Error) -> bool {
    error.downcast_ref::<rusqlite::Error>().is_some_and(|err| {
        matches!(
            err.sqlite_error_code(),
            Some(rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked)
        )
    })
}

fn journal_uncertain(error: &anyhow::Error) -> bool {
    error.downcast_ref::<rusqlite::Error>().is_some_and(|err| {
        matches!(
            err.sqlite_error_code(),
            Some(rusqlite::ErrorCode::SystemIoFailure | rusqlite::ErrorCode::DiskFull)
        )
    })
}

fn dispatch_ids(message: &Dispatch) -> FaultIds {
    match message {
        Dispatch::AdapterStarted { run, id, .. }
        | Dispatch::Pulse { run, id, .. }
        | Dispatch::StepSteerRefused { run, id, .. }
        | Dispatch::Finish { run, id, .. } => FaultIds::turn(run, id),
        Dispatch::Request(Request {
            run,
            command: Command::Turn { id, .. } | Command::Cancel { id } | Command::Steer { id, .. },
            ..
        }) => FaultIds::turn(run, id),
        Dispatch::Request(request) => FaultIds {
            run: Some(request.run.clone()),
            turn: None,
        },
    }
}

pub(crate) async fn call(actor: &Journal, action: Dispatch, retain_custody: bool) -> Result<CommandReply> {
    let ids = dispatch_ids(&action);
    let action = match action {
        Dispatch::Request(request) if journal::is_read(&request) => {
            return timeout(JOURNAL_TIMEOUT, actor.readers.read(request))
                .await
                .map_err(|_| {
                    journal_fault("journal read exceeded 8000 ms", true, false, ids.clone())
                })?
                .map_err(|error| classify_error(error, ids, false));
        }
        action => action,
    };
    let (reply, result) = oneshot::channel();
    submit(
        actor,
        JournalMessage::command(action, reply),
        result,
        ids,
        retain_custody,
    )
    .await
}

pub(crate) async fn claim(actor: &Journal) -> Result<Option<advice::jobs::Claim>> {
    let (reply, result) = oneshot::channel();
    submit(
        actor,
        JournalMessage::Claim(reply),
        result,
        FaultIds::default(),
        true,
    )
    .await
}

/// One wake-journal pass at `observed_ms`, supplied by the ticker (never read in a turn).
pub(crate) async fn tick_wakes(actor: &Journal, observed_ms: i64) -> Result<crate::wakes::Pass> {
    let (reply, result) = oneshot::channel();
    submit(
        actor,
        JournalMessage::TickWakes(observed_ms, reply),
        result,
        FaultIds::default(),
        true,
    )
    .await
}

impl crate::step_loop::StepJournal for Journal {
    async fn transact<R: Send + 'static>(
        &self,
        work: impl FnOnce(&mut Connection) -> Result<R> + Send + 'static,
    ) -> Result<R> {
        let (reply, result) = oneshot::channel();
        let phase = StepPhase(std::sync::Mutex::new(Box::new(move |db: &mut Connection| {
            let outcome = work(db);
            let success = outcome.is_ok();
            if reply.send(outcome).is_err() {
                eprintln!("step_phase_receiver_closed");
            }
            success
        })));
        submit(self, JournalMessage::Transact(phase), result, FaultIds::default(), true).await
    }

    async fn execute_effect(&self, run: &str, effect: &str) -> Result<()> {
        let request = Request {
            version: crate::protocol::WIRE_VERSION,
            viewer: None,
            run: run.to_owned(),
            command: Command::Execute {
                effect: effect.to_owned(),
            },
        };
        match call(self, Dispatch::Request(request), true).await {
            Ok(_) => Ok(()),
            Err(error) => {
                let owned_run = run.to_owned();
                let owned_effect = effect.to_owned();
                let settled = self
                    .transact(move |db| {
                        crate::step_loop::step_call_settled(db, &owned_run, &owned_effect)
                    })
                    .await?;
                if settled { Ok(()) } else { Err(error) }
            }
        }
    }
}

async fn submit<T>(
    actor: &Journal,
    message: JournalMessage,
    mut result: oneshot::Receiver<Result<T>>,
    ids: FaultIds,
    retain_custody: bool,
) -> Result<T> {
    actor.writer.try_send(message).map_err(|error| {
        journal_fault(
            error.to_string(),
            matches!(error, mpsc::error::TrySendError::Full(_)),
            false,
            ids.clone(),
        )
    })?;
    let reply = match timeout(JOURNAL_TIMEOUT, &mut result).await {
        Ok(reply) => reply,
        Err(_) => {
            let unavailable =
                journal_fault("journal reply exceeded 8000 ms", true, true, ids.clone());
            if !retain_custody {
                return Err(unavailable.into());
            }
            // Waiting keeps the original mutation's receipt and prevents resubmission.
            eprintln!("{unavailable}");
            result.await
        }
    };
    reply
        .map_err(|error| journal_fault(error.to_string(), false, true, ids.clone()))?
        .map_err(|error| classify_error(error, ids, true))
}

fn classify_error(error: anyhow::Error, ids: FaultIds, mutation: bool) -> anyhow::Error {
    if journal_contention(&error) {
        journal_fault(format!("{error:#}"), true, false, ids).into()
    } else if error
        .downcast_ref::<rusqlite::Error>()
        .and_then(rusqlite::Error::sqlite_error_code)
        .is_some()
    {
        let uncertain = journal_uncertain(&error);
        journal_fault(format!("{error:#}"), uncertain, uncertain && mutation, ids).into()
    } else {
        error
    }
}

#[cfg(test)]
#[path = "journal_actor_tests.rs"]
mod tests;
