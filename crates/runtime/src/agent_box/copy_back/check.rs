//! The check command of an approved package, run on what the box gave back.
//!
//! Actor: the person, who read the command on the package's card. Operation: run it once for each
//! set of changes. Resource: a new box, which gets the approved files as they were when the session
//! began and the changes that a yes would copy, and nothing of the box they came from. Authority:
//! none; it decides nothing. The person sees what the command said and may copy after any answer.
//!
//! The changes take part in the run, so what the command says is no more trusted than they are.
use std::{
    collections::BTreeMap,
    sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError},
    thread,
    time::Duration,
};

use engine_core::limits::{BOX_CHECK_SECONDS, BOX_CHECK_WAIT_SECONDS};

use super::{
    super::{
        BoxBackend as _, BoxCommand, BoxContents, BoxEnding, BoxRequest, BoxRun, Capture, Stop, docker::DockerBoxes, package::HeldFile,
        saved::Shelf, session::image_named,
    },
    *,
};

/// Of each output, for the card.
const SHOWN_LINES: usize = 20;
const SHOWN_CHARS: usize = 4_000;
/// What a shell and Docker answer for a program that is not there or does not start.
const NO_PROGRAM: [i32; 2] = [126, 127];

pub(in crate::agent_box) struct Check {
    pub(in crate::agent_box) argv: Vec<String>,
    /// The SHA-256 of each approved file, by its name in the box.
    pub(in crate::agent_box) digests: BTreeMap<String, String>,
    pub(in crate::agent_box) image: String,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum State {
    /// The package names no command.
    None,
    Running,
    /// The command ended; `code` is its own answer.
    Ended,
    CouldNotRun,
}

/// What the card says first. The two outputs are untrusted text.
#[derive(Clone, Debug, Serialize)]
pub(super) struct Checked {
    pub(super) state: State,
    pub(super) command: Vec<String>,
    pub(super) code: Option<i32>,
    pub(super) why: Option<String>,
    pub(super) output: String,
    pub(super) errors: String,
}

impl Checked {
    fn new(state: State, command: &[String]) -> Self {
        Self { state, command: command.to_vec(), code: None, why: None, output: String::new(), errors: String::new() }
    }

    fn could_not_run(command: &[String], why: &str) -> Self {
        Self { why: Some(bounded_cause(why)), ..Self::new(State::CouldNotRun, command) }
    }

    pub(super) fn of(command: &[String], run: &BoxRun) -> Self {
        let said = match run.ending {
            BoxEnding::Exited { code } if NO_PROGRAM.contains(&code) => Self::could_not_run(command, "the program did not start"),
            BoxEnding::Exited { code } => Self { code: Some(code), ..Self::new(State::Ended, command) },
            BoxEnding::TimedOut => Self::could_not_run(command, &format!("it did not end in {BOX_CHECK_SECONDS} seconds")),
            BoxEnding::Stopped => Self::could_not_run(command, "it was stopped"),
        };
        Self { output: last(&run.stdout), errors: last(&run.stderr), ..said }
    }
}

/// The last lines of OUTPUT.
fn last(output: &Capture) -> String {
    let text = String::from_utf8_lossy(if output.end.is_empty() { &output.bytes } else { &output.end }).into_owned();
    let lines: Vec<&str> = text.lines().collect();
    let shown = lines[lines.len().saturating_sub(SHOWN_LINES)..].join("\n");
    shown.chars().skip(shown.chars().count().saturating_sub(SHOWN_CHARS)).collect()
}

/// One run of the command, for the changes that OF names.
struct Job {
    of: String,
    stop: Stop,
    done: Mutex<Option<Result<Checked, BoxRefusal>>>,
    ended: Condvar,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

fn jobs() -> MutexGuard<'static, BTreeMap<String, Arc<Job>>> {
    static JOBS: Mutex<BTreeMap<String, Arc<Job>>> = Mutex::new(BTreeMap::new());
    lock(&JOBS)
}

/// End the check of RUN, and its box with it.
pub(in crate::agent_box) fn end(run: &str) {
    if let Some(job) = jobs().remove(run) {
        job.stop.stop();
    }
}

/// The approved files with COPIED and then CHANGES over them. A name in FIXED keeps its approved file.
pub(super) fn contents(check: &Check, approved: Saved, copied: Option<Saved>, changes: Vec<PatchEntry>, fixed: &[String]) -> Result<BTreeMap<BoxPath, HeldFile>, BoxRefusal> {
    let mut files = BTreeMap::new();
    for PatchEntry { path, change } in approved.changes {
        let Change::Added { bytes, executable } = change else { return Err(not_kept()) };
        if check.digests.get(path.as_str()) != Some(&format!("{:x}", Sha256::digest(&bytes))) {
            return Err(not_kept());
        }
        files.insert(path, HeldFile { bytes, executable });
    }
    if files.len() != check.digests.len() {
        return Err(not_kept());
    }
    for layer in [copied.map_or_else(Vec::new, |copied| copied.changes), changes] {
        let (gone, written): (Vec<_>, Vec<_>) = layer
            .into_iter()
            .filter(|entry| !fixed.iter().any(|name| name.to_lowercase() == entry.path.as_str().to_lowercase()))
            .partition(|entry| matches!(entry.change, Change::Deleted { .. }));
        for entry in gone {
            files.remove(&entry.path);
        }
        for PatchEntry { path, change } in written {
            if let Change::Added { bytes, executable } | Change::Changed { bytes, executable, .. } = change {
                files.insert(path, HeldFile { bytes, executable });
            }
        }
    }
    Ok(files)
}

fn not_kept() -> BoxRefusal {
    refused(BoxFault::NotCopied, "the approved files of this session are not kept as they were, so nothing can be checked against them")
}

fn work(state: &Path, run: &str, check: &Check, changes: Vec<PatchEntry>, fixed: &[String], stop: &Stop) -> Result<Checked, BoxRefusal> {
    let approved = Saved::load_from(Shelf::Package, state, run)?.ok_or_else(not_kept)?;
    let files = contents(check, approved, Saved::load_from(Shelf::Copied, state, run)?, changes, fixed)?;
    let request = BoxRequest { contents: BoxContents::Held(files), image: image_named(&check.image)? };
    let mut open = DockerBoxes::find(state)?.create(&request, stop)?;
    let command = BoxCommand { argv: check.argv.clone(), cwd: None, timeout: Duration::from_secs(BOX_CHECK_SECONDS) };
    Ok(Checked::of(&check.argv, &open.run(&command, stop)?))
}

/// What the check says of the changes that the person saw as SHOWN. It starts it when it has not run
/// on them yet, and gives [`State::Running`] when it takes longer than a person waits for a card.
pub(super) fn ask(state: &Path, run: &str, mut folder: Folder, shown: &str) -> Result<Checked, BoxRefusal> {
    let Some(check) = folder.check.take() else { return Ok(Checked::new(State::None, &[])) };
    let fixed = [folder.stand_ins.as_slice(), &folder.protected].concat();
    let saved = load(state, run)?;
    let seen = look(&Target::open(folder)?, &saved)?;
    if seen.shown != shown {
        return Err(refused(BoxFault::ChangesDiffer, "the changes or the folder are not what you saw. Look again"));
    }
    let argv = check.argv.clone();
    let mut all = jobs();
    let job = match all.get(run) {
        Some(job) if job.of == shown => job.clone(),
        old => {
            if let Some(old) = old {
                old.stop.stop();
            }
            let job = Arc::new(Job { of: shown.to_owned(), stop: Stop::default(), done: Mutex::default(), ended: Condvar::new() });
            all.insert(run.to_owned(), job.clone());
            let changes = saved.changes.into_iter().zip(seen.changes).filter(|(_, row)| !matches!(row.fit, Fit::Blocked { .. })).map(|(entry, _)| entry).collect();
            let (state, run, started) = (state.to_owned(), run.to_owned(), job.clone());
            thread::spawn(move || {
                let stop = started.stop.clone();
                // Its own thread, so that a fault in it is an answer too.
                let done = thread::spawn(move || work(&state, &run, &check, changes, &fixed, &stop)).join();
                *lock(&started.done) = Some(done.unwrap_or_else(|_| Err(refused(BoxFault::NotCopied, "the check broke off"))));
                started.ended.notify_all();
            });
            job
        }
    };
    drop(all);
    let wait = Duration::from_secs(BOX_CHECK_WAIT_SECONDS);
    let (done, _) = job.ended.wait_timeout_while(lock(&job.done), wait, |done| done.is_none()).unwrap_or_else(PoisonError::into_inner);
    Ok(match &*done {
        None => Checked::new(State::Running, &argv),
        Some(Ok(checked)) => checked.clone(),
        Some(Err(refusal)) => {
            // No box: the person can repair that and ask again.
            let mut all = jobs();
            if all.get(run).is_some_and(|now| Arc::ptr_eq(now, &job)) {
                all.remove(run);
            }
            Checked::could_not_run(&argv, &refusal.cause)
        }
    })
}
