//! The single integration point the ticker calls each pass.
use super::evaluate::{MonitorState, MonitorVerdict, advance, carried, evaluate, field};
use super::model::{Condition, Every, Monitor, Observation, ObservationRefused, Source};
use super::store::{self, Approval};
use anyhow::Result;
use engine_core::limits::MONITOR_BACKLOG_ROWS_MAX;
use rusqlite::Transaction;
use serde::Serialize;

/// Reads the current value of a monitor source. The ticker owns the implementation
/// (panels, glyph streams, jobs, files, approved probes); monitors never do I/O.
pub(crate) trait Observe {
    /// `Err` is an engine fault; an unreadable source is a typed [`ObservationRefused`].
    fn observe(&mut self, source: &Source) -> Result<Result<Observation, ObservationRefused>>;

    /// The rows of `field` that `source` produced after the observation whose digest is
    /// `after` and before the current one, oldest first, at most `max`. A source whose
    /// observation folds several rows into one value (Glyph's latest `judgment`) returns
    /// them so the monitor sees each in order; every other source has none.
    fn backlog(&mut self, source: &Source, field: &str, after: &str, max: usize) -> Result<Backlog> {
        let _ = (source, field, after, max);
        Ok(Backlog::default())
    }
}

/// One folded row: the digest it would have been observed at, and its field value.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct BacklogRow {
    pub(crate) digest: String,
    pub(crate) value: f64,
}

/// Rows a pass replays before the current observation, and how many the bound skipped.
#[derive(Clone, Debug, Default, PartialEq, Serialize)]
pub(crate) struct Backlog {
    pub(crate) rows: Vec<BacklogRow>,
    pub(crate) skipped: u64,
}

/// A monitor's backlog was longer than `rust_monitor_backlog_rows_max`: the oldest
/// `replayed` rows were evaluated, `skipped` were not; the ticker journals this fact.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct BacklogTruncated {
    pub(crate) monitor_id: String,
    pub(crate) field: String,
    pub(crate) replayed: u64,
    pub(crate) skipped: u64,
}

/// A monitor whose condition held: the ticker wakes `owner_role` with this payload
/// (`{monitor, snapshot, observed_at}`, spec §2.1) and applies the badge, if any.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct FiredMonitor {
    pub(crate) monitor: Monitor,
    pub(crate) snapshot: Observation,
    pub(crate) observed_at_ms: u64,
}

/// One pass: the fired monitors, plus any observation refused by the per-evaluation bound.
#[derive(Debug, Default, PartialEq, Serialize)]
pub(crate) struct TickOutcome {
    pub(crate) fired: Vec<FiredMonitor>,
    pub(crate) refused: Vec<(String, ObservationRefused)>,
    pub(crate) truncated: Vec<BacklogTruncated>,
}

/// Evaluate every approved, due monitor of `run` at `observed_at_ms`, persist each
/// monitor's state and drop expired ones. Pending probes are never observed.
pub(crate) fn tick(tx: &Transaction, run: &str, observed_at_ms: u64, observe: &mut dyn Observe) -> Result<TickOutcome> {
    let mut outcome = TickOutcome::default();
    for stored in store::list(tx, run)? {
        if stored.approval != Approval::Approved || !due(&stored.monitor, &stored.state, observed_at_ms) {
            continue;
        }
        let monitor = &stored.monitor;
        let observation = match observe.observe(&monitor.spec.source)? {
            Ok(observation) => observation,
            Err(refusal) => {
                outcome.refused.push((monitor.id.clone(), refusal));
                continue;
            }
        };
        if let Err(refusal) = observation.check() {
            outcome.refused.push((monitor.id.clone(), refusal));
            continue;
        }
        let mut state = stored.state.clone();
        // Rows the observation folded since this monitor last looked: each is evaluated in
        // order, as an uninterrupted daemon passing between them would have (lane:glyphdur2).
        for row in replayed(monitor, &state, &observation, observe, &mut outcome)? {
            match step(monitor, &state, &row, observed_at_ms, &mut outcome) {
                Some(next) => state = next,
                None => break,
            }
        }
        let observation = carried(&state, observation);
        match step(monitor, &state, &observation, observed_at_ms, &mut outcome) {
            Some(next) => store::save_state(tx, run, &monitor.id, &next)?,
            None => store::remove(tx, run, &monitor.id)?,
        }
    }
    Ok(outcome)
}

/// One evaluation: the state after `observation`, or `None` when the monitor expired.
fn step(
    monitor: &Monitor,
    state: &MonitorState,
    observation: &Observation,
    observed_at_ms: u64,
    outcome: &mut TickOutcome,
) -> Option<MonitorState> {
    let verdict = evaluate(monitor, state, observation, observed_at_ms);
    if verdict == MonitorVerdict::Expire {
        return None;
    }
    let next = advance(monitor, state, observation, observed_at_ms, &verdict);
    if let MonitorVerdict::Fire { snapshot } = verdict {
        outcome.fired.push(FiredMonitor { monitor: monitor.clone(), snapshot, observed_at_ms });
    }
    Some(next)
}

/// The observations a monitor replays before `current`: one per backlog row, each the
/// current observation with that row's digest and field value. Only conditions that compare
/// one value against remembered state replay; `rate` divides by time between passes and the
/// digest/count/status conditions read the source as a whole. A monitor that has never
/// observed has no cursor: its first observation is its baseline, as on an uninterrupted
/// daemon.
fn replayed(
    monitor: &Monitor,
    state: &MonitorState,
    current: &Observation,
    observe: &mut dyn Observe,
    outcome: &mut TickOutcome,
) -> Result<Vec<Observation>> {
    let replays = matches!(
        monitor.spec.condition,
        Condition::NewBest { .. } | Condition::Regressed { .. } | Condition::Threshold { .. }
    );
    let (Some(field), Some(last), true) = (field(&monitor.spec.condition), state.last.as_ref(), replays) else {
        return Ok(Vec::new());
    };
    let backlog = observe.backlog(&monitor.spec.source, field, &last.digest, MONITOR_BACKLOG_ROWS_MAX)?;
    if backlog.skipped > 0 {
        outcome.truncated.push(BacklogTruncated {
            monitor_id: monitor.id.clone(),
            field: field.to_owned(),
            replayed: u64::try_from(backlog.rows.len()).unwrap_or(u64::MAX),
            skipped: backlog.skipped,
        });
    }
    Ok(backlog
        .rows
        .into_iter()
        .map(|row| {
            let mut observation = current.clone();
            observation.digest = row.digest;
            observation.fields.insert(field.to_owned(), row.value);
            observation
        })
        .collect())
}

fn due(monitor: &Monitor, state: &super::evaluate::MonitorState, at: u64) -> bool {
    match (monitor.spec.every, &state.last) {
        (Every::OnCommit, _) | (Every::Interval { .. }, None) => true,
        (Every::Interval { ms }, Some(last)) => at.saturating_sub(last.at_ms) >= ms,
    }
}
