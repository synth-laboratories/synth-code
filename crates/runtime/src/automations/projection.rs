//! `automation.list`: what both clients show. One state per automation, worked out here from the
//! live row, its commands and its source, so no client infers one of its own.
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;
use serde_json::value::RawValue;

use super::control::{self, Action};
use super::jobs::{self, JobPhase};
use super::model::{Definition, Event, Kind, Step};
use super::store::{self, Automation, Phase, Progress, Reason, ReasonCode, Unreadable};
use super::tick;
use crate::domain_refusal::DomainRefusalCode;
use crate::journal_reply::CommandReply;
use crate::monitors::model::Source;
use crate::set_aside::{self, RowKind};

mod watches;

const VERSION: u32 = 1;
const HISTORY_ROWS: u32 = 12;
/// A schedule this far past its due time was not acted on: the runtime is not keeping up.
const OVERDUE_MS: i64 = 120_000;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum State {
    Running,
    Waiting,
    Stale,
    Paused,
    Done,
    Failed,
    Cancelled,
    Removed,
}

#[derive(Serialize)]
struct List<'a> {
    version: u32,
    run: &'a str,
    observed_at_ms: i64,
    automations: Vec<Row>,
}

#[derive(Serialize)]
pub(crate) struct Row {
    id: String,
    label: String,
    owner_role: String,
    revision: u32,
    /// The journal event after which it stands in the conversation; none for one older than that record.
    created_seq: Option<i64>,
    /// What the agent said it is for; none where it said nothing.
    #[serde(skip_serializing_if = "Option::is_none")]
    purpose: Option<String>,
    kind: Kind,
    state: State,
    state_reason: Option<Reason>,
    next_run_ms: Option<i64>,
    last_run: Option<LastRun>,
    last_checked_ms: Option<i64>,
    machine: Option<Machine>,
    steps: Vec<StepRow>,
    history: Vec<History>,
    controls: Vec<ControlRow>,
    definition: Shown,
}

/// What the list shows of a definition. One that cannot be read is named, never guessed.
#[derive(Serialize)]
#[serde(untagged)]
enum Shown {
    Known(Definition),
    Unreadable(UnreadableDefinition),
}

#[derive(Serialize)]
#[serde(tag = "type", rename = "unreadable")]
struct UnreadableDefinition {}

#[derive(Serialize)]
struct LastRun {
    seq: i64,
    at_ms: i64,
    /// When its command ended ([`jobs::ended_ms`]).
    ended_ms: Option<i64>,
    outcome: String,
    missed: u32,
    reason: Option<String>,
}

#[derive(Serialize)]
struct Machine {
    current: String,
    transitions_used: u32,
    limit: u32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum StepState {
    Waiting,
    Running,
    Done,
    Failed,
    Blocked,
    Cancelled,
    Unknown,
}

#[derive(Serialize)]
struct StepRow {
    id: String,
    needs: Vec<String>,
    state: StepState,
    attempt: u32,
    attempts_max: u32,
    command: String,
    reason: Option<String>,
}

#[derive(Serialize)]
struct History {
    seq: i64,
    at_ms: i64,
    /// When the command it started ended ([`jobs::ended_ms`]).
    ended_ms: Option<i64>,
    event: Box<RawValue>,
    from: Option<String>,
    to: Option<String>,
    cause: Box<RawValue>,
    outcome: Option<String>,
    missed: u32,
    reason: Option<String>,
}

#[derive(Serialize)]
struct ControlRow {
    action: Action,
    allowed: bool,
    refusal: Option<&'static str>,
}

impl Row {
    pub(crate) fn is(&self, id: &str) -> bool {
        self.id == id
    }
}

pub(crate) fn list(db: &Connection, run: &str, observed_ms: i64) -> Result<CommandReply> {
    let mut automations = rows(db, run, observed_ms)?;
    automations.extend(watches::rows(db, run)?);
    CommandReply::encoded(&List { version: VERSION, run, observed_at_ms: observed_ms, automations })
}

/// The automations alone, as the agents' own tool reads them.
pub(crate) fn rows(db: &Connection, run: &str, observed_ms: i64) -> Result<Vec<Row>> {
    let mut rows = Vec::new();
    for key in store::present(db, run)? {
        let shown = match store::read(db, &key)? {
            Some(Ok(item)) => match row(db, item, observed_ms) {
                Err(error) if !set_aside::is_journal_fault(&error) => {
                    unreadable_row(Unreadable { key, cause: set_aside::cause_text(&error) })
                }
                shown => shown?,
            },
            Some(Err(unreadable)) => unreadable_row(unreadable),
            // Removed between the two reads.
            None => continue,
        };
        rows.push(shown);
    }
    Ok(rows)
}

/// A row whose name is all that can be shown. The owner can only remove it.
fn unreadable_row(Unreadable { key, cause }: Unreadable) -> Row {
    Row {
        id: key.id,
        label: key.label,
        owner_role: key.owner_role,
        revision: key.revision,
        created_seq: None,
        purpose: None,
        kind: Kind::Unreadable,
        state: State::Failed,
        state_reason: Some(ReasonCode::Unreadable.because(cause)),
        next_run_ms: None,
        last_run: None,
        last_checked_ms: None,
        machine: None,
        steps: Vec::new(),
        history: Vec::new(),
        controls: controls(control::unreadable_permits),
        definition: Shown::Unreadable(UnreadableDefinition {}),
    }
}

fn controls(permitted: impl Fn(Action) -> Result<(), DomainRefusalCode>) -> Vec<ControlRow> {
    Action::ALL
        .into_iter()
        .map(|action| {
            let refusal = permitted(action).err().map(DomainRefusalCode::name);
            ControlRow { action, allowed: refusal.is_none(), refusal }
        })
        .collect()
}

fn row(db: &Connection, item: Automation, observed_ms: i64) -> Result<Row> {
    let (state, state_reason) = state(db, &item, observed_ms)?;
    let history = history(db, &item)?;
    let last_run = db
        .query_row(
            "SELECT seq,at_ms,outcome,missed,reason FROM automation_history_v1
             WHERE run=?1 AND automation=?2 AND outcome IS NOT NULL ORDER BY seq DESC LIMIT 1",
            params![item.run, item.id],
            |row| {
                Ok(LastRun {
                    seq: row.get(0)?, at_ms: row.get(1)?, ended_ms: None, outcome: row.get(2)?, missed: row.get(3)?, reason: row.get(4)?,
                })
            },
        )
        .optional()?
        .map(|run| anyhow::Ok(LastRun { ended_ms: jobs::ended_ms(db, &item, run.seq)?, ..run }))
        .transpose()?;
    let steps = match &item.definition {
        Definition::Dag { steps, .. } => step_rows(db, &item, steps)?,
        _ => Vec::new(),
    };
    let machine = match (&item.definition, &item.progress) {
        (Definition::StateMachine { limit, .. }, Progress::Machine { current, used }) => {
            Some(Machine { current: current.clone(), transitions_used: *used, limit: *limit })
        }
        _ => None,
    };
    let controls = controls(|action| control::permitted(&item, action));
    Ok(Row {
        last_checked_ms: last_checked(db, &item)?,
        created_seq: watches::created_seq(db, &item)?,
        purpose: None,
        kind: item.definition.kind(),
        id: item.id,
        label: item.label,
        owner_role: item.owner_role,
        revision: item.revision,
        next_run_ms: item.next_run_ms,
        definition: Shown::Known(item.definition),
        state, state_reason, last_run, machine, steps, history, controls,
    })
}

/// The one state shown for `item`, and why when it is not simply working.
pub(crate) fn state(db: &Connection, item: &Automation, observed_ms: i64) -> Result<(State, Option<Reason>)> {
    let reason = || item.reason.clone();
    Ok(match item.phase {
        Phase::Paused => (State::Paused, reason()),
        Phase::Done => (State::Done, reason()),
        Phase::Failed => (State::Failed, reason()),
        Phase::Cancelled => (State::Cancelled, reason()),
        Phase::Removed => (State::Removed, reason()),
        Phase::Active => working(db, item, observed_ms)?,
    })
}

fn working(db: &Connection, item: &Automation, observed_ms: i64) -> Result<(State, Option<Reason>)> {
    if let Some(cause) = set_aside::standing(db, &item.run, RowKind::Automation, &item.id)? {
        return Ok((State::Failed, Some(ReasonCode::SetAside.because(cause))));
    }
    if let Some(cause) = set_aside::standing(db, &item.run, RowKind::AutomationCheck, &item.id)? {
        return Ok((State::Stale, Some(ReasonCode::SetAside.because(cause))));
    }
    let running: Vec<_> = jobs::of(db, item)?.into_iter().filter(|run| run.phase == JobPhase::Running).collect();
    for run in &running {
        if let Some(cause) = set_aside::standing(db, &item.run, RowKind::AutomationCommand, &run.effect)? {
            return Ok((State::Stale, Some(ReasonCode::SetAside.because(cause))));
        }
    }
    if !running.is_empty() {
        return Ok((State::Running, None));
    }
    Ok(match &item.definition {
        // Its time zone could not be read; the schedule tries again.
        Definition::Schedule { .. } if item.reason.is_some() => (State::Stale, item.reason.clone()),
        Definition::Schedule { .. } => match item.next_run_ms {
            Some(due) if observed_ms.saturating_sub(due) > OVERDUE_MS => {
                (State::Stale, Some(ReasonCode::ScheduleOverdue.because(due.to_string())))
            }
            _ => (State::Waiting, None),
        },
        Definition::Event { on, .. } => awaiting(db, &item.run, &[on])?,
        Definition::StateMachine { transitions, .. } => {
            let Progress::Machine { current, .. } = &item.progress else { return Ok((State::Waiting, None)) };
            let next: Vec<&Event> = transitions.iter().filter(|edge| edge.from == *current).map(|edge| &edge.on).collect();
            awaiting(db, &item.run, &next)?
        }
        Definition::Dag { .. } => (State::Running, None),
        Definition::Check { source, .. } => {
            let id = tick::monitor_id(&item.id);
            if crate::monitors::store::load(db, &item.run, &id)?.is_none() {
                (State::Failed, Some(ReasonCode::CheckRemoved.because(id)))
            } else {
                watched(db, &item.run, source)?
            }
        }
        Definition::Panel { source, view, panel_id, check } => {
            if let Some(check) = check
                && crate::monitors::store::load(db, &item.run, &check.monitor_id)?.is_none()
            {
                return Ok((State::Failed, Some(ReasonCode::CheckRemoved.because(&check.monitor_id))));
            }
            let mounted = crate::surface::view::load(db, &item.run)?.layout.mounts.iter().any(|mount| {
                mount.id.as_str() == panel_id && mount.source_id.as_str() == source && mount.view_id.as_str() == view
            });
            if !mounted {
                return Ok((State::Stale, Some(ReasonCode::PanelClosed.because(panel_id))));
            }
            let stalled: Option<Option<i64>> = db
                .query_row(
                    "SELECT stalled_at_seq FROM side_panels_v1 WHERE run=?1 AND panel_id=?2",
                    params![item.run, panel_id],
                    |row| row.get(0),
                )
                .optional()?;
            match stalled.flatten() {
                Some(_) => (State::Stale, Some(ReasonCode::SourceSilent.because(source))),
                None => watched(db, &item.run, &Source::Glyph { stream: source.clone() })?,
            }
        }
    })
}

/// Waiting for one of `events`, unless every one of them comes from a stream that stopped moving.
fn awaiting(db: &Connection, run: &str, events: &[&Event]) -> Result<(State, Option<Reason>)> {
    let mut silent = None;
    for event in events {
        let Event::SourceFact { source, .. } = event else { return Ok((State::Waiting, None)) };
        match watched(db, run, &Source::Glyph { stream: source.clone() })? {
            (State::Stale, reason) => silent = reason,
            _ => return Ok((State::Waiting, None)),
        }
    }
    Ok(silent.map_or((State::Waiting, None), |reason| (State::Stale, Some(reason))))
}

/// A followed stream says whether it still moves; other sources are simply watched.
fn watched(db: &Connection, run: &str, source: &Source) -> Result<(State, Option<Reason>)> {
    let Source::Glyph { stream } = source else { return Ok((State::Running, None)) };
    let state: Option<String> = db
        .query_row("SELECT state FROM glyph_sources WHERE run=?1 AND stream=?2", params![run, stream], |row| row.get(0))
        .optional()?;
    Ok(match state.as_deref() {
        Some("stalled") => (State::Stale, Some(ReasonCode::SourceSilent.because(stream))),
        Some("ended") => (State::Done, None),
        Some(_) => (State::Running, None),
        // Nothing has written to this stream yet.
        None => (State::Waiting, None),
    })
}

fn last_checked(db: &Connection, item: &Automation) -> Result<Option<i64>> {
    let id = match &item.definition {
        Definition::Check { .. } => tick::monitor_id(&item.id),
        Definition::Panel { check: Some(check), .. } => check.monitor_id.clone(),
        _ => return Ok(None),
    };
    let seen = crate::monitors::store::load(db, &item.run, &id)?.and_then(|stored| stored.state.last);
    Ok(seen.map(|seen| i64::try_from(seen.at_ms)).transpose()?)
}

fn step_rows(db: &Connection, item: &Automation, steps: &[Step]) -> Result<Vec<StepRow>> {
    let last = tick::latest_attempts(jobs::of(db, item)?);
    let mut rows: Vec<StepRow> = Vec::with_capacity(steps.len());
    for step in steps {
        let run = last.get(&step.id);
        let state = match run.map(|run| run.phase) {
            Some(JobPhase::Running) => StepState::Running,
            Some(JobPhase::Completed) => StepState::Done,
            Some(JobPhase::Cancelled) => StepState::Cancelled,
            Some(JobPhase::Failed) => StepState::Failed,
            Some(JobPhase::Unknown) => StepState::Unknown,
            None if item.phase == Phase::Cancelled => StepState::Cancelled,
            None => StepState::Waiting,
        };
        rows.push(StepRow {
            id: step.id.clone(),
            needs: step.needs.clone(),
            state,
            attempt: run.map_or(0, |run| run.attempt),
            attempts_max: step.attempts_max,
            command: step.job.line(),
            reason: run.and_then(|run| run.reason.clone()),
        });
    }
    // A step behind one that failed for good can never start; repeat until none is left to mark.
    loop {
        let stuck = rows.iter().position(|row| {
            row.state == StepState::Waiting
                && rows.iter().any(|need| {
                    row.needs.contains(&need.id)
                        && match need.state {
                            StepState::Failed => need.attempt >= need.attempts_max,
                            StepState::Blocked | StepState::Cancelled | StepState::Unknown => true,
                            StepState::Waiting | StepState::Running | StepState::Done => false,
                        }
                })
        });
        match stuck.and_then(|index| rows.get_mut(index)) {
            Some(row) => row.state = StepState::Blocked,
            None => return Ok(rows),
        }
    }
}

fn history(db: &Connection, item: &Automation) -> Result<Vec<History>> {
    db.prepare(
        "SELECT seq,at_ms,event,from_state,to_state,cause,outcome,missed,reason FROM automation_history_v1
         WHERE run=?1 AND automation=?2 ORDER BY seq DESC LIMIT ?3",
    )?
    .query_map(params![item.run, item.id, HISTORY_ROWS], |row| {
        Ok((
            row.get::<_, String>(2)?,
            row.get::<_, String>(5)?,
            (row.get(0)?, row.get(1)?, row.get(3)?, row.get(4)?, row.get(6)?, row.get(7)?, row.get(8)?),
        ))
    })?
    .collect::<rusqlite::Result<Vec<_>>>()?
    .into_iter()
    .map(|(event, cause, (seq, at_ms, from, to, outcome, missed, reason))| {
        Ok(History {
            seq, at_ms, from, to, outcome, missed, reason,
            ended_ms: jobs::ended_ms(db, item, seq)?,
            event: RawValue::from_string(event)?,
            cause: RawValue::from_string(cause)?,
        })
    })
    .collect()
}
