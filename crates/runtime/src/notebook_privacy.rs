//! What no agent reads of a person's notebooks: a notebook's own store, in any project, and the
//! owner's folders with threads, grants and records. An agent gets the pages that a person shared,
//! through Agent access. `python/synth_code/private_notes.py` and `known_notebooks.py` close the
//! same names and folders to commands; `tests/test_private_notes.py` compares the two.
use crate::credential_files::{own_folders, same_place};
use engine_core::limits::NOTEBOOK_RUN_RECORD_BYTES_MAX;
use std::ffi::OsStr;
use std::fs::{File, canonicalize};
use std::io::Read;
use std::path::{Path, PathBuf};

const NOTEBOOK_STORES: [&str; 2] = [".synth-notebook", ".synth-evidence"];
const OWNER_FOLDERS: [&str; 2] = [
    "Library/Application Support/Synth Code/Notebook",
    "Library/Application Support/Synth Code/notebook-profile",
];
const MOVED_OWNER_FOLDER: &str = "SYNTH_NOTEBOOK_STATE";
/// One small file for each run a notebook is connected to; it names the owner's folder.
const CONNECTED_RUNS: &str = "mcp/state/notebook";

/// Letter case is ignored, as the default macOS volume does.
pub(crate) fn is_store(name: &OsStr) -> bool {
    NOTEBOOK_STORES.iter().any(|store| name.eq_ignore_ascii_case(store))
}

/// Whether PATH, with its links followed, is in a store or in an owner's folder.
pub(crate) fn is_private(path: &Path) -> bool {
    let folder = |owner: &PathBuf| path.ancestors().any(|above| same_place(above, owner));
    path.iter().any(is_store) || owner_folders().iter().any(folder)
}

/// The owner's folders that exist, without links. A record that names a folder around the home
/// folder or the working folder is no owner's folder, and closes nothing.
pub(crate) fn owner_folders() -> Vec<PathBuf> {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    let usual = home.iter().flat_map(|home| OWNER_FOLDERS.iter().map(|folder| home.join(folder)));
    let moved = std::env::var_os(MOVED_OWNER_FOLDER).filter(|place| !place.is_empty()).map(PathBuf::from);
    let around: Vec<PathBuf> =
        home.iter().cloned().chain(std::env::current_dir()).filter_map(|path| canonicalize(path).ok()).collect();
    let mut found: Vec<PathBuf> = usual
        .chain(moved)
        .chain(own_folders().iter().flat_map(|own| connected_owners(&own.join(CONNECTED_RUNS))))
        .filter_map(|folder| canonicalize(folder).ok())
        .filter(|folder| folder.is_dir() && !around.iter().any(|path| path.starts_with(folder)))
        .collect();
    found.sort();
    found.dedup();
    found
}

/// A damaged record connects no run, so it names no folder either.
fn connected_owners(runs: &Path) -> Vec<PathBuf> {
    let owner = |path: PathBuf| {
        let mut text = String::new();
        File::open(path).ok()?.take(NOTEBOOK_RUN_RECORD_BYTES_MAX).read_to_string(&mut text).ok()?;
        let record: serde_json::Value = serde_json::from_str(&text).ok()?;
        Some(PathBuf::from(record.get("owner")?.as_str()?)).filter(|owner| owner.is_absolute())
    };
    let Ok(entries) = std::fs::read_dir(runs) else { return Vec::new() };
    entries
        .filter_map(|entry| Some(entry.ok()?.path()))
        .filter(|path| path.is_file() && path.extension() == Some(OsStr::new("json")))
        .filter_map(owner)
        .collect()
}

/// Every store in WORKSPACE. Bubblewrap closes paths, not names, so they are looked for before each
/// start. Follows no link. An error, or DEADLINE passed, means that some may be missing.
#[cfg(target_os = "linux")]
pub(crate) fn stores_in(workspace: &Path, deadline: std::time::Instant) -> std::io::Result<Vec<PathBuf>> {
    use std::io::ErrorKind::{NotFound, PermissionDenied, TimedOut};
    let (mut found, mut pending) = (Vec::new(), vec![workspace.to_owned()]);
    while let Some(folder) = pending.pop() {
        if std::time::Instant::now() >= deadline {
            return Err(TimedOut.into());
        }
        let entries = match std::fs::read_dir(&folder) {
            Ok(entries) => entries,
            // Closed to this user and so to the probe, or removed since it was listed.
            Err(error) if matches!(error.kind(), NotFound | PermissionDenied) => continue,
            Err(error) => return Err(error),
        };
        for entry in entries {
            let entry = entry?;
            if !entry.file_type()?.is_dir() {
                continue;
            }
            let list = if is_store(&entry.file_name()) { &mut found } else { &mut pending };
            list.push(entry.path());
        }
    }
    Ok(found)
}
