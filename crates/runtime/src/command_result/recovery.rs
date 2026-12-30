//! What the records and the output of a command that did not succeed say about running it again.
use std::path::Path;

use serde::Serialize;

use super::{Ending, Exit, Job};
use crate::{effect_refusal::bounded_cause, system_refusal};

#[derive(Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(super) enum RecoveryHint {
    WritableRootAlreadyExists { message: &'static str },
    /// The output has the system's refusal text. Who refused, and what, is not known.
    SystemRefusalReported { reported: String, writable: Vec<String>, message: &'static str },
    /// Python named its own start method and the call that the system refused.
    PythonForkserverRefused { message: &'static str },
    CommandWorkerLost { message: &'static str },
    CommandExitUnreadable { message: &'static str },
}

/// The end of a command's redacted output; a stream that could not be read is `None`. It is
/// command output: match it, and advise the caller, but decide nothing on it.
pub(super) struct Output<'a> {
    pub(super) stderr: Option<&'a str>,
    pub(super) stdout: Option<&'a str>,
}

/// `workspace` is the resolved workspace root, when there is one.
pub(super) fn hint(job: &Job, exit: Option<&Exit>, output: &Output<'_>, workspace: Option<&Path>) -> Option<RecoveryHint> {
    if !exit.is_some_and(|exit| exit.ending == Ending::Exited && exit.status.is_some_and(|status| status > 0)) {
        return None;
    }
    existing_root(job, output)
        .or_else(|| forkserver_refused(output))
        .or_else(|| reported_refusal(job, output, workspace))
}

fn existing_root(job: &Job, output: &Output<'_>) -> Option<RecoveryHint> {
    let line = output.stderr?.lines().rev().find(|line| !line.trim().is_empty())?;
    let quoted = line.strip_prefix("FileExistsError: [Errno 17] File exists: ")?;
    let quote = quoted.chars().next().filter(|quote| matches!(*quote, '\'' | '"'))?;
    let path = quoted.strip_prefix(quote)?.strip_suffix(quote)?;
    if path.is_empty() || path.contains([quote, '\\']) {
        return None;
    }
    let path = Path::new(path);
    let path = if path.is_absolute() {
        path.to_path_buf()
    } else {
        job.cwd.as_ref().filter(|cwd| cwd.is_absolute())?.join(path)
    };
    job.writes.contains(&path).then_some(RecoveryHint::WritableRootAlreadyExists {
        message: "The command reported that a declared writable path already exists. If it requires a new output, use a fresh child path under a dedicated writable parent and leave the child out of writes.",
    })
}

/// Python ends with a refused socket right inside its `forkserver`. Any other shape of the traceback says nothing here.
fn forkserver_refused(output: &Output<'_>) -> Option<RecoveryHint> {
    [output.stderr, output.stdout].into_iter().flatten().find_map(|text| {
        let mut lines = text
            .lines()
            .skip_while(|line| !(line.contains("/multiprocessing/forkserver.py\", line ") && line.ends_with(", in ensure_running")))
            .skip(1);
        let next = lines.find(|line| line.starts_with("  File \""))?;
        let error = lines.find(|line| !line.starts_with(' '))?;
        (next.contains("/socket.py\", line ") && next.ends_with(", in __init__") && error == "PermissionError: [Errno 1] Operation not permitted")
            .then_some(RecoveryHint::PythonForkserverRefused {
                message: "Python's start method forkserver needs a named Unix socket, which a command may not open. Set the start method to spawn or fork.",
            })
    })
}

fn reported_refusal(job: &Job, output: &Output<'_>, workspace: Option<&Path>) -> Option<RecoveryHint> {
    let mut lines = [output.stderr, output.stdout].into_iter().flatten().flat_map(str::lines);
    let line = lines.find(|line| system_refusal::is_reported(line))?;
    Some(RecoveryHint::SystemRefusalReported {
        reported: bounded_cause(line),
        writable: job.writes.iter().map(|path| named(path, workspace)).collect(),
        message: "The command reported the text in reported, which can have more than one cause. It was allowed to write to the paths in writable and to its temporary folder (TMPDIR). Each path is a literal name, not a pattern: one file or one folder. If the program makes files whose names you cannot list, pass it one folder as its output folder and list that folder.",
    })
}

/// The launcher resolved a job's writable paths inside the workspace. Without a workspace a path keeps its whole name.
fn named(path: &Path, workspace: Option<&Path>) -> String {
    workspace.and_then(|root| path.strip_prefix(root).ok()).unwrap_or(path).display().to_string()
}
