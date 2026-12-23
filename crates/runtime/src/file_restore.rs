//! SYN-6694: Core undoes its own approved edits. A `replace_file` restore may return a file to
//! the content it had before any applied edit of this run (the pre-image pinned as a run blob
//! at proposal) or to any content the run itself applied. The file must not have changed
//! outside the run since the last applied edit, unless it already holds the requested target.
//!
//! [`plan`] is pure over the run's applied-edit history so it can be property-tested; [`load`]
//! reads that history from the journal.
use crate::domain_refusal::DomainRefusalCode;
use crate::effect_refusal::EffectRefusal;
use anyhow::Result;
use engine_core::lifecycle::EffectPhase;
use rusqlite::Transaction;
use sha2::{Digest, Sha256};

/// One applied (`succeeded`) create or replace of a path, oldest first.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct AppliedEdit {
    /// The file's content before this edit, when its pre-image is stored and UTF-8.
    pub(crate) before: Option<String>,
    /// The content this edit wrote.
    pub(crate) after: String,
}

/// Why a restore is refused before any card exists.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum RestoreRefusal {
    /// The target is neither a stored pre-image nor content this run applied to the path.
    Unavailable { target: String },
    /// The file now differs from the run's last applied content and is not the target.
    ChangedOutsideRun { current: String, last_applied: String },
}

impl RestoreRefusal {
    pub(crate) fn code(&self) -> DomainRefusalCode {
        match self {
            Self::Unavailable { .. } => DomainRefusalCode::RecordedRevisionUnavailable,
            Self::ChangedOutsideRun { .. } => DomainRefusalCode::FileChangedOutsideRun,
        }
    }

    /// The typed refusal Core reads: code, stage, and a cause naming the next step.
    pub(crate) fn effect_refusal(&self, path: &str) -> EffectRefusal {
        let cause = match self {
            Self::Unavailable { target } => format!(
                "{path} has no revision {target} in this run: restore_sha256 must be the content \
                 before one of this run's applied edits of {path}, or content one of them wrote."
            ),
            Self::ChangedOutsideRun { current, last_applied } => format!(
                "{path} is {current}, but this run last wrote {last_applied}: it changed outside \
                 the run, so restoring could discard that change. Read the file and send content instead."
            ),
        };
        EffectRefusal {
            code: self.code().name().to_owned(),
            stage: "tool_dispatch".to_owned(),
            cause: crate::effect_refusal::bounded_cause(&cause),
        }
    }
}

pub(crate) fn sha256_hex(content: &str) -> String {
    format!("{:x}", Sha256::digest(content.as_bytes()))
}

/// The content to restore PATH to, given its applied edits (oldest first), the sha256 of the
/// file now (`current`, the model's pin; `propose` re-checks it), and the requested `target`.
pub(crate) fn plan(history: &[AppliedEdit], current: &str, target: &str) -> Result<String, RestoreRefusal> {
    let content = history
        .iter()
        .flat_map(|edit| edit.before.iter().chain(std::iter::once(&edit.after)))
        .find(|content| sha256_hex(content) == target)
        .cloned()
        .ok_or_else(|| RestoreRefusal::Unavailable { target: target.to_owned() })?;
    // `history` is non-empty here: the target was found in it.
    if let Some(last) = history.last() {
        let last_applied = sha256_hex(&last.after);
        if current != last_applied && current != target {
            return Err(RestoreRefusal::ChangedOutsideRun {
                current: current.to_owned(),
                last_applied,
            });
        }
    }
    Ok(content)
}

/// The run's applied create/replace edits of NAME, oldest first, with stored pre-images.
pub(crate) fn load(transaction: &Transaction, run: &str, name: &str) -> Result<Vec<AppliedEdit>> {
    let mut statement = transaction.prepare(
        r#"SELECT e.body,
                  (SELECT b.body FROM run_blobs r JOIN blobs b USING(sha256)
                    WHERE r.run=e.run AND r.sha256=f.before)
             FROM effects e JOIN file_actions f USING(run,id)
            WHERE e.run=?1 AND e.name=?2 AND e.phase=?3
              AND f.action IN ('"create"','"replace"')
            ORDER BY e.cursor ASC"#,
    )?;
    let rows = statement.query_map(rusqlite::params![run, name, EffectPhase::Succeeded.as_str()], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, Option<Vec<u8>>>(1)?))
    })?;
    let mut history = Vec::new();
    for row in rows {
        let (after, before) = row?;
        let before = before.and_then(|bytes| String::from_utf8(bytes).ok());
        history.push(AppliedEdit { before, after });
    }
    Ok(history)
}

/// Whether CONTENT, proposed by EFFECT, is a revision a restore of NAME may target: what
/// [`plan`] would accept, ignoring the drift check. The approval card shows its sha256 when it is.
pub(crate) fn is_restorable(db: &rusqlite::Connection, run: &str, effect: &str, name: &str, content: &str) -> Result<bool> {
    let target = sha256_hex(content);
    let found: bool = db.query_row(
        r#"SELECT EXISTS(
             SELECT 1 FROM effects e JOIN file_actions f USING(run,id)
              WHERE e.run=?1 AND e.id<>?5 AND e.name=?2 AND e.phase=?6
                AND f.action IN ('"create"','"replace"')
                AND (e.body=?3 OR (f.before=?4 AND EXISTS(
                      SELECT 1 FROM run_blobs r WHERE r.run=e.run AND r.sha256=f.before))))"#,
        rusqlite::params![run, name, content, target, effect, EffectPhase::Succeeded.as_str()],
        |row| row.get(0),
    )?;
    Ok(found)
}

#[cfg(test)]
#[path = "file_restore_tests.rs"]
mod tests;

#[cfg(test)]
#[path = "file_restore_property_tests.rs"]
mod property_tests;
