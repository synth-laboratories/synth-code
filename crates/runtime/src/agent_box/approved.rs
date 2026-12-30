//! A package that the person approved file by file: exact names, bytes and stand-ins, for one lab.
//!
//! Actor: the person's client, with the digest of the package. Operation: read which files go in, and
//! what the lab's agent is told. Resource: those files of the project, and no other. Authority: the
//! person's yes, which Synth Code keeps with the package in its own folder, where no confined program
//! writes (`python/synth_code/lab_package_approvals.py`). Each file must still hold the bytes that it
//! names. Whether the lab may be asked is decided again at each request (`lab_session.py`).
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
};

use engine_core::limits::BOX_APPROVALS_BYTES_MAX;
use serde::{Deserialize, Serialize};

use super::{BoxFault, BoxRefusal, BoxStage};
use crate::{credential_files::own_folders, off_limits::text_of};

const LIST: &str = "lab-packages.json";
const SCHEMA: &str = "synth-lab-packages/v1";
/// The part of a digest that a card shows.
const CODE_CHARS: usize = 12;

/// One file as the box gets it.
#[derive(Clone, Debug, Deserialize)]
pub(crate) struct ExactFile {
    /// Its name in the box.
    pub(super) path: String,
    /// The project's file whose bytes go in.
    pub(super) source: String,
    pub(super) sha256: String,
    pub(super) bytes: u64,
    pub(super) executable: bool,
    /// Why another file took the place of the real one.
    stands_in: Option<String>,
    /// A patch that changes it does not come back.
    protected: bool,
}

/// What a session made from a package keeps of it.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub(crate) struct Lab {
    /// The project's files whose bytes went in.
    pub(super) sources: Vec<String>,
    /// The names under which the box has another file than the project.
    pub(super) stand_ins: Vec<String>,
    /// The names that a patch may not change.
    pub(super) protected: Vec<String>,
    /// The command that runs on what comes back, and the SHA-256 of each file that went in, by its name in the box.
    pub(super) check: Option<Vec<String>>,
    pub(super) digests: BTreeMap<String, String>,
    /// What the lab's agent reads first. `lab_session.py` sends no other text in its place.
    pub(super) instructions: String,
}

#[derive(Deserialize)]
struct Kept {
    project: PathBuf,
    lab: Route,
    task: String,
    check: Option<Vec<String>>,
    files: Vec<ExactFile>,
}

#[derive(Deserialize)]
struct Route {
    /// The model and its companies, as the person read them.
    line: String,
}

#[derive(Deserialize)]
struct Listed {
    schema: String,
    packages: Vec<Row>,
}

#[derive(Deserialize)]
struct Row {
    digest: String,
    package: Kept,
}

#[derive(Deserialize)]
struct Form {
    instructions: String,
}

pub(super) struct Approved {
    pub(super) digest: String,
    pub(super) model: String,
    pub(super) files: Vec<ExactFile>,
    pub(super) lab: Lab,
}

fn refused(cause: &str) -> BoxRefusal {
    BoxRefusal::new(BoxFault::PackageRefused, BoxStage::Prepare, cause)
}

fn instructions(task: &str, protected: &[String]) -> Result<String, BoxRefusal> {
    let form: Form = serde_json::from_str(include_str!("../../schema/lab_session.json"))
        .map_err(|error| refused(&format!("the instructions of a lab session cannot be read: {error}")))?;
    let kept = if protected.is_empty() { String::new() } else { format!("\n\nProtected files: {}", protected.join(", ")) };
    Ok(format!("{}{kept}\n\nThe task:\n{task}", form.instructions))
}

fn kept(own: &[PathBuf]) -> Result<Vec<Row>, BoxRefusal> {
    let mut rows = Vec::new();
    for list in own.iter().map(|own| own.join(LIST)) {
        let unreadable = || refused(&format!("the list of approved packages cannot be read, so none is approved: {}", list.display()));
        let Some(text) = text_of(&list, BOX_APPROVALS_BYTES_MAX).map_err(|_| unreadable())? else { continue };
        let listed: Listed = serde_json::from_str(&text).map_err(|_| unreadable())?;
        if listed.schema != SCHEMA {
            return Err(unreadable());
        }
        rows.extend(listed.packages);
    }
    Ok(rows)
}

impl Approved {
    /// The one package of the folder PROJECT with a yes whose digest is CODE, or starts with it.
    pub(super) fn read(code: &str, project: &Path) -> Result<Self, BoxRefusal> {
        Self::read_in(&own_folders(), code, project)
    }

    fn read_in(own: &[PathBuf], code: &str, project: &Path) -> Result<Self, BoxRefusal> {
        let mut named = kept(own)?.into_iter().filter(|row| code.len() >= CODE_CHARS && row.digest.starts_with(code) && row.package.project == project);
        let (Some(Row { digest, package }), None) = (named.next(), named.next()) else {
            return Err(refused("you did not approve a package with this code for this project. /box package lists them"));
        };
        let names = |of: &dyn Fn(&ExactFile) -> bool| package.files.iter().filter(|file| of(file)).map(|file| file.path.clone()).collect::<Vec<_>>();
        let protected = names(&|file| file.protected);
        let lab = Lab {
            sources: package.files.iter().map(|file| file.source.clone()).collect(),
            stand_ins: names(&|file| file.stands_in.is_some() || file.source != file.path),
            digests: package.files.iter().map(|file| (file.path.clone(), file.sha256.clone())).collect(),
            check: package.check,
            instructions: instructions(&package.task, &protected)?,
            protected,
        };
        Ok(Self { digest, model: package.lab.line, files: package.files, lab })
    }
}

#[cfg(test)]
#[path = "approved_tests.rs"]
mod tests;
