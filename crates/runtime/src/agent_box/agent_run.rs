//! Another company's agent, in a box of its own, for one task (SUB-1537).
//!
//! Actor: the person, in their own client. Operation: start the agent's program on a copy of the project
//! folder. Resource: that copy, and one model of the maker, asked with the person's key. Authority: the
//! person's yes to the plan (`outside_agent.py`); no agent tool and no MCP client reaches [`AgentStep`].
//!
//! The box is the same as every other, with no mount and no network, and its settings are checked the same
//! way. Its one way out is the stream of one `docker exec -i`: [`INSIDE`] in the box and [`HOST`] on this
//! computer speak frames over it. The program, the stand-in key, its settings and each connection to the
//! broker go there, so nothing of them is in an argument, and nothing on this computer listens. The broker
//! and the real key are in [`HOST`] alone.
//!
//! The program's own limits are not relied on, so there is no way to start it without the box. It ends with
//! its task, a stop, the end of the session or of the runtime, and the box is removed. What it changed is
//! kept first; the person copies it with the checks of [`super::copy_back`].
use std::{
    collections::BTreeMap,
    fs,
    io::Write,
    os::unix::{
        fs::{DirBuilderExt, OpenOptionsExt},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::{Command as Process, Stdio},
    sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError},
    time::{Duration, Instant},
};

use anyhow::{Context, Result};
use engine_core::limits::{BOX_AGENT_SECONDS, BOX_START_SECONDS, BOX_SHOWN_BYTES_MAX};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use super::{
    AgentBox, BoxContents, BoxFault, BoxImage, BoxRefusal, BoxRequest, BoxStage, Stop,
    copy_back::{self, Folder},
    docker::{DockerBox, DockerBoxes, SWEEP_LATER, random, time_to_end},
    docker_cli::{Ended, end as end_process, wait},
    docker_settings::WORK,
    package::Package,
    saved::{Saved, Summary},
    session::{Reply, append, default_image, lab_package},
};
use crate::{journal_actor::Journal, journal_reply::CommandReply, protocol::Command, step_loop::StepJournal};

pub(crate) const STARTED: &str = "box.agent_started";
pub(crate) const FINISHED: &str = "box.agent_finished";
pub(crate) const COPIED_BACK: &str = "box.agent_copied_back";

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS outside_agents(
    run TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    model TEXT NOT NULL,
    package TEXT NOT NULL,
    state TEXT NOT NULL,
    said TEXT,
    fault TEXT,
    changes TEXT
);";

/// The inside end, `box_way.py`: [`HOST`] sends its text first.
const INSIDE: &str = "import sys; exec(compile(sys.stdin.buffer.read(int(sys.stdin.buffer.readline())), 'box_way', 'exec'))";
/// This computer's end.
const HOST: &str = "synth_code.outside_agent_host";
const FOLDER: &str = "agent-box/agents";
const JOB: &str = "job.json";
const RESULT: &str = "result.json";
/// Where `box_way.py` unpacks the verified outside-agent archive inside the box.
const BOX_PROGRAM_ROOT: &str = "/tmp/program";
/// Where pinned in-image outside-agent binaries live inside a digest-pinned proof image.
const IMAGE_PROGRAM_ROOT: &str = "/usr/local/bin/";

/// The closed set of outside agents permitted to run in a box (SUB-1537).
/// Each entry pins the exact maker service, proxy path allowlist, stand-in key
/// environment variables, container command under [`BOX_PROGRAM_ROOT`], and
/// vendor-side search refusal invariant.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum BoxedAgent {
    Codex,
    Mirror,
    GrokBuild,
}

/// Container-side security contract for one boxed outside agent (SUB-1537).
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) struct BoxedProgram {
    pub(crate) id: &'static str,
    pub(crate) display_name: &'static str,
    pub(crate) service_id: &'static str,
    /// Exact `(HTTP method, path)` pairs the broker proxy may forward for this agent.
    pub(crate) proxy_allowlist: &'static [(&'static str, &'static str)],
    /// Environment variable carrying the loopback broker base URL inside the box.
    pub(crate) base_url_env: &'static str,
    /// Environment variable carrying the per-run stand-in key (never the real key, never in argv).
    pub(crate) stand_in_key_env: &'static str,
    /// Exact argv launched inside the box; binary must live under [`BOX_PROGRAM_ROOT`].
    pub(crate) command: &'static [&'static str],
    /// Vendor-side web/live search is always disabled in settings and refused by the broker.
    pub(crate) refuse_vendor_search: bool,
}

const CODEX_PROGRAM: BoxedProgram = BoxedProgram {
    id: "codex",
    display_name: "Codex",
    service_id: "openai",
    proxy_allowlist: &[("POST", "/v1/responses")],
    base_url_env: "OPENAI_BASE_URL",
    stand_in_key_env: "OPENAI_API_KEY",
    command: &["/tmp/program/bin/codex", "app-server"],
    refuse_vendor_search: true,
};

const MIRROR_PROGRAM: BoxedProgram = BoxedProgram {
    id: "mirror",
    display_name: "Mirror",
    service_id: "reflection",
    proxy_allowlist: &[("POST", "/openai/v1/chat/completions")],
    base_url_env: "REFLECTION_BASE_URL",
    stand_in_key_env: "REFLECTION_API_KEY",
    command: &[
        "/usr/local/bin/mirror",
        "--no-update",
        "--api",
        "openai-chat-completions",
        "--context-window",
        "256000",
        "--approval-mode",
        "bypass",
        "--remote-endpoint",
        "",
        "exec",
        "-",
    ],
    refuse_vendor_search: true,
};

const GROK_BUILD_PROGRAM: BoxedProgram = BoxedProgram {
    id: "grok-build",
    display_name: "Grok Build",
    service_id: "xai",
    proxy_allowlist: &[("POST", "/v1/responses"), ("POST", "/v1/chat/completions")],
    base_url_env: "XAI_BASE_URL",
    stand_in_key_env: "XAI_API_KEY",
    command: &[
        "/usr/local/bin/grok",
        "--no-auto-update",
        "--always-approve",
        "--permission-mode",
        "bypassPermissions",
        "--disable-web-search",
        "--no-memory",
        "--no-subagents",
        "--no-plan",
        "--sandbox",
        "off",
        "--output-format",
        "plain",
        "-p",
    ],
    refuse_vendor_search: true,
};

impl BoxedAgent {
    #[cfg_attr(not(test), expect(dead_code, reason = "enumerated by boxed-agent tests and registry checks"))]
    pub(crate) const ALL: [Self; 3] = [Self::Codex, Self::Mirror, Self::GrokBuild];

    /// Parse a client-supplied agent identifier, failing closed on any unknown name.
    pub(crate) fn parse(id: &str) -> Result<Self, BoxRefusal> {
        match id {
            "codex" => Ok(Self::Codex),
            "mirror" => Ok(Self::Mirror),
            "grok-build" => Ok(Self::GrokBuild),
            _ => Err(refused(&format!(
                "unknown outside agent '{id}': supported boxed agents are codex, mirror, grok-build"
            ))),
        }
    }

    /// The pinned container security contract for this boxed agent.
    pub(crate) const fn program(self) -> &'static BoxedProgram {
        match self {
            Self::Codex => &CODEX_PROGRAM,
            Self::Mirror => &MIRROR_PROGRAM,
            Self::GrokBuild => &GROK_BUILD_PROGRAM,
        }
    }
}

impl BoxedProgram {
    #[cfg_attr(not(test), expect(dead_code, reason = "checked by boxed-agent contract tests and host parity"))]
    pub(crate) fn allows_proxy_request(&self, method: &str, path: &str) -> bool {
        self.proxy_allowlist.iter().any(|(m, p)| *m == method && *p == path)
    }

    pub(crate) const fn refuses_vendor_search(&self) -> bool {
        self.refuse_vendor_search
    }
}

/// What the person does with an outside agent of their session.
#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "step", rename_all = "snake_case")]
pub(crate) enum AgentStep {
    /// PLAN is the digest of what the person agreed to; [`HOST`] refuses another. CONTENTS names the files that they saw.
    Start { agent: String, model: String, task: String, plan: String, contents: String, #[serde(default)] image: Option<String> },
    State,
    Stop,
    Changes,
    Change { path: String },
    CopyBack { shown: String },
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum State {
    Working,
    Finished,
    /// It did not come to its end, or never started. What it changed is kept all the same.
    Failed,
}

impl State {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Working => "working",
            Self::Finished => "finished",
            Self::Failed => "failed",
        }
    }
}

/// The answer to a step that gives nothing back.
#[derive(Serialize)]
struct Nothing {}

#[derive(Serialize)]
struct Seen {
    agent: Option<AgentView>,
}

#[derive(Debug, Serialize)]
struct AgentView {
    state: State,
    agent: String,
    model: String,
    package: String,
    /// Its last answer. It came out of a box and is not trusted.
    said: String,
    fault: Option<String>,
    changes: Option<Summary>,
}

/// One agent at work. The box itself belongs to the thread that made it.
#[derive(Default)]
struct Live {
    stop: Stop,
    gone: Mutex<bool>,
    left: Condvar,
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

fn all() -> MutexGuard<'static, BTreeMap<String, Arc<Live>>> {
    static LIVE: Mutex<BTreeMap<String, Arc<Live>>> = Mutex::new(BTreeMap::new());
    lock(&LIVE)
}

/// Whether an agent works now: the runtime stays for it when every window is closed.
pub(crate) fn working() -> bool {
    !all().is_empty()
}

/// Stop the agent of RUN and wait until its box is gone.
pub(crate) fn end(run: &str) {
    let Some(live) = all().get(run).cloned() else { return };
    live.stop.stop();
    let mut gone = lock(&live.gone);
    while !*gone {
        gone = live.left.wait(gone).unwrap_or_else(PoisonError::into_inner);
    }
}

/// Takes the agent of RUN off the list however its thread ends.
struct Leaving {
    run: String,
    live: Arc<Live>,
}

impl Drop for Leaving {
    fn drop(&mut self) {
        all().remove(&self.run);
        *lock(&self.live.gone) = true;
        self.live.left.notify_all();
    }
}

/// The kept changes of an agent have a place beside those of the session's own box.
fn key(run: &str) -> String {
    format!("{run}/outside-agent")
}

/// All that [`HOST`] is told. No key is in it.
#[derive(Serialize)]
struct Job {
    agent: String,
    model: String,
    task: String,
    plan: String,
    image: String,
    workspace: PathBuf,
}

/// What [`HOST`] says at the end.
#[derive(Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Answer {
    said: String,
    fault: Option<String>,
}

#[derive(Debug)]
struct Outcome {
    answer: Answer,
    changes: Option<Summary>,
}

impl From<BoxRefusal> for Outcome {
    fn from(refusal: BoxRefusal) -> Self {
        Self { answer: Answer { said: String::new(), fault: Some(refusal.cause) }, changes: None }
    }
}

fn started(cause: &str) -> BoxRefusal {
    BoxRefusal::new(BoxFault::StartFailed, BoxStage::Start, cause)
}

/// The folder of one run: its job, which [`HOST`] removes, its records and its answer.
fn prepare(state: &Path, job: &Job) -> Result<PathBuf, BoxRefusal> {
    let root = state.join(FOLDER).join(random()?);
    let write = || -> std::io::Result<()> {
        fs::DirBuilder::new().recursive(true).mode(0o700).create(&root)?;
        let mut file = fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(root.join(JOB))?;
        file.write_all(&serde_json::to_vec(job)?)
    };
    write().map_err(|error| started(&format!("the agent's folder cannot be made: {error}")))?;
    Ok(root)
}

fn answer(root: &Path) -> Answer {
    let read = || -> Result<Answer> {
        let path = root.join(RESULT);
        anyhow::ensure!(fs::metadata(&path)?.len() <= BOX_SHOWN_BYTES_MAX as u64, "too long");
        Ok(serde_json::from_slice(&fs::read(path)?)?)
    };
    read().unwrap_or_else(|_| Answer { said: String::new(), fault: Some("the agent ended without an answer".to_owned()) })
}

impl DockerBox {
    /// Join HOST to the inside end in this box, and wait until HOST ends, STOP or DEADLINE. Nothing of
    /// the agent runs in the box after it.
    fn accompany(&mut self, mut host: Process, deadline: Instant, stop: &Stop) -> Result<Ended, BoxRefusal> {
        self.require_running(BoxFault::Ended, BoxStage::Start)?;
        let failed = |error: std::io::Error| started(&format!("the agent's helper failed: {error}"));
        let mut near = host.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).process_group(0).spawn().map_err(failed)?;
        let (Some(into), Some(out)) = (near.stdin.take(), near.stdout.take()) else {
            end_process(&mut near);
            return Err(started("the agent's helper has no pipes"));
        };
        // As in a box's own commands: it waits in the box, so that a stop asks nothing new of Docker.
        let later = self.arguments(true, "/", ["/bin/sh", "-c", SWEEP_LATER].map(str::to_owned));
        let sweeper = self.cli.command(&later).stdin(Stdio::piped()).stdout(Stdio::null()).stderr(Stdio::null()).spawn().ok();
        let arguments = self.arguments(true, WORK, ["python3", "-I", "-c", INSIDE].map(str::to_owned));
        // The command is dropped here, so that each pipe has one holder on either side.
        let far = self.cli.command(&arguments).stdin(out).stdout(into).stderr(Stdio::null()).spawn();
        let mut far = match far {
            Ok(far) => far,
            Err(error) => {
                end_process(&mut near);
                if let Some(mut sweeper) = sweeper {
                    drop(sweeper.stdin.take());
                    end_process(&mut sweeper);
                }
                return Err(failed(error));
            }
        };
        let ended = wait(&mut near, deadline, stop).map_err(failed);
        end_process(&mut near); // the key's end first: from here on nothing in the box reaches the broker
        end_process(&mut far);
        self.sweep(sweeper, ended.as_ref().map_or(Duration::from_secs(BOX_START_SECONDS), time_to_end))?;
        ended
    }
}

/// The program that [`accompany`](DockerBox::accompany) joins to the box, for the run in ROOT.
fn host(root: &Path) -> Result<Process, BoxRefusal> {
    let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").ok_or_else(|| started("Synth Code's Python is not known"))?;
    let mut host = Process::new(python);
    host.args(["-I", "-m", HOST]).arg(root);
    Ok(host)
}

/// The files of WORKSPACE, when they are still those that the person saw as CONTENTS. These go into the box, and none that comes later.
fn as_seen(workspace: &Path, contents: &str) -> Result<Package, BoxRefusal> {
    let package = Package::of(workspace, None)?;
    if package.digest() == contents {
        Ok(package)
    } else {
        Err(BoxRefusal::new(BoxFault::ChangesDiffer, BoxStage::Prepare, "the files of the project changed after you saw the card. Nothing was started. Ask again"))
    }
}

/// Make the box with PACKAGE, let the agent work in it, keep what it changed and remove the box.
fn perform(state: &Path, run: &str, image: BoxImage, (job, package): (&Job, Package), stop: &Stop, host: impl FnOnce(&Path) -> Result<Process, BoxRefusal>) -> Result<Outcome, BoxRefusal> {
    let boxes = DockerBoxes::find(state)?;
    let request = BoxRequest { contents: BoxContents::Folder(job.workspace.clone()), image };
    let mut open = boxes.with_settings(&request, stop, |settings| boxes.create_with(settings, &settings.arguments(), package, stop))?;
    let root = prepare(state, job)?;
    let deadline = Instant::now() + Duration::from_secs(BOX_AGENT_SECONDS);
    let ended = host(&root).and_then(|host| open.accompany(host, deadline, stop));
    // Also what an agent did that was stopped.
    let kept = open.patch(&Stop::default()).and_then(|patch| Saved::from(patch).keep(state, &key(run)));
    let removed = Box::new(open).destroy();
    drop(fs::remove_file(root.join(JOB)));
    let mut answer = answer(&root);
    match ended {
        Ok(Ended::Exited(_)) => {}
        Ok(Ended::Stopped) => answer.fault = Some("stopped".to_owned()),
        Ok(Ended::TimedOut) => answer.fault = Some(format!("it was not done after {} minutes", BOX_AGENT_SECONDS / 60)),
        Err(refusal) => answer.fault = Some(refusal.cause),
    }
    let changes = match kept {
        Ok(summary) => Some(summary),
        Err(refusal) => {
            answer.fault = Some(format!("its changes could not be kept: {}", refusal.cause));
            None
        }
    };
    if let Err(refusal) = removed {
        eprintln!("outside_agent_box_not_removed: {refusal}");
    }
    Ok(Outcome { answer, changes })
}

#[derive(Serialize)]
struct Start<'a> {
    agent: &'a str,
    model: &'a str,
    package: &'a Path,
}

#[derive(Serialize)]
struct Finish<'a> {
    agent: &'a str,
    said: &'a str,
    fault: Option<&'a str>,
    changes: usize,
}

fn view(db: &Connection, run: &str) -> Result<Option<AgentView>> {
    let row = db
        .query_row("SELECT agent,model,package,state,said,fault,changes FROM outside_agents WHERE run=?", [run], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get::<_, String>(3)?, row.get::<_, Option<String>>(4)?, row.get(5)?, row.get::<_, Option<String>>(6)?))
        })
        .optional()?;
    let Some((agent, model, package, state, said, fault, changes)) = row else { return Ok(None) };
    let (state, fault) = match (state.as_str(), all().contains_key(run)) {
        ("finished", _) => (State::Finished, fault),
        ("working", true) => (State::Working, fault),
        ("working", false) => (State::Failed, Some("Synth Code ended while it worked, and its box with it".to_owned())),
        _ => (State::Failed, fault),
    };
    let changes = changes.map(|text| serde_json::from_str(&text)).transpose().context("outside_agent_changes")?;
    Ok(Some(AgentView { state, agent, model, package, said: said.unwrap_or_default(), fault, changes }))
}

fn refused(cause: &str) -> BoxRefusal {
    BoxRefusal::new(BoxFault::SessionRefused, BoxStage::Prepare, cause)
}

/// Note that JOB begins in RUN inside an existing journal transaction.
fn claim_tx(tx: &Transaction<'_>, run: &str, job: &Job) -> Result<Result<(), BoxRefusal>> {
    let agent = match BoxedAgent::parse(&job.agent) {
        Ok(agent) => agent,
        Err(refusal) => return Ok(Err(refusal)),
    };
    let program = agent.program();
    if !program.refuses_vendor_search()
        || !program.command.first().is_some_and(|bin| bin.starts_with(BOX_PROGRAM_ROOT) || bin.starts_with(IMAGE_PROGRAM_ROOT))
    {
        return Ok(Err(refused("boxed agent contract violated")));
    }
    let open: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM runs WHERE run=?1) AND NOT EXISTS(SELECT 1 FROM endings WHERE run=?1)", [run], |row| row.get(0))?;
    if !open {
        return Ok(Err(refused("this session is over")));
    }
    if lab_package(tx, run)?.is_some() {
        return Ok(Err(refused("this session is for one model alone, with a package that you approved. Start a new session")));
    }
    let package = job.workspace.to_str().context("outside_agent_package_utf8")?;
    tx.execute(
        "INSERT INTO outside_agents(run,agent,model,package,state) VALUES(?1,?2,?3,?4,?5)
         ON CONFLICT(run) DO UPDATE SET agent=?2,model=?3,package=?4,state=?5,said=NULL,fault=NULL,changes=NULL",
        params![run, job.agent, job.model, package, State::Working.as_str()],
    )?;
    append(tx, run, STARTED, "outside_agent_start", Start { agent: &job.agent, model: &job.model, package: &job.workspace })?;
    Ok(Ok(()))
}

/// Note that JOB begins in RUN.
fn claim(db: &mut Connection, run: &str, job: &Job) -> Result<Result<(), BoxRefusal>> {
    let tx = db.transaction()?;
    let claimed = claim_tx(&tx, run, job)?;
    if claimed.is_ok() {
        tx.commit()?;
    }
    Ok(claimed)
}

fn settle(db: &mut Connection, run: &str, agent: &str, outcome: &Outcome) -> Result<()> {
    let tx = db.transaction()?;
    let Outcome { answer, changes } = outcome;
    let state = if answer.fault.is_none() { State::Finished } else { State::Failed };
    let kept = changes.as_ref().map(serde_json::to_string).transpose()?;
    tx.execute("UPDATE outside_agents SET state=?,said=?,fault=?,changes=? WHERE run=?", params![state.as_str(), answer.said, answer.fault, kept, run])?;
    let ended: bool = tx.query_row("SELECT EXISTS(SELECT 1 FROM endings WHERE run=?)", [run], |row| row.get(0))?;
    if !ended {
        let files = changes.as_ref().map_or(0, |kept| kept.files);
        append(&tx, run, FINISHED, "outside_agent_end", Finish { agent, said: &answer.said, fault: answer.fault.as_deref(), changes: files })?;
    }
    Ok(tx.commit()?)
}

fn worker_outcome(delivered: Option<Outcome>, joined: bool) -> Outcome {
    match (delivered, joined) {
        (Some(outcome), true) => outcome,
        _ => Outcome::from(started("outside agent thread ended without a result")),
    }
}

async fn start(journal: &Journal, run: &str, state: PathBuf, (job, package, image): (Job, Package, BoxImage)) -> Result<Result<(), BoxRefusal>> {
    let live = Arc::new(Live::default());
    {
        let mut all = all();
        if all.contains_key(run) {
            return Ok(Err(BoxRefusal::new(BoxFault::Busy, BoxStage::Prepare, "an outside agent works in this session already. Stop it first")));
        }
        all.insert(run.to_owned(), live.clone());
    }
    let leaving = Leaving { run: run.to_owned(), live: live.clone() };
    let of = run.to_owned();
    let (claimed, job) = journal.transact(move |db| Ok((claim(db, &of, &job)?, job))).await?;
    if let Err(refusal) = claimed {
        return Ok(Err(refusal));
    }
    let agent = job.agent.clone();
    let (tell, told) = tokio::sync::oneshot::channel();
    let of = run.to_owned();
    // A thread of its own: the runtime does not wait for it when it exits, and the box ends with the runtime.
    let worker = std::thread::Builder::new().name("outside-agent".to_owned()).spawn(move || {
        let outcome = perform(&state, &of, image, (&job, package), &live.stop, host).unwrap_or_else(Outcome::from);
        drop(tell.send(outcome));
    });
    let worker = match worker {
        Ok(worker) => worker,
        Err(error) => {
            let of = run.to_owned();
            let outcome = Outcome::from(started("outside agent thread could not start"));
            journal
                .transact(move |db| settle(db, &of, &agent, &outcome))
                .await?;
            return Err(error).context("outside_agent_thread");
        }
    };
    let (journal, of) = (journal.clone(), run.to_owned());
    tokio::spawn(async move {
        let delivered = told.await;
        // The worker has returned its result or dropped the sender while unwinding.
        let joined = tokio::task::spawn_blocking(move || worker.join().is_ok()).await;
        let outcome = worker_outcome(delivered.ok(), matches!(joined, Ok(true)));
        // It leaves the list after its end is noted, so no client sees a gap.
        if let Err(error) = journal.transact(move |db| settle(db, &of, &agent, &outcome)).await {
            eprintln!("outside_agent_not_settled: {error:#}");
        }
        drop(leaving);
    });
    Ok(Ok(()))
}

/// Answer the person's step with an outside agent; `None` is another command.
pub(crate) async fn person(journal: &Journal, run: &str, command: &Command) -> Result<Option<CommandReply>> {
    let Command::BoxAgent(step) = command else { return Ok(None) };
    let of = run.to_owned();
    let (state, workspace, seen) = journal
        .transact(move |db| {
            let workspace: String = db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))?;
            Ok((crate::research_actions::state_directory(db)?, PathBuf::from(workspace), view(db, &of)?))
        })
        .await?;
    // Only what the last agent left: the folder of one that kept nothing can still hold older changes.
    let folder = seen.as_ref().filter(|seen| seen.changes.is_some())
        .map(|seen| Folder { path: PathBuf::from(&seen.package), stand_ins: Vec::new(), protected: Vec::new(), check: None });
    let none = || refused("no outside agent left changes in this session");
    let place = key(run);
    let reply = match step {
        AgentStep::Start { agent, model, task, plan, contents, image } => {
            let started = match BoxedAgent::parse(agent) {
                Err(refusal) => Err(refusal),
                Ok(_) => {
                    let named = workspace.canonicalize().map_err(|error| refused(&format!("the project folder cannot be read: {error}")));
                    let contents = contents.clone();
                    let requested_image = image.clone();
                    let looked = tokio::task::spawn_blocking(move || -> Result<_, BoxRefusal> {
                        let workspace = named?;
                        let package = as_seen(&workspace, &contents)?;
                        let resolved_image = match requested_image.as_deref() {
                            Some(digest) => BoxImage::parse(digest)?,
                            None => BoxImage::own(default_image()?)?,
                        };
                        Ok((workspace, package, resolved_image))
                    }).await.context("outside_agent_files_task")?;
                    match looked {
                        Ok((workspace, package, resolved_image)) => {
                            let image_str = resolved_image.as_str().to_owned();
                            let job = Job { agent: agent.clone(), model: model.clone(), task: task.clone(), plan: plan.clone(), image: image_str, workspace };
                            start(journal, run, state, (job, package, resolved_image)).await?
                        }
                        Err(refusal) => Err(refusal),
                    }
                }
            };
            CommandReply::encoded(&Reply::from(started.map(|()| Nothing {})))?
        }
        AgentStep::State => CommandReply::encoded(&Reply::Done(Seen { agent: seen }))?,
        AgentStep::Stop => {
            let of = run.to_owned();
            tokio::task::spawn_blocking(move || end(&of)).await.context("outside_agent_stop_task")?;
            CommandReply::encoded(&Reply::Done(Nothing {}))?
        }
        AgentStep::Changes | AgentStep::Change { .. } if folder.is_none() => CommandReply::encoded(&Reply::<Nothing>::from(Err(none())))?,
        AgentStep::Changes => copy_back::person(journal, &place, &Command::BoxChanges, state, folder).await?,
        AgentStep::Change { path } => copy_back::person(journal, &place, &Command::BoxChange { path: path.clone() }, state, folder).await?,
        AgentStep::CopyBack { shown } => {
            let shown = shown.clone();
            let copied = tokio::task::spawn_blocking(move || copy_back::copy(&state, &place, folder.ok_or_else(none)?, &shown))
            .await
            .context("outside_agent_copy_task")?;
            let of = run.to_owned();
            let reply = match copied {
                Ok((copied, summary)) => journal.transact(move |db| {
                    let tx = db.transaction()?;
                    tx.execute("UPDATE outside_agents SET changes=? WHERE run=?", params![serde_json::to_string(&summary)?, of])?;
                    append(&tx, &of, COPIED_BACK, "outside_agent_copy_back", &copied)?;
                    tx.commit()?;
                    Ok(Reply::Done(copied))
                }).await?,
                Err(refusal) => Reply::Refused(refusal.into()),
            };
            CommandReply::encoded(&reply)?
        }
    };
    Ok(Some(reply))
}

#[path = "core_tools.rs"]
pub(crate) mod core_tools;

#[cfg(test)]
#[path = "agent_run_tests.rs"]
mod tests;

#[cfg(test)]
#[test]
fn lost_worker_settles_as_a_failure() -> Result<()> {
    let mut db = Connection::open_in_memory()?;
    db.execute_batch(SCHEMA)?;
    db.execute_batch("CREATE TABLE endings(run TEXT); INSERT INTO endings VALUES('run');
        INSERT INTO outside_agents(run,agent,model,package,state) VALUES('run','local','m','p','working');")?;
    let success = || Outcome { answer: Answer { said: String::new(), fault: None }, changes: None };
    assert!(worker_outcome(Some(success()), true).answer.fault.is_none());
    assert!(worker_outcome(Some(success()), false).answer.fault.is_some());
    let failed = worker_outcome(None, true);
    settle(&mut db, "run", "local", &failed)?;
    let state: String = db.query_row("SELECT state FROM outside_agents", [], |row| row.get(0))?;
    assert_eq!(state, State::Failed.as_str());
    Ok(())
}
