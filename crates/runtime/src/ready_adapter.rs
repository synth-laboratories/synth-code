//! One provider adapter that is started before its request.
//!
//! A new Python process needs about 0.4 s before it can send anything, and every model step used one.
//! The runtime keeps one started process here: it has loaded its modules and waits for a request line. It knows
//! no run, and it reads a credential only when asked who is signed in ([`standing`]). After a step that went to
//! Shoal it has also opened its connection. A step takes it and the next one is started, so no process serves two
//! steps. It ends unused after [`IDLE_MAX`], with the runtime (its input closes), or by `pidfile::recover`.

use std::{
    ffi::{OsStr, OsString},
    path::{Path, PathBuf},
    sync::{Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use anyhow::{Context, Result};
use engine_core::limits::{ACCOUNT_ANSWER_SECONDS, RUNTIME_IDLE_EXIT_SECONDS};

use crate::{
    accounts::Standing,
    provider_session::{Ahead, StepProcess},
};

/// How long a process waits for a step before it ends: long enough for a person who reads the last answer, and as long
/// as an unused runtime.
const IDLE_MAX: Duration = Duration::from_secs(RUNTIME_IDLE_EXIT_SECONDS);

struct Ready {
    program: OsString,
    directory: PathBuf,
    process: StepProcess,
    /// Which [`IDLE_MAX`] timer this process belongs to.
    generation: u64,
}

struct Place {
    ready: Option<Ready>,
    starting: bool,
    generation: u64,
}

static PLACE: Mutex<Place> = Mutex::new(Place { ready: None, starting: false, generation: 0 });

fn place() -> MutexGuard<'static, Place> {
    // Every change below is one assignment, so a poisoned place is still a whole one.
    PLACE.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The waiting process for this program and custody directory, if it still runs.
pub(crate) fn take(program: &OsStr, directory: &Path) -> Option<StepProcess> {
    let ready = {
        let mut place = place();
        let fits = place.ready.as_ref().is_some_and(|ready| ready.program == program && ready.directory == directory);
        if fits { place.ready.take() } else { None }
    }?;
    let mut process = ready.process;
    process.waits().then_some(process)
}

/// Whether a process for this program and custody directory waits now.
#[cfg(test)]
pub(crate) fn is_waiting(program: &OsStr, directory: &Path) -> bool {
    place().ready.as_mut().is_some_and(|ready| {
        ready.program == program && ready.directory == directory && ready.process.waits()
    })
}

/// End the waiting process. The runtime calls this when it stops.
pub(crate) fn release() {
    let unused = place().ready.take();
    drop(unused);
}

/// Start the process for the next step in the background, unless one waits or is being started.
pub(crate) fn prepare(program: &OsStr, directory: &Path, ahead: Ahead) {
    {
        let mut place = place();
        if place.starting || place.ready.is_some() {
            return;
        }
        place.starting = true;
    }
    let (program, directory) = (program.to_owned(), directory.to_owned());
    tokio::spawn(async move {
        let (program_, directory_) = (program.clone(), directory.clone());
        let started = tokio::task::spawn_blocking(move || StepProcess::start(&program_, &directory_, ahead)).await;
        let process = match started.map_err(anyhow::Error::from).and_then(|started: Result<StepProcess>| started) {
            Ok(process) => process,
            Err(error) => {
                // The step that needs a process starts its own and reports why it cannot.
                place().starting = false;
                eprintln!("ready_adapter_start_failed: {error:#}");
                return;
            }
        };
        place().starting = false;
        keep(program, directory, process).await;
    });
}

/// Let `process` wait for a step, unless one waits already, and end it when it was not used in time.
async fn keep(program: OsString, directory: PathBuf, process: StepProcess) {
    let generation = {
        let mut place = place();
        if place.ready.is_some() {
            return;
        }
        place.generation += 1;
        let generation = place.generation;
        place.ready = Some(Ready { program, directory, process, generation });
        generation
    };
    tokio::time::sleep(IDLE_MAX).await;
    let unused = {
        let mut place = place();
        let mine = place.ready.as_ref().is_some_and(|ready| ready.generation == generation);
        if mine { place.ready.take() } else { None }
    };
    drop(unused);
}

/// Who is signed in, as the waiting process reads it now. The process then waits for its step as before.
pub(crate) async fn standing(program: &OsStr, directory: &Path) -> Result<Standing> {
    let mut process = match take(program, directory) {
        Some(process) => process,
        None => StepProcess::start(program, directory, Ahead::Modules)?,
    };
    let answer = tokio::time::timeout(Duration::from_secs(ACCOUNT_ANSWER_SECONDS), process.ask_standing())
        .await
        .context("account_answer_timeout")??;
    tokio::spawn(keep(program.to_owned(), directory.to_owned(), process));
    Ok(answer)
}
