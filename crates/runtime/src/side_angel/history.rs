//! Late resolution of a small, explicitly selected set of findings. The plugin
//! performs the content checks at approval and submission. Here only the consent
//! document, registry fingerprints and fresh filesystem metadata are needed.
use super::guidance::{Excerpt, Pointer, Review, fingerprint, locked};
use super::*;
use crate::turn_steps::StepKey;
use std::ffi::CString;
use std::fs::File;
use std::io::ErrorKind;
use std::os::unix::fs::MetadataExt;

pub(super) fn bind(tx: &Transaction<'_>, run: &str, turn: &str, pointer: &Pointer) -> Result<()> {
    pointer.validate()?;
    tx.execute(
        "INSERT INTO angel_history(run,turn,project,token,expires) VALUES(?,?,?,?,?)",
        params![run, turn, pointer.project, pointer.token, pointer.expires],
    )?;
    Ok(())
}

pub(super) fn pointer(db: &Connection, key: &StepKey<'_>) -> Result<Option<Pointer>> {
    Ok(db
        .query_row(
            "SELECT project,token,expires FROM angel_history WHERE run=? AND turn=?",
            params![key.run, key.turn],
            Pointer::read,
        )
        .optional()?)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Stamp {
    path: String,
    fingerprint: String,
    database: bool,
}

impl Stamp {
    fn current(&self) -> Result<()> {
        ensure!(
            (1..=512).contains(&self.path.len())
                && self.path.split('/').all(|p| !p.is_empty()
                    && !p.starts_with('.')
                    && !p.chars().any(char::is_control)),
            "source_invalid"
        );
        let mut parent = File::open(".")?;
        let mut parts = self.path.split('/');
        let name = parts.next_back().context("source_missing")?;
        for part in parts {
            parent = crate::files::open_at(
                &parent,
                &CString::new(part)?,
                libc::O_RDONLY | libc::O_DIRECTORY,
            )?;
        }
        let flags = libc::O_RDONLY | libc::O_NONBLOCK;
        if self.database {
            for suffix in ["-wal", "-shm", "-journal"] {
                let sidecar = CString::new(format!("{name}{suffix}"))?;
                ensure!(
                    matches!(crate::files::open_at(&parent,&sidecar,flags),
                         Err(e) if e.kind() == ErrorKind::NotFound),
                    "source_busy"
                );
            }
        }
        let meta = crate::files::open_at(&parent, &CString::new(name)?, flags)?.metadata()?;
        let modified = meta
            .mtime()
            .checked_mul(1_000_000_000)
            .and_then(|n| n.checked_add(meta.mtime_nsec()))
            .context("mtime_invalid")?;
        let changed = meta
            .ctime()
            .checked_mul(1_000_000_000)
            .and_then(|n| n.checked_add(meta.ctime_nsec()))
            .context("ctime_invalid")?;
        ensure!(
            meta.is_file()
                && meta.nlink() == 1
                && fingerprint(&json!([
                    meta.dev(),
                    meta.ino(),
                    meta.size(),
                    modified,
                    changed
                ]))? == self.fingerprint,
            "source_changed"
        );
        Ok(())
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Guard {
    registry: String,
    digest: String,
    files: Vec<Stamp>,
}

impl Guard {
    fn current(&self, review: &Review<'_>, reference: &Value) -> Result<File> {
        let (name, data) = match (self.registry.as_str(), reference["authority"].as_str()) {
            ("index", Some("local_index")) => (c"index.lock", c"index.json"),
            ("evidence", Some("comparison")) => (c"evidence.lock", c"evidence.json"),
            _ => anyhow::bail!("source_unavailable"),
        };
        let (lock, bytes) = locked(&review.folder, name, data, 262_144)?;
        ensure!(
            digest(&bytes) == self.digest && (1..=2).contains(&self.files.len()),
            "source_grant_changed"
        );
        for stamp in &self.files {
            stamp.current()?;
        }
        Ok(lock)
    }
}

#[derive(Deserialize)]
struct Note {
    id: String,
    revision: u64,
    finding: String,
    outcome: String,
    evaluator: String,
    #[serde(rename = "ref")]
    reference: Value,
    excluded: bool,
}

impl Note {
    fn fragment(&self, review: &Review<'_>, evaluator: &str) -> Result<Value> {
        ensure!(
            !self.excluded
                && self.reference["project"] == review.project
                && self.evaluator == evaluator
                && hex_digest(&self.id)
                && self.revision > 0
                && matches!(self.outcome.as_str(), "accepted" | "failed" | "rejected")
                && !self.finding.trim().is_empty()
                && self.finding.len() <= 320
                && !self.finding.chars().any(char::is_control),
            "history_note_invalid"
        );
        Ok(
            json!({"id":self.id,"revision":self.revision,"finding":self.finding,
          "result":self.outcome,"evaluator":self.evaluator,"evidence":fingerprint(&self.reference)?}),
        )
    }
}

pub(super) fn resolve(review: &Review<'_>, pointer: &Pointer) -> Result<Excerpt> {
    let (_lease, bytes) = locked(&review.folder, c"history.lock", c"history.json", 262_144)?;
    let store: Value = serde_json::from_slice(&bytes)?;
    let grant = &store["reviews"][&review.scope];
    review.validate(pointer, grant, &grant["checkpoint"])?;
    ensure!(
        store["schema"] == 1
            && store["project"] == review.project
            && store["active"] == true
            && store["roles"]
                .as_array()
                .is_some_and(|r| r.iter().any(|v| v == "advisor"))
            && grant["scope"] == review.scope
            && grant["consumer"] == "advisor"
            && grant["consent"].is_string()
            && grant["consent"] == store["consent"]
            && fingerprint(grant)? == pointer.token,
        "history_withdrawn"
    );
    let evaluator = grant["evaluator"].as_str().context("evaluator_required")?;
    let action = grant["action"].as_str().context("action_required")?;
    let included = grant["included"].as_array().context("history_unselected")?;
    let guards: Vec<Guard> = serde_json::from_value(grant["guards"].clone())?;
    let items: Vec<Note> = serde_json::from_value(store["items"].clone())?;
    ensure!(
        hex_digest(evaluator)
            && (1..=3).contains(&included.len())
            && included.len() == guards.len()
            && items.len() <= 64
            && matches!(
                action,
                "verify_prior_failure" | "check_current_evidence" | "recheck_conflict"
            ),
        "history_invalid"
    );
    let mut selected = Vec::new();
    let mut locks = Vec::new();
    for (index, (expected, guard)) in included.iter().zip(guards.iter()).enumerate() {
        ensure!(!included[..index].contains(expected), "history_duplicate");
        let mut found = None;
        for item in &items {
            let Ok(fragment) = item.fragment(review, evaluator) else {
                continue;
            };
            if *expected == fingerprint(&fragment)? {
                locks.push(guard.current(review, &item.reference)?);
                found = Some(fragment);
                break;
            }
        }
        selected.push(found.context("history_changed")?);
    }
    let data = Value::Array(selected);
    Excerpt::new(grant, &data, format!("Prior findings ({action}): {data}"))
}
