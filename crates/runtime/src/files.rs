use crate::domain_refusal::{DomainRefusalCode, ValidationRefusal};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    ffi::{CStr, CString},
    fs::File,
    io::Read,
    os::{fd::{AsRawFd, FromRawFd}, unix::fs::MetadataExt},
    path::{Component, Path},
};

mod json_selection;
pub(crate) use json_selection::JsonRead;

const MAX: usize = engine_core::limits::GENERATED_FILE_BYTES_MAX;
/// Largest file a ranged `read_file` reads part of (SYN-6688).
const RANGE_FILE_MAX: usize = engine_core::limits::READ_RANGE_FILE_BYTES_MAX;
/// Bytes one `read` call pulls into the hasher during a ranged read; a buffer size, not a cap.
const RANGE_CHUNK_BYTES: usize = 65_536;
/// A UTF-8 character is at most 4 bytes, so a range start skips at most 3 continuation bytes.
const UTF8_CONTINUATION_MAX: usize = 3;
/// The most bytes one `read_file` call returns, whole or ranged.
pub(crate) const READ_BYTES_MAX: usize = MAX;
/// The smallest ranged read: one whole character of any width.
pub(crate) const RANGE_LIMIT_MIN: usize = UTF8_CONTINUATION_MAX + 1;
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
        let relative = matches!(part, "." | "..");
        if part.starts_with('.') && !relative {
            return Err(ValidationRefusal::required(DomainRefusalCode::HiddenTargetRefused, run, "target_not_hidden"));
        }
        if relative || !part.bytes().all(|b| b.is_ascii_alphanumeric() || b"_-. ".contains(&b)) {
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
    } else if error.raw_os_error() == Some(libc::ENOTDIR) {
        // A link to a folder, or a file, in the middle of the path.
        (DomainRefusalCode::InvalidTarget, "parent_is_an_unlinked_folder")
    } else {
        return error.into();
    };
    code.required(None, check).into()
}

pub(super) fn target(name: &str) -> Result<(File, CString)> {
    refuse_off_limits(Path::new(name))?;
    target_below(File::open(".")?, name, false, None)
}
/// [`target`] for an approved create: missing intermediate directories are made (`0o755` less
/// umask), because the card names the full path and its parents are part of what the owner
/// approved. Every component is still opened `O_NOFOLLOW | O_DIRECTORY`, so a symlinked or
/// non-directory parent refuses exactly as in [`target`].
pub(super) fn target_creating(name: &str) -> Result<(File, CString)> {
    refuse_off_limits(Path::new(name))?;
    target_below(File::open(".")?, name, true, None)
}
/// The parent directory of NAME below ROOT, and its file name. With DEVICE, a folder on another
/// volume refuses: one can be mounted inside the folder that the person gave.
pub(crate) fn target_below(root: File, name: &str, create: bool, device: Option<u64>) -> Result<(File, CString)> {
    validate_target(name, DomainRefusalCode::InvalidTarget, None)?;
    let mut parts = name.split('/').collect::<Vec<_>>();
    let leaf = CString::new(parts.pop().context("empty_target")?)?;
    let mut dir = root;
    for part in parts {
        let part = CString::new(part)?;
        let flags = libc::O_RDONLY | libc::O_DIRECTORY;
        dir = match open_at(&dir, &part, flags) {
            Err(error) if create && error.kind() == std::io::ErrorKind::NotFound => {
                mkdir_at(&dir, &part)?;
                open_at(&dir, &part, flags).map_err(path_error)?
            }
            opened => opened.map_err(path_error)?,
        };
        if let Some(device) = device {
            ensure!(
                dir.metadata()?.dev() == device,
                DomainRefusalCode::InvalidTarget.required(None, "target_on_folder_volume")
            );
        }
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
    regular_within(dir, name, MAX as u64)
}

fn regular_within(dir: &File, name: &CStr, max: u64) -> Result<File> {
    let file = open_at(dir, name, libc::O_RDONLY | libc::O_NONBLOCK).map_err(path_error)?;
    let meta = file.metadata()?;
    ensure!(
        meta.is_file(),
        DomainRefusalCode::BoundedRegularFileRequired.required(None, "regular_file")
    );
    ensure!(
        meta.len() <= max,
        DomainRefusalCode::BoundedRegularFileRequired.limit(None, "file_bytes_lte", max, meta.len())
    );
    Ok(file)
}

/// A byte range `read_file` asks for with `offset` and `limit`.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct ByteRange {
    pub(crate) offset: u64,
    pub(crate) limit: usize,
}

/// Part of a file, read without holding more than the range in memory.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct RangeRead {
    /// SHA-256 of the whole file: the revision `replace_file` names as `before`.
    pub(crate) sha256: String,
    pub(crate) file_bytes: u64,
    /// The first byte returned: the requested offset, moved forward to a character boundary.
    pub(crate) offset: u64,
    pub(crate) content: String,
    /// Where the next read continues; `None` once the content reaches the end of the file.
    pub(crate) next_offset: Option<u64>,
}

/// Read RANGE of workspace file NAME (up to the ranged-read file cap).
pub(crate) fn read_range(name: &str, range: ByteRange) -> Result<RangeRead> {
    let (dir, leaf) = target(name)?;
    range_of(regular_within(&dir, &leaf, RANGE_FILE_MAX as u64)?, range)
}

/// Select a top-level JSON array entry in a workspace file.
pub(crate) fn read_json_index(name: &str, index: u64) -> Result<JsonRead> {
    let (dir, leaf) = target(name)?;
    json_selection::read(regular_within(&dir, &leaf, RANGE_FILE_MAX as u64)?, index)
}

/// Hash all of FILE and keep the bytes of RANGE, cut to whole UTF-8 characters.
///
/// A start inside a character moves forward to the next one; an end inside a character
/// stops before it, and `next_offset` points at it. Bytes that are not UTF-8 inside the
/// range, or a character cut off by the end of the file, refuse as `target_not_utf8`; the
/// rest of the file is only hashed.
fn range_of(mut file: File, range: ByteRange) -> Result<RangeRead> {
    let start = range.offset;
    let end = start.saturating_add(range.limit as u64);
    let mut hasher = Sha256::new();
    let mut window = Vec::with_capacity(range.limit.min(MAX));
    let mut chunk = vec![0_u8; RANGE_CHUNK_BYTES];
    let mut position: u64 = 0;
    loop {
        let count = match file.read(&mut chunk) {
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            read => read?,
        };
        if count == 0 {
            break;
        }
        let bytes = &chunk[..count];
        hasher.update(bytes);
        let chunk_start = position;
        position += count as u64;
        ensure!(
            position <= RANGE_FILE_MAX as u64,
            DomainRefusalCode::FileGrew.limit(None, "file_bytes_lte", RANGE_FILE_MAX as u64, position)
        );
        let (low, high) = (start.max(chunk_start), end.min(position));
        if low < high {
            window.extend_from_slice(&bytes[(low - chunk_start) as usize..(high - chunk_start) as usize]);
        }
    }
    let skip = window
        .iter()
        .take(UTF8_CONTINUATION_MAX)
        .take_while(|byte| (**byte & 0xC0) == 0x80)
        .count();
    let body = &window[skip..];
    let reaches_end = start.saturating_add(window.len() as u64) >= position;
    let valid = match std::str::from_utf8(body) {
        // A character cut by the range end continues in the next read; one cut by the end
        // of the file never completes, so it refuses as not UTF-8 like a whole read does.
        Err(error) if error.error_len().is_none() && !reaches_end => error.valid_up_to(),
        _ => body.len(),
    };
    let content = String::from_utf8(body[..valid].to_vec())?;
    let offset = start.min(position) + skip as u64;
    let after = offset + valid as u64;
    Ok(RangeRead {
        sha256: format!("{:x}", hasher.finalize()),
        file_bytes: position,
        offset,
        content,
        next_offset: (after < position).then_some(after),
    })
}
#[derive(Serialize)]
pub(crate) struct ReadFile<'a> {
    name: &'a str,
    pub(crate) sha256: String,
    pub(crate) content: String,
}

pub fn read(name: &str) -> Result<ReadFile<'_>> {
    let (dir, leaf) = target(name)?;
    read_below(&dir, &leaf, name)
}

/// The text of LEAF in the opened folder DIR; NAME is what the reader called it.
pub(crate) fn read_below<'a>(dir: &File, leaf: &CStr, name: &'a str) -> Result<ReadFile<'a>> {
    let data = read_at(dir, leaf)?;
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
pub(crate) struct ExternalReadFile {
    pub(crate) canonical_path: String,
    pub(crate) sha256: String,
    pub(crate) content: String,
}

/// Where an absolute `read_file` / `count_bytes` path resolves.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ExternalReadTarget {
    /// Absolute path that resolves to a valid workspace-relative target.
    InsideWorkspace(String),
    /// A canonical path outside the workspace (or a hidden workspace path). It is read
    /// directly, with no approval card: the owner's 2026-12-10 ruling follows Codex's default,
    /// where reading needs no approval and writes do (SYN-6688).
    OutsideWorkspace(String),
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
    open_external_regular_within(canonical_path, MAX as u64)
}

fn open_external_regular_within(canonical_path: &str, max: u64) -> Result<File> {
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
        meta.len() <= max,
        DomainRefusalCode::BoundedRegularFileRequired.limit(None, "file_bytes_lte", max, meta.len())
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

/// Refuse PATH when it is in a folder the person put off limits, also after its card was approved.
pub(crate) fn refuse_off_limits(path: &Path) -> Result<()> {
    match crate::off_limits::refused(path) {
        Some(_) => Err(DomainRefusalCode::OffLimits.required(None, "target_not_off_limits").into()),
        None => Ok(()),
    }
}

/// Refuse a direct read of a person's notebooks. PATH may be relative; one that is not there is left
/// to the read itself.
pub(crate) fn refuse_notebook(path: &Path) -> Result<()> {
    match std::fs::canonicalize(path) {
        Ok(real) if crate::notebook_privacy::is_private(&real) => {
            Err(DomainRefusalCode::HiddenTargetRefused.required(None, "target_not_hidden").into())
        }
        _ => Ok(()),
    }
}

/// Resolve an explicit absolute path for `read_file` / `count_bytes`. A missing file refuses as
/// `target_not_found`; a path inside the workspace comes back workspace-relative; any other
/// path comes back canonical, for `read_external` or `read_external_range`.
pub(crate) fn resolve_external(raw: &str) -> Result<ExternalReadTarget> {
    validate_external_path(raw)?;
    let canonical = std::fs::canonicalize(raw).map_err(path_error)?;
    refuse_off_limits(&canonical)?;
    refuse_notebook(&canonical)?;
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
    Ok(ExternalReadTarget::OutsideWorkspace(canonical_str))
}

/// Read all of the regular UTF-8 file at CANONICAL_PATH, at most one read's worth.
pub(crate) fn read_external(canonical_path: &str) -> Result<ExternalReadFile> {
    let data = read_external_bytes(canonical_path)?;
    let sha256 = format!("{:x}", Sha256::digest(&data));
    let content = String::from_utf8(data)?;
    Ok(ExternalReadFile {
        canonical_path: canonical_path.to_owned(),
        sha256,
        content,
    })
}

/// Read RANGE of the regular file at CANONICAL_PATH, up to the ranged-read file cap.
pub(crate) fn read_external_range(canonical_path: &str, range: ByteRange) -> Result<RangeRead> {
    range_of(open_external_regular_within(canonical_path, RANGE_FILE_MAX as u64)?, range)
}

/// Select a top-level JSON array entry at an admitted absolute path.
pub(crate) fn read_external_json_index(canonical_path: &str, index: u64) -> Result<JsonRead> {
    json_selection::read(
        open_external_regular_within(canonical_path, RANGE_FILE_MAX as u64)?,
        index,
    )
}

/// Deliver a `read_external` card: re-read the exact canonical file and verify its SHA-256 still
/// matches the approved proposal.
pub(crate) fn read_external_pinned(
    canonical_path: &str,
    expected_sha256: &str,
) -> Result<ExternalReadFile> {
    validate_external_path(canonical_path)?;
    let resolved = std::fs::canonicalize(canonical_path).map_err(path_error)?;
    refuse_off_limits(&resolved)?;
    let resolved_str = resolved
        .to_str()
        .ok_or_else(|| DomainRefusalCode::InvalidTarget.required(None, "external_path_utf8"))?;
    ensure!(
        resolved_str == canonical_path,
        DomainRefusalCode::TargetRevisionConflict.required(None, "external_path_matches")
    );
    let file = read_external(canonical_path)?;
    ensure!(
        file.sha256 == expected_sha256,
        DomainRefusalCode::TargetRevisionConflict.required(None, "target_revision_matches")
    );
    Ok(file)
}

#[derive(Serialize, Deserialize, Debug, Default, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    #[default]
    Create,
    Replace,
    CountBytes,
    /// One read of one credential file (`credential_read`), or, in a journal from before SYN-6688
    /// (2026-12-10), of any file outside the workspace. Delivered by `read_external_pinned`.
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
    /// An approval-gated change to an automation (SUB-635..640); delivery applies it.
    Automation,
    /// An approval-gated memory adoption (Tanha, MEMORY_V01_API.md): delivery records the
    /// approval in the journal only; the pack writes the memory repo through the memory API.
    MemoryAdopt,
    /// An approval-gated MCP write (MCP_PLAN.md §4.3): delivery runs the host `call` op.
    McpCall,
    PluginRead,
    /// An approval-gated agent-written script run as a confined background job (SYN-6629).
    ScriptLaunch,
    /// An approval-gated shell command run as a confined detached job (SYN-6712); delivery
    /// starts `synth_code.command_launch` through the retained effect root (not a file write).
    CommandRun,
    /// An approval-gated Temper or Jesterky swarm launch (paid spend); delivery spawns the
    /// detached swarm worker and wakes Core on completion.
    SwarmLaunch,
    /// An approval-gated subagent concurrency/per-run cap expansion for the active run; delivery
    /// commits inside the journal transaction without touching the filesystem.
    ExpandCapacity,
    /// An approval-gated launch of an isolated outside boxed agent (`codex`, `mirror`, `grok-build`).
    BoxAgentLaunch,
    /// A change that lets more companies get the project's text (`security_change`, SUB-1523).
    SecurityChange,
    /// A push, an issue, a comment or a pull request that code makes with the person's key (`outside_write`, SUB-1527).
    OutsideWrite,
}

impl Action {
    pub(crate) fn is_research(&self) -> bool {
        matches!(
            self,
            Self::HillclimbLaunch | Self::GlyphMount | Self::WorkspaceEvaluate | Self::WorkspaceCompare | Self::EnablePack | Self::ScriptLaunch
        )
    }

    /// Only an agent's turn asks for these: its tool checks the content before a card exists. A
    /// client that wants one uses the command made for it.
    pub(crate) fn needs_a_turn(&self) -> bool {
        match self {
            Self::AgentProfile | Self::MonitorProbe | Self::Automation | Self::McpCall | Self::PluginRead | Self::ReadExternal | Self::SwarmLaunch | Self::ExpandCapacity | Self::BoxAgentLaunch | Self::SecurityChange | Self::OutsideWrite => true,
            Self::HillclimbLaunch | Self::GlyphMount | Self::WorkspaceEvaluate | Self::EnablePack | Self::ScriptLaunch => true,
            Self::Create | Self::Replace | Self::CountBytes | Self::WorkspaceCompare | Self::MemoryAdopt | Self::CommandRun => false,
        }
    }

    /// Delivered inside the settling journal transaction, never on the filesystem.
    pub(crate) fn is_journal(&self) -> bool {
        matches!(self, Self::AgentProfile | Self::MonitorProbe | Self::Automation | Self::MemoryAdopt | Self::ExpandCapacity)
    }
}
