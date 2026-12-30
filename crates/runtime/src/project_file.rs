//! One safe open for the project's own files that are read without anyone asking for them:
//! `AGENTS.md`, role documents, project settings and checked-in memory.
//!
//! Actor: the runtime, for a turn. Operation: read. Resource: a file the opened folder names.
//! Authority: nobody approves these reads, so the file must be the project's own. `read_file` is
//! different: there an agent asks, and only credentials are refused.
//!
//! A path is resolved and checked first, then opened from the project folder one component at a
//! time without following a link. What is read is therefore the file that was checked, or nothing.
//! `python/synth_code/project_file.py` is the same rule for the client.
use std::ffi::{CString, OsStr};
use std::fs::File;
use std::io::{Error, ErrorKind, Read};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

use serde::Serialize;

const VERSION_CONTROL: &str = ".git";

/// Why a project file was not read. Closed; the names are journaled and shown by the clients.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub(crate) enum ProjectFileRefusal {
    /// The name, or the file a link leads to, holds credentials (`credential_files`).
    #[serde(rename = "project_file_credential")]
    Credential,
    /// A link leads out of the repository, or into its version-control folder.
    #[serde(rename = "project_file_outside")]
    OutsideProject,
    /// A pipe, socket or device.
    #[serde(rename = "project_file_not_regular")]
    NotRegular,
    #[serde(rename = "project_file_too_large")]
    TooLarge,
    /// The path led somewhere else when it was opened than when it was checked.
    #[serde(rename = "project_file_changed")]
    Changed,
    #[serde(rename = "project_file_unreadable")]
    Unreadable,
    #[serde(rename = "project_file_not_utf8")]
    NotUtf8,
    /// The person gave the file a stricter label than its project.
    #[serde(rename = "project_file_labelled")]
    Labelled,
    /// A shared memory entry whose record of its project cannot be read, so it counts as Local only.
    #[serde(rename = "project_file_origin_unreadable")]
    OriginUnreadable,
}

impl ProjectFileRefusal {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Credential => "project_file_credential",
            Self::OutsideProject => "project_file_outside",
            Self::NotRegular => "project_file_not_regular",
            Self::TooLarge => "project_file_too_large",
            Self::Changed => "project_file_changed",
            Self::Unreadable => "project_file_unreadable",
            Self::NotUtf8 => "project_file_not_utf8",
            Self::Labelled => "project_file_labelled",
            Self::OriginUnreadable => "project_file_origin_unreadable",
        }
    }
}

/// A project file whose real place was checked; `open` reads that place or refuses.
#[derive(Debug)]
struct Located {
    project: PathBuf,
    inside: PathBuf,
}

/// Up to `limit` bytes of `name` in `folder`, and one more when the file is longer. `None` when
/// there is no such file; a folder of that name is none.
pub(crate) fn read_head(folder: &Path, name: &Path, limit: usize) -> Result<Option<Vec<u8>>, ProjectFileRefusal> {
    let Some(located) = locate(folder, name)? else { return Ok(None) };
    let Some(file) = located.open()? else { return Ok(None) };
    let mut bytes = Vec::new();
    file.take(limit as u64 + 1).read_to_end(&mut bytes).map_err(|_| ProjectFileRefusal::Unreadable)?;
    Ok(Some(bytes))
}

/// All of the text file `name` in `folder`, or `None` when there is no such file.
pub(crate) fn read_text(folder: &Path, name: &Path, limit: usize) -> Result<Option<String>, ProjectFileRefusal> {
    let Some(bytes) = read_head(folder, name, limit)? else { return Ok(None) };
    if bytes.len() > limit {
        return Err(ProjectFileRefusal::TooLarge);
    }
    String::from_utf8(bytes).map(Some).map_err(|_| ProjectFileRefusal::NotUtf8)
}

fn locate(folder: &Path, name: &Path) -> Result<Option<Located>, ProjectFileRefusal> {
    let named = folder.join(name);
    let real = match named.canonicalize() {
        Ok(real) => real,
        Err(error) if matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => return Ok(None),
        Err(_) => return Err(ProjectFileRefusal::Unreadable),
    };
    if holds_credentials(&named) || holds_credentials(&real) {
        return Err(ProjectFileRefusal::Credential);
    }
    let folder = folder.canonicalize().map_err(|_| ProjectFileRefusal::Unreadable)?;
    let project = project_of(&folder);
    // Nobody asked for this read, so the file is left out, and the session keeps its own label.
    if crate::project_rules::stricter_than_project(&real, project).unwrap_or(true) {
        return Err(ProjectFileRefusal::Labelled);
    }
    match real.strip_prefix(project) {
        Ok(inside) if !in_version_control(inside) => {
            Ok(Some(Located { project: project.to_owned(), inside: inside.to_owned() }))
        }
        _ => Err(ProjectFileRefusal::OutsideProject),
    }
}

impl Located {
    fn open(&self) -> Result<Option<File>, ProjectFileRefusal> {
        let (Some(parents), Some(leaf)) = (self.inside.parent(), self.inside.file_name()) else {
            return Ok(None);
        };
        let mut folder = File::open(&self.project).map_err(refused_open)?;
        for part in parents {
            folder = open_at(&folder, part, libc::O_RDONLY | libc::O_DIRECTORY)?;
        }
        // Without O_NONBLOCK, opening a named pipe waits for a writer.
        let file = open_at(&folder, leaf, libc::O_RDONLY | libc::O_NONBLOCK)?;
        match file.metadata() {
            Ok(metadata) if metadata.is_file() => Ok(Some(file)),
            Ok(metadata) if metadata.is_dir() => Ok(None),
            Ok(_) => Err(ProjectFileRefusal::NotRegular),
            Err(_) => Err(ProjectFileRefusal::Unreadable),
        }
    }
}

fn open_at(folder: &File, name: &OsStr, flags: i32) -> Result<File, ProjectFileRefusal> {
    let name = CString::new(name.as_bytes()).map_err(|_| ProjectFileRefusal::Unreadable)?;
    crate::files::open_at(folder, &name, flags).map_err(refused_open)
}

/// The checked path holds no link, so a link or a gap found while opening it is a change.
fn refused_open(error: Error) -> ProjectFileRefusal {
    let moved = matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory)
        || error.raw_os_error() == Some(libc::ELOOP);
    if moved { ProjectFileRefusal::Changed } else { ProjectFileRefusal::Unreadable }
}

fn holds_credentials(path: &Path) -> bool {
    crate::credential_files::credential_file(&path.to_string_lossy()).is_some()
}

/// `.git/config` can hold a sign-in, and nothing in the folder is the project's own text.
fn in_version_control(inside: &Path) -> bool {
    inside.iter().any(|part| part.eq_ignore_ascii_case(VERSION_CONTROL))
}

/// The repository that holds `folder`, else `folder` itself. A home folder kept in git is not the
/// project of every folder below it.
pub(crate) fn project_of(folder: &Path) -> &Path {
    let home = crate::turn_context::agents_md::home().and_then(|home| home.canonicalize().ok());
    folder
        .ancestors()
        .take_while(|dir| Some(*dir) != home.as_deref())
        .find(|dir| dir.join(VERSION_CONTROL).symlink_metadata().is_ok())
        .unwrap_or(folder)
}

#[cfg(test)]
#[path = "project_file_tests.rs"]
mod tests;
