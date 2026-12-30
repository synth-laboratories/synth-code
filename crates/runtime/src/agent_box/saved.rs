//! The last changes of a box, kept in the state folder, so that they outlive the box.
//!
//! One file per session: a line of JSON that lists the changes, then the bytes of the changed files
//! in the same order. It came out of a box: nothing is copied from it before the person has seen it.
use std::{
    fs::{self, OpenOptions},
    io::{self, Write},
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    path::{Path, PathBuf},
};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::{
    BoxFault, BoxPath, BoxRefusal, BoxStage,
    patch::{BoxPatch, Change, PatchEntry},
    session::LeftOutRow,
};

const FOLDER: &str = "agent-box";

/// The files that are kept for one session.
#[derive(Clone, Copy)]
pub(super) enum Shelf {
    /// What the box changed and nobody copied yet.
    Changes,
    /// The approved files, all as added, for the check of what comes back.
    Package,
    /// What the person copied since the box was made, for the same check.
    Copied,
}

impl Shelf {
    const fn name(self) -> &'static str {
        match self {
            Self::Changes => "changes",
            Self::Package => "package",
            Self::Copied => "copied",
        }
    }
}

/// What a client shows of the kept changes without reading them.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(crate) struct Summary {
    pub(super) files: usize,
    pub(super) bytes: u64,
    /// Changes that are not carried.
    pub(super) refused: usize,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Kind {
    Added,
    Changed,
    Deleted,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Row {
    path: String,
    kind: Kind,
    before: Option<String>,
    bytes: u64,
    executable: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Head {
    /// Always true: for whoever finds the file.
    untrusted: bool,
    changes: Vec<Row>,
    refused: Vec<LeftOutRow>,
}

#[derive(Default)]
pub(super) struct Saved {
    pub(super) changes: Vec<PatchEntry>,
    pub(super) refused: Vec<LeftOutRow>,
}

impl From<BoxPatch> for Saved {
    fn from(patch: BoxPatch) -> Self {
        Self { changes: patch.changes, refused: patch.refused.iter().map(LeftOutRow::from).collect() }
    }
}

fn fault(cause: &str) -> BoxRefusal {
    BoxRefusal::new(BoxFault::NotCopied, BoxStage::CopyBack, cause)
}

impl Change {
    pub(super) const fn kind(&self) -> Kind {
        match self {
            Self::Added { .. } => Kind::Added,
            Self::Changed { .. } => Kind::Changed,
            Self::Deleted { .. } => Kind::Deleted,
        }
    }

    /// The new content, and whether it is a program.
    pub(super) fn after(&self) -> Option<(&[u8], bool)> {
        match self {
            Self::Added { bytes, executable } | Self::Changed { bytes, executable, .. } => Some((bytes, *executable)),
            Self::Deleted { .. } => None,
        }
    }

    pub(super) fn before(&self) -> Option<&str> {
        match self {
            Self::Added { .. } => None,
            Self::Changed { before, .. } | Self::Deleted { before } => Some(before),
        }
    }
}

impl Saved {
    fn place(shelf: Shelf, state: &Path, run: &str) -> PathBuf {
        // A digest: a run's name is not made to be a file's name.
        state.join(FOLDER).join(shelf.name()).join(format!("{:x}", Sha256::digest(run)))
    }

    pub(super) fn summary(&self) -> Summary {
        let bytes = self.changes.iter().filter_map(|entry| entry.change.after()).map(|(bytes, _)| bytes.len() as u64).sum();
        Summary { files: self.changes.len(), bytes, refused: self.refused.len() }
    }

    fn head(&self) -> Head {
        let changes = self.changes.iter().map(|PatchEntry { path, change }| {
            let (bytes, executable) = change.after().map_or((0, false), |(bytes, executable)| (bytes.len() as u64, executable));
            Row { path: path.as_str().to_owned(), kind: change.kind(), before: change.before().map(str::to_owned), bytes, executable }
        });
        Head { untrusted: true, changes: changes.collect(), refused: self.refused.clone() }
    }

    fn write(&self, out: &mut dyn Write) -> io::Result<()> {
        serde_json::to_writer(&mut *out, &self.head())?;
        out.write_all(b"\n")?;
        self.changes.iter().filter_map(|entry| entry.change.after()).try_for_each(|(bytes, _)| out.write_all(bytes))
    }

    /// One digest for all that is kept: every path, every byte and what is not carried.
    pub(super) fn digest(&self) -> Result<String, BoxRefusal> {
        let mut hasher = Sha256::new();
        self.write(&mut hasher).map_err(|error| fault(&error.to_string()))?;
        Ok(format!("{:x}", hasher.finalize()))
    }

    /// Keep these changes of RUN in the place of the ones before.
    pub(super) fn keep(&self, state: &Path, run: &str) -> Result<Summary, BoxRefusal> {
        self.keep_on(Shelf::Changes, state, run)
    }

    pub(super) fn keep_on(&self, shelf: Shelf, state: &Path, run: &str) -> Result<Summary, BoxRefusal> {
        let write = || -> io::Result<()> {
            fs::DirBuilder::new().recursive(true).mode(0o700).create(state.join(FOLDER).join(shelf.name()))?;
            let place = Self::place(shelf, state, run);
            let new = place.with_extension("new");
            let mut file = io::BufWriter::new(OpenOptions::new().write(true).create(true).truncate(true).mode(0o600).open(&new)?);
            self.write(&mut file)?;
            file.into_inner().map_err(io::Error::from)?.sync_all()?;
            fs::rename(new, place)
        };
        write().map_err(|error| fault(&format!("the changes could not be kept: {error}")))?;
        Ok(self.summary())
    }

    /// The kept changes of RUN; `None` when it never changed a file.
    pub(super) fn load(state: &Path, run: &str) -> Result<Option<Self>, BoxRefusal> {
        Self::load_from(Shelf::Changes, state, run)
    }

    /// The names in OVER take the place of the same names here.
    pub(super) fn covered_by(mut self, over: &Self) -> Self {
        self.changes.retain(|entry| over.changes.iter().all(|new| new.path != entry.path));
        self.changes.extend(over.changes.iter().cloned());
        self
    }

    pub(super) fn load_from(shelf: Shelf, state: &Path, run: &str) -> Result<Option<Self>, BoxRefusal> {
        let unreadable = |cause: &str| fault(&format!("the kept changes cannot be read: {cause}"));
        let whole = match fs::read(Self::place(shelf, state, run)) {
            Ok(whole) => whole,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(unreadable(&error.to_string())),
        };
        let cut = whole.iter().position(|byte| *byte == b'\n').ok_or_else(|| unreadable("it has no list"))?;
        let (head, mut rest) = (&whole[..cut], &whole[cut + 1..]);
        let head: Head = serde_json::from_slice(head).map_err(|error| unreadable(&error.to_string()))?;
        let mut changes = Vec::with_capacity(head.changes.len());
        for row in head.changes {
            let path = BoxPath::parse(&row.path)?;
            let length = usize::try_from(row.bytes).map_err(|_| unreadable("a length"))?;
            let (bytes, after) = rest.split_at_checked(length).ok_or_else(|| unreadable("it is cut off"))?;
            rest = after;
            let (bytes, executable) = (bytes.to_vec(), row.executable);
            let change = match (row.kind, row.before) {
                (Kind::Added, None) => Change::Added { bytes, executable },
                (Kind::Changed, Some(before)) => Change::Changed { before, bytes, executable },
                (Kind::Deleted, Some(before)) => Change::Deleted { before },
                _ => return Err(unreadable("a change of no known kind")),
            };
            changes.push(PatchEntry { path, change });
        }
        Ok(Some(Self { changes, refused: head.refused }))
    }
}
