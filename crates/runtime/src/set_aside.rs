//! A row that cannot be processed is set aside, so a pass over many rows still serves the others.
//!
//! [`guard`] runs one row's work in its own savepoint. A fault of the row undoes only what that
//! row wrote, is journaled once as `row.set_aside`, and leaves the row to be tried again on later
//! passes. A fault of the journal itself (a lock, the disk, a damaged file) belongs to no row, so
//! it still ends the pass.
use anyhow::{Context, Result};
use engine_core::limits::{SET_ASIDE_CAUSE_CHARS_MAX, SET_ASIDE_GONE_MS};
use rusqlite::{Connection, ErrorCode, OptionalExtension, Transaction, params};
use serde::Serialize;

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

/// Migration step `rows_set_aside_v1`. `seq` is the fact that told the person; it is NULL when
/// the session's journal could not take that fact either.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS rows_set_aside_v1(
    run TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, tried_ms INTEGER NOT NULL,
    cause TEXT NOT NULL, seq INTEGER, PRIMARY KEY(run,kind,id));";

pub(crate) const SET_ASIDE: &str = "row.set_aside";
const SAVEPOINT: &str = "set_aside_row";

/// Which pass a row belongs to. Each guard has its own kind: a row that one pass can process and
/// another cannot would otherwise be cleared and journaled again on every pass.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum RowKind {
    Automation,
    AutomationCheck,
    AutomationCommand,
    Campaign,
    GlyphSource,
    Monitor,
    MonitorFire,
    MonitorOccurrence,
    SessionMonitors,
    Wake,
    WakeRearm,
    AgentWakes,
    RemovedAgents,
    QueuedInput,
    DetachedPanels,
    InterruptedTurn,
    Effect,
    RefusedCall,
    RexEffect,
    PausedReviews,
    ApprovalGrants,
    StalledWorker,
}

impl RowKind {
    /// The rows that every ticker pass goes over.
    const TICKED: [Self; 13] = [
        Self::Automation,
        Self::AutomationCheck,
        Self::AutomationCommand,
        Self::Campaign,
        Self::GlyphSource,
        Self::Monitor,
        Self::MonitorFire,
        Self::MonitorOccurrence,
        Self::SessionMonitors,
        Self::Wake,
        Self::WakeRearm,
        Self::AgentWakes,
        Self::RemovedAgents,
    ];

    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Automation => "automation",
            Self::AutomationCheck => "automation_check",
            Self::AutomationCommand => "automation_command",
            Self::Campaign => "campaign",
            Self::GlyphSource => "glyph_source",
            Self::Monitor => "monitor",
            Self::MonitorFire => "monitor_fire",
            Self::MonitorOccurrence => "monitor_occurrence",
            Self::SessionMonitors => "session_monitors",
            Self::Wake => "wake",
            Self::WakeRearm => "wake_rearm",
            Self::AgentWakes => "agent_wakes",
            Self::RemovedAgents => "removed_agents",
            Self::QueuedInput => "queued_input",
            Self::DetachedPanels => "detached_panels",
            Self::InterruptedTurn => "interrupted_turn",
            Self::Effect => "effect",
            Self::RefusedCall => "refused_call",
            Self::RexEffect => "rex_effect",
            Self::PausedReviews => "paused_reviews",
            Self::ApprovalGrants => "approval_grants",
            Self::StalledWorker => "stalled_worker",
        }
    }
}

/// One row of a pass: its address, and the name a person knows it by.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Row<'a> {
    pub(crate) kind: RowKind,
    pub(crate) run: &'a str,
    pub(crate) id: &'a str,
    pub(crate) label: &'a str,
}

impl<'a> Row<'a> {
    pub(crate) const fn new(kind: RowKind, run: &'a str, id: &'a str) -> Self {
        Self { kind, run, id, label: id }
    }
}

#[derive(Serialize)]
struct Fact<'a> {
    row: RowKind,
    id: &'a str,
    label: &'a str,
    cause: &'a str,
    observed_at: i64,
}

/// Do one row's work. `None` means the row was set aside, and nothing it wrote is left.
pub(crate) fn guard<T>(
    tx: &Transaction<'_>, row: Row<'_>, observed_ms: i64, work: impl FnOnce() -> Result<T>,
) -> Result<Option<T>> {
    tx.execute(&format!("SAVEPOINT {SAVEPOINT}"), [])?;
    match work() {
        Ok(value) => {
            tx.execute(&format!("RELEASE {SAVEPOINT}"), [])?;
            clear(tx, row)?;
            Ok(Some(value))
        }
        // The caller drops the whole transaction, and this savepoint with it.
        Err(error) if is_journal_fault(&error) => Err(error),
        Err(error) => {
            undo(tx).with_context(|| format!("row_not_undone: {error:#}"))?;
            note(tx, row, &error, observed_ms)?;
            Ok(None)
        }
    }
}

/// The same at startup, for work that commits its own transactions.
/// The row is tried again at the next start.
pub(crate) fn guard_startup(
    db: &mut Connection, row: Row<'_>, work: impl FnOnce(&mut Connection) -> Result<()>,
) -> Result<()> {
    let done = work(db);
    let tx = db.transaction()?;
    match done {
        Ok(()) => clear(&tx, row)?,
        Err(error) if is_journal_fault(&error) => return Err(error),
        Err(error) => note(&tx, row, &error, now_ms())?,
    }
    Ok(tx.commit()?)
}

/// The clock for a pass at startup, which no ticker observes.
pub(crate) fn now_ms() -> i64 {
    use crate::wakes::ticker::{Observe, SystemObserver};
    SystemObserver.observed_ms()
}

/// Why `kind` and `id` stand aside now, if they do.
pub(crate) fn standing(db: &Connection, run: &str, kind: RowKind, id: &str) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT cause FROM rows_set_aside_v1 WHERE run=?1 AND kind=?2 AND id=?3",
            params![run, kind.as_str(), id],
            |row| row.get(0),
        )
        .optional()?)
}

/// Called at the end of a ticker pass: forget the rows that are gone, and say whether one that
/// stands aside needs another pass.
pub(crate) fn retry_wanted(tx: &Transaction<'_>, observed_ms: i64) -> Result<bool> {
    let ticked = serde_json::to_string(&RowKind::TICKED)?;
    tx.execute(
        "DELETE FROM rows_set_aside_v1 WHERE tried_ms<?1 AND kind IN (SELECT value FROM json_each(?2))",
        params![observed_ms.saturating_sub(SET_ASIDE_GONE_MS), ticked],
    )?;
    tx.execute(
        "DELETE FROM rows_set_aside_v1 WHERE kind=?1 AND NOT EXISTS(
             SELECT 1 FROM input_queue q WHERE q.run=rows_set_aside_v1.run AND q.id=rows_set_aside_v1.id AND q.status=?2)",
        params![RowKind::QueuedInput.as_str(), engine_core::lifecycle::Input::Queued.phase()],
    )?;
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM rows_set_aside_v1
             WHERE kind=?1 OR kind IN (SELECT value FROM json_each(?2)))",
        params![RowKind::QueuedInput.as_str(), ticked],
        |row| row.get(0),
    )?)
}

/// Whether the journal failed rather than the row: retrying or skipping the row cannot help.
pub(crate) fn is_journal_fault(error: &anyhow::Error) -> bool {
    error
        .chain()
        .filter_map(|cause| cause.downcast_ref::<rusqlite::Error>())
        .filter_map(rusqlite::Error::sqlite_error_code)
        .any(|code| {
            !matches!(
                code,
                ErrorCode::ConstraintViolation
                    | ErrorCode::TypeMismatch
                    | ErrorCode::TooBig
                    | ErrorCode::ParameterOutOfRange
                    // SQLite's general code: malformed JSON in a stored payload arrives as this.
                    | ErrorCode::Unknown
            )
        })
}

/// The cause on one bounded line, for a list or a notice.
pub(crate) fn cause_text(error: &anyhow::Error) -> String {
    let line = format!("{error:#}").split_whitespace().collect::<Vec<_>>().join(" ");
    match line.char_indices().nth(SET_ASIDE_CAUSE_CHARS_MAX) {
        Some((end, _)) => format!("{}…", &line[..end]),
        None => line,
    }
}

/// The row's owner ended it, so nothing is left to try again.
pub(crate) fn forget(tx: &Transaction<'_>, row: Row<'_>) -> Result<()> {
    clear(tx, row)
}

fn undo(tx: &Transaction<'_>) -> Result<()> {
    tx.execute(&format!("ROLLBACK TO {SAVEPOINT}"), [])?;
    tx.execute(&format!("RELEASE {SAVEPOINT}"), [])?;
    Ok(())
}

fn clear(tx: &Transaction<'_>, row: Row<'_>) -> Result<()> {
    if standing(tx, row.run, row.kind, row.id)?.is_some() {
        tx.execute(
            "DELETE FROM rows_set_aside_v1 WHERE run=?1 AND kind=?2 AND id=?3",
            params![row.run, row.kind.as_str(), row.id],
        )?;
    }
    Ok(())
}

/// Tell the person once. A row that already stands aside says nothing new.
fn note(tx: &Transaction<'_>, row: Row<'_>, error: &anyhow::Error, observed_ms: i64) -> Result<()> {
    if standing(tx, row.run, row.kind, row.id)?.is_some() {
        tx.execute(
            "UPDATE rows_set_aside_v1 SET tried_ms=?4 WHERE run=?1 AND kind=?2 AND id=?3",
            params![row.run, row.kind.as_str(), row.id, observed_ms],
        )?;
        return Ok(());
    }
    let cause = cause_text(error);
    let (kind, run, id) = (row.kind.as_str(), row.run, row.id);
    eprintln!("row_set_aside kind={kind} run={run} id={id}: {cause}");
    tx.execute(&format!("SAVEPOINT {SAVEPOINT}"), [])?;
    let seq = match told(tx, row, &cause, observed_ms) {
        Ok(seq) => {
            tx.execute(&format!("RELEASE {SAVEPOINT}"), [])?;
            Some(seq)
        }
        Err(refused) if is_journal_fault(&refused) => return Err(refused),
        // The session cannot take a new fact either. The row still must not stop the others.
        Err(refused) => {
            undo(tx).with_context(|| format!("row_not_undone: {refused:#}"))?;
            eprintln!("row_set_aside_not_journaled kind={kind} run={run} id={id}: {refused:#}");
            None
        }
    };
    tx.execute(
        "INSERT INTO rows_set_aside_v1(run,kind,id,tried_ms,cause,seq) VALUES(?1,?2,?3,?4,?5,?6)",
        params![run, kind, id, observed_ms, cause, seq],
    )?;
    Ok(())
}

fn told(tx: &Transaction<'_>, row: Row<'_>, cause: &str, observed_ms: i64) -> Result<i64> {
    let head: i64 =
        tx.query_row("SELECT coalesce(max(seq),0) FROM events WHERE run=?1", [row.run], |row| row.get(0))?;
    append_explicit(
        tx,
        row.run,
        SET_ASIDE,
        head,
        Fact { row: row.kind, id: row.id, label: row.label, cause, observed_at: observed_ms },
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("set_aside"),
            subject: SubjectId::Config(row.id),
            turn: None,
            kind_version: 1,
        },
    )
}

#[cfg(test)]
mod tests;
