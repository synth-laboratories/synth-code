//! The strictest label of a file that a run read. It stays with the run (SUB-1520).
//!
//! Actor: any agent of the run. Operation: read a file that the person labelled more strictly than its
//! project. Resource: the text of the run, which holds what was read from then on. Authority: the person;
//! nothing here lowers a label. It is a fact of the journal, so a compaction, a resume, a subagent and another
//! model change nothing about it. A fork takes it over, and a new run has none. The adapter gets it with
//! each step and refuses a model that may not get text of that label (`model_access.py`).
//!
//! A file that is closed to every model is never read (`off_limits`), so today only `private` is raised here,
//! in a public project. A program that an agent starts may read any file of the project: it counts as if it did.
//! So does every tool of a session in a box, which has a copy of the project.
use anyhow::Result;
use rusqlite::{Connection, Transaction, params};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

use crate::effect_refusal::EffectRefusal;
use crate::off_limits::refusal;
use crate::project_rules::{Label, files, label_of, of};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::tool_registry::{StepContext, ToolCall};

pub(crate) const RAISED: &str = "session.label_raised";

/// They open no file of the project themselves.
const WITHOUT_FILES: [&str; 5] =
    ["delegate_subagents", "set_workflow_status", "hide_monitor", "open_side_agent_panel", crate::tool_groups::TOOL];
/// They open the one file they name.
const ONE_FILE: [&str; 4] = ["read_file", "count_bytes", "create_file", "replace_file"];

#[derive(Deserialize, Serialize)]
struct Raised {
    label: Label,
}

#[derive(Deserialize)]
struct Named {
    path: PathBuf,
}

/// What a box got a copy of.
pub(crate) enum Held {
    /// All of a folder but some names in it.
    Folder { package: PathBuf, left_out: Vec<String> },
    /// These files alone.
    Files(Vec<PathBuf>),
}

/// The label of RUN; `public` when it read no labelled file.
pub(crate) fn current(db: &Connection, run: &str) -> Result<Label> {
    db.prepare_cached("SELECT payload FROM events WHERE run=?1 AND kind=?2")?
        .query_map(params![run, RAISED], |row| row.get::<_, String>(0))?
        .try_fold(Label::Public, |strictest, raw| Ok(strictest.max(serde_json::from_str::<Raised>(&raw?)?.label)))
}

/// Keep the label of what CALL may read, before it runs. The refusal when the person's rules cannot be read.
pub(crate) fn before(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<Option<EffectRefusal>> {
    if WITHOUT_FILES.contains(&call.name) {
        return Ok(None);
    }
    let project = std::env::current_dir()?;
    let named = ONE_FILE.contains(&call.name).then(|| serde_json::from_str::<Named>(call.arguments).ok()).flatten();
    let label = match named {
        Some(named) => label_of(&project.join(named.path)),
        None => in_project(&project),
    };
    note(tx, step, &project, label)
}

/// [`before`], for a tool of a session in a box. The box HOLDS a copy of a folder without what was left out. A closed file never goes
/// in. The copy does not follow the person's lists, so once they close something that is in it, no tool works there.
pub(crate) fn before_box(
    tx: &Transaction<'_>, step: &StepContext<'_>, holds: Option<Held>,
) -> Result<Option<EffectRefusal>> {
    match crate::off_limits::folders() {
        Err(refused) => return Ok(Some(refused)),
        Ok(closed) => if let Some(path) = closed.iter().find(|path| {
            holds.as_ref().is_some_and(|holds| match holds {
                Held::Folder { package, left_out } => in_box(package, left_out, path),
                Held::Files(files) => files.iter().any(|file| in_box(file, &[], path)),
            })
        }) {
            return Ok(Some(refusal(&format!(
                "the person closed this to agents after the box was made, and the box can hold a copy, so nothing more is read there. They can still copy the changes back, and start a new session: {}",
                path.display()
            ))));
        },
    }
    let project = std::env::current_dir()?;
    let label = match &holds {
        Some(Held::Files(files)) => files.iter().try_fold(Label::Public, |strictest, file| Ok(strictest.max(label_of(file)?))),
        Some(Held::Folder { .. }) | None => in_project(&project),
    };
    note(tx, step, &project, label)
}

/// Whether a box with PACKAGE without LEFT_OUT can hold something of CLOSED.
fn in_box(package: &Path, left_out: &[String], closed: &Path) -> bool {
    let lowered = |path: &Path| path.to_string_lossy().to_lowercase();
    let (package, closed) = (PathBuf::from(lowered(package)), PathBuf::from(lowered(closed)));
    package.starts_with(&closed)
        || closed.strip_prefix(&package).is_ok_and(|inside| !left_out.iter().any(|out| inside.starts_with(lowered(Path::new(out)))))
}

fn note(tx: &Transaction<'_>, step: &StepContext<'_>, project: &Path, label: Result<Label, String>) -> Result<Option<EffectRefusal>> {
    let (label, project) = match label.and_then(|label| Ok((label, of(project)?.label))) {
        Ok(labels) => labels,
        Err(cause) => return Ok(Some(refusal(&cause))),
    };
    // A closed file is refused, not read.
    if label < Label::CLOSED && label > project {
        raise(tx, step.run, step.cause, label)?;
    }
    Ok(None)
}

/// The strictest label in PROJECT that a program can still read.
fn in_project(project: &Path) -> Result<Label, String> {
    let project = project.canonicalize().map_err(|error| error.to_string())?;
    Ok(files()?.into_iter().filter(|(file, label)| *label < Label::CLOSED && file.starts_with(&project))
        .map(|(_, label)| label).max().unwrap_or_default())
}

/// A fork holds the conversation of SOURCE, and so its label.
pub(crate) fn carry(tx: &Transaction<'_>, source: &str, into: &str) -> Result<()> {
    raise(tx, into, 1, current(tx, source)?)
}

pub(crate) fn raise(tx: &Transaction<'_>, run: &str, cause: i64, label: Label) -> Result<()> {
    if label <= current(tx, run)? {
        return Ok(());
    }
    crate::journal::append_explicit(tx, run, RAISED, cause, Raised { label }, FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::System("labelled_file_read"),
        subject: SubjectId::Run(run),
        turn: None,
        kind_version: 1,
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::in_box;
    use std::path::Path;

    #[test]
    fn what_is_closed_after_a_box_was_made_is_still_in_it_and_what_stayed_out_is_not() {
        let left_out = [".git".to_owned(), "plans".to_owned()];
        let holds = |closed: &str| in_box(Path::new("/work/part"), &left_out, Path::new(closed));
        assert!(holds("/work/part/own.txt") && holds("/work/part/deep/own.txt") && holds("/Work/Part") && holds("/work"));
        assert!(!holds("/work/part/plans") && !holds("/work/part/Plans/a.txt") && !holds("/work/other.txt") && !holds("/work/party"));
        assert!(holds("/work/part/plans.txt"), "another name than the folder that stayed out");
    }
}
