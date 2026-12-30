//! One pass over the live automations, inside the ticker's transaction.
//!
//! Time and events come in as observations. A change, its fact, its history row and its action
//! commit together, so a restart neither loses nor repeats one.
use std::collections::BTreeMap;

use anyhow::{Context, Result};
use engine_core::limits::{AUTOMATION_ZONE_RETRY_MS, AUTOMATION_ZONE_SHIFT_MAX_MS};
use rusqlite::Transaction;
use serde_json::json;

use super::cron::Cron;
use super::events;
use super::jobs::{self, ACTION_STEP, JobPhase, Launch};
use super::model::{Action, Definition, Missed, Step};
use super::store::{self, Automation, Cause, Change, Entry, Key, Outcome, Phase, Progress, ReasonCode};
use super::zone::{Zone, Zones};
use crate::monitors::tick::FiredMonitor;
use crate::set_aside::{self, RowKind};
use crate::wakes::Pass;

/// A due time acted on within this long is on time; later, it was missed.
const ON_TIME_MS: i64 = 60_000;
/// Missed due times are counted up to here; the count then reads as at least this many.
const MISSED_COUNT_MAX: u32 = 10_000;
/// How soon to look again while a command is starting or running.
const JOB_POLL_MS: i64 = 1_000;

pub(crate) const MONITOR_PREFIX: &str = "automation:";

pub(crate) fn monitor_id(automation: &str) -> String {
    format!("{MONITOR_PREFIX}{automation}")
}

/// Advance every live automation at `observed_ms`; the launches are for the driver, after commit.
pub(crate) fn pass(tx: &Transaction<'_>, observed_ms: i64, pass: &mut Pass) -> Result<()> {
    pass_with(tx, &Zones::host(), observed_ms, pass)
}

pub(super) fn pass_with(tx: &Transaction<'_>, zones: &Zones, observed_ms: i64, pass: &mut Pass) -> Result<()> {
    jobs::follow(tx, observed_ms)?;
    for key in store::active(tx)? {
        // What a row set aside had queued in memory is dropped with what it wrote.
        let mut own = Pass::default();
        let done = set_aside::guard(tx, key.row(RowKind::Automation), observed_ms, || {
            work_on(tx, zones, &key, observed_ms, &mut own)
        })?;
        if done.is_some() {
            pass.absorb(own);
        }
    }
    let (launches, open): (Vec<Launch>, bool) = jobs::follow(tx, observed_ms)?;
    pass.launches = launches;
    if open {
        look_again(pass, observed_ms.saturating_add(JOB_POLL_MS));
    }
    Ok(())
}

fn look_again(pass: &mut Pass, due: i64) {
    pass.look_again(due);
}

/// One automation's share of a pass.
fn work_on(tx: &Transaction<'_>, zones: &Zones, key: &Key, observed_ms: i64, pass: &mut Pass) -> Result<()> {
    let Some(mut item) = store::load(tx, &key.run, &key.id)? else { return Ok(()) };
    match item.definition.clone() {
        Definition::Schedule { cron, time_zone, missed, then } => {
            let timing = Timing { cron: &cron, time_zone: &time_zone, missed };
            schedule(tx, zones, &mut item, timing, &then, observed_ms, pass)?;
        }
        Definition::Event { .. } | Definition::StateMachine { .. } => react(tx, &mut item, observed_ms, pass)?,
        Definition::Dag { steps, then } => advance(tx, &mut item, &steps, &then, observed_ms, pass)?,
        // Their monitors are evaluated by the monitor tick; `checks_fired` acts on a fire.
        Definition::Check { .. } | Definition::Panel { .. } => {}
    }
    // A due time that has passed waits for something else, which asks for its own next look.
    if let Some(due) = item.next_run_ms.filter(|due| item.phase == Phase::Active && *due > observed_ms) {
        look_again(pass, due);
    }
    Ok(())
}

/// The first due time after `after_ms`, for a definition that has one.
pub(crate) fn first_due(definition: &Definition, after_ms: i64) -> Result<Option<i64>, &'static str> {
    let Definition::Schedule { cron, time_zone, .. } = definition else { return Ok(None) };
    let cron = Cron::parse(cron).map_err(super::cron::CronRefusal::cause)?;
    let zone = Zone::load(time_zone).map_err(super::zone::ZoneRefusal::cause)?;
    cron.next_after(&zone, after_ms).map(Some).ok_or("cron_never_runs")
}

#[derive(Clone, Copy)]
struct Timing<'a> {
    cron: &'a str,
    time_zone: &'a str,
    missed: Missed,
}

fn schedule(
    tx: &Transaction<'_>, zones: &Zones, item: &mut Automation, timing: Timing<'_>, then: &Action, observed_ms: i64,
    pass: &mut Pass,
) -> Result<()> {
    let Timing { time_zone, missed, .. } = timing;
    let mut first = item.next_run_ms.context("automation_schedule_without_due_time")?;
    if observed_ms < first {
        return Ok(());
    }
    let cron = match Cron::parse(timing.cron) {
        Ok(cron) => cron,
        Err(refusal) => {
            item.reason = Some(ReasonCode::ScheduleInvalid.because(format!("{}: {}", timing.cron, refusal.cause())));
            return finish(tx, item, Phase::Failed, Cause::Due { at_ms: first }, observed_ms);
        }
    };
    let zone = match zones.load(time_zone) {
        Ok(zone) => zone,
        // The host has no such zone; firing on a guess is worse than ending.
        Err(refusal) if refusal.is_final() => {
            item.reason = Some(ReasonCode::TimeZoneUnavailable.because(time_zone));
            return finish(tx, item, Phase::Failed, Cause::Due { at_ms: first }, observed_ms);
        }
        // The due time stays, so the pass that can read the zone acts on it, or counts it missed.
        Err(refusal) => {
            let reason = ReasonCode::TimeZoneUnreadable.because(format!("{time_zone}: {}", refusal.cause()));
            if item.reason.as_ref() != Some(&reason) {
                item.reason = Some(reason);
                store::save(tx, item)?;
            }
            look_again(pass, observed_ms.saturating_add(AUTOMATION_ZONE_RETRY_MS));
            return Ok(());
        }
    };
    item.reason = None;
    if let Some(later) = moved_later(&cron, &zone, first) {
        first = later;
        item.next_run_ms = Some(first);
        if observed_ms < first {
            return store::save(tx, item);
        }
    }
    // Every due time that passed becomes one action, for the latest of them.
    let (mut due, mut passed) = (first, 0_u32);
    let next = loop {
        let next = cron.next_after(&zone, due).context("automation_schedule_never_runs")?;
        if next > observed_ms {
            break next;
        }
        if passed == MISSED_COUNT_MAX {
            break cron.next_after(&zone, observed_ms).context("automation_schedule_never_runs")?;
        }
        due = next;
        passed += 1;
    };
    item.next_run_ms = Some(next);
    store::save(tx, item)?;
    let late = observed_ms.saturating_sub(due) > ON_TIME_MS;
    let entry = Entry {
        missed: passed + u32::from(late),
        ..Entry::new(Change::Transitioned, Cause::Due { at_ms: due })
    };
    let Some(seq) = store::record(tx, item, &entry, observed_ms)? else { return Ok(()) };
    if late && missed == Missed::Skip {
        return store::set_outcome(tx, item, &entry.cause.key(), Outcome::Skipped, Some("missed"));
    }
    act(tx, item, then, seq, &entry.cause, None, observed_ms, pass)
}

/// The new instant of a due time whose reading of the clock moved later, because the zone's file
/// changed its rules after `due` was worked out. Acting at both instants would run it twice. A
/// reading that moved earlier has passed, so `due` itself is the time to act on.
fn moved_later(cron: &Cron, zone: &Zone, due: i64) -> Option<i64> {
    let next = cron.next_after(zone, due.saturating_sub(1))?;
    (next > due && next - due <= AUTOMATION_ZONE_SHIFT_MAX_MS).then_some(next)
}

/// Read the events since the cursor: an event automation acts on each match, a state machine
/// takes the transition its current state has for it.
fn react(tx: &Transaction<'_>, item: &mut Automation, observed_ms: i64, pass: &mut Pass) -> Result<()> {
    let (seen, through) = events::after_cursor(tx, item)?;
    let before = item.cursor;
    for event in &seen {
        if item.phase != Phase::Active {
            break;
        }
        item.cursor = event.seq;
        let cause = Cause::Event { seq: event.seq, kind: event.kind.clone() };
        if event.unreadable() {
            // It might have been the one this automation waits for, so its history says so.
            let entry = Entry::new(Change::Transitioned, cause);
            store::save(tx, item)?;
            if store::record(tx, item, &entry, observed_ms)?.is_some() {
                store::set_outcome(tx, item, &entry.cause.key(), Outcome::Skipped, Some("event_unreadable"))?;
            }
            continue;
        }
        match item.definition.clone() {
            Definition::Event { on, then } if event.matches(&on, item, false) => {
                let entry = Entry::new(Change::Transitioned, cause);
                store::save(tx, item)?;
                if let Some(seq) = store::record(tx, item, &entry, observed_ms)? {
                    act(tx, item, &then, seq, &entry.cause, None, observed_ms, pass)?;
                }
            }
            Definition::StateMachine { states, transitions, limit, .. } => {
                let Progress::Machine { current, used } = item.progress.clone() else {
                    anyhow::bail!("automation_machine_without_state: {}", item.id);
                };
                let Some(taken) = transitions.iter().find(|edge| edge.from == current && event.matches(&edge.on, item, true)) else {
                    continue;
                };
                let entry = Entry { from: Some(current), to: Some(taken.to.clone()), ..Entry::new(Change::Transitioned, cause) };
                let Some(seq) = store::record(tx, item, &entry, observed_ms)? else { continue };
                item.progress = Progress::Machine { current: taken.to.clone(), used: used + 1 };
                store::save(tx, item)?;
                act(tx, item, &taken.then, seq, &entry.cause, None, observed_ms, pass)?;
                let ended = if states.iter().any(|state| state.name == taken.to && state.terminal) {
                    Some(Phase::Done)
                } else if used + 1 >= limit {
                    item.reason = Some(ReasonCode::TransitionLimitReached.because(limit.to_string()));
                    Some(Phase::Failed)
                } else {
                    None
                };
                if let Some(phase) = ended {
                    finish(tx, item, phase, Cause::Step { step: taken.to.clone(), attempt: used + 1, settled: true }, observed_ms)?;
                }
            }
            _ => {}
        }
    }
    if item.phase == Phase::Active {
        item.cursor = through;
    }
    if item.cursor != before {
        store::save(tx, item)?;
    }
    Ok(())
}

/// Start every step whose needs are done, retry a failed one while it has attempts, and end the
/// DAG when nothing can move.
fn advance(
    tx: &Transaction<'_>, item: &mut Automation, steps: &[Step], then: &Action, observed_ms: i64, pass: &mut Pass,
) -> Result<()> {
    let last = latest_attempts(jobs::of(tx, item)?);
    let done = |id: &str| last.get(id).is_some_and(|run| run.phase == JobPhase::Completed);
    let mut open = false;
    let mut failed: Option<&str> = None;
    for step in steps {
        let attempt = match last.get(&step.id) {
            None if step.needs.iter().all(|need| done(need)) => 1,
            None => continue,
            Some(run) if run.phase == JobPhase::Running => {
                open = true;
                continue;
            }
            Some(run) if run.phase == JobPhase::Completed => continue,
            Some(run) if run.phase == JobPhase::Failed && run.attempt < step.attempts_max => run.attempt + 1,
            Some(_) => {
                failed = failed.or(Some(&step.id));
                continue;
            }
        };
        let cause = Cause::Step { step: step.id.clone(), attempt, settled: false };
        let entry = Entry { to: Some(step.id.clone()), ..Entry::new(Change::Transitioned, cause) };
        if let Some(seq) = store::record(tx, item, &entry, observed_ms)? {
            jobs::start(tx, item, &step.id, attempt, &step.job, &entry.cause.key(), seq)?;
            store::set_outcome(tx, item, &entry.cause.key(), Outcome::Started, None)?;
        }
        open = true;
    }
    if open {
        return Ok(());
    }
    if let Some(step) = failed {
        let attempt = last.get(step).map_or(1, |run| run.attempt);
        item.reason = Some(ReasonCode::StepFailed.because(step));
        return finish(tx, item, Phase::Failed, Cause::Step { step: step.to_owned(), attempt, settled: true }, observed_ms);
    }
    let cause = Cause::Step { step: String::new(), attempt: 1, settled: true };
    let entry = Entry::new(Change::Finished, cause);
    item.phase = Phase::Done;
    store::save(tx, item)?;
    match store::record(tx, item, &entry, observed_ms)? {
        Some(seq) => act(tx, item, then, seq, &entry.cause, None, observed_ms, pass),
        None => Ok(()),
    }
}

pub(crate) fn latest_attempts(runs: Vec<jobs::Run>) -> BTreeMap<String, jobs::Run> {
    // `of` lists attempts in order, so the last one of a step wins.
    runs.into_iter().map(|run| (run.step.clone(), run)).collect()
}

/// An automation's own monitor fired: act for it, and return the fires that belong to others.
pub(crate) fn checks_fired(
    tx: &Transaction<'_>, run: &str, fired: Vec<FiredMonitor>, observed_ms: i64, pass: &mut Pass,
) -> Result<Vec<FiredMonitor>> {
    let mut others = Vec::new();
    for fire in fired {
        let owner = match fire.monitor.id.strip_prefix(MONITOR_PREFIX) {
            Some(id) => store::key(tx, run, id)?,
            None => None,
        };
        let Some(key) = owner else {
            others.push(fire);
            continue;
        };
        let mut own = Pass::default();
        let done = set_aside::guard(tx, key.row(RowKind::AutomationCheck), observed_ms, || {
            check_fired(tx, &key, &fire, observed_ms, &mut own)
        })?;
        if done.is_some() {
            pass.absorb(own);
        }
    }
    Ok(others)
}

fn check_fired(tx: &Transaction<'_>, key: &Key, fire: &FiredMonitor, observed_ms: i64, pass: &mut Pass) -> Result<()> {
    let Some(item) = store::load(tx, &key.run, &key.id)? else { return Ok(()) };
    let Definition::Check { then, .. } = item.definition.clone() else {
        anyhow::bail!("automation_monitor_without_check: {}", item.id);
    };
    if item.phase != Phase::Active {
        return Ok(());
    }
    let occurrence = format!("{}@{}", fire.monitor.id, fire.observed_at_ms);
    let fact = crate::monitors::facts::record_fired(tx, &key.run, fire, &occurrence)?;
    let entry = Entry::new(
        Change::Transitioned,
        Cause::Event { seq: fact, kind: crate::monitors::facts::MONITOR_FIRED.to_owned() },
    );
    if let Some(seq) = store::record(tx, &item, &entry, observed_ms)? {
        act(tx, &item, &then, seq, &entry.cause, Some(fire), observed_ms, pass)?;
    }
    Ok(())
}

/// Queue the action of the change at `cause`, in the change's own transaction.
#[allow(clippy::too_many_arguments, reason = "one change, its action and the pass it runs in")]
pub(crate) fn act(
    tx: &Transaction<'_>, item: &Automation, action: &Action, seq: i64, cause: &Cause, fire: Option<&FiredMonitor>,
    observed_ms: i64, pass: &mut Pass,
) -> Result<()> {
    let key = cause.key();
    match action {
        Action::None {} => store::set_outcome(tx, item, &key, Outcome::Completed, None),
        Action::Wake { role, note } => {
            let wake_key = wake_key(&item.id);
            // The agent may have been removed since the owner approved this.
            if let Some(code) = crate::wakes::schedule::refusal(tx, &item.run, role, &wake_key)? {
                return store::set_outcome(tx, item, &key, Outcome::Blocked, Some(code.name()));
            }
            // While nobody is signed in only the latest due time waits, so the sign-in starts one turn and not all of them.
            if crate::accounts::waits(tx, &item.run, role, crate::accounts::StartedBy::Automation)? {
                crate::input_queue::supersede_queued_wakes(tx, &item.run, role, &wake_key)?;
            }
            let detail = json!({
                "automation": item.id, "label": item.label, "note": note, "cause": cause,
                "observation": fire.map(|fire| &fire.snapshot),
            });
            if let Some(fired) = crate::wakes::fire_automation(tx, &item.run, role, &wake_key, seq, observed_ms, detail)? {
                pass.fired.push(fired);
                store::set_outcome(tx, item, &key, Outcome::Queued, None)
            } else {
                store::set_outcome(tx, item, &key, Outcome::Blocked, Some("reaction_depth_exceeded"))
            }
        }
        Action::RunCommand { job } => {
            let attempt = jobs::next_attempt(tx, item, ACTION_STEP)?;
            jobs::start(tx, item, ACTION_STEP, attempt, job, &key, seq)?;
            store::set_outcome(tx, item, &key, Outcome::Started, None)
        }
    }
}

pub(crate) fn wake_key(automation: &str) -> String {
    format!("{MONITOR_PREFIX}{automation}")
}

pub(super) fn finish(tx: &Transaction<'_>, item: &mut Automation, phase: Phase, cause: Cause, observed_ms: i64) -> Result<()> {
    item.phase = phase;
    store::save(tx, item)?;
    let change = if phase == Phase::Done { Change::Finished } else { Change::Failed };
    store::record(tx, item, &Entry::new(change, cause), observed_ms)?;
    Ok(())
}
