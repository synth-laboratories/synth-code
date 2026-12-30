//! Folders the person put off limits: no agent reads, searches or changes what is in one. A project's rule
//! can put everything outside the project off limits too (`project_rules`).
//!
//! Actor: any agent. Operation: list, read, search or write. Resource: the folders in the person's
//! own list. Authority: the person. A `command_run` card can ask to read one for that one command
//! (`off_limits_reads`); no standing approval and no session mode answers it.
//!
//! A file or folder that the person labelled secret or do not train (`project_rules`) is closed in the same
//! places, and no card opens it: no model off this Mac may get it. So is every project whose own rule is stricter than
//! that of the project this runtime works in, also one inside it.
//!
//! `python/synth_code/off_limits.py` writes the list and closes the same folders to confined
//! programs. The list lies in Synth Code's own folder, which no confined program opens. It is read
//! again for each use, so a folder is closed from the next read or command on.
use std::path::{Path, PathBuf};

use engine_core::limits::OFF_LIMITS_LIST_BYTES_MAX;
use serde::Deserialize;

use crate::credential_files::{own_folders, same_place};
use crate::effect_refusal::{EffectRefusal, bounded_cause};
use crate::project_rules::Label;

pub(crate) const CODE: &str = "off_limits";
const SCHEMA: &str = "synth-off-limits/v1";
const LIST: &str = "off-limits.json";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Listed {
    schema: String,
    folders: Vec<Folder>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Folder {
    path: PathBuf,
    #[serde(rename = "since")]
    _since: String,
}

/// Every folder on the list, and every file and project that a label closes, or why a list says nothing. A list that
/// cannot be read opens nothing.
pub(crate) fn folders() -> Result<Vec<PathBuf>, EffectRefusal> {
    let mut found = listed_in(&own_folders())?;
    found.extend(by_label()?.into_iter().map(|closed| closed.place));
    Ok(found)
}

/// What a label closes. No card opens it.
struct ByLabel {
    place: PathBuf,
    label: Label,
    /// The label is that of a whole project, not of this one file or folder.
    project: bool,
}

fn by_label() -> Result<Vec<ByLabel>, EffectRefusal> {
    let here = std::env::current_dir().map_err(|error| refusal(&error.to_string()))?;
    let files = crate::project_rules::files().map_err(|cause| refusal(&cause))?;
    let projects = crate::project_rules::stricter_projects(&here).map_err(|cause| refusal(&cause))?;
    let closed = |project| move |(place, label)| ByLabel { place, label, project };
    Ok(files.into_iter().filter(|(_, label)| *label >= Label::CLOSED).map(closed(false))
        .chain(projects.into_iter().map(closed(true))).collect())
}

/// Whether PATH is FOLDER or lies in it, with links followed and letter case ignored.
pub(crate) fn lies_in(path: &Path, folder: &Path) -> bool {
    covering(&[folder.to_owned()], path).is_some()
}

fn listed_in(own: &[PathBuf]) -> Result<Vec<PathBuf>, EffectRefusal> {
    let mut found = Vec::new();
    for list in own.iter().map(|own| own.join(LIST)) {
        match read(&list) {
            Ok(folders) => found.extend(folders),
            Err(fault) => {
                return Err(refusal(&format!(
                    "the list of off-limits folders cannot be read ({fault}), so nothing is opened; the person can repair it with `synth-code off-limits`"
                )));
            }
        }
    }
    found.sort();
    found.dedup();
    Ok(found)
}

/// The text of a list of the person's, none when there is no list, or why it says nothing.
pub(crate) fn text_of(list: &Path, bytes_max: u64) -> Result<Option<String>, &'static str> {
    use std::io::Read;
    let file = match std::fs::File::open(list) {
        Ok(file) => file,
        Err(error) if matches!(error.kind(), std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory) => {
            return Ok(None);
        }
        Err(_) => return Err("it does not open"),
    };
    let mut text = String::new();
    file.take(bytes_max + 1).read_to_string(&mut text).map_err(|_| "it is not text")?;
    if text.len() as u64 > bytes_max {
        return Err("it is too long");
    }
    Ok(Some(text))
}

fn read(list: &Path) -> Result<Vec<PathBuf>, &'static str> {
    let Some(text) = text_of(list, OFF_LIMITS_LIST_BYTES_MAX)? else { return Ok(Vec::new()) };
    let listed: Listed = serde_json::from_str(&text).map_err(|_| "its fields are not valid")?;
    if listed.schema != SCHEMA || listed.folders.iter().any(|folder| !folder.path.is_absolute()) {
        return Err("its fields are not valid");
    }
    Ok(listed.folders.into_iter().map(|folder| folder.path).collect())
}

/// The one of FOLDERS that PATH is or lies in, with links followed and letter case ignored. PATH may be missing.
fn covering<'a>(folders: &'a [PathBuf], path: &Path) -> Option<&'a PathBuf> {
    let real = std::fs::canonicalize(path).ok();
    let named = std::path::absolute(path).ok();
    folders.iter().find(|folder| {
        [&real, &named].into_iter().flatten().any(|path| path.ancestors().any(|above| same_place(above, folder)))
    })
}

/// Whether PATH leads out of PROJECT, with links followed. What is missing of PATH is judged by the folder it
/// would be made in.
fn leaves(project: &Path, path: &Path) -> bool {
    let (Ok(project), Ok(named)) = (project.canonicalize(), std::path::absolute(path)) else { return true };
    named.components().any(|part| part == std::path::Component::ParentDir) && named.canonicalize().is_err()
        || named.ancestors().find_map(|above| above.canonicalize().ok()).is_none_or(|real| !real.starts_with(&project))
}

/// Whether the person closed everything outside the project that this runtime works in.
pub(crate) fn project_only() -> Result<bool, EffectRefusal> {
    let project = std::env::current_dir().map_err(|error| refusal(&error.to_string()))?;
    Ok(crate::project_rules::of(&project).map_err(|cause| refusal(&cause))?.project_only)
}

fn outside(path: &Path) -> Result<bool, EffectRefusal> {
    Ok(project_only()? && std::env::current_dir().is_ok_and(|project| leaves(&project, path)))
}

/// The refusal for reading or changing PATH, or none when it is not off limits.
pub(crate) fn refused(path: &Path) -> Option<EffectRefusal> {
    match by_label() {
        Ok(closed) => if let Some(closed) = closed.iter().find(|closed| lies_in(path, &closed.place)) {
            return Some(label_refusal(closed));
        },
        Err(refusal) => return Some(refusal),
    }
    match outside(path) {
        Ok(false) => {}
        Ok(true) => {
            return Some(refusal(
                "the person put everything outside this project off limits. Do not look for another way in. If the task needs it, say why, then ask with command_run and off_limits_reads",
            ));
        }
        Err(refusal) => return Some(refusal),
    }
    let folders = match folders() {
        Ok(folders) => folders,
        Err(refusal) => return Some(refusal),
    };
    covering(&folders, path).map(|folder| {
        refusal(&format!(
            "{} is off limits: the person closed it to every agent. Do not look for another way in. If the task needs it, say why, then ask with command_run and off_limits_reads",
            folder.display()
        ))
    })
}

/// The real path of each of PATHS, which a card asks to read. Each must be off limits: another path needs no card.
pub(crate) fn asked(paths: &[String]) -> Result<Vec<String>, String> {
    let folders = listed_in(&own_folders()).map_err(|refusal| refusal.cause)?;
    let by_label = by_label().map_err(|refusal| refusal.cause)?;
    paths.iter().map(|path| {
        if let Some(closed) = by_label.iter().find(|closed| lies_in(Path::new(path), &closed.place)) {
            return Err(label_refusal(closed).cause);
        }
        let real = Path::new(path).is_absolute().then(|| std::fs::canonicalize(path).ok()).flatten();
        real.filter(|real| covering(&folders, real).is_some() || outside(real).unwrap_or(true))
            .and_then(|real| real.to_str().map(str::to_owned))
            .ok_or_else(|| format!("off_limits_reads takes absolute paths that exist and are off limits. Not {path}"))
    }).collect()
}

/// The path comes last: a long one is cut, and never what the person can do.
fn label_refusal(closed: &ByLabel) -> EffectRefusal {
    let (place, label) = (closed.place.display(), closed.label);
    if closed.project {
        return refusal(&format!(
            "that project is {}, stricter than this one, so it is closed here; the person can open a session there. Do not look for another way in: {place}",
            label.of_project()
        ));
    }
    refusal(&format!(
        "labelled {} by the person: only a model on this Mac may read it, and none is set up. Only the person can open it, with /security label PATH private. Do not look for another way in: {}",
        label.words(), place
    ))
}

pub(crate) fn refusal(cause: &str) -> EffectRefusal {
    EffectRefusal { code: CODE.to_owned(), stage: "read".to_owned(), cause: bounded_cause(cause) }
}

#[cfg(test)]
mod tests {
    use super::{LIST, covering, leaves, listed_in};
    use anyhow::Result;
    use std::path::{Path, PathBuf};

    struct Home(PathBuf);

    impl Drop for Home {
        fn drop(&mut self) {
            drop(std::fs::remove_dir_all(&self.0));
        }
    }

    fn home(label: &str) -> Result<Home> {
        let root = std::env::temp_dir().join(format!("off-limits-{label}-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        for folder in ["own", "Secret/deep", "open"] {
            std::fs::create_dir_all(root.join(folder))?;
        }
        std::fs::write(root.join("Secret/deep/a.txt"), "x")?;
        Ok(Home(root.canonicalize()?))
    }

    #[test]
    fn a_folder_is_closed_through_a_link_another_case_and_a_new_name_below_it() -> Result<()> {
        let home = home("covering")?;
        let root = &home.0;
        std::os::unix::fs::symlink("../Secret/deep", root.join("open/link"))?;
        let folders = [root.join("Secret")];
        for (path, closed) in [
            ("Secret", true), ("Secret/deep/a.txt", true), ("open/link/a.txt", true), ("open/../Secret/deep/a.txt", true),
            ("Secret/not/there/yet.txt", true), ("open", false), ("Secret2/a.txt", false), ("open/new.txt", false),
        ] {
            assert_eq!(covering(&folders, &root.join(path)).is_some(), closed, "{path}");
        }
        #[cfg(target_os = "macos")]
        assert!(covering(&folders, &root.join("SECRET/Deep/A.txt")).is_some());
        assert!(covering(&folders, Path::new("/")).is_none());
        Ok(())
    }

    #[test]
    fn a_path_leaves_the_project_through_a_link_and_a_parent_folder() -> Result<()> {
        let home = home("leaves")?;
        let project = home.0.join("open");
        std::os::unix::fs::symlink("../Secret", project.join("link"))?;
        std::fs::create_dir(project.join("sub"))?;
        for (path, out) in [
            ("sub", false), ("sub/new/file.txt", false), ("sub/../new.txt", true), ("link/deep/a.txt", true), ("link/new.txt", true),
            ("../Secret/deep/a.txt", true), ("../open2/new.txt", true), ("/usr/bin/true", true), ("..", true),
        ] {
            assert_eq!(leaves(&project, &project.join(path)), out, "{path}");
        }
        Ok(())
    }

    #[test]
    fn a_labelled_file_says_why_and_what_the_person_can_do_also_with_a_long_path() {
        let closed = |project| super::ByLabel { place: PathBuf::from("/long".repeat(99)), label: super::Label::Secret, project };
        let other = super::label_refusal(&closed(true)).cause;
        assert!(other.contains("is Local only") && other.contains("open a session there") && other.contains("another way in: /long"), "{other}");
        let cause = super::label_refusal(&closed(false)).cause;
        assert!(cause.contains("only a model on this Mac") && cause.contains("/security label PATH private") && cause.contains("another way in"));
    }

    #[test]
    fn a_damaged_list_opens_nothing_and_a_missing_one_closes_nothing() -> Result<()> {
        let home = home("list")?;
        let own = [home.0.join("own"), home.0.join("never-made")];
        assert_eq!(listed_in(&own).map_err(|refusal| anyhow::anyhow!(refusal.cause))?, Vec::<PathBuf>::new());
        let list = own[0].join(LIST);
        std::fs::write(&list, r#"{"schema":"synth-off-limits/v1","folders":[{"path":"/a","since":"2026-12-24T00:00:00+00:00"}]}"#)?;
        assert_eq!(listed_in(&own).map_err(|refusal| anyhow::anyhow!(refusal.cause))?, [PathBuf::from("/a")]);
        for damaged in ["", "{", r#"{"schema":"v0","folders":[]}"#, r#"{"schema":"synth-off-limits/v1","folders":[{"path":"a","since":""}]}"#] {
            std::fs::write(&list, damaged)?;
            assert_eq!(listed_in(&own).err().map(|refusal| refusal.code).as_deref(), Some("off_limits"), "{damaged}");
        }
        Ok(())
    }
}
