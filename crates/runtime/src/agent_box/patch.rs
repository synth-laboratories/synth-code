//! What a box gives back: its changed files, measured against what went in. None of it is trusted.
use std::{
    collections::BTreeSet,
    io::{self, Read},
};

use engine_core::limits::{BOX_PATCH_BYTES_MAX, BOX_WORK_BYTES_MAX};
use sha2::{Digest, Sha256};

use super::{
    BoxPath,
    archive::{self, Kind},
    package::{LeftOut, Sent, SentFile, closed_name},
};

#[derive(Debug, Default)]
pub(crate) struct BoxPatch {
    pub(crate) changes: Vec<PatchEntry>,
    /// Changes that a patch does not carry, and why.
    pub(crate) refused: Vec<LeftOut>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct PatchEntry {
    pub(crate) path: BoxPath,
    pub(crate) change: Change,
}

/// `before` is the SHA-256 of the file that went in.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum Change {
    Added { bytes: Vec<u8>, executable: bool },
    Changed { before: String, bytes: Vec<u8>, executable: bool },
    Deleted { before: String },
}

impl BoxPatch {
    /// Read the archive INPUT of a box's work folder. SENT and LEFT_OUT say what went in.
    pub(super) fn read(input: &mut dyn Read, sent: &Sent, left_out: &[LeftOut]) -> io::Result<Self> {
        let mut patch = Self::default();
        let mut seen = BTreeSet::new();
        let mut kept: u64 = 0;
        archive::read(input, BOX_WORK_BYTES_MAX, &mut |entry, content| {
            if entry.path.is_empty() || entry.kind == Kind::Folder {
                return Ok(());
            }
            let Ok(path) = BoxPath::parse(&entry.path) else {
                patch.refuse(entry.path, "its name cannot be carried");
                return Ok(());
            };
            seen.insert(path.clone());
            let executable = match entry.kind {
                Kind::File { executable } => executable,
                Kind::Link { target } if sent.links.get(&path) == Some(&target) => return Ok(()),
                Kind::Link { .. } => {
                    patch.refuse(entry.path, "a link");
                    return Ok(());
                }
                Kind::Other | Kind::Folder => {
                    patch.refuse(entry.path, "not a plain file");
                    return Ok(());
                }
            };
            let budget = BOX_PATCH_BYTES_MAX - kept;
            let (sha256, bytes) = digest(content, budget)?;
            let now = SentFile { sha256, executable };
            let before = sent.files.get(&path);
            if before == Some(&now) {
                return Ok(());
            }
            if let Some(why) = closed(path.as_str(), left_out) {
                patch.refuse(entry.path, why);
                return Ok(());
            }
            let Some(bytes) = bytes else {
                return Err(io::Error::new(io::ErrorKind::InvalidData, format!("the changes hold more than {BOX_PATCH_BYTES_MAX} bytes")));
            };
            kept += bytes.len() as u64;
            let change = match before {
                None => Change::Added { bytes, executable },
                Some(before) => Change::Changed { before: before.sha256.clone(), bytes, executable },
            };
            patch.changes.push(PatchEntry { path, change });
            Ok(())
        })?;
        for (path, before) in sent.files.iter().filter(|(path, _)| !seen.contains(path)) {
            patch.changes.push(PatchEntry { path: path.clone(), change: Change::Deleted { before: before.sha256.clone() } });
        }
        for path in sent.links.keys().filter(|path| !seen.contains(path)) {
            patch.refuse(path.as_str().to_owned(), "a removed link");
        }
        patch.changes.sort_by(|one, other| one.path.cmp(&other.path));
        patch.refused.sort_by(|one, other| one.path.cmp(&other.path));
        Ok(patch)
    }

    fn refuse(&mut self, path: String, why: &'static str) {
        self.refused.push(LeftOut { path, why });
    }
}

/// Why a change at PATH is not carried: the name is closed, or something stayed out there that the agent did not see.
fn closed(path: &str, left_out: &[LeftOut]) -> Option<&'static str> {
    closed_name(path).or_else(|| {
        let below = |left: &LeftOut| path.strip_prefix(left.path.as_str()).is_some_and(|rest| rest.is_empty() || rest.starts_with('/'));
        left_out.iter().any(below).then_some("something with this name did not go into the box")
    })
}

/// The digest of CONTENT, and its bytes when there are at most BUDGET.
fn digest(content: &mut dyn Read, budget: u64) -> io::Result<(String, Option<Vec<u8>>)> {
    let mut hasher = Sha256::new();
    let mut kept = Some(Vec::new());
    let mut chunk = vec![0_u8; 65_536];
    loop {
        let count = content.read(&mut chunk)?;
        if count == 0 {
            return Ok((format!("{:x}", hasher.finalize()), kept));
        }
        hasher.update(&chunk[..count]);
        if kept.as_ref().is_some_and(|kept: &Vec<u8>| (kept.len() + count) as u64 > budget) {
            kept = None;
        }
        if let Some(kept) = &mut kept {
            kept.extend_from_slice(&chunk[..count]);
        }
    }
}
