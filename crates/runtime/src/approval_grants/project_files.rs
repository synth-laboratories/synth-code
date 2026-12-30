//! Files that decide what agents may do, or that run outside the sandbox later.
//!
//! Actor: an agent. Operation: write. Resource: the project's Synth Code settings, its
//! version-control folders, whose hooks run as the owner, and Synth Code's own folders where the
//! project holds them (a moved home, or a project that is the home folder). Authority: the owner's
//! own card, each time; a standing approval never covers one.

use crate::credential_files::{linked_file, same_place};
use std::io::{Error, ErrorKind, Result};
use std::path::{Component, Path, PathBuf, absolute};

/// Settings folders, version-control folders (hooks and `core.hooksPath` live there), the folders
/// and files hook managers run from, and what an editor, a shell or another agent runs from a
/// project by itself: tasks, a virtual environment's programs, hooks and MCP servers.
const FOLDERS: [&str; 18] = [
    ".synth-code", ".synth", ".git", ".hg", ".jj", ".githooks", ".husky", ".vscode", ".idea", ".zed", ".fleet",
    ".venv", ".claude", ".codex", ".cursor", ".gemini", ".mirror", ".devcontainer",
];
/// The Markdown files and rules are what an agent is told at the start of its next session.
const FILES: [&str; 14] = [
    "synth-code.toml", ".pre-commit-config.yaml", ".pre-commit-config.yml", "lefthook.yml", ".lefthook.yml",
    ".envrc", ".mcp.json", "pyvenv.cfg",
    "AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md", "GEMINI.md", ".cursorrules",
];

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

/// What a build tool, a test runner or a shell runs by itself. An agent may change one on its own card and a standing
/// approval covers that; a command that could write one does not run on a reviewer's yes alone (SUB-1539).
const BUILD_FILES: [&str; 47] = [
    "Makefile", "GNUmakefile", "BSDmakefile", "CMakeLists.txt", "configure", "meson.build", "justfile", "Taskfile.yml",
    "Taskfile.yaml", "BUILD.bazel", "MODULE.bazel", "Dockerfile", "flake.nix", "Cargo.toml", "build.rs", ".cargo",
    "package.json", ".npmrc", ".yarnrc.yml", "setup.py", "setup.cfg", "pyproject.toml", "conftest.py", "tox.ini", "noxfile.py",
    "pytest.ini", "sitecustomize.py", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradlew", "pom.xml",
    "build.zig", "build.sbt", "lakefile.lean", "lakefile.toml", "Rakefile", "Gemfile", "mix.exs",
    ".bashrc", ".bash_profile", ".profile", ".zshrc", ".zshenv", ".zprofile", "config.fish",
];

/// Fixed bounds for recursive directory scans (TigerStyle: fail closed if exceeded).
const WALK_DEPTH_MAX: usize = engine_core::limits::WALK_DEPTH_MAX;
const WALK_ENTRIES_MAX: usize = engine_core::limits::WALK_ENTRIES_MAX;

fn names_build_file(path: &Path) -> bool {
    path.components().any(|part| {
        matches!(
            part,
            Component::Normal(part) if BUILD_FILES.iter().any(|known| part.eq_ignore_ascii_case(known))
        )
    })
}

/// Whether the workspace path PATH is such a file, by its name or through a link, or a folder with one in it.
pub(super) fn holds_build_file(workspace: &Path, path: &str) -> bool {
    let held = || -> Result<bool> {
        let target = resolved(&workspace.canonicalize()?.join(path))?;
        if target.file_name().is_some_and(|name| names_build_file(Path::new(name))) {
            return Ok(true);
        }
        walk_bounded(&target, |child, name, file_type| {
            if names_build_file(Path::new(name)) {
                return Ok(true);
            }
            if file_type.is_symlink() {
                let dest = resolved(child)?;
                return Ok(names_build_file(&dest));
            }
            Ok(false)
        })
    };
    names_build_file(Path::new(path)) || held().unwrap_or(true)
}

/// Where a write lands.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Written {
    /// An ordinary file or folder of the project.
    Ordinary,
    /// Outside the project, by its name or through a link.
    Outside,
    /// It may change one of these files, or one in Synth Code's own folders.
    Authority,
}

/// Where writing the workspace path PATH lands; OWN are Synth Code's own folders. A path that
/// cannot be read cannot be shown to be ordinary, so it may change authority.
pub(super) fn written(workspace: &Path, path: &str, own: &[PathBuf]) -> Written {
    lands(workspace, Path::new(path), own).unwrap_or(Written::Authority)
}

/// PATH is judged by its name, by the file a link leads to, by a second name that nobody can
/// follow, and by what the folder it opens for writing holds.
fn lands(workspace: &Path, path: &Path, own: &[PathBuf]) -> Result<Written> {
    if names_authority(path) {
        return Ok(Written::Authority);
    }
    let root = workspace.canonicalize()?;
    let target = resolved(&root.join(path))?;
    let mut own_resolved = Vec::with_capacity(own.len());
    for folder in own {
        let folder = resolved(&absolute(folder)?)?;
        if lies_in(&target, &folder) || lies_in(&folder, &target) {
            return Ok(Written::Authority);
        }
        own_resolved.push(folder);
    }
    // A link out of the workspace is refused at launch; its card is still the owner's to see.
    let Ok(inside) = target.strip_prefix(&root) else { return Ok(Written::Outside) };
    if inside.as_os_str().is_empty() || names_authority(inside) || linked_file(&target).is_some() {
        return Ok(Written::Authority);
    }
    for folder in target.ancestors().take_while(|folder| *folder != root) {
        if runs_under_another_name(folder)? {
            return Ok(Written::Authority);
        }
    }
    let has_nested_authority = walk_bounded(&target, |child, name, file_type| {
        if names_authority(Path::new(name)) {
            return Ok(true);
        }
        if file_type.is_symlink() {
            let dest = resolved(child)?;
            if names_authority(&dest)
                || !dest.starts_with(&root)
                || own_resolved.iter().any(|folder| lies_in(&dest, folder) || lies_in(folder, &dest))
            {
                return Ok(true);
            }
            return Ok(false);
        }
        if file_type.is_dir() && runs_under_another_name(child)? {
            return Ok(true);
        }
        Ok(false)
    })?;
    if has_nested_authority {
        return Ok(Written::Authority);
    }
    Ok(Written::Ordinary)
}

/// Walk `target` recursively with fixed depth and entry bounds. Returns `Ok(true)` if any entry
/// matches `predicate` or if the directory tree exceeds `WALK_DEPTH_MAX` or `WALK_ENTRIES_MAX`
/// (fail-closed). Non-existent targets and non-directories return `Ok(false)`.
fn walk_bounded<F>(target: &Path, mut predicate: F) -> Result<bool>
where
    F: FnMut(&Path, &std::ffi::OsStr, std::fs::FileType) -> Result<bool>,
{
    assert!(WALK_DEPTH_MAX > 0 && WALK_ENTRIES_MAX > 0);
    let meta = match target.symlink_metadata() {
        Ok(meta) => meta,
        Err(error) if matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => {
            return Ok(false);
        }
        Err(error) => return Err(error),
    };
    if !meta.is_dir() {
        return Ok(false);
    }
    let mut stack: Vec<(PathBuf, usize)> = vec![(target.to_path_buf(), 0)];
    let mut visited: usize = 0;
    while let Some((dir, depth)) = stack.pop() {
        for entry in std::fs::read_dir(&dir)? {
            let entry = entry?;
            visited = visited.saturating_add(1);
            if visited > WALK_ENTRIES_MAX {
                return Ok(true);
            }
            let child = entry.path();
            let name = entry.file_name();
            let file_type = entry.file_type()?;
            if predicate(&child, &name, file_type)? {
                return Ok(true);
            }
            if file_type.is_dir() {
                if depth >= WALK_DEPTH_MAX {
                    return Ok(true);
                }
                stack.push((child, depth + 1));
            }
        }
    }
    Ok(false)
}

/// Whether FOLDER is a Git folder or a virtual environment by what it holds. Git runs the hooks and
/// `core.fsmonitor` of one that is not named `.git`, and an editor starts the Python of any `env`.
fn runs_under_another_name(folder: &Path) -> Result<bool> {
    Ok(exists(&folder.join("pyvenv.cfg"))?
        || (exists(&folder.join("HEAD"))? && exists(&folder.join("objects"))? && exists(&folder.join("refs"))?))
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
                     ".synth-code/profile.json", ".synth-code/SECURITY.md", ".synth/plugins.toml", ".husky/pre-push", ".githooks/x", ".pre-commit-config.yaml",
                     ".vscode/tasks.json", ".VSCode/settings.json", ".idea/workspace.xml", ".venv/bin/python", "api/.venv/bin/python",
                     ".claude/settings.local.json", ".codex/config.toml", ".cursor/mcp.json", ".mcp.json", ".envrc", "env/pyvenv.cfg",
                     "AGENTS.md", "api/agents.md", "CLAUDE.md"] {
            assert!(names_authority(Path::new(path)), "{path}");
        }
        for path in ["src/main.rs", ".github/workflows/ci.yml", ".gitignore", "docs/synth-code.md", "hooks/use_state.ts", "git/config", "package.json",
                     "Makefile", "docs/vscode.md", "venv.md", "claude/notes.md"] {
            assert!(!names_authority(Path::new(path)), "{path}");
        }
    }

    #[test]
    fn a_build_file_is_found_by_name_through_a_link_and_in_its_folder() -> Result<()> {
        let root = std::env::temp_dir().join(format!("standing-build-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        std::fs::create_dir_all(root.join("app/dist"))?;
        std::fs::create_dir_all(root.join("build"))?;
        std::fs::write(root.join("app/package.json"), "{}")?;
        std::os::unix::fs::symlink("app/package.json", root.join("notes.md"))?;
        for (path, held) in [("Makefile", true), ("sub/makefile", true), ("app", true), ("notes.md", true), ("app/dist", false), ("build", false), ("out", false)] {
            assert_eq!(holds_build_file(&root, path), held, "{path}");
        }
        std::fs::remove_dir_all(&root)?;
        Ok(())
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
            let expected = if held { Written::Authority } else { Written::Ordinary };
            assert_eq!(written(&root, path, &[]), expected, "{path}");
        }
        assert_eq!(written(&root.join("gone"), "out", &[]), Written::Authority);
        std::fs::remove_dir_all(&root)?;
        Ok(())
    }

    #[test]
    fn a_git_folder_or_environment_is_the_owners_whatever_its_name() -> Result<()> {
        let root = std::env::temp_dir().join(format!("standing-renamed-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        for folder in ["meta/objects", "meta/refs", "meta/hooks", "env/bin", "src/refs"] {
            std::fs::create_dir_all(root.join(folder))?;
        }
        for file in ["meta/HEAD", "env/pyvenv.cfg", "src/HEAD"] {
            std::fs::write(root.join(file), "")?;
        }
        std::os::unix::fs::symlink("env/bin", root.join("tools"))?;
        for (path, held) in [
            ("meta", true), ("meta/config", true), ("meta/hooks/post-checkout", true), ("env/bin/python", true),
            ("tools/python", true), ("src/HEAD", false), ("src/refs/a.md", false), ("new.txt", false),
        ] {
            let expected = if held { Written::Authority } else { Written::Ordinary };
            assert_eq!(written(&root, path, &[]), expected, "{path}");
        }
        std::fs::remove_dir_all(&root)?;
        Ok(())
    }

    #[test]
    fn a_write_that_leaves_the_project_is_outside_unless_it_reaches_synth_codes_own_folder() -> Result<()> {
        let base = std::env::temp_dir().join(format!("standing-outside-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&base));
        let root = base.join("project");
        for folder in ["project/out", "beside", "state"] {
            std::fs::create_dir_all(base.join(folder))?;
        }
        std::os::unix::fs::symlink("../beside", root.join("link"))?;
        std::os::unix::fs::symlink("../state", root.join("own"))?;
        let absolute = base.join("beside/new.txt").to_string_lossy().into_owned();
        let own = [base.join("state")];
        for (path, expected) in [
            ("out/new.txt", Written::Ordinary),
            ("link", Written::Outside),
            ("link/new.txt", Written::Outside),
            ("../beside/new.txt", Written::Outside),
            (absolute.as_str(), Written::Outside),
            ("own/new.txt", Written::Authority),
            ("../state/new.txt", Written::Authority),
        ] {
            assert_eq!(written(&root, path, &own), expected, "{path}");
        }
        std::fs::remove_dir_all(&base)?;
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
            let expected = if held { Written::Authority } else { Written::Ordinary };
            assert_eq!(written(&root, path, &own), expected, "{path}");
        }
        std::fs::remove_dir_all(&root)?;
        Ok(())
    }

    #[test]
    fn nested_authority_and_build_files_are_caught_recursively_with_fixed_bounds() -> Result<()> {
        let root = std::env::temp_dir().join(format!("standing-nested-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        for folder in [
            "plain/a/b",
            "has_git/sub/repo/.git/hooks",
            "has_agents/sub/deep",
            "has_venv/sub/pkg/.venv/bin",
            "has_vscode/sub/ide/.vscode",
            "has_renamed_git/sub/meta/objects",
            "has_renamed_git/sub/meta/refs",
            "build_rs/crates/core",
            "pkg_json/apps/web",
            "makefile_dir/tools/ci",
        ] {
            std::fs::create_dir_all(root.join(folder))?;
        }
        std::fs::write(root.join("plain/a/b/readme.txt"), "ok")?;
        std::fs::write(root.join("has_agents/sub/deep/AGENTS.md"), "# rules")?;
        std::fs::write(root.join("has_vscode/sub/ide/.vscode/tasks.json"), "{}")?;
        std::fs::write(root.join("has_renamed_git/sub/meta/HEAD"), "ref: refs/heads/main\n")?;
        std::fs::write(root.join("build_rs/crates/core/build.rs"), "fn main() {}")?;
        std::fs::write(root.join("pkg_json/apps/web/package.json"), "{}")?;
        std::fs::write(root.join("makefile_dir/tools/ci/Makefile"), "all:\n")?;

        // Deep tree exceeding WALK_DEPTH_MAX must fail closed for both authority and build checks.
        let mut deep = root.join("too_deep");
        for i in 0..=(WALK_DEPTH_MAX + 1) {
            deep = deep.join(format!("d{i}"));
        }
        std::fs::create_dir_all(&deep)?;

        assert_eq!(written(&root, "plain", &[]), Written::Ordinary);
        for path in ["has_git", "has_agents", "has_venv", "has_vscode", "has_renamed_git", "too_deep"] {
            assert_eq!(written(&root, path, &[]), Written::Authority, "{path}");
        }

        assert!(!holds_build_file(&root, "plain"));
        for path in ["build_rs", "pkg_json", "makefile_dir", "too_deep"] {
            assert!(holds_build_file(&root, path), "{path}");
        }

        std::fs::remove_dir_all(&root)?;
        Ok(())
    }
}
