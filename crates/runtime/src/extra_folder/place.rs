//! Which folders can never be given, whoever asks.
//!
//! Places are compared by device and inode, not by words: other letter case, another unicode form,
//! a link and a second mount of one folder are all the same place. A place that does not exist is
//! judged by the nearest folder above it that does.

use super::FolderFault;
use crate::credential_files;
use crate::notebook_privacy::owner_folders;
use anyhow::Result;
use rusqlite::Connection;
use std::fs::File;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

pub(super) const PATH_BYTES_MAX: usize = engine_core::limits::EXTRA_FOLDER_PATH_BYTES_MAX;

/// Folders of the system and of installed programs.
const SYSTEM: [&str; 18] = [
    "/System",
    "/Library",
    "/Applications",
    "/usr",
    "/bin",
    "/sbin",
    "/etc",
    "/opt",
    "/dev",
    "/proc",
    "/sys",
    "/boot",
    "/root",
    "/run",
    "/var/db",
    "/var/lib",
    "/var/root",
    "/var/log",
];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct Identity {
    pub(super) device: u64,
    pub(super) inode: u64,
}

impl Identity {
    /// The place that PATH leads to; `None` when there is none.
    pub(super) fn of(path: &Path) -> Option<Self> {
        std::fs::metadata(path).ok().map(|facts| Self {
            device: facts.dev(),
            inode: facts.ino(),
        })
    }
}

/// What stands around the folder: the places that it may neither lie in nor hold.
pub(super) struct Around {
    pub(super) home: Option<PathBuf>,
    pub(super) closed: Vec<(FolderFault, PathBuf)>,
    pub(super) local: fn(&File) -> std::io::Result<bool>,
}

impl Around {
    /// This process's own surroundings; DB adds the folder of the runtime's state.
    pub(super) fn here(db: Option<&Connection>) -> Result<Self> {
        let home = std::env::var_os("HOME")
            .filter(|home| !home.is_empty())
            .map(PathBuf::from);
        let mut closed: Vec<(FolderFault, PathBuf)> = Vec::new();
        let mut close = |fault, places: Vec<PathBuf>| {
            closed.extend(places.into_iter().map(|place| (fault, place)))
        };
        close(FolderFault::SynthCode, credential_files::own_folders());
        close(FolderFault::SynthCode, owner_folders());
        close(FolderFault::Credentials, credential_files::places());
        close(FolderFault::OffLimits, crate::off_limits::folders().map_err(|refusal| anyhow::anyhow!(refusal.cause))?);
        if crate::off_limits::project_only().map_err(|refusal| anyhow::anyhow!(refusal.cause))? {
            close(FolderFault::OffLimits, vec![PathBuf::from("/")]);
        }
        close(FolderFault::Project, vec![std::env::current_dir()?]);
        close(
            FolderFault::System,
            home.iter().map(|home| home.join("Library")).collect(),
        );
        close(
            FolderFault::System,
            SYSTEM.iter().map(PathBuf::from).collect(),
        );
        if let Some(db) = db.filter(|db| db.path().is_some_and(|path| !path.is_empty())) {
            close(
                FolderFault::SynthCode,
                vec![crate::research_actions::state_directory(db)?],
            );
        }
        Ok(Self {
            home,
            closed,
            local,
        })
    }
}

/// The real path and identity of the folder the person named, when it can be given.
pub(super) fn resolved(raw: &str, around: &Around) -> Result<(PathBuf, Identity), FolderFault> {
    let named = Path::new(raw);
    if !named.is_absolute() {
        return Err(FolderFault::NotAbsolute);
    }
    let path = named.canonicalize().map_err(|_| FolderFault::Missing)?;
    let identity = allowed(&path, around)?;
    Ok((path, identity))
}

/// Whether PATH, which has no links, can be the folder. The person's own word does not change it.
pub(super) fn allowed(path: &Path, around: &Around) -> Result<Identity, FolderFault> {
    let words = path.to_str().ok_or(FolderFault::Name)?;
    if words.len() > PATH_BYTES_MAX || !words.chars().all(super::plain) {
        return Err(FolderFault::Name);
    }
    let directory = open_directory(path)?;
    let own = Identity::of(path).ok_or(FolderFault::Missing)?;
    let above = line(path);
    let home = around.home.as_deref().map(line).unwrap_or_default();
    if path.parent().is_none() || home.contains(&own) {
        return Err(FolderFault::HoldsHome);
    }
    for (fault, place) in &around.closed {
        let closed = Identity::of(place);
        // A home inside a system place (`/root`) is the person's own; what it holds is judged by the rest.
        if *fault == FolderFault::System && closed.is_some_and(|closed| home.contains(&closed)) {
            continue;
        }
        if closed.is_some_and(|closed| above.contains(&closed)) || line(place).contains(&own) {
            return Err(*fault);
        }
    }
    if credential_files::holds_or_lies_in_place(path) {
        return Err(FolderFault::Credentials);
    }
    if path.iter().any(|part| part.as_bytes().starts_with(b".")) {
        return Err(FolderFault::Hidden);
    }
    if !(around.local)(&directory).map_err(|_| FolderFault::Network)? {
        return Err(FolderFault::Network);
    }
    Ok(own)
}

/// PATH and every folder above it, as places, after links are followed.
fn line(path: &Path) -> Vec<Identity> {
    let found = path.ancestors().find_map(|above| above.canonicalize().ok());
    found
        .iter()
        .flat_map(|real| real.ancestors())
        .filter_map(Identity::of)
        .collect()
}

/// The folder at PATH itself; a link there is not followed.
pub(super) fn open_directory(path: &Path) -> Result<File, FolderFault> {
    std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)
        .map_err(|error| match error.raw_os_error() {
            Some(libc::ELOOP) => FolderFault::Changed,
            Some(libc::ENOTDIR)
                if std::fs::symlink_metadata(path).is_ok_and(|facts| facts.is_symlink()) =>
            {
                FolderFault::Changed
            }
            Some(libc::ENOTDIR) => FolderFault::NotAFolder,
            _ => FolderFault::Missing,
        })
}

/// Whether the folder is on a disk of this computer. A shared volume can be changed, and exchanged,
/// by others while a check runs.
fn local(folder: &File) -> std::io::Result<bool> {
    use std::os::fd::AsRawFd;
    let mut facts = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: the descriptor is open and the buffer has the size that fstatfs fills.
    if unsafe { libc::fstatfs(folder.as_raw_fd(), facts.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    // SAFETY: fstatfs succeeded, so it filled the whole structure.
    Ok(on_this_computer(&unsafe { facts.assume_init() }))
}

#[cfg(target_os = "macos")]
pub(super) fn on_this_computer(facts: &libc::statfs) -> bool {
    facts.f_flags & libc::MNT_LOCAL.cast_unsigned() != 0
}

/// Linux marks no volume as local: these are the network ones, and FUSE, which carries sshfs.
#[cfg(not(target_os = "macos"))]
pub(super) fn on_this_computer(facts: &libc::statfs) -> bool {
    const NETWORK: [u32; 10] = [
        0x6969,      // NFS
        0x517B,      // SMB
        0xFF53_4D42, // CIFS
        0xFE53_4D42, // SMB2
        0x6573_5546, // FUSE
        0x0102_1997, // 9P
        0x00C3_6400, // Ceph
        0x5346_414F, // AFS
        0x6B41_4653, // kAFS
        0x7375_7245, // Coda
    ];
    // The kernel's magic numbers have 32 bits; the field is wider, or signed, on some machines.
    #[allow(
        clippy::cast_possible_truncation,
        clippy::cast_sign_loss,
        clippy::unnecessary_cast
    )]
    let kind = facts.f_type as u32;
    !NETWORK.contains(&kind)
}
