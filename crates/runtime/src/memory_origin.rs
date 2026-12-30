//! Which project an entry of the person's shared memory came from, and whether this project's turns may show it (SUB-1520).
//!
//! Actor: any agent. Operation: read a shared entry, or its row in the index. Resource: the text of the project in which it
//! was written. Authority: the person's rules for both projects. What a turn reads leaves in its requests, which follow the
//! rule of the turn's own project. So an entry is shown only where that rule is at least as strict as the one of its origin.
//!
//! `python/synth_code/memory/origin.py` writes the records, `python/synth_code/project_rules.py` the rules; both are read again
//! for each use. The person's yes to a model holds in one project, so the entry's own project must let every model of the run
//! have it too ([`crate::route_access`]). An entry with no record is held to the strictest rule that the person set for any project. One
//! whose record is there and cannot be read counts as Local only. Rules that cannot be read show no shared entry.
use std::cell::RefCell;
use std::collections::BTreeSet;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

use engine_core::limits::PROJECT_RULES_BYTES_MAX;
use rusqlite::{Connection, OptionalExtension, Transaction};
use serde::Deserialize;
use sha2::{Digest, Sha256};

use crate::project_file::ProjectFileRefusal;
use crate::project_file_notice;
use crate::project_rules::{Label, Row};
use crate::route_access::{Answers, Route};

const ORIGINS: &str = "memory-origins";
const ORIGIN_SCHEMA: &str = "synth-memory-origin/v1";
/// In place of the projects of an entry whose record cannot be read. No project has this name: each is a full path.
const UNREADABLE: &str = "?";
/// What stands in for the name of an entry that may not be shown: a name can repeat its title.
pub(crate) const WITHHELD: &str = "an entry of a stricter project";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Origin {
    schema: String,
    projects: Vec<PathBuf>,
}

struct Rule {
    label: Label,
    stopped: BTreeSet<String>,
}

/// The project that a turn works in, and every rule of the person as it is now.
pub(crate) struct Reader {
    records: PathBuf,
    here: Option<PathBuf>,
    routes: Vec<Route>,
    answers: Answers,
    shown: RefCell<BTreeSet<PathBuf>>,
    unreadable: RefCell<BTreeSet<String>>,
    rows: Vec<Row>,
    own: Option<Rule>,
}

impl Reader {
    /// For turns in WORKSPACE, which read the memory in ROOT and send it over ROUTES.
    pub(crate) fn new(root: &Path, workspace: Option<&str>, routes: Vec<Route>) -> Self {
        let home = root.parent().unwrap_or(root);
        let folders = if cfg!(test) { vec![home.to_owned()] } else { crate::credential_files::own_folders() };
        let rows = crate::project_rules::rows_in(&folders);
        let readable = rows.is_ok();
        let rows = rows.unwrap_or_default();
        // Without a workspace the rule is known only while the person has set none: then every project is private.
        let place = workspace.map(Path::new).or_else(|| rows.is_empty().then_some(root));
        let own = place.filter(|_| readable).map(|place| rule(&rows, place));
        Self {
            records: home.join(ORIGINS),
            here: workspace.map(|here| lowered(&real(Path::new(here)))),
            routes,
            answers: Answers::read(&folders),
            shown: RefCell::default(),
            unreadable: RefCell::default(),
            rows,
            own,
        }
    }

    /// Whether a turn here may show the shared entry whose file holds BYTES.
    pub(crate) fn may_read(&self, bytes: &[u8]) -> bool {
        let Some(own) = &self.own else { return false };
        self.others(bytes).iter().all(|project| {
            let origin = rule(&self.rows, project);
            let covered = own.label >= origin.label
                && (own.label == Label::Secret || own.stopped.is_superset(&origin.stopped));
            covered && self.routes.iter().all(|route| match origin.label {
                _ if route.stopped_by(&origin.stopped) => false,
                Label::Public => true,
                Label::Private => self.answers.open(project, route),
                Label::NoTraining | Label::Secret => false,
            })
        })
    }

    /// [`Self::may_read`], for an entry that the turn gets now.
    pub(crate) fn show(&self, bytes: &[u8]) -> bool {
        let shown = self.may_read(bytes);
        if shown {
            self.shown.borrow_mut().extend(self.others(bytes));
        }
        shown
    }

    /// The entry NAME, which holds BYTES, was not shown.
    pub(crate) fn withhold(&self, name: &str, bytes: &[u8]) {
        if self.others(bytes).iter().any(|project| project == Path::new(UNREADABLE)) {
            self.unreadable.borrow_mut().insert(name.to_owned());
        }
    }

    /// Tell the person which entries count as Local only, and that their records are why. The agent gets a count alone,
    /// because a name can repeat a title.
    pub(crate) fn report(&self, tx: &Transaction<'_>, run: &str, turn: Option<&str>) -> anyhow::Result<()> {
        for name in self.unreadable.borrow().iter() {
            let cause = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [run], |row| row.get(0))?;
            let reader = project_file_notice::Reader { run, turn, cause };
            project_file_notice::record(tx, reader, name, ProjectFileRefusal::OriginUnreadable)?;
        }
        Ok(())
    }

    /// The other projects whose entries were shown.
    pub(crate) fn projects(self) -> BTreeSet<PathBuf> {
        self.shown.into_inner()
    }

    /// The projects of the entry without the one of the turn. `/` when they are not known.
    fn others(&self, bytes: &[u8]) -> Vec<PathBuf> {
        others(&self.records, self.here.as_deref(), &format!("{:x}", Sha256::digest(bytes)))
    }

    /// The generated index BODY of the memory in ROOT, without the rows of entries that may not be shown.
    pub(crate) fn index(&self, root: &Path, body: &str) -> String {
        let mut shown = String::with_capacity(body.len());
        let mut withheld = 0usize;
        for line in body.split_inclusive('\n') {
            let Some(key) = line.strip_prefix("- ").filter(|row| !row.starts_with('…')).map(row_key) else {
                shown.push_str(line);
                continue;
            };
            if !self.read_key(root, key, Self::show) {
                if let Some(bytes) = entry_bytes(root, key) {
                    self.withhold(key, &bytes);
                }
                withheld += 1;
                continue;
            }
            shown.push_str(&self.without_successor(root, key, line));
        }
        if withheld > 0 {
            shown.push_str(&format!("- … {withheld} not shown: their project does not allow it here (/security)\n"));
        }
        shown
    }

    fn read_key(&self, root: &Path, key: &str, read: fn(&Self, &[u8]) -> bool) -> bool {
        entry_bytes(root, key).is_some_and(|bytes| read(self, &bytes))
    }

    /// A row names the entry that replaced it.
    fn without_successor(&self, root: &Path, key: &str, line: &str) -> String {
        const BY: &str = " · SUPERSEDED by ";
        let Some((row, successor)) = line.trim_end_matches('\n').rsplit_once(BY) else { return line.to_owned() };
        let folder = key.rsplit_once('/').map_or("", |(folder, _)| folder);
        if successor.contains(' ') || self.read_key(root, &format!("{folder}/{successor}"), Self::may_read) {
            return line.to_owned();
        }
        format!("{row}{BY}{WITHHELD}\n")
    }
}

/// Whether the project of the turns is one that anybody may see.
pub(crate) fn in_public_project(db: &Connection) -> anyhow::Result<bool> {
    let workspace: Option<String> =
        db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    let (Some(root), Some(workspace)) = (crate::turn_context::memory_index::memory_root(), workspace) else {
        return Ok(false);
    };
    Ok(Reader::new(&root, Some(&workspace), Vec::new()).own.is_some_and(|rule| rule.label == Label::Public))
}

/// The other projects of the shared entry with this SHA256, for turns in WORKSPACE, which read the memory in ROOT.
pub(crate) fn projects_of(root: &Path, workspace: Option<&str>, sha256: &str) -> BTreeSet<PathBuf> {
    let here = workspace.map(|here| lowered(&real(Path::new(here))));
    others(&root.parent().unwrap_or(root).join(ORIGINS), here.as_deref(), sha256).into_iter().collect()
}

fn others(records: &Path, here: Option<&Path>, sha256: &str) -> Vec<PathBuf> {
    let mut found = match origins(&records.join(format!("{sha256}.json"))) {
        Origins::Known(projects) => projects,
        Origins::None => vec![PathBuf::from("/")],
        Origins::Unreadable => vec![PathBuf::from(UNREADABLE)],
    };
    found.retain(|project| here != Some(lowered(&real(project)).as_path()));
    found
}

fn entry_bytes(root: &Path, key: &str) -> Option<Vec<u8>> {
    let plain = !key.is_empty() && key.split('/').all(|part| !part.is_empty() && !part.starts_with('.'));
    plain.then(|| std::fs::read(root.join(format!("{key}.md"))).ok()).flatten()
}

/// What the record of a text says.
enum Origins {
    Known(Vec<PathBuf>),
    /// An older version wrote the text, or somebody changed it: there is no record.
    None,
    /// There is one, and it says nothing.
    Unreadable,
}

fn origins(record: &Path) -> Origins {
    let text = match crate::off_limits::text_of(record, PROJECT_RULES_BYTES_MAX) {
        Ok(Some(text)) => text,
        // A link that leads nowhere is a record too.
        Ok(None) if std::fs::symlink_metadata(record).is_err_and(|error| error.kind() == ErrorKind::NotFound) => {
            return Origins::None;
        }
        _ => return Origins::Unreadable,
    };
    match serde_json::from_str::<Origin>(&text) {
        Ok(origin) if origin.schema == ORIGIN_SCHEMA && !origin.projects.is_empty()
            && origin.projects.iter().all(|project| project.is_absolute()) => Origins::Known(origin.projects),
        _ => Origins::Unreadable,
    }
}

fn row_key(row: &str) -> &str {
    row.split(" · ").next().unwrap_or("").trim()
}

/// The rule of FOLDER with those around it and inside it, as `project_rules.rules_of` finds it: the strictest wins.
fn rule(rows: &[Row], folder: &Path) -> Rule {
    if folder == Path::new(UNREADABLE) {
        return Rule { label: Label::Secret, stopped: BTreeSet::new() };
    }
    let here = lowered(&real(folder));
    let mut found = Rule { label: Label::Public, stopped: BTreeSet::new() };
    let mut own = false;
    for row in rows {
        let there = lowered(&row.project);
        if here.starts_with(&there) || there.starts_with(&here) {
            own |= there == here;
            found.label = found.label.max(row.label);
            found.stopped.extend(row.stopped.iter().cloned());
        }
    }
    if !own {
        found.label = found.label.max(Label::Private);
    }
    found
}

fn real(folder: &Path) -> PathBuf {
    std::fs::canonicalize(folder).unwrap_or_else(|_| folder.to_owned())
}

fn lowered(path: &Path) -> PathBuf {
    PathBuf::from(path.to_string_lossy().to_lowercase())
}

fn is_sha256_hex(digest: &str) -> bool {
    digest.len() == 64 && digest.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Owner-only repair: remove a damaged shared-memory origin record for SHA256 under ROOT so the
/// entry is no longer stuck as `Origins::Unreadable` (Local only). Never deletes a valid
/// `Origins::Known` record, never follows symlinks, and rejects non-hex digests.
/// Returns `Ok(true)` if a damaged record was removed, `Ok(false)` if no record existed.
#[cfg_attr(not(test), expect(dead_code, reason = "owner repair helper; wired by follow-up CLI/protocol command"))]
pub(crate) fn clear_damaged(root: &Path, sha256: &str) -> anyhow::Result<bool> {
    clear_damaged_in(&root.parent().unwrap_or(root).join(ORIGINS), sha256)
}

fn clear_damaged_in(records: &Path, sha256: &str) -> anyhow::Result<bool> {
    anyhow::ensure!(is_sha256_hex(sha256), "memory_origin_digest_invalid");
    let record = records.join(format!("{sha256}.json"));
    match origins(&record) {
        Origins::None => Ok(false),
        Origins::Known(_) => anyhow::bail!("memory_origin_valid: refusing to clear a readable origin record"),
        Origins::Unreadable => {
            std::fs::remove_file(&record)?;
            Ok(true)
        }
    }
}

#[cfg(test)]
mod tests {
    use anyhow::{Result, ensure};

    use super::*;

    const DIGEST: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    #[test]
    fn clear_damaged_removes_only_unreadable_records_and_preserves_valid_ones() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("sc-memory-origin-repair-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&dir));
        let root = dir.join("memory");
        let records = dir.join(ORIGINS);
        std::fs::create_dir_all(&root)?;
        std::fs::create_dir_all(&records)?;
        let result = (|| -> Result<()> {
            // Absent record is a clean no-op.
            ensure!(!clear_damaged(&root, DIGEST)?);

            // Corrupt JSON is cleared and returns to Origins::None.
            let record = records.join(format!("{DIGEST}.json"));
            std::fs::write(&record, "{corrupt")?;
            ensure!(matches!(origins(&record), Origins::Unreadable));
            ensure!(clear_damaged(&root, DIGEST)?);
            ensure!(matches!(origins(&record), Origins::None));

            // Empty projects list (marked unreadable by origin.py) is cleared.
            std::fs::write(&record, r#"{"schema":"synth-memory-origin/v1","projects":[]}"#)?;
            ensure!(matches!(origins(&record), Origins::Unreadable));
            ensure!(clear_damaged(&root, DIGEST)?);
            ensure!(!record.exists());

            // Broken symlink is unlinked without error.
            std::os::unix::fs::symlink(dir.join("nowhere"), &record)?;
            ensure!(matches!(origins(&record), Origins::Unreadable));
            ensure!(clear_damaged(&root, DIGEST)?);
            ensure!(std::fs::symlink_metadata(&record).is_err());

            // Valid readable record is refused and preserved untouched.
            let valid = r#"{"schema":"synth-memory-origin/v1","projects":["/tmp/project-a"]}"#;
            std::fs::write(&record, valid)?;
            ensure!(matches!(origins(&record), Origins::Known(_)));
            ensure!(clear_damaged(&root, DIGEST).is_err());
            ensure!(std::fs::read_to_string(&record)? == valid);

            // Invalid or path-traversal digests are rejected.
            for bad in ["", "not-hex", "../escape", "0123456789ABCDEF0123456789abcdef0123456789abcdef0123456789abcdef"] {
                ensure!(clear_damaged(&root, bad).is_err(), "accepted bad digest {bad:?}");
            }
            Ok(())
        })();
        drop(std::fs::remove_dir_all(&dir));
        result
    }
}
