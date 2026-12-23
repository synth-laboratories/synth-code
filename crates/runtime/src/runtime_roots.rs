//! The two folders of a runtime: its private state folder and the workspace it works in.
//!
//! The state folder holds the journal and the `synth-code.toml` that sets tool grants, message
//! grants and limits (`temper_config::policy_text`). A repository can write anything inside its
//! own workspace, so keeping the two apart is what stops a repository from granting tools to
//! the agents that work in it.
use std::{
    fmt, fs, io,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
};

/// Both folders, canonical, neither inside the other.
#[derive(Debug)]
pub(crate) struct RuntimeRoots {
    pub(crate) state: PathBuf,
    pub(crate) workspace: PathBuf,
}

#[derive(Debug)]
pub(crate) enum RootsError {
    StateUnreadable(io::Error),
    WorkspaceUnreadable(io::Error),
    StateNotPrivate,
    Overlapping,
}

impl fmt::Display for RootsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::StateUnreadable(cause) => write!(f, "state_directory_unreadable: {cause}"),
            Self::WorkspaceUnreadable(cause) => write!(f, "workspace_unreadable: {cause}"),
            Self::StateNotPrivate => f.write_str("state_directory_must_be_private"),
            Self::Overlapping => f.write_str("overlapping_roots"),
        }
    }
}

impl std::error::Error for RootsError {}

impl RuntimeRoots {
    /// Links are followed before the folders are compared.
    pub(crate) fn resolve(state: &Path, workspace: &Path) -> Result<Self, RootsError> {
        let state = fs::canonicalize(state).map_err(RootsError::StateUnreadable)?;
        let workspace = fs::canonicalize(workspace).map_err(RootsError::WorkspaceUnreadable)?;
        let metadata = state.metadata().map_err(RootsError::StateUnreadable)?;
        if !metadata.is_dir() || metadata.permissions().mode() & 0o077 != 0 {
            return Err(RootsError::StateNotPrivate);
        }
        if state.starts_with(&workspace) || workspace.starts_with(&state) {
            return Err(RootsError::Overlapping);
        }
        Ok(Self { state, workspace })
    }
}

#[cfg(test)]
#[path = "runtime_roots_tests.rs"]
mod tests;
