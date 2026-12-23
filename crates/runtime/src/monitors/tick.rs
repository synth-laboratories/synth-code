//! The single integration point the ticker calls each pass.
use super::evaluate::{
    MonitorState, MonitorVerdict, advance, carried, comparison_key, evaluate, expired, field,
    ProbeFailure, ProbeFailureDetail, record_probe_failure, supporting_cause_seq,
};
use super::model::{
    Condition, Every, Monitor, Observation, ObservationRefused, ProbeObservationError, Source,
};
use super::store::{self, Approval, ProbeApprovalPin, StoredMonitor};
use crate::set_aside::{self, Row, RowKind};
use anyhow::Result;
use engine_core::limits::MONITOR_BACKLOG_ROWS_MAX;
use rusqlite::Transaction;
use serde::Serialize;
use std::collections::BTreeMap;

/// An observation together with optional provenance metadata (`evidence_ref`, exact supporting
/// journal `cause_seq`, and explicit `unavailable` fields kept distinct from measured `0.0`).
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ObservedReading {
    pub(crate) observation: Observation,
    pub(crate) evidence_ref: Option<String>,
    pub(crate) cause_seq: Option<i64>,
    pub(crate) unavailable_fields: BTreeMap<String, String>,
}

impl From<Observation> for ObservedReading {
    fn from(observation: Observation) -> Self {
        Self { observation, evidence_ref: None, cause_seq: None, unavailable_fields: BTreeMap::new() }
    }
}

/// Reads the current value of a monitor source. The ticker owns the implementation
/// (panels, glyph streams, jobs, files, approved probes); monitors never do I/O.
pub(crate) trait Observe {
    /// `Err` is an engine fault; an unreadable source is a typed [`ObservationRefused`].
    fn observe(&mut self, source: &Source) -> Result<Result<Observation, ObservationRefused>>;

    /// Observe one stored monitor with its approval state and optional SHA-256 probe pin.
    fn observe_stored(
        &mut self,
        stored: &StoredMonitor,
        _pin: Option<&ProbeApprovalPin>,
    ) -> Result<Result<ObservedReading, ObservationRefused>> {
        if matches!(stored.monitor.spec.source, Source::Probe { .. })
            && stored.approval != Approval::Approved
        {
            return Ok(Err(ObservationRefused::ProbeFailed {
                error: ProbeObservationError::ProbeNotApproved,
            }));
        }
        Ok(self.observe(&stored.monitor.spec.source)?.map(ObservedReading::from))
    }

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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) evidence_ref: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) cause_seq: Option<i64>,
    #[serde(default)]
    pub(crate) spec_revision: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) edit_cause_seq: Option<i64>,
    #[serde(default)]
    pub(crate) comparison_key: String,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub(crate) unavailable_fields: BTreeMap<String, String>,
}

/// One pass: the fired monitors, plus any observation refused by the per-evaluation bound.
#[derive(Debug, Default, PartialEq, Serialize)]
pub(crate) struct TickOutcome {
    pub(crate) fired: Vec<FiredMonitor>,
    pub(crate) refused: Vec<(String, ObservationRefused)>,
    pub(crate) truncated: Vec<BacklogTruncated>,
    /// First failures of approved probes since their last successful observation.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub(crate) first_probe_failures: Vec<ProbeFailureNotice>,
    /// Probe monitors quarantined this pass; the ticker wakes each owner once (SYN-6709).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub(crate) quarantined: Vec<ProbeFailureNotice>,
}

impl TickOutcome {
    fn absorb(&mut self, monitor: Self) {
        self.fired.extend(monitor.fired);
        self.refused.extend(monitor.refused);
        self.truncated.extend(monitor.truncated);
        self.first_probe_failures.extend(monitor.first_probe_failures);
        self.quarantined.extend(monitor.quarantined);
    }
}

/// The owner and diagnostic for a probe's first failure or quarantine transition.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct ProbeFailureNotice {
    pub(crate) monitor_id: String,
    pub(crate) owner_role: String,
    pub(crate) failure: ProbeFailure,
}

impl ProbeFailureNotice {
    /// The wake text: monitor, code, exit status, and the first kept stderr line (already
    /// redacted). Re-approve the probe to lift the quarantine.
    pub(crate) fn wake_message(&self) -> String {
        let failure = &self.failure;
        let first = failure.stderr_tail.first().map_or("(no stderr)", String::as_str);
        let status = match (failure.exit_code, failure.signal, failure.elapsed_ms) {
            (Some(code), _, _) => format!("exit {code}"),
            (None, Some(signal), _) => format!("signal {signal}"),
            (None, None, Some(elapsed)) => format!("timed out after {elapsed} ms"),
            (None, None, None) => "no exit status".to_owned(),
        };
        let hint = failure.hint.as_deref().map_or(String::new(), |hint| format!(" ({hint})"));
        let transition = if failure.quarantined {
            format!("quarantined after {} failures", failure.attempt)
        } else {
            "failed".to_owned()
        };
        format!(
            "probe monitor {} {transition}: {} ({status}): {first}{hint}",
            self.monitor_id, failure.code
        )
    }
}

/// Evaluate every approved, due monitor of `run` at `observed_at_ms`, persist each
/// monitor's state and drop expired ones. Pending probes are never observed. A monitor that
/// cannot be read or evaluated stands aside; the others go on.
pub(crate) fn tick(tx: &Transaction, run: &str, observed_at_ms: u64, observe: &mut dyn Observe) -> Result<TickOutcome> {
    let mut outcome = TickOutcome::default();
    let observed_ms = i64::try_from(observed_at_ms)?;
    for id in store::ids(tx, run)? {
        let mut own = TickOutcome::default();
        let done = set_aside::guard(tx, Row::new(RowKind::Monitor, run, &id), observed_ms, || {
            match store::load(tx, run, &id)? {
                Some(stored) => tick_one(tx, run, &stored, observed_at_ms, &mut *observe, &mut own),
                None => Ok(()),
            }
        })?;
        if done.is_some() {
            outcome.absorb(own);
        }
    }
    Ok(outcome)
}

fn tick_one(
    tx: &Transaction, run: &str, stored: &StoredMonitor, observed_at_ms: u64, observe: &mut dyn Observe,
    outcome: &mut TickOutcome,
) -> Result<()> {
    if stored.approval != Approval::Approved {
        return Ok(());
    }
    let monitor = &stored.monitor;
    if store::watches_mounted_snapshot(tx, run, &monitor.spec)? {
        store::remove(tx, run, &monitor.id)?;
        return Ok(());
    }
    if expired(monitor, &stored.state, observed_at_ms) {
        store::remove(tx, run, &monitor.id)?;
        return Ok(());
    }
    let control = super::control::state(tx, run, &monitor.id)?;
    if control.paused || control.next_eligible_at_ms.is_some_and(|at| observed_at_ms < at)
        || !due(monitor, &stored.state, observed_at_ms)
    {
        return Ok(());
    }
    let is_probe = matches!(monitor.spec.source, Source::Probe { .. });
    let pin = if is_probe { store::load_probe_pin(tx, run, &monitor.id)? } else { None };
    let reading = match observe.observe_stored(stored, pin.as_ref())? {
        Ok(reading) => reading,
        Err(refusal) => {
            if is_probe {
                persist_probe_refusal(tx, run, stored, observed_at_ms, &refusal, outcome)?;
            } else if let ObservationRefused::FileFailed { cause } = &refusal
                && stored.state.file_refusal.as_ref() != Some(cause)
            {
                let mut state = stored.state.clone();
                state.file_refusal = Some(cause.clone());
                store::save_state(tx, run, &monitor.id, &state)?;
            }
            outcome.refused.push((monitor.id.clone(), refusal));
            return Ok(());
        }
    };
    if let Err(refusal) = reading.observation.check() {
        if is_probe {
            persist_probe_refusal(tx, run, stored, observed_at_ms, &refusal, outcome)?;
        }
        outcome.refused.push((monitor.id.clone(), refusal));
        return Ok(());
    }
    let mut state = stored.state.clone();
    // Rows the observation folded since this monitor last looked: each is evaluated in
    // order, as an uninterrupted daemon passing between them would have (lane:glyphdur2).
    if control.next_eligible_at_ms.is_some() {
        // The first post-resume sample compares against the retained baseline.
        // Folded backlogs can contain transitions from the paused interval.
        super::control::first_observation_after_resume(tx, run, &monitor.id)?;
    } else {
        for row in replayed(monitor, &state, &reading.observation, observe, outcome)? {
            match step(monitor, &state, &row, None, None, &BTreeMap::new(), observed_at_ms, outcome) {
                Some(next) => state = next,
                None => break,
            }
        }
    }
    let observation = carried(&state, reading.observation);
    match step(
        monitor,
        &state,
        &observation,
        reading.evidence_ref.as_deref(),
        reading.cause_seq,
        &reading.unavailable_fields,
        observed_at_ms,
        outcome,
    ) {
        Some(next) => store::save_state(tx, run, &monitor.id, &next)?,
        None => store::remove(tx, run, &monitor.id)?,
    }
    Ok(())
}

fn persist_probe_refusal(
    tx: &Transaction,
    run: &str,
    stored: &StoredMonitor,
    observed_at_ms: u64,
    refusal: &ObservationRefused,
    outcome: &mut TickOutcome,
) -> Result<()> {
    let (code, retryable, detail) = match refusal {
        ObservationRefused::ProbeFailed { error } if error.is_pass_deferred() => return Ok(()),
        ObservationRefused::ProbeFailed { error } => (error.code(), error.is_retryable(), error.failure_detail()),
        ObservationRefused::TooManyEntries { .. } => ("too_many_entries", true, ProbeFailureDetail::default()),
        ObservationRefused::FieldNotFinite { .. } => ("field_not_finite", true, ProbeFailureDetail::default()),
        ObservationRefused::FileFailed { .. } => ("file_failed", false, ProbeFailureDetail::default()),
    };
    let state = &stored.state;
    let was_quarantined = state.probe_retry.as_ref().is_some_and(|retry| retry.quarantined);
    let next = record_probe_failure(state, observed_at_ms, code, retryable, detail);
    if !was_quarantined
        && let Some(failure) = next.probe_retry.as_ref().and_then(|retry| retry.last_failure.clone())
    {
        if let Some(notices) = match (failure.quarantined, failure.attempt) {
            (true, _) => Some(&mut outcome.quarantined),
            (false, 1) => Some(&mut outcome.first_probe_failures),
            (false, _) => None,
        } {
            notices.push(ProbeFailureNotice {
                monitor_id: stored.monitor.id.clone(),
                owner_role: stored.monitor.owner_role.clone(),
                failure,
            });
        }
    }
    store::save_state(tx, run, &stored.monitor.id, &next)
}

/// One evaluation: the state after `observation`, or `None` when the monitor expired.
#[allow(clippy::too_many_arguments)]
fn step(
    monitor: &Monitor,
    state: &MonitorState,
    observation: &Observation,
    evidence_ref: Option<&str>,
    reading_cause_seq: Option<i64>,
    unavailable_fields: &BTreeMap<String, String>,
    observed_at_ms: u64,
    outcome: &mut TickOutcome,
) -> Option<MonitorState> {
    let verdict = evaluate(monitor, state, observation, observed_at_ms);
    if verdict == MonitorVerdict::Expire {
        return None;
    }
    let next = advance(monitor, state, observation, observed_at_ms, &verdict);
    if let MonitorVerdict::Fire { mut snapshot } = verdict {
        let cause_seq = supporting_cause_seq(&monitor.spec.condition, &snapshot)
            .or_else(|| reading_cause_seq.filter(|seq| *seq > 0));
        if let (Some(seq), Some(source_evidence)) = (cause_seq, snapshot.source_evidence.as_mut()) {
            source_evidence.fact_seq = Some(seq);
        }
        let key = comparison_key(&monitor.spec.condition, &snapshot);
        outcome.fired.push(FiredMonitor {
            monitor: monitor.clone(),
            snapshot,
            observed_at_ms,
            evidence_ref: evidence_ref.map(str::to_owned),
            cause_seq,
            spec_revision: state.spec_revision,
            edit_cause_seq: state.edit_cause_seq,
            comparison_key: key,
            unavailable_fields: unavailable_fields.clone(),
        });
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
    if let Some(retry) = &state.probe_retry {
        if retry.quarantined {
            return false;
        }
        if let Some(retry_after) = retry.retry_after_ms {
            return at >= retry_after;
        }
    }
    match (monitor.spec.every, &state.last) {
        (Every::OnCommit, _) | (Every::Interval { .. }, None) => true,
        (Every::Interval { ms }, Some(last)) => at.saturating_sub(last.at_ms) >= ms,
    }
}
