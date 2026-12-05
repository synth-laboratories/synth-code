use crate::domain_refusal::{DomainRefusalCode, ValidationRefusal};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    ffi::{CStr, CString},
    fs::File,
    io::Read,
    os::fd::{AsRawFd, FromRawFd},
};

const MAX: usize = 24 * 1024;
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
    let data = read_at(dir, leaf)?;
    ensure!(
        format!("{:x}", Sha256::digest(&data)) == expected,
        DomainRefusalCode::TargetRevisionConflict.required(None, "target_revision_matches")
    );
    Ok(())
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

#[derive(Serialize, Deserialize, Debug, Default, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    #[default]
    Create,
    Replace,
    CountBytes,
}
