//! The automation tables. A row is the live state; every change to it appends one
//! `automation.changed` or `automation.transitioned` fact and its history row in the caller's
//! transaction. The history key `(run, automation, revision, cause)` is what makes one due time
//! or one event act once, across restarts, repeated passes and clocks that move back.
use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Row as SqlRow, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use super::model::Definition;
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::set_aside::{self, RowKind};

/// Migration step `automations_v1`.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS automations_v1(
    run TEXT NOT NULL REFERENCES runs, id TEXT NOT NULL, revision INTEGER NOT NULL,
    label TEXT NOT NULL, owner_role TEXT NOT NULL, definition TEXT NOT NULL,
    phase TEXT NOT NULL, reason TEXT, progress TEXT NOT NULL, cursor INTEGER NOT NULL,
    next_run_ms INTEGER, last_checked_ms INTEGER, PRIMARY KEY(run,id));
CREATE INDEX IF NOT EXISTS automations_phase ON automations_v1(phase,next_run_ms);
CREATE TABLE IF NOT EXISTS automation_history_v1(
    run TEXT NOT NULL, automation TEXT NOT NULL, revision INTEGER NOT NULL, cause_key TEXT NOT NULL,
    seq INTEGER NOT NULL, at_ms INTEGER NOT NULL, event TEXT NOT NULL,
    from_state TEXT, to_state TEXT, cause TEXT NOT NULL,
    outcome TEXT, missed INTEGER NOT NULL DEFAULT 0, reason TEXT,
    PRIMARY KEY(run,automation,revision,cause_key));
CREATE INDEX IF NOT EXISTS automation_history_seq ON automation_history_v1(run,automation,seq DESC);
CREATE TABLE IF NOT EXISTS automation_jobs_v1(
    run TEXT NOT NULL, automation TEXT NOT NULL, revision INTEGER NOT NULL,
    step TEXT NOT NULL, attempt INTEGER NOT NULL, effect TEXT NOT NULL,
    phase TEXT NOT NULL, reason TEXT, cause_key TEXT NOT NULL, in_doubt_ms INTEGER,
    PRIMARY KEY(run,automation,revision,step,attempt), UNIQUE(run,effect));
CREATE INDEX IF NOT EXISTS automation_jobs_phase ON automation_jobs_v1(phase);
CREATE TABLE IF NOT EXISTS automation_operations_v1(
    run TEXT NOT NULL, operation TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY(run,operation));";

pub(crate) const CHANGED: &str = "automation.changed";
pub(crate) const TRANSITIONED: &str = "automation.transitioned";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Phase {
    Active,
    Paused,
    Done,
    Failed,
    Cancelled,
    Removed,
}

impl Phase {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Active => "active",
            Self::Paused => "paused",
            Self::Done => "done",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
            Self::Removed => "removed",
        }
    }

    fn parse(raw: &str) -> Result<Self> {
        [Self::Active, Self::Paused, Self::Done, Self::Failed, Self::Cancelled, Self::Removed]
            .into_iter()
            .find(|phase| phase.as_str() == raw)
            .with_context(|| format!("automation_phase_invalid: {raw}"))
    }

    pub(crate) const fn finished(self) -> bool {
        matches!(self, Self::Done | Self::Failed | Self::Cancelled | Self::Removed)
    }
}

/// Why an automation is not simply running: a code the clients word, and the detail behind it.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
pub(crate) struct Reason {
    pub(crate) code: ReasonCode,
    pub(crate) cause: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ReasonCode {
    StepFailed,
    TransitionLimitReached,
    CheckRemoved,
    PanelClosed,
    ScheduleOverdue,
    SourceSilent,
    /// This computer has no such time zone.
    TimeZoneUnavailable,
    /// The time zone exists and could not be read this time. It is read again.
    TimeZoneUnreadable,
    /// The stored schedule is no schedule this build can follow.
    ScheduleInvalid,
    /// The stored automation cannot be read by this build.
    Unreadable,
    /// It was read, and working on it failed.
    SetAside,
    /// One of its commands may have run and left no record of how it ended.
    CommandOutcomeUnknown,
}

impl ReasonCode {
    pub(crate) fn because(self, cause: impl Into<String>) -> Reason {
        Reason { code: self, cause: cause.into() }
    }
}

/// What moves as an automation works. Steps are not here: their jobs hold them.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum Progress {
    None,
    Machine { current: String, used: u32 },
}

#[derive(Clone, Debug)]
pub(crate) struct Automation {
    pub(crate) run: String,
    pub(crate) id: String,
    pub(crate) revision: u32,
    pub(crate) label: String,
    pub(crate) owner_role: String,
    pub(crate) definition: Definition,
    pub(crate) phase: Phase,
    pub(crate) reason: Option<Reason>,
    pub(crate) progress: Progress,
    pub(crate) cursor: i64,
    pub(crate) next_run_ms: Option<i64>,
    pub(crate) last_checked_ms: Option<i64>,
}

/// Whether an automation that the person approved in RUN may start a command with the network on. What a turn writes in
/// the project can be a part of that command.
pub(crate) fn one_can_send(db: &Connection, run: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM automations_v1 a, json_tree(a.definition) part
             WHERE a.run=?1 AND a.phase IN (?2,?3) AND part.key='network' AND part.value<>'off')",
        params![run, Phase::Active.as_str(), Phase::Paused.as_str()],
        |row| row.get(0),
    )?)
}

const COLUMNS: &str = "run,id,revision,label,owner_role,definition,phase,reason,progress,cursor,next_run_ms,last_checked_ms";

struct Raw {
    row: Automation0,
    definition: String,
    phase: String,
    reason: Option<String>,
    progress: String,
}

struct Automation0 {
    run: String,
    id: String,
    revision: u32,
    label: String,
    owner_role: String,
    cursor: i64,
    next_run_ms: Option<i64>,
    last_checked_ms: Option<i64>,
}

fn raw(row: &SqlRow<'_>) -> rusqlite::Result<Raw> {
    Ok(Raw {
        row: Automation0 {
            run: row.get(0)?,
            id: row.get(1)?,
            revision: row.get(2)?,
            label: row.get(3)?,
            owner_role: row.get(4)?,
            cursor: row.get(9)?,
            next_run_ms: row.get(10)?,
            last_checked_ms: row.get(11)?,
        },
        definition: row.get(5)?,
        phase: row.get(6)?,
        reason: row.get(7)?,
        progress: row.get(8)?,
    })
}

impl Raw {
    fn decode(self) -> Result<Automation> {
        let Automation0 { run, id, revision, label, owner_role, cursor, next_run_ms, last_checked_ms } = self.row;
        let corrupt = || format!("automation_row_corrupt: {id}");
        Ok(Automation {
            definition: serde_json::from_str(&self.definition).with_context(corrupt)?,
            phase: Phase::parse(&self.phase)?,
            reason: self.reason.as_deref().map(serde_json::from_str).transpose().with_context(corrupt)?,
            progress: serde_json::from_str(&self.progress).with_context(corrupt)?,
            run, id, revision, label, owner_role, cursor, next_run_ms, last_checked_ms,
        })
    }
}

pub(crate) fn load(db: &Connection, run: &str, id: &str) -> Result<Option<Automation>> {
    db.query_row(&format!("SELECT {COLUMNS} FROM automations_v1 WHERE run=?1 AND id=?2"), params![run, id], raw)
        .optional()?
        .map(Raw::decode)
        .transpose()
}

/// What names an automation even when the rest of its row cannot be read.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Key {
    pub(crate) run: String,
    pub(crate) id: String,
    /// 0 when the row holds no revision a control could name.
    pub(crate) revision: u32,
    pub(crate) label: String,
    pub(crate) owner_role: String,
    pub(crate) removed: bool,
}

impl Key {
    pub(crate) fn row(&self, kind: RowKind) -> set_aside::Row<'_> {
        set_aside::Row { kind, run: &self.run, id: &self.id, label: &self.label }
    }
}

/// A row this build cannot read, and why.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Unreadable {
    pub(crate) key: Key,
    pub(crate) cause: String,
}

/// The automation `id` of `run`, readable or not.
pub(crate) fn find(db: &Connection, run: &str, id: &str) -> Result<Option<Result<Automation, Unreadable>>> {
    match key(db, run, id)? {
        Some(key) => read(db, &key),
        None => Ok(None),
    }
}

/// One automation as it is stored. `None` when no row has this key.
pub(crate) fn read(db: &Connection, key: &Key) -> Result<Option<Result<Automation, Unreadable>>> {
    match load(db, &key.run, &key.id) {
        Ok(item) => Ok(item.map(Ok)),
        Err(error) if set_aside::is_journal_fault(&error) => Err(error),
        Err(error) => Ok(Some(Err(Unreadable { key: key.clone(), cause: set_aside::cause_text(&error) }))),
    }
}

/// The key of `run`'s automation `id`, readable or not.
pub(crate) fn key(db: &Connection, run: &str, id: &str) -> Result<Option<Key>> {
    Ok(keys(db, "run=?1 AND id=?2", params![run, id])?.pop())
}

/// Every automation of `run` the owner has not removed, oldest first.
pub(crate) fn present(db: &Connection, run: &str) -> Result<Vec<Key>> {
    keys(db, "run=?1 AND phase<>?2", params![run, Phase::Removed.as_str()])
}

/// Active automations of every live run.
pub(crate) fn active(db: &Connection) -> Result<Vec<Key>> {
    keys(
        db,
        "phase=?1 AND run IN (SELECT run FROM run_state WHERE phase=?2)",
        params![Phase::Active.as_str(), engine_core::lifecycle::Run::Active.phase()],
    )
}

fn keys(db: &Connection, filter: &str, values: &[&dyn rusqlite::ToSql]) -> Result<Vec<Key>> {
    // The casts read a column that holds the wrong type, so such a row still has its name.
    let named = "CAST(run AS TEXT),CAST(id AS TEXT),CAST(revision AS INTEGER),CAST(label AS TEXT),CAST(owner_role AS TEXT)";
    let removed = Phase::Removed.as_str();
    Ok(db
        .prepare(&format!("SELECT {named},CAST(phase AS TEXT) FROM automations_v1 WHERE {filter} ORDER BY run,rowid"))?
        .query_map(values, |row| {
            Ok(Key {
                run: row.get(0)?,
                id: row.get(1)?,
                revision: u32::try_from(row.get::<_, i64>(2)?).unwrap_or(0),
                label: row.get(3)?,
                owner_role: row.get(4)?,
                removed: row.get::<_, String>(5)? == removed,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}

pub(crate) fn save(tx: &Transaction<'_>, item: &Automation) -> Result<()> {
    tx.execute(
        "INSERT INTO automations_v1(run,id,revision,label,owner_role,definition,phase,reason,progress,cursor,next_run_ms,last_checked_ms)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12)
         ON CONFLICT(run,id) DO UPDATE SET revision=excluded.revision,label=excluded.label,
           owner_role=excluded.owner_role,definition=excluded.definition,phase=excluded.phase,
           reason=excluded.reason,progress=excluded.progress,cursor=excluded.cursor,
           next_run_ms=excluded.next_run_ms,last_checked_ms=excluded.last_checked_ms",
        params![
            item.run, item.id, item.revision, item.label, item.owner_role,
            serde_json::to_string(&item.definition)?, item.phase.as_str(),
            item.reason.as_ref().map(serde_json::to_string).transpose()?,
            serde_json::to_string(&item.progress)?, item.cursor, item.next_run_ms, item.last_checked_ms,
        ],
    )?;
    Ok(())
}

pub(crate) fn head(db: &Connection, run: &str) -> Result<i64> {
    Ok(db.query_row("SELECT coalesce(max(seq),0) FROM events WHERE run=?1", [run], |row| row.get(0))?)
}

/// What made an automation change, as the journal and the history show it.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum Cause {
    /// An owner control; `operation` is its key.
    Owner { #[serde(skip)] operation: String },
    /// The owner approved the card for this effect.
    Approval { #[serde(skip)] effect: String },
    Due { at_ms: i64 },
    Event { seq: i64, kind: String },
    RunNow { #[serde(skip)] operation: String },
    Step { step: String, attempt: u32, #[serde(skip)] settled: bool },
}

impl Cause {
    pub(crate) fn key(&self) -> String {
        match self {
            Self::Owner { operation } => format!("owner:{operation}"),
            Self::Approval { effect } => format!("approval:{effect}"),
            Self::Due { at_ms } => format!("due:{at_ms}"),
            Self::Event { seq, .. } => format!("event:{seq}"),
            Self::RunNow { operation } => format!("run_now:{operation}"),
            Self::Step { step, attempt, settled } => format!("step:{attempt}:{settled}:{step}"),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Change {
    Deployed,
    Revised,
    Paused,
    Resumed,
    Removed,
    Cancelled,
    Transitioned,
    Finished,
    Failed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Outcome {
    Queued,
    Started,
    Completed,
    Failed,
    Skipped,
    Blocked,
    Unknown,
}

impl Outcome {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Queued => "queued",
            Self::Started => "started",
            Self::Completed => "completed",
            Self::Failed => "failed",
            Self::Skipped => "skipped",
            Self::Blocked => "blocked",
            Self::Unknown => "unknown",
        }
    }
}

/// One change, before it is written.
pub(crate) struct Entry {
    pub(crate) change: Change,
    pub(crate) cause: Cause,
    pub(crate) from: Option<String>,
    pub(crate) to: Option<String>,
    pub(crate) missed: u32,
}

impl Entry {
    pub(crate) fn new(change: Change, cause: Cause) -> Self {
        Self { change, cause, from: None, to: None, missed: 0 }
    }
}

impl Automation {
    pub(crate) fn key(&self) -> Key {
        Key {
            run: self.run.clone(),
            id: self.id.clone(),
            revision: self.revision,
            label: self.label.clone(),
            owner_role: self.owner_role.clone(),
            removed: self.phase == Phase::Removed,
        }
    }
}

/// Write one change of `item`. `None` means this cause was already acted on: do nothing again.
pub(crate) fn record(tx: &Transaction<'_>, item: &Automation, entry: &Entry, observed_ms: i64) -> Result<Option<i64>> {
    record_for(tx, &item.key(), entry, observed_ms)
}

/// End the row of an automation that cannot be read, leaving what it holds as it is.
pub(crate) fn remove_unreadable(tx: &Transaction<'_>, key: &Key) -> Result<()> {
    tx.execute(
        "UPDATE automations_v1 SET phase=?3,next_run_ms=NULL WHERE run=?1 AND id=?2",
        params![key.run, key.id, Phase::Removed.as_str()],
    )?;
    Ok(())
}

/// [`record`] for an automation known only by its key.
pub(crate) fn record_for(tx: &Transaction<'_>, item: &Key, entry: &Entry, observed_ms: i64) -> Result<Option<i64>> {
    let key = entry.cause.key();
    let known: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM automation_history_v1 WHERE run=?1 AND automation=?2 AND revision=?3 AND cause_key=?4)",
        params![item.run, item.id, item.revision, key],
        |row| row.get(0),
    )?;
    if known {
        return Ok(None);
    }
    let owner = matches!(entry.cause, Cause::Owner { .. } | Cause::Approval { .. } | Cause::RunNow { .. });
    let cause_seq = match &entry.cause {
        Cause::Event { seq, .. } => *seq,
        _ => head(tx, &item.run)?,
    };
    let kind = if entry.change == Change::Transitioned { TRANSITIONED } else { CHANGED };
    let seq = append_explicit(
        tx, &item.run, kind, cause_seq,
        json!({
            "automation": item.id, "revision": item.revision, "label": item.label, "event": entry.change,
            "from": entry.from, "to": entry.to, "cause": entry.cause, "missed": entry.missed, "observed_at": observed_ms,
        }),
        FactMetadata {
            actor: if owner { ActorRef::Owner } else { ActorRef::Engine },
            cause: CauseRef::System("automation"),
            subject: SubjectId::Config(&item.id),
            turn: None,
            kind_version: 1,
        },
    )?;
    let event = serde_json::to_string(&entry.change)?;
    tx.execute(
        "INSERT INTO automation_history_v1(run,automation,revision,cause_key,seq,at_ms,event,from_state,to_state,cause,missed)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
        params![
            item.run, item.id, item.revision, key, seq, observed_ms, event, entry.from, entry.to,
            serde_json::to_string(&entry.cause)?, entry.missed,
        ],
    )?;
    Ok(Some(seq))
}

/// How the action of the change at `cause_key` stands now.
pub(crate) fn set_outcome(
    tx: &Transaction<'_>, item: &Automation, cause_key: &str, outcome: Outcome, reason: Option<&str>,
) -> Result<()> {
    tx.execute(
        "UPDATE automation_history_v1 SET outcome=?5,reason=?6 WHERE run=?1 AND automation=?2 AND revision=?3 AND cause_key=?4",
        params![item.run, item.id, item.revision, cause_key, outcome.as_str(), reason],
    )?;
    Ok(())
}
