//! Routes committed work and control to the active run and turn mailboxes.

use std::{
    collections::HashMap,
    path::PathBuf,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};

use crate::journal_reply::CommandReply;
use anyhow::{Context, Result};
use tokio::{
    sync::{Notify, mpsc, oneshot, watch},
    task::{Id, JoinHandle, JoinSet},
};

use crate::{
    JOURNAL_RETRY, Journal,
    accounts::AdapterAccounts,
    advice::jobs::Claim,
    fault::{EngineFault, FaultCode, FaultIds, Stage},
    journal::{Command, Request},
    roles::ProviderDispatch,
    turn_actor::{self, TurnActor},
    turn_live::LiveRetries,
    wakes::deadline::{Deadline, LOOK_AGAIN},
    worker::AdapterOutcome,
};

// The journal reserves at most eight active jobs. The extra slots accommodate
// new reservations while earlier actors return their already committed receipts.
const ADMISSION_MAILBOX_CAPACITY: usize = 16;

#[derive(Clone)]
pub struct RunSupervisors {
    routes: Routes,
    resumed: ResumedRoutes,
    advice: Arc<Notify>,
    accounts: Arc<AdapterAccounts>,
    tasks: Arc<Mutex<SupervisorTasks>>,
}

struct SupervisorTasks {
    closed: bool,
    admission: Option<mpsc::Sender<Admission>>,
    dispatcher: Option<JoinHandle<()>>,
    stalls: Option<JoinHandle<()>>,
    reviews: Option<JoinHandle<()>>,
}

impl SupervisorTasks {
    fn abort_all(&mut self) {
        self.closed = true;
        self.admission = None;
        for handle in [
            self.dispatcher.take(),
            self.stalls.take(),
            self.reviews.take(),
        ]
        .into_iter()
        .flatten()
        {
            handle.abort();
        }
    }
}

impl Drop for SupervisorTasks {
    fn drop(&mut self) {
        self.abort_all();
    }
}

type Routes = Arc<Mutex<HashMap<String, RunRoute>>>;
type ResumedRoutes = Arc<Mutex<HashMap<(String, String), Vec<(u64, watch::Sender<turn_actor::TurnMsg>)>>>>;

static NEXT_RESUMED_ROUTE: AtomicU64 = AtomicU64::new(1);

/// Removes one resumed stepped turn's control route when its resume task finishes or parks.
pub(crate) struct ResumedRouteGuard {
    resumed: ResumedRoutes,
    run: String,
    id: String,
    token: u64,
}

impl Drop for ResumedRouteGuard {
    fn drop(&mut self) {
        let mut resumed = self
            .resumed
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let key = (self.run.clone(), self.id.clone());
        if let Some(entries) = resumed.get_mut(&key) {
            entries.retain(|(token, _)| *token != self.token);
            if entries.is_empty() {
                resumed.remove(&key);
            }
        }
    }
}

struct RunRoute {
    generation: Arc<()>,
    admission: mpsc::Sender<Admission>,
    admission_space: Arc<Notify>,
    turns: HashMap<String, watch::Sender<turn_actor::TurnMsg>>,
}

enum RunMsg<'a> {
    TurnControlsCommitted(&'a str),
    RunControlsCommitted,
}

struct Admission {
    run: String,
    id: String,
    work: Box<ProviderDispatch>,
    receipt: Option<oneshot::Sender<Result<CommandReply>>>,
}

struct ActiveTurn {
    run: String,
    id: String,
    receipt: Option<oneshot::Sender<Result<CommandReply>>>,
    recovering: bool,
}

pub enum CommitWake {
    Turn { run: String, id: String },
    RunAndAdmission(String),
    Admission,
}

impl CommitWake {
    pub fn for_request(request: &Request) -> Option<Self> {
        let run = &request.run;
        match &request.command {
            Command::Cancel { id }
            | Command::Steer { id, .. }
            | Command::ResolveProviderApproval { id, .. } => Some(Self::Turn {
                run: run.clone(),
                id: id.clone(),
            }),
            Command::End { cancel: true, .. } | Command::Close { cancel: true, .. } => {
                Some(Self::RunAndAdmission(run.clone()))
            }
            Command::Record { .. }
            | Command::SubmitInput(_)
            | Command::WithdrawInput { .. }
            | Command::GiveInput { .. }
            | Command::Configure { .. }
            | Command::End { cancel: false, .. }
            | Command::Assess { .. }
            | Command::HillclimbGrade(_)
            | Command::Close { cancel: false, .. } => Some(Self::RunAndAdmission(run.clone())),
            // Assignments enqueue work on another run in this same journal.
            // The global dispatcher must also wake when the parent stays idle.
            Command::SideAngel { request }
                if matches!(request.as_ref(), crate::side_angel::Request::Checkpoint { .. }
                    | crate::side_angel::Request::ManagerMessage { .. }
                    | crate::side_angel::Request::ManagerOrder { .. }
                    | crate::side_angel::Request::Pause { paused: true, .. }
                    | crate::side_angel::Request::Revoke { .. }) =>
            {
                Some(Self::Admission)
            }
            Command::JobLaunchSettle(receipt) if receipt.is_failure() => Some(Self::Admission),
            // `source.registered` and durable `source.fact` commits (which transactionally emit
            // derived signals such as `glyph.paired_evidence`) nudge the coalescing admission
            // dispatcher after commit; live telemetry frames and health updates stay off it.
            Command::Resume
            | Command::ResumeProvider { .. }
            | Command::CoreIntent(_)
            | Command::SourceRegister(_)
            | Command::SourceFact(_)
            | Command::GlyphRegister(_)
            | Command::AutomationControl(_)
            | Command::WakeFireNow { .. }
            // An approved automation starts when its card is applied, not at the next turn.
            | Command::Execute { .. }
            | Command::HillclimbCampaign(_) => Some(Self::Admission), // lane:adv9: a campaign's first revision registers `native-hillclimb`
            // A committed layout edit that alters mounted review criteria emits
            // `glyph.paired_evidence` transactionally, so nudge idle admission.
            Command::UiManage(operation) if !operation.is_read() => Some(Self::Admission),
            _ => None,
        }
    }
}

impl RunSupervisors {
    pub fn start(journal: Journal, directory: PathBuf, live: LiveRetries) -> Self {
        let (admission, inbox) = mpsc::channel(ADMISSION_MAILBOX_CAPACITY);
        let routes = Routes::default();
        let resumed = ResumedRoutes::default();
        let advice = Arc::new(Notify::new());
        let observer: Arc<dyn crate::wakes::ticker::Observe> = Arc::new(crate::wakes::ticker::SystemObserver);
        let stalls = tokio::spawn(crate::worker_stall::watch(journal.clone(), live.clone(), observer.clone()));
        let reviews = tokio::spawn(crate::auto_approve::watch(journal.clone()));
        let accounts = Arc::new(AdapterAccounts { directory: directory.clone() });
        let dispatcher = Dispatcher {
            observer,
            journal,
            directory,
            live,
            routes: routes.clone(),
            resumed: resumed.clone(),
            advice: advice.clone(),
        };
        let task = tokio::spawn(dispatcher.run(inbox));
        advice.notify_one();
        Self {
            routes,
            resumed,
            advice,
            accounts,
            tasks: Arc::new(Mutex::new(SupervisorTasks {
                closed: false,
                admission: Some(admission),
                dispatcher: Some(task),
                stalls: Some(stalls),
                reviews: Some(reviews),
            })),
        }
    }

    /// Close admission, abort supervisor background tasks (`dispatcher`, `stalls`, `reviews`),
    /// and clear active routes even if `'static` clones (e.g. wakers/nudges) remain alive.
    pub fn shutdown(&self) {
        {
            let mut tasks = self
                .tasks
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            tasks.abort_all();
        }
        self.routes
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clear();
        self.resumed
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clear();
    }

    /// Subscribe a resumed stepped turn to turn-level and run-level control commits.
    pub(crate) fn register_resumed(
        &self,
        run: &str,
        id: &str,
    ) -> (watch::Receiver<turn_actor::TurnMsg>, ResumedRouteGuard) {
        let (mailbox, controls) = watch::channel(turn_actor::TurnMsg::ControlsCommitted);
        let token = NEXT_RESUMED_ROUTE.fetch_add(1, Ordering::Relaxed);
        self.resumed
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .entry((run.to_owned(), id.to_owned()))
            .or_default()
            .push((token, mailbox));
        let guard = ResumedRouteGuard {
            resumed: self.resumed.clone(),
            run: run.to_owned(),
            id: id.to_owned(),
            token,
        };
        (controls, guard)
    }

    /// Refuse a turn that a client starts directly while no account is signed in.
    pub(crate) async fn require_account(&self, run: &str, turn: &str) -> Result<()> {
        crate::accounts::require(run, turn, &*self.accounts).await
    }

    pub async fn admit(
        &self,
        run: String,
        id: String,
        work: Box<ProviderDispatch>,
    ) -> Result<oneshot::Receiver<Result<CommandReply>>> {
        let admission = {
            let tasks = self
                .tasks
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if tasks.closed {
                anyhow::bail!("run_supervisor_closed");
            }
            tasks.admission.clone().context("run_supervisor_closed")?
        };
        let (receipt, result) = oneshot::channel();
        admission
            .send(Admission {
                run,
                id,
                work,
                receipt: Some(receipt),
            })
            .await
            .context("run_supervisor_closed")?;
        Ok(result)
    }

    pub fn wake(&self, wake: CommitWake) {
        match wake {
            CommitWake::Turn { run, id } => self.wake_turn(&run, &id),
            CommitWake::RunAndAdmission(run) => {
                self.wake_run(&run);
                self.wake_advice();
            }
            CommitWake::Admission => self.wake_advice(),
        }
    }

    pub fn wake_run(&self, run: &str) {
        wake_routes(&self.routes, &self.resumed, run, None);
    }

    pub fn wake_turn(&self, run: &str, id: &str) {
        wake_routes(&self.routes, &self.resumed, run, Some(id));
    }

    pub fn wake_advice(&self) {
        self.advice.notify_one();
    }
}

fn wake_routes(routes: &Routes, resumed: &ResumedRoutes, run: &str, id: Option<&str>) {
    {
        let routes = routes
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Some(supervisor) = routes.get(run) {
            let message = id.map_or(RunMsg::RunControlsCommitted, RunMsg::TurnControlsCommitted);
            supervisor.receive(message);
        }
    }
    let resumed = resumed
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    match id {
        Some(turn) => {
            if let Some(entries) = resumed.get(&(run.to_owned(), turn.to_owned())) {
                for (_, mailbox) in entries {
                    mailbox.send_replace(turn_actor::TurnMsg::ControlsCommitted);
                }
            }
        }
        None => {
            for ((route_run, _), entries) in resumed.iter() {
                if route_run == run {
                    for (_, mailbox) in entries {
                        mailbox.send_replace(turn_actor::TurnMsg::ControlsCommitted);
                    }
                }
            }
        }
    }
}

impl RunRoute {
    fn receive(&self, message: RunMsg<'_>) {
        match message {
            RunMsg::TurnControlsCommitted(id) => {
                if let Some(mailbox) = self.turns.get(id) {
                    mailbox.send_replace(turn_actor::TurnMsg::ControlsCommitted);
                }
            }
            RunMsg::RunControlsCommitted => {
                for mailbox in self.turns.values() {
                    mailbox.send_replace(turn_actor::TurnMsg::ControlsCommitted);
                }
            }
        }
    }
}

#[derive(Clone)]
struct Dispatcher {
    /// The driver's clock: the ticker observes time here and nowhere inside a turn.
    observer: Arc<dyn crate::wakes::ticker::Observe>,
    journal: Journal,
    directory: PathBuf,
    live: LiveRetries,
    routes: Routes,
    resumed: ResumedRoutes,
    advice: Arc<Notify>,
}

impl Dispatcher {
    async fn run(self, mut inbox: mpsc::Receiver<Admission>) {
        let mut run_actors = JoinSet::new();
        let mut claims = JoinSet::new();
        let mut launches = Launches::default();
        let mut deadline: Option<Deadline> = None;
        let mut requested = false;
        loop {
            if requested && claims.is_empty() {
                let journal = self.journal.clone();
                let observed_ms = self.observer.observed_ms();
                let accounts = AdapterAccounts { directory: self.directory.clone() };
                claims.spawn(async move { crate::wakes::ticker::pass_with(&journal, observed_ms, &accounts).await });
                requested = false;
            }
            tokio::select! {
                admission = inbox.recv() => {
                    let Some(admission) = admission else { break };
                    self.route_admission(admission, &mut run_actors).await;
                }
                _ = self.advice.notified() => requested = true,
                () = wait_until(deadline, &*self.observer), if deadline.is_some() => {
                    deadline = None;
                    requested = true;
                }
                Some(result) = claims.join_next(), if !claims.is_empty() => {
                    let result = result.map(|pass| pass.map(|pass| {
                        if let Some(due) = pass.deadline() {
                            deadline = Some(due.sooner(deadline));
                        }
                        if !pass.wakes.fired.is_empty() {
                            requested = true;
                        }
                        launches.start(&self.journal, pass.wakes.launches);
                        pass.claim
                    }));
                    match result {
                        Ok(Ok(None)) => (),
                        Ok(Ok(Some(Claim::Retry { .. }))) => requested = true,
                        Ok(Ok(Some(Claim::Deadline { ready_after_ms }))) => {
                            let wait = Duration::from_millis(ready_after_ms);
                            deadline = Some(Deadline::after(wait, &*self.observer).sooner(deadline));
                        }
                        Ok(Ok(Some(Claim::Dispatch { run, id, work }))) => {
                            self.route_admission(Admission { run, id, work, receipt: None }, &mut run_actors).await;
                            requested = true;
                        }
                        Ok(Err(error)) => {
                            eprintln!("turn_admission_unavailable {error:#}");
                            if turn_actor::retryable_journal_error(&error) {
                                deadline = Some(Deadline::after(JOURNAL_RETRY, &*self.observer));
                            }
                        }
                        Err(error) => eprintln!("turn_admission_task_failed {error}"),
                    }
                }
                // A launched automation command is followed from the next pass.
                Some(()) = launches.finished(), if launches.any() => requested = true,
                Some(completed) = run_actors.join_next(), if !run_actors.is_empty() => {
                    if let Err(error) = completed {
                        eprintln!("run_supervisor_task_failed {error}");
                    }
                }
            }
        }
    }

    async fn route_admission(&self, mut admission: Admission, actors: &mut JoinSet<()>) {
        loop {
            let admission_space = {
                let mut routes = self
                    .routes
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                if let Some(route) = routes.get(&admission.run) {
                    match route.admission.try_send(admission) {
                        Ok(()) => return,
                        Err(mpsc::error::TrySendError::Full(pending)) => {
                            admission = pending;
                            Some(route.admission_space.clone())
                        }
                        Err(mpsc::error::TrySendError::Closed(pending)) => {
                            admission = pending;
                            routes.remove(&admission.run);
                            None
                        }
                    }
                } else {
                    let (admissions, inbox) = mpsc::channel(ADMISSION_MAILBOX_CAPACITY);
                    let generation = Arc::new(());
                    let admission_space = Arc::new(Notify::new());
                    routes.insert(
                        admission.run.clone(),
                        RunRoute {
                            generation: generation.clone(),
                            admission: admissions,
                            admission_space: admission_space.clone(),
                            turns: HashMap::new(),
                        },
                    );
                    let actor = RunSupervisor {
                        owner: self.clone(),
                        run: admission.run.clone(),
                        generation,
                        admission_space,
                    };
                    actors.spawn(actor.run(inbox, admission));
                    return;
                }
            };
            if let Some(admission_space) = admission_space {
                // The run signals space on dequeue and retirement. A waiting
                // dispatcher resumes with custody of the original admission.
                admission_space.notified().await;
            }
        }
    }
}

/// Automation commands being handed to the effect authority. Each is held here until it answers,
/// so a pass that still sees it unlaunched never starts a second lookup beside the first.
#[derive(Default)]
struct Launches {
    tasks: JoinSet<Result<()>>,
    held: HashMap<Id, crate::automations::jobs::Launch>,
}

impl Launches {
    fn start(&mut self, journal: &Journal, due: Vec<crate::automations::jobs::Launch>) {
        use crate::step_loop::StepJournal;
        for launch in due {
            if self.held.values().any(|held| *held == launch) {
                continue;
            }
            let (journal, task) = (journal.clone(), launch.clone());
            let handle = self.tasks.spawn(async move { journal.execute_effect(&task.run, &task.effect).await });
            self.held.insert(handle.id(), launch);
        }
    }

    fn any(&self) -> bool {
        !self.tasks.is_empty()
    }

    async fn finished(&mut self) -> Option<()> {
        let (task, error) = match self.tasks.join_next_with_id().await? {
            Ok((task, result)) => (task, result.err()),
            Err(error) => (error.id(), Some(error.into())),
        };
        let launch = self.held.remove(&task);
        if let Some(error) = error {
            // The effect keeps its own state; the next pass reads it and tries or settles it.
            eprintln!("automation_command_launch_failed launch={launch:?}: {error:#}");
        }
        Some(())
    }
}

struct RunSupervisor {
    owner: Dispatcher,
    run: String,
    generation: Arc<()>,
    admission_space: Arc<Notify>,
}

impl Drop for RunSupervisor {
    fn drop(&mut self) {
        let mut routes = self
            .owner
            .routes
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if routes
            .get(&self.run)
            .is_some_and(|route| Arc::ptr_eq(&route.generation, &self.generation))
        {
            routes.remove(&self.run);
        }
        self.admission_space.notify_one();
    }
}

impl RunSupervisor {
    async fn run(self, mut inbox: mpsc::Receiver<Admission>, initial: Admission) {
        let mut turns = JoinSet::new();
        let mut identities = HashMap::new();
        self.admit(initial, &mut turns, &mut identities);
        loop {
            tokio::select! {
                admission = inbox.recv() => {
                    let Some(admission) = admission else { break };
                    self.admission_space.notify_one();
                    self.admit(admission, &mut turns, &mut identities);
                }
                Some(result) = turns.join_next_with_id(), if !turns.is_empty() => {
                    match result {
                        Ok((task, result)) => {
                            if let Some(active) = identities.remove(&task) {
                                self.complete(active, result);
                            } else {
                                eprintln!("turn_actor_identity_missing task={task}");
                            }
                        }
                        Err(error) => {
                            match identities.remove(&error.id()) {
                                Some(active) if !active.recovering => {
                                    self.settle_failed_task(active, error, &mut turns, &mut identities);
                                    continue;
                                }
                                Some(active) => self.complete(active, Err(error.into())),
                                None => eprintln!("turn_actor_identity_missing {error}"),
                            }
                        }
                    }
                    self.owner.advice.notify_one();
                }
            }
            if turns.is_empty() && self.retire_if_idle(&inbox) {
                break;
            }
        }
    }

    fn retire_if_idle(&self, inbox: &mpsc::Receiver<Admission>) -> bool {
        // The dispatcher enqueues under this lock, so an empty mailbox can
        // retire its route atomically with respect to incoming reservations.
        let mut routes = self
            .owner
            .routes
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if !inbox.is_empty() {
            return false;
        }
        let Some(route) = routes.get(&self.run) else {
            return true;
        };
        debug_assert!(Arc::ptr_eq(&route.generation, &self.generation));
        routes.remove(&self.run);
        true
    }

    fn admit(
        &self,
        admission: Admission,
        turns: &mut JoinSet<Result<CommandReply>>,
        identities: &mut HashMap<Id, ActiveTurn>,
    ) {
        let Admission {
            run,
            id,
            work,
            receipt,
        } = admission;
        let (mailbox, controls) = watch::channel(turn_actor::TurnMsg::ControlsCommitted);
        {
            let mut routes = self
                .owner
                .routes
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            let Some(supervisor) = routes.get_mut(&run) else {
                let error = anyhow::anyhow!("turn_actor_route_missing run={run} turn={id}");
                send_receipt(receipt, Err(error));
                return;
            };
            if supervisor.turns.contains_key(&id) {
                let error = anyhow::anyhow!("duplicate_turn_actor run={run} turn={id}");
                send_receipt(receipt, Err(error));
                return;
            }
            supervisor.turns.insert(id.clone(), mailbox);
        }
        let actor = TurnActor {
            journal: self.owner.journal.clone(),
            directory: self.owner.directory.clone(),
            live: self.owner.live.clone(),
            run: run.clone(),
            id: id.clone(),
            controls,
        };
        let handle = turns.spawn(async move { Box::pin(actor.run(work)).await });
        identities.insert(
            handle.id(),
            ActiveTurn {
                run,
                id,
                receipt,
                recovering: false,
            },
        );
    }

    fn settle_failed_task(
        &self,
        mut active: ActiveTurn,
        error: tokio::task::JoinError,
        turns: &mut JoinSet<Result<CommandReply>>,
        identities: &mut HashMap<Id, ActiveTurn>,
    ) {
        let fault = EngineFault::new(
            "engine",
            Stage::Settlement,
            FaultCode::AdapterTransport,
            format!("turn_actor_failed: {error}"),
            FaultIds::turn(&active.run, &active.id),
        );
        let journal = self.owner.journal.clone();
        let (run, id) = (active.run.clone(), active.id.clone());
        let handle = turns.spawn(async move {
            turn_actor::settle(&journal, &run, &id, AdapterOutcome::failure(fault)).await
        });
        active.recovering = true;
        identities.insert(handle.id(), active);
    }

    fn complete(&self, active: ActiveTurn, result: Result<CommandReply>) {
        let ActiveTurn {
            run, id, receipt, ..
        } = active;
        if let Err(error) = &result {
            eprintln!("turn_actor_unsettled run={run} turn={id} {error:#}");
        }
        self.remove_route(&run, &id);
        wake_routes(&self.owner.routes, &self.owner.resumed, &run, None);
        send_receipt(receipt, result);
    }

    fn remove_route(&self, run: &str, id: &str) {
        let mut routes = self
            .owner
            .routes
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Some(supervisor) = routes.get_mut(run) {
            supervisor.turns.remove(id);
        }
    }
}

async fn wait_until(deadline: Option<Deadline>, observer: &dyn crate::wakes::ticker::Observe) {
    if let Some(deadline) = deadline {
        deadline.reached(observer, LOOK_AGAIN).await;
    }
}

fn send_receipt(
    receipt: Option<oneshot::Sender<Result<CommandReply>>>,
    result: Result<CommandReply>,
) {
    if let Some(receipt) = receipt {
        // A caller may detach after reservation. The journal retains the result.
        drop(receipt.send(result));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Guard (SYN-6434): a `source.register` commit nudges the ticker, so a
    /// `source.registered` signal wake fires without waiting for an unrelated commit.
    /// Dropping `Command::SourceRegister(_)` from the `Admission` arm fails this.
    #[test]
    fn source_register_nudges_the_ticker() -> Result<()> {
        let request: Request = serde_json::from_value(serde_json::json!({
            "version": 1, "run": "r", "command": {
                "op": "source.register", "source": "eval-source", "plugin": "rex",
                "dialect": "eval", "dialect_version": 1, "schema_ref": "eval.schema",
                "transport": "push", "bounds": {"max_payload_bytes": 256},
                "facts": {}, "streams": {}, "views": ["score"]
            }
        }))?;
        assert!(matches!(CommitWake::for_request(&request), Some(CommitWake::Admission)));
        Ok(())
    }

    /// Guard (SYN-6427): a Hillclimb campaign revision nudges the ticker. Its first revision
    /// registers `native-hillclimb` (the launch), so the Advisor's `source.registered` setup wake
    /// fires at once, not on the next unrelated commit. Dropping `Command::HillclimbCampaign(_)`
    /// from the `Admission` arm fails this.
    #[test]
    fn a_hillclimb_campaign_revision_nudges_the_ticker() -> Result<()> {
        let request: Request = serde_json::from_value(serde_json::json!({
            "version": 1, "run": "r", "command": {
                "op": "hillclimb.campaign.revise", "operation": "campaign-train", "id": "hc-7",
                "expected_revision": 0, "cohort": "train", "objective": "raise held-out score"
            }
        }))?;
        assert!(matches!(CommitWake::for_request(&request), Some(CommitWake::Admission)));
        Ok(())
    }

    #[test]
    fn glyph_register_nudges_the_ticker() -> Result<()> {
        let request: Request = serde_json::from_value(serde_json::json!({
            "version": 1,
            "run": "r",
            "command": {"op": "glyph.register", "stream": "eval-1", "path": "/tmp/eval-1.ndjson"}
        }))?;
        assert!(matches!(CommitWake::for_request(&request), Some(CommitWake::Admission)));
        Ok(())
    }

    #[test]
    fn source_fact_nudges_admission_while_live_frames_and_health_do_not() -> Result<()> {
        let fact: Request = serde_json::from_value(serde_json::json!({
            "version": 2,
            "run": "r",
            "command": {
                "op": "source.fact",
                "source": "paired-priority",
                "dialect": "returns",
                "dialect_version": 1,
                "id": "paired-outcome",
                "kind": "state",
                "cause": 2,
                "payload": {"ok": true}
            }
        }))?;
        assert!(matches!(CommitWake::for_request(&fact), Some(CommitWake::Admission)));
        let frame: Request = serde_json::from_value(serde_json::json!({
            "version": 2,
            "run": "r",
            "command": {
                "op": "source.frame",
                "source": "paired-priority",
                "dialect": "returns",
                "dialect_version": 1,
                "stream": "status",
                "frame": {"mode": "latest_value", "revision": 1, "payload": {"count": 1}}
            }
        }))?;
        assert!(CommitWake::for_request(&frame).is_none());
        let health: Request = serde_json::from_value(serde_json::json!({
            "version": 2,
            "run": "r",
            "command": {
                "op": "source.health",
                "source": "paired-priority",
                "dialect": "returns",
                "dialect_version": 1,
                "state": "connected"
            }
        }))?;
        assert!(CommitWake::for_request(&health).is_none());
        Ok(())
    }

    #[test]
    fn ui_manage_mutation_nudges_admission_while_read_does_not() -> Result<()> {
        let apply: Request = serde_json::from_value(serde_json::json!({
            "version": 2,
            "run": "r",
            "command": {
                "op": "ui_manage",
                "action": "apply",
                "args": {
                    "expected_revision": 0,
                    "changes": [{"change": "set_composer_visibility", "visible": true}]
                }
            }
        }))?;
        assert!(matches!(CommitWake::for_request(&apply), Some(CommitWake::Admission)));
        let observe: Request = serde_json::from_value(serde_json::json!({
            "version": 2,
            "run": "r",
            "command": {"op": "ui_manage", "action": "observe", "args": {}}
        }))?;
        assert!(CommitWake::for_request(&observe).is_none());
        Ok(())
    }

    #[test]
    fn control_mailboxes_coalesce_and_preserve_run_and_turn_routing() -> Result<()> {
        let routes = Routes::default();
        let resumed = ResumedRoutes::default();
        let (first, mut first_mailbox) = watch::channel(turn_actor::TurnMsg::ControlsCommitted);
        let (sibling, sibling_mailbox) = watch::channel(turn_actor::TurnMsg::ControlsCommitted);
        let (other, other_mailbox) = watch::channel(turn_actor::TurnMsg::ControlsCommitted);
        let (resumed_tx, mut resumed_mailbox) = watch::channel(turn_actor::TurnMsg::ControlsCommitted);
        let (first_admission, _first_inbox) = mpsc::channel(ADMISSION_MAILBOX_CAPACITY);
        let (other_admission, _other_inbox) = mpsc::channel(ADMISSION_MAILBOX_CAPACITY);
        {
            let mut routes = routes
                .lock()
                .map_err(|_| anyhow::anyhow!("test routes poisoned"))?;
            routes.insert(
                "run-a".into(),
                RunRoute {
                    generation: Arc::new(()),
                    admission: first_admission,
                    admission_space: Arc::new(Notify::new()),
                    turns: HashMap::from([("turn-a".into(), first), ("turn-b".into(), sibling)]),
                },
            );
            routes.insert(
                "run-b".into(),
                RunRoute {
                    generation: Arc::new(()),
                    admission: other_admission,
                    admission_space: Arc::new(Notify::new()),
                    turns: HashMap::from([("turn-a".into(), other)]),
                },
            );
        }
        {
            let mut resumed = resumed
                .lock()
                .map_err(|_| anyhow::anyhow!("test resumed routes poisoned"))?;
            resumed.insert(("run-a".into(), "turn-resumed".into()), vec![(1, resumed_tx)]);
        }

        for _ in 0..1024 {
            wake_routes(&routes, &resumed, "run-a", Some("turn-a"));
        }
        assert!(first_mailbox.has_changed()?);
        first_mailbox.borrow_and_update();
        assert!(!first_mailbox.has_changed()?);
        assert!(!sibling_mailbox.has_changed()?);
        assert!(!other_mailbox.has_changed()?);
        assert!(!resumed_mailbox.has_changed()?);

        wake_routes(&routes, &resumed, "run-a", Some("turn-resumed"));
        assert!(resumed_mailbox.has_changed()?);
        resumed_mailbox.borrow_and_update();
        assert!(!resumed_mailbox.has_changed()?);

        wake_routes(&routes, &resumed, "run-a", None);
        assert!(first_mailbox.has_changed()?);
        assert!(sibling_mailbox.has_changed()?);
        assert!(resumed_mailbox.has_changed()?);
        assert!(!other_mailbox.has_changed()?);
        Ok(())
    }

    #[tokio::test]
    async fn shutdown_closes_admission_and_aborts_tasks_with_retained_clones() -> Result<()> {
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("run-sup-shutdown-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let db = crate::journal::open(&dir)?;
        let (actor, mut writer_task) = Journal::start(db, &dir, crate::journal_actor::CommitHints::default())?;
        let runs = RunSupervisors::start(actor.clone(), dir.clone(), LiveRetries::default());
        // Simulate process-wide `OnceLock` clones that outlive `drop(runs)` in `main.rs`.
        let pinned = runs.clone();
        let (_controls, _guard) = runs.register_resumed("run-1", "turn-1");

        {
            let tasks = runs
                .tasks
                .lock()
                .map_err(|_| anyhow::anyhow!("supervisor tasks poisoned"))?;
            assert!(!tasks.closed);
            assert!(tasks.admission.is_some());
            assert!(tasks.dispatcher.is_some());
            assert!(tasks.stalls.is_some());
            assert!(tasks.reviews.is_some());
        }

        runs.shutdown();
        drop(runs);

        {
            let tasks = pinned
                .tasks
                .lock()
                .map_err(|_| anyhow::anyhow!("supervisor tasks poisoned"))?;
            assert!(tasks.closed);
            assert!(tasks.admission.is_none());
            assert!(tasks.dispatcher.is_none());
            assert!(tasks.stalls.is_none());
            assert!(tasks.reviews.is_none());
        }
        assert!(
            pinned
                .resumed
                .lock()
                .map_err(|_| anyhow::anyhow!("resumed routes poisoned"))?
                .is_empty()
        );

        let dummy_work: Box<ProviderDispatch> = Box::new(serde_json::from_value(serde_json::json!({
            "activity_updates": true,
            "active_nodes": {"nodes": [], "truncated": false},
            "active_sources": [],
            "agent_tools": false,
            "workspace_write": false,
            "delegated_write": false,
            "provider": "inkling-2-mini",
            "role": "core",
            "model": null,
            "effort": null,
            "service_tier": null,
            "thread": null,
            "provider_thread_binding": null,
            "context": "test",
            "identity": "run-1/core/turn/turn-2",
            "request_identity": "journal/run-1/core/turn/turn-2"
        }))?);
        let err = pinned
            .admit("run-1".to_owned(), "turn-2".to_owned(), dummy_work)
            .await
            .err()
            .context("admit after shutdown must fail")?;
        assert!(format!("{err:#}").contains("run_supervisor_closed"), "{err:#}");

        actor.shutdown_and_checkpoint(&mut writer_task).await;
        drop(pinned);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
