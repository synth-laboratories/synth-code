//! Copy a box's changes to the project folder, after the person saw them.
//!
//! Actor: the person. Operation: write, replace or delete the files of a box's kept changes.
//! Resource: the folder that went into the box. Authority: the person's yes to exactly the list and
//! the contents that [`Command::BoxChanges`] and [`Command::BoxChange`] showed, by their digest. No
//! session mode and no standing approval answers it, and no agent tool leads here.
//!
//! The changes come out of a box and are not trusted. Each path is opened from the folder down
//! without following a link, and a file is written only where the Mac still has what went in.
use std::{
    ffi::{CStr, CString},
    fs::{File, Permissions},
    io::{self, Read, Write},
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
};

use anyhow::{Context, Result};
use engine_core::limits::BOX_SHOWN_BYTES_MAX;
use serde::Serialize;
use sha2::{Digest, Sha256};

pub(super) mod check;

use super::{
    BoxFault, BoxPath, BoxRefusal, BoxStage,
    package::closed_name,
    patch::{Change, PatchEntry},
    saved::{Kind, Saved, Shelf, Summary},
    session::{COPIED_BACK, LeftOutRow, Reply, append, note_changes, when_quiet},
};
use crate::{
    effect_delivery::file_authority::{link, rename, unlink},
    effect_refusal::bounded_cause,
    files::{open_at, target_below},
    journal_actor::Journal,
    journal_reply::CommandReply,
    off_limits,
    protocol::Command,
    step_loop::StepJournal,
};

fn refused(fault: BoxFault, cause: &str) -> BoxRefusal {
    BoxRefusal::new(fault, BoxStage::CopyBack, cause)
}

/// What stands on the Mac where one change goes.
#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
#[serde(tag = "fit", rename_all = "snake_case")]
enum Fit {
    Ready,
    /// The Mac has it already.
    Done,
    /// It is not copied.
    Blocked { why: String },
}

/// The folder that went into the box, and the names of it that hold another file there.
pub(super) struct Folder {
    pub(super) path: PathBuf,
    pub(super) stand_ins: Vec<String>,
    /// The names that a patch may not change.
    pub(super) protected: Vec<String>,
    /// The command of an approved package that runs on what comes back.
    pub(super) check: Option<check::Check>,
}

struct Target {
    path: PathBuf,
    stand_ins: Vec<String>,
    protected: Vec<String>,
    root: File,
    device: u64,
}

fn digest(mut file: &File) -> io::Result<String> {
    let mut hasher = Sha256::new();
    io::copy(&mut file, &mut hasher)?;
    Ok(format!("{:x}", hasher.finalize()))
}

impl Target {
    fn open(Folder { path, stand_ins, protected, .. }: Folder) -> Result<Self, BoxRefusal> {
        let unreadable = |error: io::Error| refused(BoxFault::NotCopied, &format!("{} cannot be read: {error}", path.display()));
        if path.canonicalize().map_err(unreadable)? != path {
            return Err(refused(BoxFault::NotCopied, &format!("{} is another folder now", path.display())));
        }
        let root = File::open(&path).map_err(unreadable)?;
        let device = root.metadata().map_err(unreadable)?.dev();
        Ok(Self { path, stand_ins, protected, root, device })
    }

    fn leaf(&self, path: &BoxPath, create: bool) -> Result<(File, CString)> {
        target_below(self.root.try_clone()?, path.as_str(), create, Some(self.device))
    }

    /// The plain file that stands at PATH now.
    fn now(&self, path: &BoxPath) -> Result<Option<File>, String> {
        let (folder, name) = match self.leaf(path, false) {
            Ok(found) => found,
            Err(error) if missing(&error) => return Ok(None),
            Err(error) => return Err(why(&error)),
        };
        match open_at(&folder, &name, libc::O_RDONLY | libc::O_NONBLOCK) {
            Ok(file) => match file.metadata() {
                Ok(facts) if facts.is_file() && facts.nlink() == 1 => Ok(Some(file)),
                Ok(_) => Err("something other than a plain file has this name".to_owned()),
                Err(error) => Err(error.to_string()),
            },
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(error) if error.raw_os_error() == Some(libc::ELOOP) => Err("a link has this name".to_owned()),
            Err(error) => Err(error.to_string()),
        }
    }

    fn fit(&self, PatchEntry { path, change }: &PatchEntry) -> Fit {
        let blocked = |why: &str| Fit::Blocked { why: bounded_cause(why) };
        if let Some(why) = closed_name(path.as_str()) {
            return blocked(why);
        }
        // Also under a name that this disk takes for the same one.
        let among = |names: &[String]| names.iter().any(|name| name.to_lowercase() == path.as_str().to_lowercase());
        if among(&self.stand_ins) {
            return blocked("the box had a stand-in for it, never your own file");
        }
        if among(&self.protected) {
            return blocked("protected, so the box may not change it");
        }
        if path.as_str().split('/').any(|part| part.starts_with('.')) {
            return blocked("a hidden name, which programs of the Mac can obey");
        }
        if off_limits::refused(&self.path.join(path.as_str())).is_some() {
            return blocked("off limits");
        }
        let now = match self.now(path).and_then(|file| file.map(|file| digest(&file).map_err(|error| error.to_string())).transpose()) {
            Ok(now) => now,
            Err(why) => return blocked(&why),
        };
        let after = change.after().map(|(bytes, _)| format!("{:x}", Sha256::digest(bytes)));
        if now.as_deref() == change.before() {
            return Fit::Ready;
        }
        if now == after {
            return Fit::Done;
        }
        blocked(match (change.kind(), now) {
            (Kind::Added, _) => "your folder has another file with this name",
            (_, None) => "it was removed on the Mac",
            (_, Some(_)) => "it was changed on the Mac",
        })
    }

    fn put(&self, entry: &PatchEntry) -> Result<()> {
        let (folder, name) = self.leaf(&entry.path, entry.change.kind() == Kind::Added)?;
        let Some((bytes, executable)) = entry.change.after() else {
            unlink(&folder, &name)?;
            return Ok(folder.sync_all()?);
        };
        let mode = match self.now(&entry.path).map_err(anyhow::Error::msg)? {
            Some(file) => file.metadata()?.permissions().mode(),
            None => 0o644,
        };
        let mode = if executable { mode | ((mode & 0o444) >> 2) } else { mode & !0o111 };
        let beside = CString::new(format!(".synth-box-{}", super::docker::random()?))?;
        let done = write_beside(&folder, &beside, bytes, mode & 0o777).and_then(|()| match entry.change {
            // A link never takes the place of a file that came in the meantime.
            Change::Added { .. } => link(&folder, &beside, &name),
            Change::Changed { .. } | Change::Deleted { .. } => rename(&folder, &beside, &name),
        });
        unlink(&folder, &beside)?;
        done?;
        Ok(folder.sync_all()?)
    }
}

fn write_beside(folder: &File, name: &CStr, bytes: &[u8], mode: u32) -> io::Result<()> {
    let mut file = open_at(folder, name, libc::O_CREAT | libc::O_EXCL | libc::O_WRONLY)?;
    file.write_all(bytes)?;
    file.set_permissions(Permissions::from_mode(mode))?;
    file.sync_all()
}

fn missing(error: &anyhow::Error) -> bool {
    crate::tool_registry::effect_domain_code(error)
        == Some(crate::tool_registry::ToolRefusalCode::Domain(crate::domain_refusal::DomainRefusalCode::TargetNotFound))
}

fn why(error: &anyhow::Error) -> String {
    match crate::tool_registry::effect_domain_code(error) {
        Some(_) => "a name or folder that agents cannot write to".to_owned(),
        None => format!("{error:#}"),
    }
}

/// One change as the person sees it in the list.
#[derive(Serialize)]
struct Shown {
    path: String,
    kind: Kind,
    bytes: u64,
    executable: bool,
    #[serde(flatten)]
    fit: Fit,
}

/// All that would be copied, and all that would not.
#[derive(Serialize)]
struct Changes {
    folder: PathBuf,
    changes: Vec<Shown>,
    refused: Vec<LeftOutRow>,
    /// Binds the person's yes to these changes and to what the Mac has now.
    shown: String,
}

fn look(target: &Target, saved: &Saved) -> Result<Changes, BoxRefusal> {
    let changes: Vec<Shown> = saved.changes.iter().map(|entry| {
        let (bytes, executable) = entry.change.after().map_or((0, false), |(bytes, executable)| (bytes.len() as u64, executable));
        Shown { path: entry.path.as_str().to_owned(), kind: entry.change.kind(), bytes, executable, fit: target.fit(entry) }
    }).collect();
    let mut hasher = Sha256::new();
    hasher.update(saved.digest()?);
    for change in &changes {
        let fit = serde_json::to_vec(&change.fit).map_err(|error| refused(BoxFault::NotCopied, &error.to_string()))?;
        hasher.update(Sha256::digest(fit));
    }
    Ok(Changes { folder: target.path.clone(), changes, refused: saved.refused.clone(), shown: format!("{:x}", hasher.finalize()) })
}

fn load(state: &Path, run: &str) -> Result<Saved, BoxRefusal> {
    Saved::load(state, run)?.ok_or_else(|| refused(BoxFault::NotCopied, "the box changed nothing yet"))
}

/// One side of one change, for a diff.
#[derive(Serialize)]
#[serde(tag = "content", rename_all = "snake_case")]
enum Side {
    None,
    Text { text: String },
    /// Not text, or too long to show.
    Facts { bytes: u64, sha256: String },
}

impl Side {
    fn of(bytes: Vec<u8>) -> Self {
        let facts = |bytes: &[u8]| Self::Facts { bytes: bytes.len() as u64, sha256: format!("{:x}", Sha256::digest(bytes)) };
        if bytes.len() > BOX_SHOWN_BYTES_MAX {
            return facts(&bytes);
        }
        String::from_utf8(bytes).map_or_else(|not| facts(not.as_bytes()), |text| Self::Text { text })
    }
}

#[derive(Serialize)]
struct OneChange {
    before: Side,
    after: Side,
}

fn one(target: &Target, saved: &Saved, path: &str) -> Result<OneChange, BoxRefusal> {
    let entry = saved.changes.iter().find(|entry| entry.path.as_str() == path)
        .ok_or_else(|| refused(BoxFault::FileNotFound, &format!("{path} is not among the changes")))?;
    let before = match (entry.change.before(), target.now(&entry.path)) {
        (Some(_), Ok(Some(mut file))) => {
            let mut bytes = Vec::new();
            file.read_to_end(&mut bytes).map_err(|error| refused(BoxFault::NotCopied, &error.to_string()))?;
            Side::of(bytes)
        }
        _ => Side::None,
    };
    let after = entry.change.after().map_or(Side::None, |(bytes, _)| Side::of(bytes.to_vec()));
    Ok(OneChange { before, after })
}

#[derive(Serialize)]
pub(super) struct Copied {
    folder: PathBuf,
    paths: Vec<String>,
    /// Stayed in the kept changes, with the reason that the list gave.
    left: usize,
    /// Why it stopped before the end.
    stopped: Option<String>,
}

/// Copy what the person saw as SHOWN. What was copied leaves the kept changes, and the box measures from it.
pub(super) fn copy(state: &Path, run: &str, folder: Folder, shown: &str) -> Result<(Copied, Summary), BoxRefusal> {
    when_quiet(run, |open| {
        let checked = folder.check.is_some();
        let target = Target::open(folder)?;
        let saved = load(state, run)?;
        let seen = look(&target, &saved)?;
        if seen.shown != shown {
            return Err(refused(BoxFault::ChangesDiffer, "the changes or the folder are not what you saw. Look again"));
        }
        let (mut copied, mut left, mut stopped) = (Vec::new(), Vec::new(), None);
        for (entry, row) in saved.changes.into_iter().zip(seen.changes) {
            let put = match row.fit {
                Fit::Done => Ok(true),
                Fit::Blocked { .. } => Ok(false),
                Fit::Ready if stopped.is_some() => Ok(false),
                // Once more, right before: the Mac has other programs.
                Fit::Ready => match target.fit(&entry) {
                    Fit::Ready => target.put(&entry).map(|()| true),
                    Fit::Done => Ok(true),
                    Fit::Blocked { why } => Err(anyhow::Error::msg(why)),
                },
            };
            match put {
                Ok(true) => copied.push(entry),
                Ok(false) => left.push(entry),
                Err(error) => {
                    stopped = Some(bounded_cause(&format!("{}: {error:#}", entry.path.as_str())));
                    left.push(entry);
                }
            }
        }
        if let Some(open) = open {
            open.copied_back(&copied);
        }
        if checked {
            let new = Saved { changes: copied.clone(), refused: Vec::new() };
            let before = Saved::load_from(Shelf::Copied, state, run)?.unwrap_or_default();
            before.covered_by(&new).keep_on(Shelf::Copied, state, run)?;
        }
        let rest = Saved { changes: left, refused: saved.refused };
        let summary = rest.keep(state, run)?;
        let paths = copied.iter().map(|entry| entry.path.as_str().to_owned()).collect();
        Ok((Copied { folder: target.path.clone(), paths, left: rest.changes.len(), stopped }, summary))
    })
}

/// Answer the person's commands about the changes of RUN, whose box got FOLDER.
pub(super) async fn person(journal: &Journal, run: &str, command: &Command, state: PathBuf, folder: Option<Folder>) -> Result<CommandReply> {
    let Some(folder) = folder else {
        let none: Reply<()> = Err(refused(BoxFault::SessionRefused, "this session does not run in a box")).into();
        return CommandReply::encoded(&none);
    };
    let of = run.to_owned();
    match command {
        Command::BoxChanges => {
            let seen = tokio::task::spawn_blocking(move || look(&Target::open(folder)?, &load(&state, &of)?)).await.context("agent_box_look_task")?;
            CommandReply::encoded(&Reply::from(seen))
        }
        Command::BoxChange { path } => {
            let path = path.clone();
            let seen = tokio::task::spawn_blocking(move || one(&Target::open(folder)?, &load(&state, &of)?, &path)).await.context("agent_box_look_task")?;
            CommandReply::encoded(&Reply::from(seen))
        }
        Command::BoxCheck { shown } => {
            let shown = shown.clone();
            let said = tokio::task::spawn_blocking(move || check::ask(&state, &of, folder, &shown)).await.context("agent_box_check_task")?;
            CommandReply::encoded(&Reply::from(said))
        }
        Command::BoxCopyBack { shown } => {
            let shown = shown.clone();
            let done = tokio::task::spawn_blocking(move || copy(&state, &of, folder, &shown)).await.context("agent_box_copy_task")?;
            let of = run.to_owned();
            let reply = match done {
                Ok((copied, summary)) => journal.transact(move |db| {
                    let tx = db.transaction()?;
                    note_changes(&tx, &of, &summary)?;
                    append(&tx, &of, COPIED_BACK, "box_copy_back", &copied)?;
                    tx.commit()?;
                    Ok(Reply::Done(copied))
                }).await?,
                Err(refusal) => Reply::Refused(refusal.into()),
            };
            CommandReply::encoded(&reply)
        }
        _ => anyhow::bail!("unexpected_box_command"),
    }
}

#[cfg(test)]
#[path = "copy_back_tests.rs"]
mod tests;
