//! What goes into a box: a copy of the files of one folder, and nothing that a link leads to.
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::CString,
    fs::{File, Metadata},
    io::{self, Read, Write},
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::Arc,
};

use engine_core::limits::{BOX_PACKAGE_BYTES_MAX, BOX_PACKAGE_FILES_MAX};
use serde::Serialize;
use sha2::{Digest, Sha256};

use super::{
    BoxContents, BoxFault, BoxPath, BoxRefusal, BoxStage, approved::ExactFile, archive,
    patch::{Change, PatchEntry},
};
use crate::{credential_files, files::open_at, off_limits};

/// One name that did not go in. Everything below a folder stays out with it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct LeftOut {
    pub(crate) path: String,
    pub(crate) why: &'static str,
}

struct Listed {
    path: BoxPath,
    bytes: u64,
    executable: bool,
    body: Body,
}

enum Body {
    InFolder {
        root: Arc<File>,
        /// Its name in the package folder.
        source: BoxPath,
        facts: Metadata,
        /// SHA-256 of the file's bytes pinned when the package was checked or approved.
        sha256: String,
    },
    Held(Vec<u8>),
}

impl Listed {
    fn in_folder(root: Arc<File>, path: BoxPath, source: BoxPath, facts: Metadata, sha256: String) -> Self {
        Self { path, bytes: facts.len(), executable: executable(&facts), body: Body::InFolder { root, source, facts, sha256 } }
    }

    /// Its bytes, to be read once. A file that is not the one that was listed is refused.
    fn open(&self) -> io::Result<Box<dyn Read + '_>> {
        let (root, source, listed) = match &self.body {
            Body::Held(bytes) => return Ok(Box::new(bytes.as_slice())),
            Body::InFolder { root, source, facts, .. } => (root, source, facts),
        };
        let at = Package::reach(root, source)?;
        let facts = at.metadata()?;
        let same = facts.is_file()
            && facts.nlink() == 1
            && (facts.dev(), facts.ino(), facts.len()) == (listed.dev(), listed.ino(), listed.len())
            && (facts.mtime(), facts.mtime_nsec(), facts.ctime(), facts.ctime_nsec())
                == (listed.mtime(), listed.mtime_nsec(), listed.ctime(), listed.ctime_nsec());
        if !same {
            return Err(self.changed());
        }
        Ok(Box::new(at))
    }

    fn changed(&self) -> io::Error {
        io::Error::other(format!("{} changed while the package was copied", self.path.as_str()))
    }

    /// Whether SHA256, of what was read, matches the bytes pinned when the package was checked.
    fn require(&self, sha256: &str) -> io::Result<()> {
        match &self.body {
            Body::InFolder { sha256: pinned, .. } if pinned != sha256 => Err(self.changed()),
            _ => Ok(()),
        }
    }
}

/// One file that the runtime holds for a box.
#[derive(Clone, Debug, Eq, PartialEq)]
pub(crate) struct HeldFile {
    pub(crate) bytes: Vec<u8>,
    pub(crate) executable: bool,
}

/// The files of a package folder, listed and not yet read.
pub(super) struct Package {
    folders: Vec<BoxPath>,
    files: Vec<Listed>,
    links: BTreeMap<BoxPath, String>,
    pub(super) left_out: Vec<LeftOut>,
    /// What the person closed to agents: folders, and files by their label.
    closed: Vec<PathBuf>,
}

/// What a box got: the measure for its patch.
#[derive(Default)]
pub(super) struct Sent {
    pub(super) files: BTreeMap<BoxPath, SentFile>,
    pub(super) links: BTreeMap<BoxPath, String>,
}

#[derive(PartialEq, Eq)]
pub(super) struct SentFile {
    pub(super) sha256: String,
    pub(super) executable: bool,
}

/// Why nothing goes in, or comes out, at PATH: a repository's history or a file with credentials.
pub(super) fn closed_name(path: &str) -> Option<&'static str> {
    if path.split('/').any(|part| part.eq_ignore_ascii_case(".git")) {
        return Some("the repository's history");
    }
    credential_files::credential_file(path).map(|_| "it can hold credentials")
}

pub(super) fn executable(facts: &Metadata) -> bool {
    facts.mode() & 0o100 != 0
}

fn refused(cause: &str) -> BoxRefusal {
    BoxRefusal::new(BoxFault::PackageRefused, BoxStage::Prepare, cause)
}

/// The folders that FILES need, a folder before what it holds.
fn folders_of(files: &[Listed]) -> Result<Vec<BoxPath>, BoxRefusal> {
    let mut folders = BTreeSet::new();
    for file in files {
        for (end, _) in file.path.as_str().match_indices('/') {
            folders.insert(BoxPath::parse(&file.path.as_str()[..end])?);
        }
    }
    let names: BTreeSet<&BoxPath> = files.iter().map(|file| &file.path).collect();
    if names.len() != files.len() || names.iter().any(|name| folders.contains(*name)) {
        return Err(refused("two files of the package have the same place"));
    }
    Ok(folders.into_iter().collect())
}

impl Package {
    pub(super) fn of_contents(contents: &BoxContents) -> Result<Self, BoxRefusal> {
        match contents {
            BoxContents::Folder(folder) => Self::list(folder),
            BoxContents::Exact(folder, files) => Self::exact(folder, files),
            BoxContents::Held(files) => {
                let files: Vec<Listed> = files.iter().map(|(path, HeldFile { bytes, executable })| Listed {
                    path: path.clone(), bytes: bytes.len() as u64, executable: *executable, body: Body::Held(bytes.clone()),
                }).collect();
                Self { folders: folders_of(&files)?, files, links: BTreeMap::new(), left_out: Vec::new(), closed: Vec::new() }.fits()
            }
        }
    }

    /// Every file of the package, read now.
    pub(super) fn read(&self) -> io::Result<Vec<PatchEntry>> {
        self.files.iter().map(|listed| {
            let mut bytes = Vec::new();
            listed.open()?.read_to_end(&mut bytes)?;
            listed.require(&format!("{:x}", Sha256::digest(&bytes)))?;
            Ok(PatchEntry { path: listed.path.clone(), change: Change::Added { bytes, executable: listed.executable } })
        }).collect()
    }

    /// All of FOLDER, or exactly FILES of it.
    pub(super) fn of(folder: &Path, files: Option<&[ExactFile]>) -> Result<Self, BoxRefusal> {
        files.map_or_else(|| Self::list(folder), |files| Self::exact(folder, files))
    }

    /// Exactly FILES of FOLDER. One that is not as approved refuses all of them.
    fn exact(folder: &Path, files: &[ExactFile]) -> Result<Self, BoxRefusal> {
        let root = File::open(folder).map(Arc::new).map_err(|error| refused(&format!("the project folder cannot be read: {error}")))?;
        if files.len() > BOX_PACKAGE_FILES_MAX {
            return Err(refused(&format!("the package holds more than {BOX_PACKAGE_FILES_MAX} files")));
        }
        let mut package = Self { folders: Vec::new(), files: Vec::new(), links: BTreeMap::new(), left_out: Vec::new(), closed: off_limits::folders().map_err(|closed| refused(&closed.cause))? };
        for file in files {
            let (path, source) = (BoxPath::parse(&file.path)?, BoxPath::parse(&file.source)?);
            if let Some(why) = closed_name(path.as_str()).or_else(|| closed_name(source.as_str())) {
                return Err(refused(&format!("{}: {why}", source.as_str())));
            }
            if package.closed.iter().any(|closed| off_limits::lies_in(&folder.join(source.as_str()), closed)) {
                return Err(refused(&format!("{}: off limits", source.as_str())));
            }
            let differs = || refused(&format!("{} is not the file that you approved. Nothing went into a box", source.as_str()));
            let mut held = Self::reach(&root, &source).map_err(|_| differs())?;
            let facts = held.metadata().map_err(|_| differs())?;
            if !facts.is_file() || facts.nlink() != 1 || facts.len() != file.bytes || executable(&facts) != file.executable {
                return Err(differs());
            }
            let mut hasher = Sha256::new();
            io::copy(&mut held, &mut hasher).map_err(|_| differs())?;
            if format!("{:x}", hasher.finalize()) != file.sha256 {
                return Err(differs());
            }
            package.files.push(Listed::in_folder(root.clone(), path, source, facts, file.sha256.clone()));
        }
        package.folders = folders_of(&package.files)?;
        package.fits()
    }

    fn fits(self) -> Result<Self, BoxRefusal> {
        let (_, bytes) = self.size();
        if bytes > BOX_PACKAGE_BYTES_MAX {
            return Err(refused(&format!("the package holds {bytes} bytes; a box takes {BOX_PACKAGE_BYTES_MAX}")));
        }
        Ok(self)
    }

    pub(super) fn list(folder: &Path) -> Result<Self, BoxRefusal> {
        Self::list_without(folder, off_limits::folders().map_err(|closed| refused(&closed.cause))?)
    }

    fn list_without(folder: &Path, closed: Vec<PathBuf>) -> Result<Self, BoxRefusal> {
        let unreadable = |error: io::Error| refused(&format!("the package folder cannot be read: {error}"));
        if !folder.is_absolute() {
            return Err(refused("name the package folder by its full path"));
        }
        let folder = folder.canonicalize().map_err(unreadable)?;
        if let Some(closed) = off_limits::refused(&folder) {
            return Err(refused(&closed.cause));
        }
        if credential_files::holds_or_lies_in_place(&folder) {
            return Err(refused("the package folder holds the folders of saved sign-ins; choose a smaller one"));
        }
        let root = File::open(&folder).map(Arc::new).map_err(unreadable)?;
        let facts = root.metadata().map_err(unreadable)?;
        if !facts.is_dir() {
            return Err(refused("the package is not a folder"));
        }
        let mut package = Self { folders: Vec::new(), files: Vec::new(), links: BTreeMap::new(), left_out: Vec::new(), closed };
        package.walk(&folder, &root, facts.dev())?;
        package.fits()
    }

    /// How many files, and their bytes.
    pub(super) fn size(&self) -> (usize, u64) {
        (self.files.len(), self.files.iter().map(|file| file.bytes).sum())
    }

    /// Names exactly this listing: each file as it stands, and what stays out. A file that came, went or was written since gives another.
    pub(super) fn digest(&self) -> String {
        let mut rows: Vec<String> = self.files.iter().map(|Listed { path, bytes, executable, body }| {
            let of = (path.as_str(), bytes, executable);
            match body {
                Body::InFolder { source, facts, sha256, root: _ } => {
                    let written = (facts.mtime(), facts.mtime_nsec(), facts.ctime(), facts.ctime_nsec());
                    format!("{:?}", ("file", of, source.as_str(), facts.dev(), facts.ino(), written, sha256.as_str()))
                }
                Body::Held(text) => format!("{:?}", ("held", of, format!("{:x}", Sha256::digest(text)))),
            }
        }).collect();
        rows.extend(self.folders.iter().map(|path| format!("{:?}", ("folder", path.as_str()))));
        rows.extend(self.links.iter().map(|(path, target)| format!("{:?}", ("link", path.as_str(), target))));
        rows.extend(self.left_out.iter().map(|left| format!("{:?}", ("out", &left.path, left.why))));
        rows.sort();
        format!("{:x}", Sha256::digest(rows.join("\n")))
    }

    fn walk(&mut self, root: &Path, held: &Arc<File>, device: u64) -> Result<(), BoxRefusal> {
        let mut open = vec![String::new()];
        let mut total_bytes: u64 = 0;
        while let Some(folder) = open.pop() {
            let here = root.join(&folder);
            let unreadable = |error: io::Error| refused(&format!("{folder} in the package cannot be read: {error}"));
            for entry in std::fs::read_dir(&here).map_err(unreadable)? {
                let entry = entry.map_err(unreadable)?;
                let name = entry.file_name();
                let shown = name.to_string_lossy();
                let shown = if folder.is_empty() { shown.into_owned() } else { format!("{folder}/{shown}") };
                let named = name.to_str().and_then(|_| BoxPath::parse(&shown).ok());
                let facts = entry.metadata().map_err(unreadable)?; // of the link itself
                let why = match &named {
                    None => Some("its name cannot be carried"),
                    Some(path) => self.why_not(&entry.path(), path, &facts, device),
                };
                let (Some(path), None) = (named, why) else {
                    self.left_out.push(LeftOut { path: shown, why: why.unwrap_or("its name cannot be carried") });
                    continue;
                };
                if facts.is_symlink() {
                    let target = std::fs::read_link(entry.path()).map_err(unreadable)?;
                    match target.to_str().filter(|target| stays_inside(path.as_str(), target)) {
                        Some(target) => drop(self.links.insert(path, target.to_owned())),
                        None => self.left_out.push(LeftOut { path: shown, why: "a link that leaves the package" }),
                    }
                } else if facts.is_dir() {
                    self.folders.push(path);
                    open.push(shown);
                } else {
                    let projected = total_bytes.saturating_add(facts.len());
                    if projected > BOX_PACKAGE_BYTES_MAX {
                        return Err(refused(&format!(
                            "the package holds {projected} bytes; a box takes {BOX_PACKAGE_BYTES_MAX}"
                        )));
                    }
                    let opened = Self::reach(held, &path).map_err(unreadable)?;
                    let opened_facts = opened.metadata().map_err(unreadable)?;
                    let same = opened_facts.is_file()
                        && opened_facts.nlink() == 1
                        && (opened_facts.dev(), opened_facts.ino()) == (facts.dev(), facts.ino());
                    if !same {
                        return Err(refused(&format!("{shown} changed while the package was listed")));
                    }
                    let next_bytes = total_bytes.saturating_add(opened_facts.len());
                    if next_bytes > BOX_PACKAGE_BYTES_MAX {
                        return Err(refused(&format!(
                            "the package holds {next_bytes} bytes; a box takes {BOX_PACKAGE_BYTES_MAX}"
                        )));
                    }
                    let mut hasher = Sha256::new();
                    let copied = io::copy(&mut opened.take(opened_facts.len().saturating_add(1)), &mut hasher)
                        .map_err(unreadable)?;
                    if copied != opened_facts.len() {
                        return Err(refused(&format!("{shown} changed while the package was listed")));
                    }
                    let sha256 = format!("{:x}", hasher.finalize());
                    total_bytes = next_bytes;
                    self.files.push(Listed::in_folder(held.clone(), path.clone(), path, opened_facts, sha256));
                }
                if self.files.len() + self.folders.len() + self.links.len() > BOX_PACKAGE_FILES_MAX {
                    return Err(refused(&format!("the package holds more than {BOX_PACKAGE_FILES_MAX} files")));
                }
            }
        }
        self.folders.sort(); // a folder before what it holds
        self.left_out.sort_by(|one, other| one.path.cmp(&other.path));
        Ok(())
    }

    fn why_not(&self, real: &Path, path: &BoxPath, facts: &Metadata, device: u64) -> Option<&'static str> {
        if let Some(why) = closed_name(path.as_str()) {
            return Some(why);
        }
        if facts.is_symlink() {
            return None;
        }
        if facts.dev() != device {
            return Some("on another disk");
        }
        if facts.is_dir() {
            return off_limits::refused(real).map(|_| "off limits");
        }
        if !facts.is_file() {
            return Some("not a file");
        }
        if self.closed.iter().any(|closed| off_limits::lies_in(real, closed)) {
            return Some("off limits");
        }
        // The other name can be a file that the person keeps apart.
        (facts.nlink() > 1).then_some("the file has a second name elsewhere")
    }

    /// Write all of the package to OUT. Each file is opened again without following a link.
    pub(super) fn send(&self, out: &mut dyn Write) -> io::Result<Sent> {
        let mut sent = Sent { files: BTreeMap::new(), links: self.links.clone() };
        for folder in &self.folders {
            archive::folder(out, folder.as_str())?;
        }
        for listed in &self.files {
            let mut content = Hashed { inner: listed.open()?, hasher: Sha256::new() };
            let executable = listed.executable;
            archive::file(out, listed.path.as_str(), executable, listed.bytes, &mut content)?;
            let sha256 = format!("{:x}", content.hasher.finalize());
            listed.require(&sha256)?;
            sent.files.insert(listed.path.clone(), SentFile { sha256, executable });
        }
        for (path, target) in &self.links {
            archive::link(out, path.as_str(), target)?;
        }
        archive::end(out)?;
        out.flush()?;
        Ok(sent)
    }

    /// NAME below ROOT, without following a link.
    fn reach(root: &File, name: &BoxPath) -> io::Result<File> {
        let mut parts = name.as_str().split('/').peekable();
        let mut at = root.try_clone()?;
        while let Some(part) = parts.next() {
            let kind = if parts.peek().is_some() { libc::O_DIRECTORY } else { libc::O_NONBLOCK };
            at = open_at(&at, &CString::new(part)?, libc::O_RDONLY | kind)?;
        }
        Ok(at)
    }
}

/// Whether a link at PATH to TARGET leads to a name inside the package.
fn stays_inside(path: &str, target: &str) -> bool {
    if target.is_empty() || target.starts_with('/') || target.contains(char::is_control) {
        return false;
    }
    let mut depth = path.split('/').count() - 1;
    target.split('/').all(|part| match part {
        "" | "." => true,
        ".." => depth.checked_sub(1).map(|above| depth = above).is_some(),
        _ => {
            depth += 1;
            true
        }
    })
}

struct Hashed<'a> {
    inner: Box<dyn Read + 'a>,
    hasher: Sha256,
}

impl Read for Hashed<'_> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let count = self.inner.read(buffer)?;
        self.hasher.update(&buffer[..count]);
        Ok(count)
    }
}

#[cfg(test)]
mod tests {
    use std::fs::OpenOptions;
    use std::io::{Seek, SeekFrom, Write};
    use std::os::unix::fs::MetadataExt;

    use anyhow::ensure;

    use super::{Body, Package};

    #[test]
    fn a_closed_file_stays_out_as_a_closed_folder_does() -> anyhow::Result<()> {
        let root = std::env::temp_dir().join(format!("box-closed-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        std::fs::create_dir_all(root.join("deep"))?;
        let root = root.canonicalize()?;
        for name in ["own.txt", "plan.txt", "deep/plan.txt"] {
            std::fs::write(root.join(name), "x")?;
        }
        let package = Package::list_without(&root, vec![root.join("plan.txt"), root.join("deep/plan.txt")]).map_err(|refusal| anyhow::anyhow!(refusal.cause))?;
        let files: Vec<_> = package.files.iter().map(|file| file.path.as_str()).collect();
        let left_out: Vec<_> = package.left_out.iter().map(|left| (left.path.as_str(), left.why)).collect();
        std::fs::remove_dir_all(&root)?;
        assert_eq!((files, left_out), (vec!["own.txt"], vec![("deep/plan.txt", "off limits"), ("plan.txt", "off limits")]));
        Ok(())
    }

    #[test]
    fn a_same_length_in_place_rewrite_between_list_and_copy_is_refused() -> anyhow::Result<()> {
        let root = std::env::temp_dir().join(format!("box-in-place-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&root));
        std::fs::create_dir_all(&root)?;
        let root = root.canonicalize()?;
        let result = (|| -> anyhow::Result<()> {
            let file = root.join("note.txt");
            std::fs::write(&file, b"alpha\n")?;
            let before_meta = std::fs::metadata(&file)?;
            let mut package = Package::list_without(&root, Vec::new())
                .map_err(|refusal| anyhow::anyhow!(refusal.cause))?;
            let before_digest = package.digest();

            // Rewrite in place with identical byte length, preserving device, inode, and nlink=1.
            let mut writer = OpenOptions::new().write(true).open(&file)?;
            writer.seek(SeekFrom::Start(0))?;
            writer.write_all(b"omega\n")?;
            writer.sync_all()?;
            drop(writer);
            let after_meta = std::fs::metadata(&file)?;
            ensure!(
                (after_meta.dev(), after_meta.ino(), after_meta.len(), after_meta.nlink())
                    == (before_meta.dev(), before_meta.ino(), before_meta.len(), 1),
                "expected in-place same-length overwrite"
            );

            // Listing digest changes immediately without relying on clock granularity.
            let after_package = Package::list_without(&root, Vec::new())
                .map_err(|refusal| anyhow::anyhow!(refusal.cause))?;
            ensure!(after_package.digest() != before_digest, "digest must reflect in-place byte rewrite");

            // Copying via send() or read() refuses the rewritten file.
            let send_err = package.send(&mut Vec::new()).err().ok_or_else(|| anyhow::anyhow!("send must fail"))?;
            ensure!(send_err.to_string().contains("changed while the package was copied"), "{send_err}");
            let read_err = package.read().err().ok_or_else(|| anyhow::anyhow!("read must fail"))?;
            ensure!(read_err.to_string().contains("changed while the package was copied"), "{read_err}");

            // Even if timestamps matched (same tick / restored mtime) so metadata pre-check passes,
            // the pinned SHA-256 still fails closed on both send() and read().
            if let Body::InFolder { facts, .. } = &mut package.files[0].body {
                *facts = after_meta;
            }
            let send_sha_err = package.send(&mut Vec::new()).err().ok_or_else(|| anyhow::anyhow!("send must fail on sha256 mismatch"))?;
            ensure!(send_sha_err.to_string().contains("changed while the package was copied"), "{send_sha_err}");
            let read_sha_err = package.read().err().ok_or_else(|| anyhow::anyhow!("read must fail on sha256 mismatch"))?;
            ensure!(read_sha_err.to_string().contains("changed while the package was copied"), "{read_sha_err}");
            Ok(())
        })();
        drop(std::fs::remove_dir_all(&root));
        result
    }
}
