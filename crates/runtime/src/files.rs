use crate::domain_refusal::{DomainRefusalCode, ValidationRefusal};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    ffi::{CStr, CString},
    fs::File,
    io::Read,
    os::fd::{AsRawFd, FromRawFd},
    path::{Component, Path},
};

const MAX: usize = engine_core::limits::GENERATED_FILE_BYTES_MAX;
const EXTERNAL_PATH_BYTES_MAX: usize = engine_core::limits::EXTERNAL_PATH_BYTES_MAX;
const TARGET_BYTES: u64 = 384;
const TARGET_COMPONENTS: u64 = 12;
const COMPONENT_BYTES: u64 = 96;

pub(crate) fn validate_target<'a>(
    name: &str,
    code: DomainRefusalCode,
    run: Option<&'a str>,
) -> Result<(), ValidationRefusal<'a>> {
    let bytes = name.len() as u64;
    if bytes > TARGET_BYTES {
        return Err(ValidationRefusal::limit(
            code,
            run,
            "target_bytes_lte",
            TARGET_BYTES,
            bytes,
        ));
    }

    let components = name.split('/').count() as u64;
    if components > TARGET_COMPONENTS {
        return Err(ValidationRefusal::limit(
            code,
            run,
            "target_components_lte",
            TARGET_COMPONENTS,
            components,
        ));
    }

    for part in name.split('/') {
        let bytes = part.len() as u64;
        if !(1..=COMPONENT_BYTES).contains(&bytes) {
            let bound = if bytes == 0 { 1 } else { COMPONENT_BYTES };
            return Err(ValidationRefusal::limit(
                code,
                run,
                "target_component_bytes",
                bound,
                bytes,
            ));
        }
        if part.starts_with('.')
            || !part
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-. ".contains(&b))
        {
            return Err(ValidationRefusal::required(
                code,
                run,
                "workspace_relative_target",
            ));
        }
    }
    Ok(())
}
pub(super) fn open_at(parent: &File, name: &CStr, flags: i32) -> std::io::Result<File> {
    // SAFETY: name is nul terminated and parent remains open throughout the syscall.
    let fd = unsafe {
        libc::openat(
            parent.as_raw_fd(),
            name.as_ptr(),
            flags | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0o600 as libc::c_uint,
        )
    };
    if fd < 0 {
        return Err(std::io::Error::last_os_error());
    }
    // SAFETY: successful openat transfers exclusive descriptor ownership to this File.
    Ok(unsafe { File::from_raw_fd(fd) })
}
pub(super) fn path_error(error: std::io::Error) -> anyhow::Error {
    let (code, check) = if error.kind() == std::io::ErrorKind::NotFound {
        (DomainRefusalCode::TargetNotFound, "target_exists")
    } else if error.kind() == std::io::ErrorKind::PermissionDenied {
        (
            DomainRefusalCode::TargetAccessDenied,
            "target_access_granted",
        )
    } else if error.raw_os_error() == Some(libc::ELOOP) {
        (
            DomainRefusalCode::TargetSymlinkDenied,
            "target_is_not_symlink",
        )
    } else {
        return error.into();
    };
    code.required(None, check).into()
}

pub(super) fn target(name: &str) -> Result<(File, CString)> {
    validate_target(name, DomainRefusalCode::InvalidTarget, None)?;
    let mut parts = name.split('/').collect::<Vec<_>>();
    let leaf = CString::new(parts.pop().context("empty_target")?)?;
    let mut dir = File::open(".")?;
    for part in parts {
        dir = open_at(
            &dir,
            &CString::new(part)?,
            libc::O_RDONLY | libc::O_DIRECTORY,
        )
        .map_err(path_error)?;
    }
    Ok((dir, leaf))
}
/// [`target`] for an approved create: missing intermediate directories are made (`0o755` less
/// umask), because the card names the full path and its parents are part of what the owner
/// approved. Every component is still opened `O_NOFOLLOW | O_DIRECTORY`, so a symlinked or
/// non-directory parent refuses exactly as in [`target`].
pub(super) fn target_creating(name: &str) -> Result<(File, CString)> {
    validate_target(name, DomainRefusalCode::InvalidTarget, None)?;
    let mut parts = name.split('/').collect::<Vec<_>>();
    let leaf = CString::new(parts.pop().context("empty_target")?)?;
    let mut dir = File::open(".")?;
    for part in parts {
        let part = CString::new(part)?;
        let flags = libc::O_RDONLY | libc::O_DIRECTORY;
        dir = match open_at(&dir, &part, flags) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                mkdir_at(&dir, &part)?;
                open_at(&dir, &part, flags).map_err(path_error)?
            }
            opened => opened.map_err(path_error)?,
        };
    }
    Ok((dir, leaf))
}
fn mkdir_at(parent: &File, name: &CStr) -> Result<()> {
    // SAFETY: name is nul terminated and parent remains open throughout the syscall.
    if unsafe { libc::mkdirat(parent.as_raw_fd(), name.as_ptr(), 0o755) } != 0 {
        let error = std::io::Error::last_os_error();
        // A concurrent create made it first: the O_NOFOLLOW open that follows decides.
        if error.kind() != std::io::ErrorKind::AlreadyExists {
            return Err(path_error(error));
        }
    }
    parent.sync_all()?;
    Ok(())
}
pub fn absent(name: &str) -> Result<()> {
    let (dir, leaf) = target(name)?;
    match open_at(&dir, &leaf, libc::O_RDONLY | libc::O_NONBLOCK) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(path_error(e)),
        Ok(_) => {
            anyhow::bail!(DomainRefusalCode::TargetAlreadyExists.required(None, "target_absent"))
        }
    }
}
pub(super) fn regular(dir: &File, name: &CStr) -> Result<File> {
    let file = open_at(dir, name, libc::O_RDONLY | libc::O_NONBLOCK).map_err(path_error)?;
    let meta = file.metadata()?;
    ensure!(
        meta.is_file(),
        DomainRefusalCode::BoundedRegularFileRequired.required(None, "regular_file")
    );
    ensure!(
        meta.len() <= MAX as u64,
        DomainRefusalCode::BoundedRegularFileRequired.limit(
            None,
            "file_bytes_lte",
            MAX as u64,
            meta.len()
        )
    );
    Ok(file)
}
#[derive(Serialize)]
pub(crate) struct ReadFile<'a> {
    name: &'a str,
    pub(crate) sha256: String,
    pub(crate) content: String,
}

pub fn read(name: &str) -> Result<ReadFile<'_>> {
    let (dir, leaf) = target(name)?;
    let data = read_at(&dir, &leaf)?;
    let digest = format!("{:x}", Sha256::digest(&data));
    Ok(ReadFile {
        name,
        sha256: digest,
        content: String::from_utf8(data)?,
    })
}

pub(super) fn ensure_revision(dir: &File, leaf: &CStr, expected: &str) -> Result<()> {
    read_revision(dir, leaf, expected).map(|_| ())
}

pub(super) fn read_revision(dir: &File, leaf: &CStr, expected: &str) -> Result<Vec<u8>> {
    let data = read_at(dir, leaf)?;
    ensure!(
        format!("{:x}", Sha256::digest(&data)) == expected,
        DomainRefusalCode::TargetRevisionConflict.required(None, "target_revision_matches")
    );
    Ok(data)
}

fn read_at(dir: &File, leaf: &CStr) -> Result<Vec<u8>> {
    let mut data = Vec::new();
    regular(dir, leaf)?
        .take((MAX + 1) as u64)
        .read_to_end(&mut data)?;
    ensure!(
        data.len() <= MAX,
        DomainRefusalCode::FileGrew.limit(None, "file_bytes_lte", MAX as u64, data.len() as u64)
    );
    Ok(data)
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct ExternalReadInfo {
    pub(crate) canonical_path: String,
    pub(crate) bytes: usize,
    pub(crate) sha256: String,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct ExternalReadFile {
    pub(crate) canonical_path: String,
    pub(crate) sha256: String,
    pub(crate) content: String,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ExternalReadTarget {
    /// Absolute path that resolves to a valid workspace-relative target.
    InsideWorkspace(String),
    /// Existing regular bounded UTF-8 file outside the workspace (or hidden path).
    OutsideWorkspace(ExternalReadInfo),
}

fn validate_external_path(raw: &str) -> Result<()> {
    ensure!(
        raw.starts_with('/'),
        DomainRefusalCode::InvalidTarget.required(None, "external_absolute_path")
    );
    ensure!(
        raw.len() <= EXTERNAL_PATH_BYTES_MAX,
        DomainRefusalCode::InvalidTarget.limit(
            None,
            "external_path_bytes_lte",
            EXTERNAL_PATH_BYTES_MAX as u64,
            raw.len() as u64
        )
    );
    ensure!(
        !raw.as_bytes().contains(&0),
        DomainRefusalCode::InvalidTarget.required(None, "external_path_no_nul")
    );
    ensure!(
        !Path::new(raw)
            .components()
            .any(|component| matches!(component, Component::ParentDir)),
        DomainRefusalCode::InvalidTarget.required(None, "external_path_no_parent_dir")
    );
    Ok(())
}

fn open_external_regular(canonical_path: &str) -> Result<File> {
    let c_path = CString::new(canonical_path)
        .map_err(|_| DomainRefusalCode::InvalidTarget.required(None, "external_path_no_nul"))?;
    // SAFETY: c_path is NUL-terminated for the duration of the syscall.
    let fd = unsafe { libc::open(c_path.as_ptr(), libc::O_RDONLY | libc::O_NONBLOCK | libc::O_CLOEXEC) };
    if fd < 0 {
        return Err(path_error(std::io::Error::last_os_error()));
    }
    // SAFETY: successful open transfers exclusive descriptor ownership to this File.
    let file = unsafe { File::from_raw_fd(fd) };
    let meta = file.metadata()?;
    ensure!(
        meta.is_file(),
        DomainRefusalCode::BoundedRegularFileRequired.required(None, "regular_file")
    );
    ensure!(
        meta.len() <= MAX as u64,
        DomainRefusalCode::BoundedRegularFileRequired.limit(
            None,
            "file_bytes_lte",
            MAX as u64,
            meta.len()
        )
    );
    Ok(file)
}

fn read_external_bytes(canonical_path: &str) -> Result<Vec<u8>> {
    let mut data = Vec::new();
    open_external_regular(canonical_path)?
        .take((MAX + 1) as u64)
        .read_to_end(&mut data)?;
    ensure!(
        data.len() <= MAX,
        DomainRefusalCode::FileGrew.limit(None, "file_bytes_lte", MAX as u64, data.len() as u64)
    );
    Ok(data)
}

/// Inspect an explicit absolute path for `read_file` / `count_bytes`: missing files,
/// directories, devices, oversized files, and non-UTF-8 files fail immediately with typed
/// domain codes; existing regular UTF-8 files outside the workspace return their canonical
/// path, byte count, and SHA-256 digest for approval-gated reading.
pub(crate) fn inspect_external(raw: &str) -> Result<ExternalReadTarget> {
    validate_external_path(raw)?;
    let canonical = std::fs::canonicalize(raw).map_err(path_error)?;
    let canonical_str = canonical
        .to_str()
        .ok_or_else(|| DomainRefusalCode::InvalidTarget.required(None, "external_path_utf8"))?
        .to_owned();
    if let Ok(cwd) = std::fs::canonicalize(".")
        && let Ok(rel) = canonical.strip_prefix(&cwd)
        && let Some(rel_str) = rel.to_str()
        && validate_target(rel_str, DomainRefusalCode::InvalidTarget, None).is_ok()
    {
        return Ok(ExternalReadTarget::InsideWorkspace(rel_str.to_owned()));
    }
    let data = read_external_bytes(&canonical_str)?;
    let bytes = data.len();
    let sha256 = format!("{:x}", Sha256::digest(&data));
    let _validated = String::from_utf8(data)?;
    Ok(ExternalReadTarget::OutsideWorkspace(ExternalReadInfo {
        canonical_path: canonical_str,
        bytes,
        sha256,
    }))
}

/// Read an approved external regular UTF-8 file, verifying its canonical path and SHA-256
/// digest still match the approved proposal.
pub(crate) fn read_external_pinned(
    canonical_path: &str,
    expected_sha256: &str,
) -> Result<ExternalReadFile> {
    validate_external_path(canonical_path)?;
    let resolved = std::fs::canonicalize(canonical_path).map_err(path_error)?;
    let resolved_str = resolved
        .to_str()
        .ok_or_else(|| DomainRefusalCode::InvalidTarget.required(None, "external_path_utf8"))?;
    ensure!(
        resolved_str == canonical_path,
        DomainRefusalCode::TargetRevisionConflict.required(None, "external_path_matches")
    );
    let data = read_external_bytes(canonical_path)?;
    let sha256 = format!("{:x}", Sha256::digest(&data));
    ensure!(
        sha256 == expected_sha256,
        DomainRefusalCode::TargetRevisionConflict.required(None, "target_revision_matches")
    );
    let content = String::from_utf8(data)?;
    Ok(ExternalReadFile {
        canonical_path: canonical_path.to_owned(),
        sha256,
        content,
    })
}

#[derive(Serialize, Deserialize, Debug, Default, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    #[default]
    Create,
    Replace,
    CountBytes,
    /// An approval-gated read/count of an existing regular UTF-8 file outside the workspace.
    ReadExternal,
    HillclimbLaunch,
    GlyphMount,
    WorkspaceEvaluate,
    WorkspaceCompare,
    /// An approval-gated bundled pack enablement; delivery verifies the pack and materializes its env.
    EnablePack,
    /// An approval-gated agent profile change (SIDE_AGENTS_SPEC §0.1); delivery stages it.
    AgentProfile,
    /// An approval-gated probe monitor (SIDE_AGENTS_SPEC §2.1); delivery stores it approved.
    MonitorProbe,
    /// An approval-gated memory adoption (Tanha, MEMORY_V01_API.md): delivery records the
    /// approval in the journal only; the pack writes the memory repo through the memory API.
    MemoryAdopt,
    /// An approval-gated MCP write (MCP_PLAN.md §4.3): delivery runs the host `call` op.
    McpCall,
    /// An approval-gated agent-written script run as a confined background job (SYN-6629).
    ScriptLaunch,
}

impl Action {
    pub(crate) fn is_research(&self) -> bool {
        matches!(
            self,
            Self::HillclimbLaunch | Self::GlyphMount | Self::WorkspaceEvaluate | Self::WorkspaceCompare | Self::EnablePack | Self::ScriptLaunch
        )
    }

    /// Delivered inside the settling journal transaction, never on the filesystem.
    pub(crate) fn is_journal(&self) -> bool {
        matches!(self, Self::AgentProfile | Self::MonitorProbe | Self::MemoryAdopt)
    }
}
