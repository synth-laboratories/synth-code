//! Files that decide what agents may do, or that run outside the sandbox later.
//!
//! Actor: an agent. Operation: write. Resource: the project's Synth Code settings, its
//! version-control folders, whose hooks run as the owner, and Synth Code's own folders where the
//! project holds them (a moved home, or a project that is the home folder). Authority: the owner's
//! own card, each time; a standing approval never covers one.

use crate::credential_files::{linked_file, same_place};
use std::io::{Error, ErrorKind, Result};
use std::path::{Component, Path, PathBuf, absolute};

/// Settings folders, version-control folders (hooks and `core.hooksPath` live there), and the
/// folders and files hook managers run from.
const FOLDERS: [&str; 7] = [".synth-code", ".synth", ".git", ".hg", ".jj", ".githooks", ".husky"];
const FILES: [&str; 5] =
    ["synth-code.toml", ".pre-commit-config.yaml", ".pre-commit-config.yml", "lefthook.yml", ".lefthook.yml"];

/// Whether PATH is one of these files or lies in one of these folders. Letter case is ignored:
/// a Mac opens `.GIT/hooks` as `.git/hooks`.
pub(super) fn names_authority(path: &Path) -> bool {
    path.components().any(|component| match component {
        Component::Normal(part) => {
            FOLDERS.iter().chain(&FILES).any(|known| part.eq_ignore_ascii_case(known))
        }
        _ => false,
    })
}

/// Whether writing the workspace path PATH may change one of these files, or one in the folders
/// OWN. A path that cannot be read cannot be shown to be ordinary, so it may.
pub(super) fn may_change_authority(workspace: &Path, path: &str, own: &[PathBuf]) -> bool {
    holds_authority(workspace, Path::new(path), own).unwrap_or(true)
}

/// Whether PATH is one of these files by its name, by the file a link leads to, by a second name
/// that nobody can follow, or because the folder it opens for writing holds one.
fn holds_authority(workspace: &Path, path: &Path, own: &[PathBuf]) -> Result<bool> {
    if names_authority(path) {
        return Ok(true);
    }
    let root = workspace.canonicalize()?;
    let target = resolved(&root.join(path))?;
    // A link out of the workspace is refused at launch; its card is still the owner's to see.
    let Ok(inside) = target.strip_prefix(&root) else { return Ok(true) };
    if inside.as_os_str().is_empty() || names_authority(inside) || linked_file(&target).is_some() {
        return Ok(true);
    }
    for folder in own {
        let folder = resolved(&absolute(folder)?)?;
        if lies_in(&target, &folder) || lies_in(&folder, &target) {
            return Ok(true);
        }
    }
    for known in FOLDERS.iter().chain(&FILES) {
        if exists(&target.join(known))? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether PATH is FOLDER or below it, whatever the letter case.
fn lies_in(path: &Path, folder: &Path) -> bool {
    path.ancestors().any(|above| same_place(above, folder))
}

/// PATH with every link followed. Parts that do not exist yet are kept as named.
fn resolved(path: &Path) -> Result<PathBuf> {
    let mut missing = Vec::new();
    let mut known = path;
    loop {
        match known.canonicalize() {
            Ok(found) => return Ok(missing.iter().rev().fold(found, |path, part| path.join(part))),
            Err(error) if error.kind() == ErrorKind::NotFound && !exists(known)? => {
                let (Some(name), Some(parent)) = (known.file_name(), known.parent()) else {
                    return Err(Error::new(ErrorKind::InvalidInput, "no existing folder"));
                };
                missing.push(name);
                known = parent;
            }
            Err(error) => return Err(error),
        }
    }
}

fn exists(path: &Path) -> Result<bool> {
    match path.symlink_metadata() {
        Ok(_) => Ok(true),
        Err(error) if matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => Ok(false),
        Err(error) => Err(error),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn settings_and_hooks_are_named_whatever_their_case_and_ordinary_files_are_not() {
        for path in ["synth-code.toml", "Synth-Code.TOML", ".git/hooks/pre-commit", ".GIT/config", "sub/.git/hooks", ".synth-code",
                     ".synth-code/profile.json", ".synth/plugins.toml", ".husky/pre-push", ".githooks/x", ".pre-commit-config.yaml"] {
            assert!(names_authority(Path::new(path)), "{path}");
        }
        for path in ["src/main.rs", ".github/workflows/ci.yml", ".gitignore", "docs/synth-code.md", "hooks/use_state.ts", "git/config"] {
            assert!(!names_authority(Path::new(path)), "{path}");
        }
    }

    #[test]
    fn a_folder_that_holds_or_links_to_a_hook_is_the_owners() -> Result<()> {
        let root = std::env::temp_dir().join(format!("standing-files-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        for folder in [".git/hooks", "out", "vendor/lib/.git"] {
            std::fs::create_dir_all(root.join(folder))?;
        }
        std::os::unix::fs::symlink(".git/hooks", root.join("scripts"))?;
        std::os::unix::fs::symlink("gone", root.join("dangling"))?;
        for (path, held) in [
            ("out", false), ("out/new/deep", false), ("scripts", true), ("scripts/pre-commit", true), ("vendor/lib", true),
            // A link to nothing says nothing about where a write would land.
            ("dangling", true),
        ] {
            assert_eq!(may_change_authority(&root, path, &[]), held, "{path}");
        }
        assert!(may_change_authority(&root.join("gone"), "out", &[]));
        std::fs::remove_dir_all(&root)?;
        Ok(())
    }

    #[test]
    fn synth_codes_own_folder_in_a_project_is_the_owners_under_every_name() -> Result<()> {
        let root = std::env::temp_dir().join(format!("standing-own-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        for folder in ["a/Moved/plugin-approvals", "out"] {
            std::fs::create_dir_all(root.join(folder))?;
        }
        for file in ["a/Moved/plugin-approvals/a.json", "out/plain.txt"] {
            std::fs::write(root.join(file), "{}")?;
        }
        std::os::unix::fs::symlink("a/Moved", root.join("link"))?;
        std::fs::hard_link(root.join("a/Moved/plugin-approvals/a.json"), root.join("out/second.json"))?;
        // The last one does not exist yet: whoever makes it first decides what it holds.
        let own = [root.join("a/Moved"), root.join("b/Later")];
        for (path, held) in [
            ("a", true), ("a/Moved", true), ("a/moved", true), ("a/Moved/plugin-approvals/new.json", true),
            ("link/plugin-approvals/new.json", true), ("out/second.json", true),
            ("b", true), ("b/Later", true), ("b/later/new.json", true),
            ("out", false), ("out/plain.txt", false), ("out/new.json", false), ("a/Moved-notes", false), ("b/other", false),
        ] {
            assert_eq!(may_change_authority(&root, path, &own), held, "{path}");
        }
        std::fs::remove_dir_all(&root)?;
        Ok(())
    }
}
