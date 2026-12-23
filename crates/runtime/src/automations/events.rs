//! The journal events an automation can wait for, read once from their stored form.
use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;

use super::jobs::{JobPhase, SETTLED};
use super::model::{Event, JobFilter};
use super::store::Automation;

const EVENTS_PER_PASS_MAX: i64 = 500;
const JOB_FAILED: &str = "job.failed";
const JOB_SETTLED: &str = "job.launch.settled";
const TURN_FINISHED: &str = "turn.finished";
const SOURCE_FACT: &str = "source.fact";

/// One stored event an automation may react to.
pub(crate) struct Seen {
    pub(crate) seq: i64,
    pub(crate) kind: String,
    fact: Fact,
}

enum Fact {
    Job { phase: JobPhase, automation: Option<String> },
    Turn { role: String },
    Source { source: String, kind: String },
    Monitor { id: String },
    /// A watched kind that carries nothing an automation can wait for.
    Other,
    /// Stored in a form this build cannot read. It must not hold back the events after it.
    Unreadable,
}

#[derive(Deserialize)]
struct SourcePayload {
    source: String,
    kind: String,
}

#[derive(Deserialize)]
struct MonitorPayload {
    monitor_id: String,
}

#[derive(Deserialize)]
struct SettledPayload {
    automation: String,
    outcome: JobPhase,
}

/// The events of `item`'s run after its cursor, oldest first, and the last sequence read.
pub(crate) fn after_cursor(db: &Connection, item: &Automation) -> Result<(Vec<Seen>, i64)> {
    let head = super::store::head(db, &item.run)?;
    let rows = db
        .prepare(
            "SELECT e.seq,e.kind,e.payload,t.role FROM events e
             LEFT JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
             LEFT JOIN turns t ON t.run=e.run AND t.id=m.turn
             WHERE e.run=?1 AND e.seq>?2 AND e.seq<=?3 AND e.kind IN (?4,?5,?6,?7,?8,?9,?10)
             ORDER BY e.seq LIMIT ?11",
        )?
        .query_map(
            params![
                item.run, item.cursor, head, JOB_FAILED, JOB_SETTLED, TURN_FINISHED, SOURCE_FACT,
                crate::glyph_bridge::EVENT_KIND, crate::monitors::facts::MONITOR_FIRED, SETTLED, EVENTS_PER_PASS_MAX,
            ],
            |row| Ok((row.get(0)?, row.get(1)?, row.get::<_, String>(2)?, row.get::<_, Option<String>>(3)?)),
        )?
        .collect::<rusqlite::Result<Vec<(i64, String, String, Option<String>)>>>()?;
    let full = i64::try_from(rows.len())? == EVENTS_PER_PASS_MAX;
    let through = if full { rows.last().map_or(head, |row| row.0) } else { head };
    let events = rows
        .into_iter()
        .map(|(seq, kind, payload, role)| {
            let fact = match fact(db, &item.run, &kind, &payload, role) {
                Err(error) if !crate::set_aside::is_journal_fault(&error) => Fact::Unreadable,
                fact => fact?,
            };
            Ok(Seen { fact, seq, kind })
        })
        .collect::<Result<Vec<_>>>()?;
    Ok((events, through))
}

fn fact(db: &Connection, run: &str, kind: &str, payload: &str, role: Option<String>) -> Result<Fact> {
    let corrupt = || format!("automation_event_payload_invalid: {kind}");
    Ok(match kind {
        JOB_FAILED => Fact::Job { phase: JobPhase::Failed, automation: None },
        JOB_SETTLED => Fact::Job { phase: JobPhase::Completed, automation: None },
        TURN_FINISHED => role.map_or(Fact::Other, |role| Fact::Turn { role }),
        SETTLED => {
            let settled: SettledPayload = serde_json::from_str(payload).with_context(corrupt)?;
            Fact::Job { phase: settled.outcome, automation: Some(settled.automation) }
        }
        crate::monitors::facts::MONITOR_FIRED => {
            Fact::Monitor { id: serde_json::from_str::<MonitorPayload>(payload).with_context(corrupt)?.monitor_id }
        }
        _ => {
            let SourcePayload { source, kind } = serde_json::from_str(payload).with_context(corrupt)?;
            if kind == crate::glyph_bridge::Kind::SourceEnded.as_str()
                && let Some(phase) = background_job(db, run, &source)?
            {
                Fact::Job { phase, automation: None }
            } else {
                Fact::Source { source, kind }
            }
        }
    })
}

/// How the background job behind `stream` ended. `None` when the stream is no job, is an
/// automation's own command (its `automation.job.settled` says so), or is a read-only command
/// Core ran while it worked.
fn background_job(db: &Connection, run: &str, stream: &str) -> Result<Option<JobPhase>> {
    let Some((_, suffix)) = stream.rsplit_once('-') else { return Ok(None) };
    if suffix.len() != engine_core::limits::COMMAND_STREAM_PREFIX_CHARS {
        return Ok(None);
    }
    let found: Option<(String, String, Option<String>)> = db
        .query_row(
            "SELECT a.action,e.body,g.lifecycle FROM effect_delivery d
             JOIN effects e USING(run,id) JOIN file_actions a USING(run,id)
             JOIN glyph_sources g ON g.run=d.run AND g.stream=?2
             WHERE d.run=?1 AND substr(d.operation,1,?3)=?4
               AND NOT EXISTS(SELECT 1 FROM automation_jobs_v1 j WHERE j.run=d.run AND j.effect=d.id)",
            params![run, stream, i64::try_from(suffix.len())?, suffix],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let Some((action, body, lifecycle)) = found else { return Ok(None) };
    if serde_json::from_str::<crate::files::Action>(&action)? == crate::files::Action::CommandRun {
        if crate::command_run::is_read_only(&body)? {
            return Ok(None);
        }
        return Ok(Some(super::jobs::ending(db, run, stream)?.0));
    }
    Ok(Some(match lifecycle.as_deref() {
        Some("completed") => JobPhase::Completed,
        Some("cancelled") => JobPhase::Cancelled,
        _ => JobPhase::Failed,
    }))
}

impl Seen {
    pub(crate) fn unreadable(&self) -> bool {
        matches!(self.fact, Fact::Unreadable)
    }

    /// Whether this is what `event` waits for. An event automation never answers its own command;
    /// a state machine does, since that is how one of its states ends.
    pub(crate) fn matches(&self, event: &Event, item: &Automation, own_jobs: bool) -> bool {
        match (&self.fact, event) {
            (Fact::Job { phase, automation }, Event::JobSettled { outcome }) => {
                (own_jobs || automation.as_deref() != Some(item.id.as_str()))
                    && match outcome {
                        JobFilter::Any => true,
                        JobFilter::Completed => *phase == JobPhase::Completed,
                        JobFilter::Failed => *phase == JobPhase::Failed,
                        JobFilter::Cancelled => *phase == JobPhase::Cancelled,
                    }
            }
            (Fact::Turn { role }, Event::TurnSettled { role: wanted }) => role == wanted,
            (Fact::Source { source, kind }, Event::SourceFact { source: from, kind: wanted }) => source == from && kind == wanted,
            (Fact::Monitor { id }, Event::MonitorFired { monitor_id }) => id == monitor_id,
            _ => false,
        }
    }
}
