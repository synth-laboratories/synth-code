//! A session that runs in a box: which box it has, who may start one, and when it ends.
//!
//! Actor: the person, in their own client. Operation: start a box for a session that said nothing
//! yet. Resource: a copy of the project folder, or of a folder in it. Authority: the person's yes to
//! the plan; no agent tool and no MCP client reaches [`crate::protocol::Command::BoxStart`].
//!
//! The row of a session is written before the box is made and is never removed. From then on
//! [`boxed`] is true, and the session's tools are those of [`super::tools`] alone, also when the
//! box was not made, or is gone: there is no way back to the Mac's own tools in such a session.
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError, TryLockError},
};

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use super::{
    AgentBox, BoxBackend, BoxFault, BoxImage, BoxContents, BoxRefusal, BoxRequest, BoxStage, Stop, approved::{Approved, Lab}, docker::DockerBoxes, package::{LeftOut, Package},
    saved::{Saved, Shelf, Summary},
};
use crate::{
    effect_refusal::EffectRefusal,
    journal::append_explicit,
    journal_actor::Journal,
    session_label::Held,
    protocol::Command,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    step_loop::StepJournal,
    turn_conversation::forked,
};

pub(crate) const STARTED: &str = "box.started";
pub(crate) const COPIED_BACK: &str = "box.copied_back";

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS boxed_sessions(
    run TEXT PRIMARY KEY,
    package TEXT NOT NULL,
    image TEXT NOT NULL,
    state TEXT NOT NULL,
    name TEXT,
    left_out TEXT,
    fault TEXT,
    changes TEXT,
    -- The digest of a package that the person approved file by file, and what the session keeps of it.
    approved TEXT,
    lab TEXT
);
CREATE TABLE IF NOT EXISTS boxed_calls(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    request TEXT NOT NULL,
    PRIMARY KEY(run,turn,step,call_id)
);";

/// Additive: a journal of an earlier build has the table without the last two columns, and no session in it had either.
pub(crate) fn migrate(tx: &Transaction<'_>) -> Result<()> {
    for (column, alter) in [
        ("approved", "ALTER TABLE boxed_sessions ADD COLUMN approved TEXT"),
        ("lab", "ALTER TABLE boxed_sessions ADD COLUMN lab TEXT"),
    ] {
        let present: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('boxed_sessions') WHERE name=?1)", [column], |row| row.get(0),
        )?;
        if !present {
            tx.execute_batch(alter)?;
        }
    }
    Ok(())
}

/// What Core reads once per turn of a boxed session, in place of the Mac's own project text.
pub(crate) const INSTRUCTIONS: &str = "You are a Synth Code agent. This session runs in a box: a closed \
container with its own copy of the user's folder. Your box_ tools work there and nowhere else. The box has no \
network, no keys and no other files of the user's computer, so do not try to download or install anything. Files \
that hold credentials and the .git folder were left out. If the folder has an AGENTS.md, read it first. \
The user sees your changes as one patch and decides whether it is copied to their computer, so leave the folder in \
the state you want them to get. When the work is done, reply with a short summary.";

/// The image that a box gets when the session names none.
#[derive(Debug, Deserialize)]
pub(super) struct DefaultImage {
    pub(super) name: String,
    pub(super) repository: String,
    pub(super) digest: String,
    pub(super) download_megabytes: u64,
}

pub(super) fn default_image() -> Result<&'static DefaultImage, BoxRefusal> {
    static IMAGE: OnceLock<Result<DefaultImage, String>> = OnceLock::new();
    IMAGE
        .get_or_init(|| serde_json::from_str(include_str!("../../schema/box_image.json")).map_err(|error| error.to_string()))
        .as_ref()
        .map_err(|error| BoxRefusal::new(BoxFault::ImageMissing, BoxStage::Prepare, &format!("schema/box_image.json: {error}")))
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum State {
    Starting,
    Running,
    /// It was not made. The session has no tools.
    Failed,
    /// It is gone, and what was in it. The last changes were kept.
    Ended,
}

impl State {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Starting => "starting",
            Self::Running => "running",
            Self::Failed => "failed",
            Self::Ended => "ended",
        }
    }
}

/// The box of a session, as every client shows it.
#[derive(Debug, Serialize)]
pub(crate) struct BoxView {
    state: State,
    package: String,
    image: String,
    /// The digest of the package, when the person approved it file by file.
    approved: Option<String>,
    left_out: Vec<LeftOutRow>,
    /// Why it was not made.
    fault: Option<String>,
    /// What would be copied back. It came out of a box and is not trusted.
    changes: Option<Summary>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub(super) struct LeftOutRow {
    pub(super) path: String,
    pub(super) why: String,
}

impl From<&LeftOut> for LeftOutRow {
    fn from(left: &LeftOut) -> Self {
        Self { path: left.path.clone(), why: left.why.to_owned() }
    }
}

/// Whether RUN is a session in a box, whatever became of the box.
pub(crate) fn boxed(db: &Connection, run: &str) -> Result<bool> {
    Ok(db.prepare_cached("SELECT EXISTS(SELECT 1 FROM boxed_sessions WHERE run=?)")?.query_row([run], |row| row.get(0))?)
}

/// The digest of the package that RUN was made from. Each request to a model names it (`lab_session.py`).
pub(crate) fn lab_package(db: &Connection, run: &str) -> Result<Option<String>> {
    Ok(db.query_row("SELECT approved FROM boxed_sessions WHERE run=?", [run], |row| row.get(0)).optional()?.flatten())
}

fn lab(db: &Connection, run: &str) -> Result<Option<Lab>> {
    let kept: Option<Option<String>> = db.query_row("SELECT lab FROM boxed_sessions WHERE run=?", [run], |row| row.get(0)).optional()?;
    kept.flatten().map(|kept| serde_json::from_str(&kept).context("agent_box_lab")).transpose()
}

/// What Core reads first in a session that runs in a box; None in every other session.
pub(crate) fn instructions(db: &Connection, run: &str) -> Result<Option<String>> {
    if !boxed(db, run)? {
        return Ok(None);
    }
    Ok(Some(lab(db, run)?.map_or_else(|| INSTRUCTIONS.to_owned(), |lab| lab.instructions)))
}

/// What the box of RUN got a copy of. None before a box is made.
pub(super) fn contents(db: &Connection, run: &str) -> Result<Option<Held>> {
    let (package, left_out): (String, Option<String>) =
        db.query_row("SELECT package,left_out FROM boxed_sessions WHERE run=?", [run], |row| Ok((row.get(0)?, row.get(1)?)))?;
    let Some(left_out) = left_out else { return Ok(None) };
    let rows: Vec<LeftOutRow> = serde_json::from_str(&left_out).context("agent_box_left_out")?;
    let package = PathBuf::from(package);
    Ok(Some(match lab(db, run)? {
        Some(lab) => Held::Files(lab.sources.iter().map(|source| package.join(source)).collect()),
        None => Held::Folder { package, left_out: rows.into_iter().map(|row| row.path).collect() },
    }))
}

pub(crate) fn view(db: &Connection, run: &str) -> Result<Option<BoxView>> {
    let row = db
        .query_row("SELECT package,image,state,left_out,fault,changes,approved FROM boxed_sessions WHERE run=?", [run], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?, row.get::<_, Option<String>>(3)?, row.get(4)?, row.get::<_, Option<String>>(5)?, row.get(6)?))
        })
        .optional()?;
    let Some((package, image, state, left_out, fault, changes, approved)) = row else { return Ok(None) };
    let state = match (state.as_str(), live(run).is_some()) {
        ("failed", _) => State::Failed,
        ("starting", true) => State::Starting,
        ("running", true) => State::Running,
        _ => State::Ended,
    };
    Ok(Some(BoxView {
        state,
        package,
        image,
        approved,
        left_out: left_out.map_or_else(|| Ok(Vec::new()), |text| serde_json::from_str(&text)).context("agent_box_left_out")?,
        fault,
        changes: changes.map(|text| serde_json::from_str(&text)).transpose().context("agent_box_changes")?,
    }))
}

/// What the box of RUN gives back now, for the clients.
pub(super) fn note_changes(tx: &Transaction<'_>, run: &str, changes: &Summary) -> Result<()> {
    tx.execute("UPDATE boxed_sessions SET changes=? WHERE run=?", params![serde_json::to_string(changes)?, run])?;
    Ok(())
}

/// The box of one session, held by this process alone.
#[derive(Default)]
pub(super) struct Live {
    open: Mutex<Option<Box<dyn AgentBox>>>,
    now: Mutex<Now>,
}

#[derive(Default)]
struct Now {
    ending: bool,
    stop: Stop,
}

/// A thread that panicked left the value as it was; every use looks at the box again.
fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

fn all() -> MutexGuard<'static, BTreeMap<String, Arc<Live>>> {
    static LIVE: Mutex<BTreeMap<String, Arc<Live>>> = Mutex::new(BTreeMap::new());
    lock(&LIVE)
}

fn live(run: &str) -> Option<Arc<Live>> {
    all().get(run).cloned()
}

fn gone(stage: BoxStage) -> BoxRefusal {
    BoxRefusal::new(
        BoxFault::Ended,
        stage,
        "this session's box is gone. The last changes were kept; the user can see them with /box and start a new box there. Nothing runs outside a box in this session",
    )
}

impl Live {
    /// Take the next thing to do. Its [`Stop`] ends it when the session ends.
    fn begin(&self, stop: &Stop) -> Result<(), BoxRefusal> {
        let mut now = lock(&self.now);
        if now.ending {
            return Err(gone(BoxStage::Command));
        }
        now.stop = stop.clone();
        Ok(())
    }

    fn end(&self) -> Result<(), BoxRefusal> {
        {
            let mut now = lock(&self.now);
            now.ending = true;
            now.stop.stop();
        }
        lock(&self.open).take().map_or(Ok(()), AgentBox::destroy)
    }
}

/// Do WORK in the box of RUN. It blocks until the box is free and WORK is done.
pub(super) fn with_box<R>(run: &str, stop: &Stop, work: impl FnOnce(&mut dyn AgentBox) -> Result<R, BoxRefusal>) -> Result<R, BoxRefusal> {
    let live = live(run).ok_or_else(|| gone(BoxStage::Command))?;
    let mut open = lock(&live.open);
    live.begin(stop)?;
    let held = open.as_mut().ok_or_else(|| gone(BoxStage::Command))?;
    let done = work(held.as_mut());
    if done.as_ref().is_err_and(|refusal| refusal.fault == BoxFault::Ended) {
        *open = None;
        drop(open);
        all().remove(run);
    }
    done
}

/// Do WORK with the box of RUN when nothing runs in it, or with `None` when it has no box now.
pub(super) fn when_quiet<R>(run: &str, work: impl FnOnce(Option<&mut dyn AgentBox>) -> Result<R, BoxRefusal>) -> Result<R, BoxRefusal> {
    let Some(live) = live(run) else { return work(None) };
    let mut open = match live.open.try_lock() {
        Ok(open) => open,
        Err(TryLockError::Poisoned(poisoned)) => poisoned.into_inner(),
        Err(TryLockError::WouldBlock) => {
            return Err(BoxRefusal::new(BoxFault::Busy, BoxStage::Files, "something runs in the box now. Copy the changes when it is done"));
        }
    };
    match open.as_mut() {
        Some(held) => work(Some(held.as_mut())),
        None => work(None),
    }
}

/// End the box of RUN and all that runs in it. The changes were kept after each call.
pub(crate) fn end(run: &str) -> Result<(), BoxRefusal> {
    let held = all().remove(run);
    super::copy_back::check::end(run);
    held.map_or(Ok(()), |live| live.end())
}

/// What a person's `box_*` command gives back. A refusal is an answer, with its cause.
#[derive(Serialize)]
#[serde(tag = "result", rename_all = "snake_case")]
pub(super) enum Reply<T> {
    Done(T),
    Refused(EffectRefusal),
}

impl<T> From<Result<T, BoxRefusal>> for Reply<T> {
    fn from(result: Result<T, BoxRefusal>) -> Self {
        match result {
            Ok(done) => Self::Done(done),
            Err(refusal) => Self::Refused(refusal.into()),
        }
    }
}

/// What the person says yes to.
#[derive(Serialize)]
struct Plan {
    package: PathBuf,
    files: usize,
    bytes: u64,
    left_out: Vec<LeftOutRow>,
    /// Names exactly these files as they stand: a start with it takes no others (`agent_run.rs`).
    contents: String,
    /// The approved package, and the model and companies that it is for.
    approved: Option<String>,
    model: Option<String>,
    image: String,
    /// The image is not on this computer: its name and size, for the question whether to download it.
    missing: Option<Missing>,
}

#[derive(Serialize)]
struct Missing {
    name: String,
    /// Known for Synth Code's own image alone.
    download_megabytes: Option<u64>,
}

/// The image with DIGEST, which a session has already.
pub(super) fn image_named(digest: &str) -> Result<BoxImage, BoxRefusal> {
    let own = default_image()?;
    if own.digest == digest { BoxImage::own(own) } else { BoxImage::parse(digest) }
}

/// The names in a request to start a box.
struct Wanted {
    folder: Option<String>,
    image: Option<String>,
    approved: Option<String>,
}

/// What goes in, by its full path and, for an approved package, its files.
struct Contents {
    package: PathBuf,
    approved: Option<Approved>,
}

impl Wanted {
    fn image(&self) -> Result<BoxImage, BoxRefusal> {
        self.image.as_deref().map_or_else(|| BoxImage::own(default_image()?), BoxImage::parse)
    }

    fn contents(&self, workspace: &Path) -> Result<Contents, BoxRefusal> {
        let package = self.package(workspace)?;
        let approved = match &self.approved {
            Some(_) if self.folder.is_some() => {
                return Err(BoxRefusal::new(BoxFault::PackageRefused, BoxStage::Prepare, "name a folder or an approved package, not both"));
            }
            Some(code) => Some(Approved::read(code, &package)?),
            None => None,
        };
        Ok(Contents { package, approved })
    }

    /// The project folder WORKSPACE, or a folder in it: the project's own rules then hold for all that goes in.
    fn package(&self, workspace: &Path) -> Result<PathBuf, BoxRefusal> {
        let refused = |cause: String| BoxRefusal::new(BoxFault::PackageRefused, BoxStage::Prepare, &cause);
        let root = workspace.canonicalize().map_err(|error| refused(format!("the project folder cannot be read: {error}")))?;
        let named = root.join(self.folder.as_deref().unwrap_or("."));
        let folder = named.canonicalize().map_err(|error| refused(format!("{} cannot be read: {error}", named.display())))?;
        if !folder.starts_with(&root) {
            return Err(refused(format!("{} is not in this project. Open Synth Code in that folder and start the box there", folder.display())));
        }
        Ok(folder)
    }
}

fn plan(state: &Path, workspace: &Path, wanted: &Wanted) -> Result<Plan, BoxRefusal> {
    let image = wanted.image()?;
    let Contents { package, approved } = wanted.contents(workspace)?;
    let listed = Package::of(&package, approved.as_ref().map(|approved| approved.files.as_slice()))?;
    let missing = match DockerBoxes::find(state)?.image(&image, &Stop::default()) {
        Ok(_) => None,
        Err(refusal) if refusal.fault == BoxFault::ImageMissing => Some(match wanted.image {
            Some(_) => Missing { name: image.as_str().to_owned(), download_megabytes: None },
            None => default_image().map(|own| Missing { name: own.name.clone(), download_megabytes: Some(own.download_megabytes) })?,
        }),
        Err(refusal) => return Err(refusal),
    };
    let (files, bytes) = listed.size();
    let (approved, model) = approved.map(|approved| (approved.digest, approved.model)).unzip();
    Ok(Plan { package, approved, model, files, bytes, contents: listed.digest(), left_out: listed.left_out.iter().map(LeftOutRow::from).collect(), image: image.as_str().to_owned(), missing })
}

fn fact<'a>(run: &'a str, operation: &'static str) -> FactMetadata<'a> {
    FactMetadata { actor: ActorRef::Owner, cause: CauseRef::System(operation), subject: SubjectId::Run(run), turn: None, kind_version: 1 }
}

pub(super) fn append(tx: &Transaction<'_>, run: &str, kind: &'static str, operation: &'static str, payload: impl Serialize) -> Result<()> {
    let last: i64 = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [run], |row| row.get(0))?;
    append_explicit(tx, run, kind, last, payload, fact(run, operation))?;
    Ok(())
}

struct Claim {
    package: String,
    image: String,
    approved: Option<(String, Lab)>,
}

/// Make RUN a session in a box, if it may be one. Its own tools are off from this commit on.
fn claim(db: &mut Connection, run: &str, Claim { package, image, approved }: &Claim) -> Result<Result<(), BoxRefusal>> {
    let refused = |cause: &str| Ok(Err(BoxRefusal::new(BoxFault::SessionRefused, BoxStage::Prepare, cause)));
    let tx = db.transaction()?;
    let (exists, ended, spoke): (bool, bool, bool) = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM runs WHERE run=?1),EXISTS(SELECT 1 FROM endings WHERE run=?1),
           EXISTS(SELECT 1 FROM turns WHERE run=?1) OR EXISTS(SELECT 1 FROM events WHERE run=?1 AND kind IN (?2,?3))",
        params![run, forked::CARRIED, forked::FORKED],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    if !exists || ended {
        return refused("this session is over");
    }
    // What was read from the Mac before is part of the conversation.
    if spoke && !boxed(&tx, run)? {
        return refused("this session has already worked outside a box. Start a new session and give /box first");
    }
    let (digest, lab) = approved.as_ref().map(|(digest, lab)| (digest, lab)).unzip();
    // The conversation belongs to the lab of the first package, and the yes was for that package alone.
    let before: Option<Option<String>> = tx.query_row("SELECT approved FROM boxed_sessions WHERE run=?", [run], |row| row.get(0)).optional()?;
    if before.is_some_and(|before| before.as_ref() != digest) {
        return refused("this session began with another package. Start a new session for this one");
    }
    if crate::profiles::load_active(&tx, run)?.1.subagents_enabled() {
        return refused("subagents and side agents are on, and they would work outside the box. Start a session without them");
    }
    if live(run).is_some() {
        return refused("this session has a box already");
    }
    tx.execute(
        "INSERT INTO boxed_sessions(run,package,image,state,approved,lab) VALUES(?1,?2,?3,?4,?5,?6)
         ON CONFLICT(run) DO UPDATE SET package=?2,image=?3,state=?4,name=NULL,left_out=NULL,fault=NULL",
        params![run, package, image, State::Starting.as_str(), digest, lab.map(serde_json::to_string).transpose()?],
    )?;
    tx.commit()?;
    Ok(Ok(()))
}

#[derive(Serialize)]
struct Started<'a> {
    package: &'a Path,
    image: &'a str,
    approved: Option<&'a str>,
    left_out: &'a [LeftOutRow],
}

/// Keep the approved files as they are now, for the check of what comes back.
fn keep_package(state: &Path, run: &str, contents: &BoxContents) -> Result<(), BoxRefusal> {
    let changes = Package::of_contents(contents)?.read()
        .map_err(|error| BoxRefusal::new(BoxFault::PackageRefused, BoxStage::Prepare, &error.to_string()))?;
    Saved { changes, refused: Vec::new() }.keep_on(Shelf::Package, state, run)?;
    Saved::default().keep_on(Shelf::Copied, state, run)?;
    Ok(())
}

async fn start(journal: &Journal, run: String, state: PathBuf, workspace: PathBuf, wanted: Wanted) -> Result<Reply<BoxView>> {
    let named = wanted.image().and_then(|image| Ok((wanted.contents(&workspace)?, image)));
    let (Contents { package, approved }, image) = match named {
        Ok(named) => named,
        Err(refusal) => return Ok(Reply::Refused(refusal.into())),
    };
    let text = package.to_str().context("agent_box_package_utf8")?.to_owned();
    let digest = approved.as_ref().map(|approved| approved.digest.clone());
    let claimed = Claim {
        package: text,
        image: image.as_str().to_owned(),
        approved: approved.as_ref().map(|approved| (approved.digest.clone(), approved.lab.clone())),
    };
    let claimed_run = run.clone();
    if let Err(refusal) = journal.transact(move |db| claim(db, &claimed_run, &claimed)).await? {
        return Ok(Reply::Refused(refusal.into()));
    }
    let making = Arc::new(Live::default());
    all().insert(run.clone(), making.clone());
    let checked = approved.as_ref().is_some_and(|approved| approved.lab.check.is_some());
    let contents = match approved {
        Some(approved) => BoxContents::Exact(package.clone(), approved.files),
        None => BoxContents::Folder(package.clone()),
    };
    let request = BoxRequest { contents, image: image.clone() };
    let kept_for = run.clone();
    // A tool call that comes now waits for this lock.
    let made = tokio::task::spawn_blocking(move || {
        let mut open = lock(&making.open);
        let stop = Stop::default();
        making.begin(&stop)?;
        if checked {
            keep_package(&state, &kept_for, &request.contents)?;
        }
        let held = DockerBoxes::find(&state)?.create(&request, &stop)?;
        let facts = (held.name().to_owned(), held.left_out().iter().map(LeftOutRow::from).collect::<Vec<_>>());
        *open = Some(held);
        Ok::<_, BoxRefusal>(facts)
    })
    .await
    .context("agent_box_start_task")?;
    if made.is_err() {
        all().remove(&run);
    }
    let of = run.clone();
    let settled = journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let ended: bool = tx.query_row("SELECT EXISTS(SELECT 1 FROM endings WHERE run=?)", [&of], |row| row.get(0))?;
            let reply = match made {
                Ok((name, left_out)) => {
                    tx.execute(
                        "UPDATE boxed_sessions SET state=?,name=?,left_out=? WHERE run=?",
                        params![State::Running.as_str(), name, serde_json::to_string(&left_out)?, of],
                    )?;
                    if !ended {
                        append(&tx, &of, STARTED, "box_start", Started { package: &package, image: image.as_str(), approved: digest.as_deref(), left_out: &left_out })?;
                    }
                    Ok(view(&tx, &of)?.context("agent_box_row")?)
                }
                Err(refusal) => {
                    tx.execute("UPDATE boxed_sessions SET state=?,fault=? WHERE run=?", params![State::Failed.as_str(), refusal.to_string(), of])?;
                    Err(refusal)
                }
            };
            tx.commit()?;
            Ok((reply, ended))
        })
        .await;
    if !matches!(settled, Ok((_, false))) {
        tokio::task::spawn_blocking(move || end(&run)).await.context("agent_box_end_task")??;
    }
    Ok(settled?.0.into())
}

/// Answer a `box_*` command of the person; `None` is another command. Docker works outside the journal.
pub(crate) async fn person(journal: &Journal, run: &str, command: &Command) -> Result<Option<crate::journal_reply::CommandReply>> {
    use crate::journal_reply::CommandReply;
    if !matches!(command, Command::BoxPlan { .. } | Command::BoxStart { .. } | Command::BoxChanges | Command::BoxChange { .. } | Command::BoxCheck { .. } | Command::BoxCopyBack { .. }) {
        return Ok(None);
    }
    let of = run.to_owned();
    let (state, workspace, folder) = journal
        .transact(move |db| {
            let workspace: String = db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))?;
            let made: Option<(String, String)> =
                db.query_row("SELECT package,image FROM boxed_sessions WHERE run=?", [&of], |row| Ok((row.get(0)?, row.get(1)?))).optional()?;
            let Lab { stand_ins, protected, check, digests, .. } = lab(db, &of)?.unwrap_or_default();
            let folder = made.map(|(package, image)| super::copy_back::Folder {
                path: PathBuf::from(package),
                stand_ins,
                protected,
                check: check.map(|argv| super::copy_back::check::Check { argv, digests, image }),
            });
            Ok((crate::research_actions::state_directory(db)?, PathBuf::from(workspace), folder))
        })
        .await?;
    let reply = match command {
        Command::BoxPlan { folder, image, approved } => {
            let wanted = Wanted { folder: folder.clone(), image: image.clone(), approved: approved.clone() };
            let planned = tokio::task::spawn_blocking(move || plan(&state, &workspace, &wanted)).await.context("agent_box_plan_task")?;
            CommandReply::encoded(&Reply::from(planned))?
        }
        Command::BoxStart { folder, image, approved } => {
            let wanted = Wanted { folder: folder.clone(), image: image.clone(), approved: approved.clone() };
            CommandReply::encoded(&start(journal, run.to_owned(), state, workspace, wanted).await?)?
        }
        _ => super::copy_back::person(journal, run, command, state, folder).await?,
    };
    Ok(Some(reply))
}

#[cfg(test)]
#[path = "session_tests.rs"]
mod tests;
