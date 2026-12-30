//! One more folder that Core may write in, for one run.
//!
//! Actor: Core, in its own turn. Operation: create or replace a file, or name it in a command's
//! `writes` or `cwd`. Resource: one real folder outside the project. Authority: the person's own
//! `folder_add`; no agent tool, no session mode and no approval card gives it. It ends when the
//! person removes it or the run ends, and a fork, a new run or another agent never has it.
//!
//! The folder is kept as its real path with its device and inode, and [`ExtraFolder::open`] checks
//! both, and the rules in [`place`], at each use: the folder can be exchanged for a link later.
//! Everything below it is opened from that descriptor without following a link.

use crate::credential_files;
use crate::domain_refusal::DomainRefusalCode;
use crate::effect_refusal::{EffectRefusal, bounded_cause};
use crate::files;
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, OptionalExtension, Row, Transaction, params};
use serde::{Deserialize, Serialize};
use std::ffi::CString;
use std::fs::File;
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};

mod place;
use place::{Around, Identity};

pub(crate) const GRANTED: &str = "folder.granted";
pub(crate) const REMOVED: &str = "folder.removed";

/// Ended rows stay: the write of an ended folder is still looked up where it was made.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS extra_folders(
    run TEXT NOT NULL,
    seq INTEGER NOT NULL,
    path TEXT NOT NULL,
    device INTEGER NOT NULL,
    inode INTEGER NOT NULL,
    ended INTEGER,
    PRIMARY KEY(run,seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS extra_folder_in_force ON extra_folders(run) WHERE ended IS NULL;";

/// Why a folder is not given, or no longer usable. Each name is the refusal's `failed_check`.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum FolderFault {
    NotAbsolute,
    Name,
    Missing,
    NotAFolder,
    HoldsHome,
    System,
    Hidden,
    SynthCode,
    Credentials,
    OffLimits,
    Project,
    Network,
    /// Another folder, or a link, stands at the path now.
    Changed,
    AlreadyOne,
    NoneGiven,
}

impl FolderFault {
    pub(crate) const fn check(self) -> &'static str {
        match self {
            Self::NotAbsolute => "folder_absolute",
            Self::Name => "folder_name_plain",
            Self::Missing => "folder_exists",
            Self::NotAFolder => "folder_is_directory",
            Self::HoldsHome => "folder_below_home",
            Self::System => "folder_outside_system",
            Self::Hidden => "folder_not_hidden",
            Self::SynthCode => "folder_outside_synth_code",
            Self::Credentials => "folder_without_credentials",
            Self::OffLimits => "folder_not_off_limits",
            Self::Project => "folder_outside_project",
            Self::Network => "folder_on_this_computer",
            Self::Changed => "folder_unchanged",
            Self::AlreadyOne => "folder_none_yet",
            Self::NoneGiven => "folder_given",
        }
    }

    fn refuse(self, run: Option<&str>) -> anyhow::Error {
        DomainRefusalCode::ExtraFolderRefused
            .required(run, self.check())
            .into()
    }
}

/// The folder a run has, or had.
#[derive(Clone, Debug, Serialize)]
pub(crate) struct ExtraFolder {
    /// Its real path: absolute, without links.
    path: PathBuf,
    device: u64,
    inode: u64,
    #[serde(skip)]
    in_force: bool,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum EndReason {
    Owner,
    RunEnded,
}

#[derive(Serialize)]
struct Granted<'a> {
    path: &'a Path,
}

#[derive(Serialize)]
struct Removed<'a> {
    path: &'a Path,
    reason: EndReason,
    grant: i64,
}

/// The reply to `folder_remove`: the commands that were started with this folder in their `writes`.
/// The client ends the ones that still run, and says which it could not end.
#[derive(Serialize)]
pub(crate) struct RemovedReply {
    path: PathBuf,
    seq: i64,
    commands: Vec<String>,
}

/// The folder as clients show it.
#[derive(Serialize)]
pub(crate) struct FolderView {
    #[serde(flatten)]
    folder: ExtraFolder,
    /// Why it cannot be used now; absent while it can.
    #[serde(skip_serializing_if = "Option::is_none")]
    fault: Option<&'static str>,
}

fn stored(row: &Row<'_>) -> rusqlite::Result<ExtraFolder> {
    let ended: Option<i64> = row.get(3)?;
    Ok(ExtraFolder {
        path: PathBuf::from(row.get::<_, String>(0)?),
        // SQLite has no unsigned integer: the bits are kept, not the sign.
        device: row.get::<_, i64>(1)?.cast_unsigned(),
        inode: row.get::<_, i64>(2)?.cast_unsigned(),
        in_force: ended.is_none(),
    })
}

/// The folder in force for RUN.
pub(crate) fn current(db: &Connection, run: &str) -> Result<Option<ExtraFolder>> {
    Ok(db
        .query_row(
            "SELECT path,device,inode,ended FROM extra_folders WHERE run=? AND ended IS NULL",
            [run],
            stored,
        )
        .optional()?)
}

/// The folder that the absolute effect target NAME was approved in: the one in force, else the
/// last one that held it. A workspace target has none.
pub(crate) fn of_target(db: &Connection, run: &str, name: &str) -> Result<Option<ExtraFolder>> {
    if !name.starts_with('/') {
        return Ok(None);
    }
    let folders = db
        .prepare_cached("SELECT path,device,inode,ended FROM extra_folders WHERE run=? ORDER BY ended IS NULL DESC, seq DESC")?
        .query_map([run], stored)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(folders
        .into_iter()
        .find(|folder| Path::new(name).starts_with(&folder.path)))
}

pub(crate) fn view(db: &Connection, run: &str) -> Result<Option<FolderView>> {
    Ok(current(db, run)?.map(|folder| {
        let fault = folder.usable().err().map(FolderFault::check);
        FolderView { folder, fault }
    }))
}

/// The line that tells Core about its folder. It is the state when the turn at CAUSE was reserved,
/// so every step of the turn, and every replay of one, reads the same.
pub(crate) fn turn_line(db: &Connection, run: &str, cause: i64) -> Result<Option<String>> {
    let path: Option<String> = db
        .query_row(
            "SELECT path FROM extra_folders WHERE run=?1 AND seq<?2 AND (ended IS NULL OR ended>?2)",
            params![run, cause],
            |row| row.get(0),
        )
        .optional()?;
    Ok(path.map(|path| {
        let path = serde_json::Value::String(path);
        format!(
            "The user also lets you write in this folder outside the workspace: {path}. \
             Name its files by absolute path in create_file, replace_file and the writes or cwd of command_run."
        )
    }))
}

/// The person gives RUN the folder RAW.
pub(crate) fn grant(tx: &Transaction<'_>, run: &str, raw: &str) -> Result<FolderView> {
    ensure!(
        current(tx, run)?.is_none(),
        FolderFault::AlreadyOne.refuse(Some(run))
    );
    let around = Around::here(Some(tx))?;
    let (path, identity) =
        place::resolved(raw, &around).map_err(|fault| fault.refuse(Some(run)))?;
    let seq = append_explicit(
        tx,
        run,
        GRANTED,
        last(tx, run)?,
        Granted { path: &path },
        owner_fact(run, "folder_add"),
    )?;
    let text = path.to_str().context("extra_folder_path_utf8")?;
    tx.execute(
        "INSERT INTO extra_folders VALUES(?,?,?,?,?,NULL)",
        params![
            run,
            seq,
            text,
            identity.device.cast_signed(),
            identity.inode.cast_signed()
        ],
    )?;
    let folder = ExtraFolder {
        path,
        device: identity.device,
        inode: identity.inode,
        in_force: true,
    };
    Ok(FolderView {
        folder,
        fault: None,
    })
}

/// The person takes the folder back.
pub(crate) fn remove(tx: &Transaction<'_>, run: &str) -> Result<RemovedReply> {
    let folder = current(tx, run)?.ok_or_else(|| FolderFault::NoneGiven.refuse(Some(run)))?;
    let seq = end(tx, run, &folder, EndReason::Owner, last(tx, run)?)?;
    let commands = commands(tx, run, &folder)?;
    Ok(RemovedReply {
        path: folder.path,
        seq,
        commands,
    })
}

/// The run ended: so does its folder.
pub(crate) fn end_with_run(tx: &Transaction<'_>, run: &str, cause: i64) -> Result<()> {
    if let Some(folder) = current(tx, run)? {
        end(tx, run, &folder, EndReason::RunEnded, cause)?;
    }
    Ok(())
}

fn end(
    tx: &Transaction<'_>,
    run: &str,
    folder: &ExtraFolder,
    reason: EndReason,
    cause: i64,
) -> Result<i64> {
    let grant: i64 = tx.query_row(
        "SELECT seq FROM extra_folders WHERE run=? AND ended IS NULL",
        [run],
        |row| row.get(0),
    )?;
    let metadata = match reason {
        EndReason::Owner => owner_fact(run, "folder_remove"),
        EndReason::RunEnded => FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("run_ended"),
            ..owner_fact(run, "run_ended")
        },
    };
    let seq = append_explicit(
        tx,
        run,
        REMOVED,
        cause,
        Removed {
            path: &folder.path,
            reason,
            grant,
        },
        metadata,
    )?;
    tx.execute(
        "UPDATE extra_folders SET ended=? WHERE run=? AND ended IS NULL",
        params![seq, run],
    )?;
    Ok(seq)
}

/// The person acts on what the run's journal says now.
fn last(tx: &Transaction<'_>, run: &str) -> Result<i64> {
    Ok(tx.query_row(
        "SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?",
        [run],
        |row| row.get(0),
    )?)
}

fn owner_fact<'a>(run: &'a str, cause: &'static str) -> FactMetadata<'a> {
    FactMetadata {
        actor: ActorRef::Owner,
        cause: CauseRef::System(cause),
        subject: SubjectId::Run(run),
        turn: None,
        kind_version: 1,
    }
}

/// The operations of the started commands whose card lets them write in FOLDER, newest first.
fn commands(db: &Connection, run: &str, folder: &ExtraFolder) -> Result<Vec<String>> {
    let action = serde_json::to_string(&files::Action::CommandRun)?;
    let started = db
        .prepare(
            "SELECT d.operation,e.body FROM effects e JOIN file_actions f USING(run,id)
             JOIN effect_delivery d USING(run,id)
             WHERE e.run=?1 AND f.action=?2 AND e.phase IN (?3,?4,?5) ORDER BY e.cursor DESC",
        )?
        .query_map(
            params![
                run,
                action,
                EffectPhase::Dispatching.as_str(),
                EffectPhase::Succeeded.as_str(),
                EffectPhase::InDoubt.as_str()
            ],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut found = Vec::new();
    for (operation, body) in started {
        let card = crate::command_run::StoredCard::read(&body)?;
        if card
            .writes
            .iter()
            .any(|path| Path::new(path).starts_with(&folder.path))
        {
            found.push(operation);
        }
    }
    Ok(found)
}

/// The target of a file tool call: a workspace path as it is, and a path in the folder by its real
/// name. Only Core has the folder.
pub(crate) fn target(
    db: &Connection,
    run: &str,
    actor: &str,
    raw: &str,
) -> Result<Result<String, EffectRefusal>> {
    if !raw.starts_with('/') {
        return Ok(Ok(raw.to_owned()));
    }
    // The daemon works from the project root. Strip only that exact component prefix.
    // Leave the leaf unopened: create may name a new file, and Landing must still
    // walk each component without following symlinks at proposal and delivery.
    let project = std::env::current_dir()?;
    if let Ok(relative) = Path::new(raw).strip_prefix(&project) {
        let Some(name) = relative.to_str() else {
            return Ok(Err(outside(raw)));
        };
        if name.is_empty() || raw.ends_with('/') || relative.components().any(|c| c == Component::ParentDir) {
            return Ok(Err(refusal(DomainRefusalCode::InvalidTarget, "Expected a file below the workspace")));
        }
        return Ok(Ok(name.to_owned()));
    }
    let folder = if actor == crate::side_digest::CORE_ROLE {
        current(db, run)?
    } else {
        None
    };
    Ok(match folder {
        Some(folder) => folder.named(raw),
        None => Err(outside(raw)),
    })
}

/// What an agent reads when it names a place outside the project. It names the place and no way in.
pub(crate) fn outside(raw: &str) -> EffectRefusal {
    refusal(
        DomainRefusalCode::InvalidTarget,
        &format!("{raw} is outside the workspace. Only the user can add a folder"),
    )
}

#[derive(Deserialize)]
struct NamedPaths {
    #[serde(default)]
    path: Option<String>,
    #[serde(default)]
    cwd: Option<String>,
    #[serde(default)]
    writes: Vec<String>,
}

/// The folder outside the project that a refused call with these ARGUMENTS named. A client shows it
/// beside the refusal and in its question; the person's answer is the only thing that gives it.
pub(crate) fn needed(arguments: &str) -> Option<String> {
    let named: NamedPaths = serde_json::from_str(arguments).ok()?;
    let parent = |file: String| Path::new(&file).parent().map(Path::to_owned);
    let folder = named
        .path
        .into_iter()
        .chain(named.writes)
        .filter_map(parent)
        .chain(named.cwd.map(PathBuf::from))
        .find(|folder| folder.is_absolute())?;
    let words = folder.to_str()?;
    let project = std::env::current_dir().ok()?;
    let climbs = folder.components().any(|part| part == Component::ParentDir);
    let shown = words.len() <= place::PATH_BYTES_MAX && words.chars().all(plain) && !climbs;
    (shown && !folder.starts_with(&project)).then(|| words.to_owned())
}

/// Not a control or a mark that turns or hides the letters around it.
fn plain(letter: char) -> bool {
    !letter.is_control()
        && !matches!(letter, '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2060}'..='\u{2069}' | '\u{feff}')
}

fn refusal(code: DomainRefusalCode, cause: &str) -> EffectRefusal {
    EffectRefusal {
        code: code.label().to_owned(),
        stage: "admission".to_owned(),
        cause: bounded_cause(cause),
    }
}

impl ExtraFolder {
    pub(crate) fn path(&self) -> &Path {
        &self.path
    }

    const fn identity(&self) -> Identity {
        Identity {
            device: self.device,
            inode: self.inode,
        }
    }

    /// RAW by its real name, when it lies in this folder under any spelling: other letter case,
    /// another unicode form or a link to the folder. Hidden and credential files stay closed.
    pub(crate) fn named(&self, raw: &str) -> Result<String, EffectRefusal> {
        let Some(rest) = self.below(Path::new(raw)) else {
            return Err(outside(raw));
        };
        self.admitted(&rest, raw)
    }

    /// As [`Self::named`], and the folder itself for a command's `cwd`.
    pub(crate) fn directory_named(&self, raw: &str) -> Result<String, EffectRefusal> {
        match self.below(Path::new(raw)) {
            Some(rest) if rest.as_os_str().is_empty() => {
                Ok(self.path.to_string_lossy().into_owned())
            }
            Some(rest) => self.admitted(&rest, raw),
            None => Err(outside(raw)),
        }
    }

    fn admitted(&self, rest: &Path, raw: &str) -> Result<String, EffectRefusal> {
        if rest.as_os_str().is_empty() {
            return Err(refusal(
                DomainRefusalCode::InvalidTarget,
                &format!("name a file or folder in {raw}, not {raw}"),
            ));
        }
        let hidden = |part: &std::ffi::OsStr| part.to_string_lossy().starts_with('.');
        if rest.iter().any(hidden) {
            return Err(refusal(
                DomainRefusalCode::HiddenTargetRefused,
                &format!("{raw} is hidden"),
            ));
        }
        let name = self.path.join(rest).to_string_lossy().into_owned();
        match credential_files::refusal(&name) {
            Some(refused) => Err(refused),
            None => Ok(name),
        }
    }

    /// The part of RAW below this folder. `..` is no part of a name here.
    fn below(&self, raw: &Path) -> Option<PathBuf> {
        if !raw.is_absolute() || raw.components().any(|part| part == Component::ParentDir) {
            return None;
        }
        if let Ok(rest) = raw.strip_prefix(&self.path) {
            return Some(rest.to_owned());
        }
        let own = self.identity();
        let place = raw
            .ancestors()
            .find(|above| Identity::of(above) == Some(own))?;
        raw.strip_prefix(place).ok().map(Path::to_owned)
    }

    /// A descriptor of the folder, if it is still the one the person gave and still allowed.
    fn usable(&self) -> Result<File, FolderFault> {
        if !self.in_force {
            return Err(FolderFault::NoneGiven);
        }
        let directory = self.found()?;
        let around = Around::here(None).map_err(|_| FolderFault::Changed)?;
        place::allowed(&self.path, &around)?;
        Ok(directory)
    }

    /// The folder's own descriptor, whatever became of the permission.
    fn found(&self) -> Result<File, FolderFault> {
        let directory = place::open_directory(&self.path)?;
        let facts = directory.metadata().map_err(|_| FolderFault::Changed)?;
        let same = Identity {
            device: facts.dev(),
            inode: facts.ino(),
        } == self.identity();
        let real = std::fs::canonicalize(&self.path).is_ok_and(|real| real == self.path);
        if same && real {
            Ok(directory)
        } else {
            Err(FolderFault::Changed)
        }
    }
}

/// Where a file effect lands, as the writer loaded it: the worker that performs it has no journal.
pub(crate) struct Landing<'a> {
    name: &'a str,
    folder: Option<&'a ExtraFolder>,
}

impl<'a> Landing<'a> {
    pub(crate) const fn new(name: &'a str, folder: Option<&'a ExtraFolder>) -> Self {
        Self { name, folder }
    }

    /// The parent directory and file name, for a write or the read that pins one.
    pub(crate) fn open(&self, create: bool) -> Result<(File, CString)> {
        // Checked again: a link to the person's SECURITY.md can be made after the card.
        crate::turn_context::security_md::refuse_write(std::env::current_dir().ok().as_deref(), self.name, None)?;
        let Some((folder, rest)) = self.extra()? else {
            return if create {
                files::target_creating(self.name)
            } else {
                files::target(self.name)
            };
        };
        // Checked again: a second name of a credential file can be made after the card.
        ensure!(
            folder.named(self.name).is_ok_and(|name| name == self.name),
            DomainRefusalCode::InvalidTarget.required(None, "target_open_to_agents")
        );
        let directory = folder.usable().map_err(|fault| fault.refuse(None))?;
        files::target_below(directory, rest, create, Some(folder.device))
    }

    /// The same place, to learn whether a write that was already made is there. It changes nothing
    /// but this effect's own scratch names, so it is allowed after the folder was taken back.
    pub(crate) fn revisit(&self) -> Result<(File, CString)> {
        let Some((folder, rest)) = self.extra()? else {
            return files::target(self.name);
        };
        let directory = folder.found().map_err(|fault| fault.refuse(None))?;
        files::target_below(directory, rest, false, Some(folder.device))
    }

    fn extra(&self) -> Result<Option<(&'a ExtraFolder, &'a str)>> {
        if !self.name.starts_with('/') {
            return Ok(None);
        }
        let folder = self
            .folder
            .ok_or_else(|| FolderFault::NoneGiven.refuse(None))?;
        let rest = Path::new(self.name)
            .strip_prefix(&folder.path)
            .ok()
            .and_then(Path::to_str);
        Ok(Some((folder, rest.context("extra_folder_target")?)))
    }
}

/// The current text of the target NAME, for a check before the card.
pub(crate) fn read<'a>(db: &Connection, run: &str, name: &'a str) -> Result<files::ReadFile<'a>> {
    let folder = of_target(db, run, name)?;
    let (directory, leaf) = Landing::new(name, folder.as_ref()).open(false)?;
    files::read_below(&directory, &leaf, name)
}

#[cfg(test)]
#[path = "extra_folder_tests.rs"]
mod tests;
