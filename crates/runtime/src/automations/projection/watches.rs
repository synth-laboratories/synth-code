//! The checks an agent made with `monitor_create`, as rows of `automation.list`. They live on beside
//! the conversation like an automation does, and until now only the agents could list them.
use std::collections::BTreeSet;

use anyhow::Result;
use engine_core::limits::MONITOR_ENDED_ROWS_MAX;
use rusqlite::{Connection, OptionalExtension, params};

use super::{ControlRow, LastRun, Row, Shown, State, controls, unreadable_row, watched};
use crate::agent_tools::panel::monitor_ids;
use crate::automations::model::{Action, Definition};
use crate::automations::store::{Automation, Key, Reason, Unreadable};
use crate::domain_refusal::DomainRefusalCode;
use crate::monitors::facts::{MONITOR_CREATED, MONITOR_FIRED};
use crate::monitors::model::Monitor;
use crate::monitors::purpose;
use crate::monitors::store::{self, Approval, StoredMonitor};
use crate::set_aside;

/// No automation has this form of id, so a row of one can never be taken for the other.
const ID_PREFIX: &str = "monitor:";

/// Every check of `run` that no automation and no panel holds. The owner's controls take none of them.
pub(super) fn rows(db: &Connection, run: &str) -> Result<Vec<Row>> {
    let held: BTreeSet<String> = panels(db, run)?.iter().flat_map(|panel| monitor_ids(panel)).collect();
    let mut rows = Vec::new();
    for id in store::ids(db, run)? {
        if held.contains(&id) || crate::automations::owns_monitor(db, run, &id)? {
            continue;
        }
        let shown = match store::load(db, run, &id).and_then(|stored| stored.map(|stored| row(db, run, stored)).transpose()) {
            Err(error) if !set_aside::is_journal_fault(&error) => unreadable(db, run, &id, &error)?,
            shown => shown?,
        };
        // None: removed between the two reads.
        rows.extend(shown);
    }
    rows.extend(ended(db, run)?);
    Ok(rows)
}

/// The checks that fired and were deleted by it, as they were made. One that an agent or the owner removed is gone.
fn ended(db: &Connection, run: &str) -> Result<Vec<Row>> {
    db.prepare(
        "SELECT made.seq,json_extract(made.payload,'$.monitor'),fired.seq,json_extract(fired.payload,'$.observed_at'),
                json_extract(made.payload,'$.purpose')
         FROM events made JOIN events fired ON fired.run=made.run AND fired.seq=(
             SELECT max(seq) FROM events WHERE run=made.run AND kind=?3 AND seq>made.seq
                AND json_extract(payload,'$.monitor_id')=json_extract(made.payload,'$.monitor.id'))
         WHERE made.run=?1 AND made.kind=?2 AND json_extract(made.payload,'$.monitor.expires.type')='after_fire'
            AND NOT EXISTS(SELECT 1 FROM monitors_v1 WHERE run=made.run AND id=json_extract(made.payload,'$.monitor.id'))
            AND NOT EXISTS(SELECT 1 FROM events again WHERE again.run=made.run AND again.kind=?2 AND again.seq>made.seq
                AND json_extract(again.payload,'$.monitor.id')=json_extract(made.payload,'$.monitor.id'))
         ORDER BY made.seq DESC LIMIT ?4",
    )?
    .query_map(params![run, MONITOR_CREATED, MONITOR_FIRED, MONITOR_ENDED_ROWS_MAX], |row| {
        Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, i64>(2)?, row.get::<_, i64>(3)?, row.get(4)?))
    })?
    .map(|found| {
        let (created_seq, raw, seq, at_ms, purpose) = found?;
        let monitor: Monitor = serde_json::from_str(&raw)?;
        Ok(shown(monitor, Shape {
            purpose,
            state: State::Done, state_reason: None, last_checked_ms: None, created_seq: Some(created_seq),
            last_run: Some(fired(seq, at_ms)),
        }))
    })
    .collect()
}

/// What is known of a check beside its definition.
struct Shape {
    purpose: Option<String>,
    state: State,
    state_reason: Option<Reason>,
    created_seq: Option<i64>,
    last_checked_ms: Option<i64>,
    last_run: Option<LastRun>,
}

/// It woke its owner, which is all that a check of an agent does.
fn fired(seq: i64, at_ms: i64) -> LastRun {
    LastRun { seq, at_ms, ended_ms: None, outcome: "completed".to_owned(), missed: 0, reason: None }
}

fn unreadable(db: &Connection, run: &str, id: &str, error: &anyhow::Error) -> Result<Option<Row>> {
    let owner_role: Option<String> = db
        .query_row("SELECT owner_role FROM monitors_v1 WHERE run=?1 AND id=?2", [run, id], |row| row.get(0))
        .optional()?;
    Ok(owner_role.map(|owner_role| {
        let key = Key { run: run.to_owned(), id: format!("{ID_PREFIX}{id}"), label: id.to_owned(), owner_role, revision: 0, removed: false };
        Row { controls: no_controls(), ..unreadable_row(Unreadable { key, cause: set_aside::cause_text(error) }) }
    }))
}

fn no_controls() -> Vec<ControlRow> {
    controls(|_| Err(DomainRefusalCode::AutomationControlInvalid))
}

fn panels(db: &Connection, run: &str) -> Result<Vec<String>> {
    Ok(db
        .prepare("SELECT panel_id FROM side_panels_v1 WHERE run=?1")?
        .query_map([run], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

fn row(db: &Connection, run: &str, stored: StoredMonitor) -> Result<Row> {
    let standing = store::standing(db, run, &stored.monitor.id)?;
    let (state, state_reason) = state(db, run, &stored, standing.paused)?;
    let last_checked_ms = stored.state.last.as_ref().map(|seen| i64::try_from(seen.at_ms)).transpose()?;
    let seq = stored.state.latest_occurrence.as_ref().map_or(0, |fire| fire.monitor_fact_seq);
    let last_run = stored.state.last_fired_ms.map(|at| anyhow::Ok(fired(seq, i64::try_from(at)?))).transpose()?;
    // Its own record is the next event after the one it was born at.
    let created_seq = (standing.born_after_seq > 0).then_some(standing.born_after_seq + 1);
    let purpose = purpose::of(db, run, &stored.monitor.id, &stored.monitor.spec)?;
    Ok(shown(stored.monitor, Shape { purpose, state, state_reason, created_seq, last_checked_ms, last_run }))
}

fn shown(monitor: Monitor, shape: Shape) -> Row {
    let then = Action::Wake { role: monitor.owner_role.clone(), note: String::new() };
    let definition = Definition::Check {
        source: monitor.spec.source, condition: monitor.spec.condition, every: monitor.spec.every,
        cooldown_ms: monitor.spec.cooldown_ms, then,
    };
    let Shape { purpose, state, state_reason, created_seq, last_checked_ms, last_run } = shape;
    Row {
        id: format!("{ID_PREFIX}{}", monitor.id),
        purpose,
        label: monitor.id,
        owner_role: monitor.owner_role,
        revision: 1,
        kind: definition.kind(),
        state, state_reason, created_seq, last_checked_ms, last_run,
        next_run_ms: None,
        machine: None,
        steps: Vec::new(),
        history: Vec::new(),
        controls: no_controls(),
        definition: Shown::Known(definition),
    }
}

fn state(db: &Connection, run: &str, stored: &StoredMonitor, paused: bool) -> Result<(State, Option<Reason>)> {
    if paused {
        return Ok((State::Paused, None));
    }
    // Its command runs only after the owner's approval.
    if stored.approval == Approval::Pending {
        return Ok((State::Waiting, None));
    }
    match &stored.state.probe_retry {
        Some(retry) if retry.quarantined => return Ok((State::Failed, None)),
        Some(_) => return Ok((State::Stale, None)),
        None if stored.state.file_refusal.is_some() => return Ok((State::Stale, None)),
        None => {}
    }
    watched(db, run, &stored.monitor.spec.source)
}

/// Where the automation began: the change that added it, or added it again after it was removed.
pub(super) fn created_seq(db: &Connection, item: &Automation) -> Result<Option<i64>> {
    Ok(db.query_row(
        "SELECT max(seq) FROM automation_history_v1 WHERE run=?1 AND automation=?2 AND event='\"deployed\"'",
        [&item.run, &item.id],
        |row| row.get(0),
    )?)
}
