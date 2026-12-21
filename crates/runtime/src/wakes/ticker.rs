//! The ticker's journal pass (SIDE_AGENTS_SPEC.md §2): fire due wakes, then claim.
//! `run_supervisor` drives it; time enters only through [`Observe`].
use std::time::Duration;

use anyhow::Result;
use tokio::time::Instant;

use std::collections::BTreeMap;

use rusqlite::OptionalExtension;

use crate::monitors::evaluate::{comparison_key, evidence_digest};
use crate::monitors::model::{
    MeasurementState, Observation, ObservationRefused, ProbeObservationError,
    ProducerDisposition, Source, SourceEvidenceRef, SourceStatus,
};
use crate::monitors::probe_runner::{
    PROBE_PASS_BUDGET, ProbeAuth, ProbeRunnerConfig, run_probe,
};
use crate::monitors::store::{
    NewOccurrence, ProbeApprovalPin, StoredMonitor, bound_workspace,
};
use crate::monitors::tick::{Observe as MonitorObserve, ObservedReading};
use crate::{Journal, advice::jobs::Claim};
use crate::turn_actor::JobPhase; // lane:roles
use engine_core::limits::MONITOR_NAME_CHARS_MAX;
use serde_json::Value;

#[path = "ticker_occurrences.rs"]
mod occurrences;
use occurrences::{live_sources, monitor_runs, reconcile_occurrences};

/// The driver's clock. The ticker is the only reader; tests inject time.
pub(crate) trait Observe: Send + Sync {
    fn observed_ms(&self) -> i64;
}

/// Wall-clock observation for the live driver.
pub(crate) struct SystemObserver;

impl Observe for SystemObserver {
    fn observed_ms(&self) -> i64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |elapsed| {
                i64::try_from(elapsed.as_millis()).unwrap_or(i64::MAX)
            })
    }
}

/// One ticker pass: wakes fired at `observed_ms`, then the claim as before.
pub(crate) struct TickerPass {
    pub(crate) observed_ms: i64,
    pub(crate) wakes: super::Pass,
    pub(crate) claim: Option<Claim>,
}

impl TickerPass {
    /// When to pass again for the earliest pending deadline, relative to `now`.
    pub(crate) fn wake_after(&self, now: Instant) -> Option<Instant> {
        let due = self.wakes.next_due_ms?;
        let wait = u64::try_from(due.saturating_sub(self.observed_ms)).unwrap_or(0);
        Some(now + Duration::from_millis(wait))
    }
}

/// Fire due wakes first (each `wake.fired` commits before any claim reads inputs),
/// then claim the next turn with the core slot kept as today.
pub(crate) async fn pass(journal: &Journal, observed_ms: i64) -> Result<TickerPass> {
    let wakes = crate::journal_actor::tick_wakes(journal, observed_ms).await?;
    let claim = crate::journal_actor::claim(journal).await?;
    Ok(TickerPass {
        observed_ms,
        wakes,
        claim,
    })
}

/// The ticker's transaction: fire due wakes, then evaluate every run's monitors and wake
/// each fired monitor's owner. One commit covers both, so a restart neither loses nor
/// repeats a fire.
pub(crate) fn journal_pass(tx: &rusqlite::Transaction<'_>, observed_ms: i64) -> Result<super::Pass> {
    // Observation before wakes: Glyph facts journaled here can fire signals this pass.
    crate::glyph_bridge::pass(tx, observed_ms)?;
    let next_campaign_due = crate::campaign_read::notify_terminal(tx, observed_ms)?; // lane:hcread: a launched campaign's end wakes Core
    let mut pass = super::tick(tx, observed_ms)?;
    if let Some(due) = next_campaign_due {
        pass.next_due_ms = Some(pass.next_due_ms.map_or(due, |next| next.min(due)));
    }
    let observed_at = u64::try_from(observed_ms).unwrap_or(0);
    let pass_deadline = std::time::Instant::now() + PROBE_PASS_BUDGET;
    for run in monitor_runs(tx)? {
        reconcile_occurrences(tx, &run, observed_ms, observed_at, &mut pass)?;
        let mut observer = BudgetedSources {
            inner: JournalSources { tx, run: &run, observed_at },
            probe_deadline: pass_deadline,
        };
        let outcome = crate::monitors::tick::tick(tx, &run, observed_at, &mut observer)?;
        let first_probe_failures: BTreeMap<_, _> = outcome.first_probe_failures.iter()
            .map(|notice| (notice.monitor_id.as_str(), notice))
            .collect();
        for (monitor_id, refusal) in &outcome.refused {
            let first = first_probe_failures.get(monitor_id.as_str()).copied();
            let fact_seq = match (refusal, first) {
                (ObservationRefused::ProbeFailed { error }, _) if !error.is_pass_deferred() => {
                    crate::monitors::facts::record_probe_refused(tx, &run, monitor_id, error, observed_at)?
                }
                (_, Some(notice)) => {
                    crate::monitors::facts::record_probe_refused(tx, &run, monitor_id, &notice.failure, observed_at)?
                }
                _ => continue,
            };
            if let Some(notice) = first {
                pass.fired.push(super::fire_probe_failure(tx, &run, notice, fact_seq, observed_ms)?);
            }
        }
        for quarantined in &outcome.quarantined {
            let fact_seq = crate::monitors::facts::record_probe_quarantined(tx, &run, quarantined, observed_at)?;
            pass.fired.push(super::fire_probe_failure(tx, &run, quarantined, fact_seq, observed_ms)?);
        }
        for truncated in &outcome.truncated {
            crate::monitors::facts::record_backlog_truncated(tx, &run, truncated, observed_at)?; // lane:glyphdur2
        }
        let waking = crate::agent_tools::panel::after_monitor_tick(tx, &run, outcome.fired)?; // lane:visualizer
        for fired in waking {
            let occurrence_id = crate::monitors::store::next_occurrence_id(
                tx,
                &run,
                &fired.monitor.owner_role,
                &fired.monitor.id,
                fired.spec_revision,
            )?;
            let monitor_fact_seq = crate::monitors::facts::record_fired(tx, &run, &fired, &occurrence_id)?; // lane:probes
            if let Source::Hillclimb { run: source_run } = &fired.monitor.spec.source
                && matches!(fired.snapshot.producer_disposition, Some(ProducerDisposition::Failed))
            {
                let superseded = crate::input_queue::supersede_queued_in_doubt_monitor_wakes(
                    tx,
                    &run,
                    &fired.monitor.owner_role,
                    source_run,
                )?;
                crate::monitors::store::mark_occurrences_superseded_by_inputs(tx, &run, &superseded)?;
            }
            let monitor = fired.monitor.clone();
            let snapshot = fired.snapshot.clone();
            let spec_revision = fired.spec_revision;
            let comp_key = if fired.comparison_key.is_empty() {
                comparison_key(&monitor.spec.condition, &snapshot)
            } else {
                fired.comparison_key.clone()
            };
            let ev_digest = evidence_digest(&snapshot);
            let source_id = source_identity(&monitor.spec.source).to_owned();
            let (owner, id) = (monitor.owner_role.clone(), monitor.id.clone());
            let mut payload: super::MonitorPayload = fired.into();
            payload.occurrence_id = Some(occurrence_id.clone());
            payload.monitor_fact_seq = Some(monitor_fact_seq);
            payload.evidence_revision = Some(1);
            let (wake, input_id) = super::fire_monitor_with_input(
                tx,
                &run,
                &owner,
                &id,
                payload,
                observed_ms,
            )?;
            if let Some(input_id) = input_id {
                crate::monitors::store::record_occurrence(
                    tx,
                    &run,
                    &NewOccurrence {
                        occurrence_id: &occurrence_id,
                        monitor: &monitor,
                        spec_revision,
                        source_id: &source_id,
                        monitor_fact_seq,
                        wake_seq: wake.seq,
                        input_id: &input_id,
                        evidence_digest: &ev_digest,
                        comparison_key: &comp_key,
                        snapshot: &snapshot,
                        observed_at_ms: observed_at,
                    },
                )?;
            }
            pass.fired.push(wake);
        }
    }
    // lane:vis8: a live monitor or a followed Glyph source needs passes while the daemon is
    // otherwise idle (no admission, no wake deadline), or a stalled source is never badged.
    if live_sources(tx)? {
        let poll = i64::try_from(engine_core::limits::SIDE_LIVE_POLL_SECONDS * MS_PER_SECOND)?;
        let due = observed_ms.saturating_add(poll);
        pass.next_due_ms = Some(pass.next_due_ms.map_or(due, |next| next.min(due)));
    }
    Ok(pass)
}

const MS_PER_SECOND: u64 = 1_000;
/// The fact kind a plugin source's lifecycle snapshot is journaled under (the SDK's `fact`).
const HILLCLIMB_STATE_FACT: &str = "state"; // lane:advfail
const MONITOR_REASON_BYTES_MAX: usize = 256;
const MONITOR_REASON_UNAVAILABLE: &str = "reason unavailable";

/// Collapse control characters and whitespace runs into a single UTF-8-bounded line.
fn format_failure_reason(raw: Option<&str>) -> String {
    let Some(raw) = raw else {
        return MONITOR_REASON_UNAVAILABLE.to_owned();
    };
    let sanitized: String = raw.chars().map(|ch| if ch.is_control() { ' ' } else { ch }).collect();
    let normalized = sanitized.split_whitespace().collect::<Vec<_>>().join(" ");
    if normalized.is_empty() {
        return MONITOR_REASON_UNAVAILABLE.to_owned();
    }
    if normalized.len() <= MONITOR_REASON_BYTES_MAX {
        return normalized;
    }
    let mut end = MONITOR_REASON_BYTES_MAX - 3;
    while end > 0 && !normalized.is_char_boundary(end) {
        end -= 1;
    }
    let formatted = format!("{}...", normalized[..end].trim_end());
    debug_assert!(formatted.len() <= MONITOR_REASON_BYTES_MAX);
    formatted
}

fn source_identity(source: &Source) -> &str {
    match source {
        Source::Panel { id } | Source::Job { id } => id,
        Source::Glyph { stream } => stream,
        Source::Hillclimb { run } => run,
        Source::Journal { kind } => kind,
        Source::File { glob } => glob,
        Source::Probe { command } => command,
    }
}

/// Sanitize an unrecognized raw lifecycle tag into a bounded single-line string.
fn sanitize_disposition(raw: &str) -> String {
    let cleaned: String = raw.chars().map(|ch| if ch.is_control() { ' ' } else { ch }).collect();
    let normalized = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    if normalized.is_empty() {
        return "empty".to_owned();
    }
    normalized.chars().take(MONITOR_NAME_CHARS_MAX).collect()
}

/// Map a producer lifecycle tag to its legacy coarse status and optional closed disposition.
fn classify_lifecycle(raw: Option<&Value>) -> (SourceStatus, Option<ProducerDisposition>) {
    let Some(value) = raw.filter(|v| !v.is_null()) else {
        return (SourceStatus::Running, None);
    };
    let Some(tag) = value.as_str() else {
        return (SourceStatus::Unknown, Some(ProducerDisposition::Unknown(sanitize_disposition(&value.to_string()))));
    };
    match tag {
        "completed" => (SourceStatus::Finished, Some(ProducerDisposition::Completed)),
        "cancelled" => (SourceStatus::Finished, Some(ProducerDisposition::Cancelled)),
        "failed" => (SourceStatus::Failed, Some(ProducerDisposition::Failed)),
        "in_doubt" => (SourceStatus::Failed, Some(ProducerDisposition::InDoubt)),
        "running" | "idle" | "pending" | "queued" | "starting" | "stopping" | "paused" | "active" => {
            (SourceStatus::Running, None)
        }
        other => (SourceStatus::Unknown, Some(ProducerDisposition::Unknown(sanitize_disposition(other)))),
    }
}

fn parse_f64_slot(raw: Option<&Value>) -> (Option<f64>, MeasurementState) {
    match raw {
        None | Some(Value::Null) => (None, MeasurementState::Unavailable),
        Some(Value::Number(num)) => match num.as_f64().filter(|v| v.is_finite()) {
            Some(value) => (Some(value), MeasurementState::Measured),
            None => (None, MeasurementState::Invalid),
        },
        Some(_) => (None, MeasurementState::Invalid),
    }
}

fn parse_u64_slot(raw: Option<&Value>) -> (Option<u64>, MeasurementState) {
    match raw {
        None | Some(Value::Null) => (None, MeasurementState::Unavailable),
        Some(Value::Number(num)) => match num.as_u64() {
            Some(value) => (Some(value), MeasurementState::Measured),
            None => (None, MeasurementState::Invalid),
        },
        Some(_) => (None, MeasurementState::Invalid),
    }
}

fn non_empty_text(raw: Option<&Value>) -> Option<String> {
    let text = raw.and_then(Value::as_str)?.trim();
    (!text.is_empty()).then(|| text.to_owned())
}

/// The lifecycle, provenance, and optional Glyph-backed Hillclimb metrics read from a source's
/// latest `state` fact.
struct HillclimbState {
    seq: i64,
    source_id: String,
    status: SourceStatus,
    disposition: Option<ProducerDisposition>,
    train: (Option<f64>, MeasurementState),
    heldout_score: (Option<f64>, MeasurementState),
    heldout_mean_delta: (Option<f64>, MeasurementState),
    rollouts: Option<u64>,
    heldout_pairs: (Option<u64>, MeasurementState),
    heldout_ci: (Option<(f64, f64)>, MeasurementState),
    reason: Option<String>,
}

/// Canonical digest over score fields only so terminal lifecycle updates with unchanged scores
/// never change the digest or re-fire `regressed`/`new_best`.
fn hillclimb_metrics_digest(
    train: Option<f64>,
    heldout_score: Option<f64>,
    heldout_mean_delta: Option<f64>,
) -> String {
    let bits = |value: f64| if value == 0.0 { 0.0_f64.to_bits() } else { value.to_bits() };
    let hex = |value: Option<f64>| value.map_or_else(String::new, |v| format!("{:016x}", bits(v)));
    match (train, heldout_score, heldout_mean_delta) {
        (None, None, None) => String::new(),
        (train, heldout_score, heldout_mean_delta) => {
            format!("t={}:h={}:d={}", hex(train), hex(heldout_score), hex(heldout_mean_delta))
        }
    }
}

/// Reads journal-backed monitor sources inside the ticker transaction.
struct JournalSources<'a> {
    tx: &'a rusqlite::Transaction<'a>,
    run: &'a str,
    observed_at: u64,
}

/// Wraps [`JournalSources`] with a shared per-pass synchronous probe wall budget so multiple
/// slow probes yield to the next ticker pass instead of breaching `JOURNAL_TIMEOUT`.
struct BudgetedSources<'a> {
    inner: JournalSources<'a>,
    probe_deadline: std::time::Instant,
}

impl JournalSources<'_> {
    /// An observation from a `(digest, count)` read. Journal rows carry no driver time, so
    /// this pass stamps it; `monitors::tick` carries the earlier stamp forward while the
    /// digest holds, so `changed_at_ms` is the pass that first saw the change.
    fn observation(&self, digest: String, counts: Vec<(&str, u64)>, status: SourceStatus) -> Observation {
        Observation {
            digest,
            changed_at_ms: self.observed_at,
            fields: BTreeMap::new(),
            counts: counts.into_iter().map(|(name, count)| (name.to_owned(), count)).collect(),
            shape: String::new(),
            status,
            producer_disposition: None,
            disposition_label: None,
            source_evidence: None,
            measurement_state: BTreeMap::new(),
            reason: None,
        }
    }

    fn journal_reading(&self, kind: &str) -> Result<ObservedReading> {
        let (count, last): (i64, Option<i64>) = self.tx.query_row(
            // lane:advfail: a journal kind is an event kind or a built-in (native) fact kind.
            "SELECT count(*), max(seq) FROM (SELECT seq FROM events WHERE run=?1 AND kind=?2
             UNION ALL SELECT seq FROM native_domain_events WHERE run=?1 AND kind=?2)",
            rusqlite::params![self.run, kind],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        let count = u64::try_from(count).unwrap_or(0);
        let observation = self.observation(last.unwrap_or(0).to_string(), vec![("events", count)], SourceStatus::Running);
        Ok(ObservedReading {
            observation,
            evidence_ref: None,
            cause_seq: last.filter(|seq| *seq > 0),
            unavailable_fields: BTreeMap::new(),
        })
    }

    fn job_reading(&self, id: &str) -> Result<ObservedReading> {
        let row: Option<(i64, String)> = self
            .tx
            .query_row(
                "SELECT seq, phase FROM jobs WHERE run=? AND id=?",
                rusqlite::params![self.run, id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        Ok(match row {
            None => ObservedReading::from(self.observation(String::new(), Vec::new(), SourceStatus::Unknown)),
            Some((seq, phase)) => {
                // lane:roles (SYN-6427): the jobs table holds the closed `JobPhase`, never
                // "finished"/"failed"; refused and unknown are failures (as in the side digest),
                // complete and cancelled settled without one.
                let (status, disposition) = match crate::turn_actor::JobPhase::from_storage(&phase)? {
                    JobPhase::Complete => (SourceStatus::Finished, Some(ProducerDisposition::Completed)),
                    JobPhase::Cancelled => (SourceStatus::Finished, Some(ProducerDisposition::Cancelled)),
                    JobPhase::Refused => (SourceStatus::Failed, Some(ProducerDisposition::Failed)),
                    JobPhase::Unknown => (SourceStatus::Failed, Some(ProducerDisposition::InDoubt)),
                    JobPhase::Running | JobPhase::AwaitingApproval | JobPhase::Stopping => (SourceStatus::Running, None),
                };
                let mut observation = self.observation(format!("{seq}:{phase}"), Vec::new(), status);
                observation.disposition_label = disposition.as_ref().map(ProducerDisposition::label);
                observation.producer_disposition = disposition;
                ObservedReading {
                    observation,
                    evidence_ref: None,
                    cause_seq: (seq > 0).then_some(seq),
                    unavailable_fields: BTreeMap::new(),
                }
            }
        })
    }

    fn attach_hillclimb_reason(observation: &mut Observation, state: Option<&HillclimbState>) {
        if observation.status == SourceStatus::Failed {
            observation.reason = Some(format_failure_reason(state.and_then(|s| s.reason.as_deref())));
        } else if matches!(observation.producer_disposition, Some(ProducerDisposition::Cancelled))
            && let Some(raw) = state.and_then(|s| s.reason.as_deref())
        {
            observation.reason = Some(format_failure_reason(Some(raw)));
        }
    }

    /// Observation convenience wrapper for callers/tests inspecting the Hillclimb snapshot directly.
    #[cfg(test)]
    fn hillclimb(&self, target: &str) -> Result<Observation> {
        Ok(self.hillclimb_reading(target)?.observation)
    }

    /// A Hillclimb run (`run` is the launch target): returns both the typed observation and exact
    /// supporting journal provenance across either the Glyph-backed `state` fact or the legacy
    /// `hillclimb.grade.recorded` + `state` separate-fact branch.
    fn hillclimb_reading(&self, target: &str) -> Result<ObservedReading> {
        let of = crate::side_judge::HILLCLIMB_GRADES_OF;
        let (count, last): (u64, Option<i64>) = self.tx.query_row(
            &format!("SELECT count(*),max(seq) FROM events {of}"),
            rusqlite::params![self.run, target],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        // lane:advfail (SYN-6427): the lifecycle is the source's latest `state` fact, read even
        // before any grade, so a run that fails or finishes ungraded still settles its monitors.
        let state = self.hillclimb_state(target)?;
        let Some(metrics_seq) = last else {
            return Ok(self.hillclimb_glyph_reading(state));
        };
        // The latest scored value per cohort; SQLite takes the bare columns from the max(seq) row.
        let mut statement = self.tx.prepare(&format!(
            "SELECT max(seq),json_extract(payload,'$.payload.cohort'),json_extract(payload,'$.payload.candidate_value')
             FROM events {of} AND json_extract(payload,'$.payload.candidate_value') IS NOT NULL
             GROUP BY json_extract(payload,'$.payload.cohort')"
        ))?;
        let latest = statement
            .query_map(rusqlite::params![self.run, target], |row| {
                Ok((row.get::<_, Option<String>>(1)?, row.get::<_, Option<f64>>(2)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        // The digest stays grade-only: a terminal fact must not re-fire `regressed`/`new_best`.
        let status = state.as_ref().map_or(SourceStatus::Running, |s| s.status);
        let disposition = state.as_ref().and_then(|s| s.disposition.clone());
        let lifecycle_seq = state.as_ref().map(|s| s.seq);
        let source_id = state.as_ref().map_or_else(|| target.to_owned(), |s| s.source_id.clone());
        let evidence_ref = match lifecycle_seq {
            Some(lseq) => format!("source:{source_id}/grade@{metrics_seq}+state@{lseq}"),
            None => format!("source:{source_id}/grade@{metrics_seq}"),
        };
        let mut observation = self.observation(metrics_seq.to_string(), vec![("grades", count)], status);
        observation.disposition_label = disposition.as_ref().map(ProducerDisposition::label);
        observation.producer_disposition = disposition;
        observation.source_evidence = Some(SourceEvidenceRef {
            source_id,
            fact_seq: Some(metrics_seq),
            lifecycle_seq,
            metrics_seq: Some(metrics_seq),
        });
        Self::attach_hillclimb_reason(&mut observation, state.as_ref());
        for (cohort, value) in latest {
            if let (Some(cohort), Some(value)) = (cohort, value)
                && value.is_finite()
            {
                if cohort == "heldout" {
                    observation.fields.insert("held_out_score".to_owned(), value);
                }
                observation.fields.insert(cohort, value);
            }
        }
        observation.measurement_state.insert(
            "train".to_owned(),
            if observation.fields.contains_key("train") { MeasurementState::Measured } else { MeasurementState::Unavailable },
        );
        observation.measurement_state.insert(
            "held_out_score".to_owned(),
            if observation.fields.contains_key("held_out_score") { MeasurementState::Measured } else { MeasurementState::Unavailable },
        );
        Ok(ObservedReading {
            observation,
            evidence_ref: Some(evidence_ref),
            cause_seq: Some(metrics_seq),
            unavailable_fields: BTreeMap::new(),
        })
    }

    /// Observation for a Hillclimb source with no legacy `hillclimb.grade.recorded` facts:
    /// reads Glyph-backed `payload.hillclimb` metrics, lifecycle disposition, and exact sequence
    /// provenance from its latest `state` fact. The digest encodes only the score values so a
    /// terminal lifecycle or telemetry-only update with unchanged scores never re-fires
    /// `regressed`/`new_best`.
    fn hillclimb_glyph_reading(&self, state: Option<HillclimbState>) -> ObservedReading {
        let Some(state) = state else {
            return ObservedReading::from(self.observation(String::new(), Vec::new(), SourceStatus::Unknown));
        };
        let (train, train_state) = state.train;
        let (heldout_score, score_state) = state.heldout_score;
        let (heldout_mean_delta, delta_state) = state.heldout_mean_delta;
        let (heldout_pairs, pairs_state) = state.heldout_pairs;
        let (heldout_ci, ci_state) = state.heldout_ci;
        let counts = state.rollouts.map_or_else(Vec::new, |rollouts| vec![("rollouts", rollouts)]);
        let mut observation = self.observation(
            hillclimb_metrics_digest(train, heldout_score, heldout_mean_delta),
            counts,
            state.status,
        );
        observation.disposition_label = state.disposition.as_ref().map(ProducerDisposition::label);
        observation.producer_disposition = state.disposition.clone();
        observation.source_evidence = Some(SourceEvidenceRef {
            source_id: state.source_id.clone(),
            fact_seq: Some(state.seq),
            lifecycle_seq: Some(state.seq),
            metrics_seq: None,
        });
        if let Some(value) = train {
            observation.fields.insert("train".to_owned(), value);
        }
        // Keep absolute held-out score strictly separate from paired gain (`mean_delta`) so a
        // small positive gain on a healthy run (or an absent score) never trips the floor monitor.
        if let Some(value) = heldout_score {
            observation.fields.insert("heldout".to_owned(), value);
            observation.fields.insert("held_out_score".to_owned(), value);
        }
        if let Some(value) = heldout_mean_delta {
            observation.fields.insert("held_out_mean_delta".to_owned(), value);
        }
        if let Some(pairs) = heldout_pairs {
            observation.counts.insert("held_out_pairs".to_owned(), pairs);
        }
        if let Some((low, high)) = heldout_ci {
            observation.fields.insert("held_out_ci_low".to_owned(), low);
            observation.fields.insert("held_out_ci_high".to_owned(), high);
        }
        observation.measurement_state.insert("train".to_owned(), train_state);
        observation.measurement_state.insert("held_out_score".to_owned(), score_state);
        observation.measurement_state.insert("held_out_mean_delta".to_owned(), delta_state);
        observation.measurement_state.insert("held_out_pairs".to_owned(), pairs_state);
        observation.measurement_state.insert("held_out_ci".to_owned(), ci_state);
        Self::attach_hillclimb_reason(&mut observation, Some(&state));
        let evidence_ref = format!("source:{}/state@{}", state.source_id, state.seq);
        ObservedReading {
            observation,
            evidence_ref: Some(evidence_ref),
            cause_seq: (state.seq > 0).then_some(state.seq),
            unavailable_fields: BTreeMap::new(),
        }
    }

    /// The lifecycle, sequence provenance, and optional Glyph metrics of Hillclimb source `target`
    /// from its latest `state` fact. Prefers `payload.hillclimb.lifecycle` over `payload.status`.
    /// Parses JSON strictly without SQLite type coercion so zero counts as measured only when the
    /// producer emitted a JSON number, and a confidence interval requires finite ordered bounds
    /// paired with a positive pair count from the same `held_out` object.
    fn hillclimb_state(&self, target: &str) -> Result<Option<HillclimbState>> {
        let row: Option<(i64, String, String)> = self
            .tx
            .query_row(
                "SELECT h.seq, h.source, e.payload
                 FROM surface_fact_heads h
                 JOIN events e ON e.run=h.run AND e.seq=h.seq
                 WHERE h.run=?1 AND h.source=?2 AND h.kind=?3",
                rusqlite::params![self.run, target, HILLCLIMB_STATE_FACT],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()?;
        let Some((seq, source_id, raw_payload)) = row else {
            return Ok(None);
        };
        let parsed: Value = serde_json::from_str(&raw_payload)?;
        let root = parsed.get("payload");
        let hc = root.and_then(|p| p.get("hillclimb")).and_then(Value::as_object);
        let lifecycle = hc
            .and_then(|h| h.get("lifecycle"))
            .filter(|v| !v.is_null())
            .or_else(|| root.and_then(|p| p.get("status")).filter(|v| !v.is_null()));
        let (status, disposition) = classify_lifecycle(lifecycle);
        let train_raw = hc
            .and_then(|h| h.get("selected_dev"))
            .filter(|v| !v.is_null())
            .or_else(|| hc.and_then(|h| h.get("observed_dev")));
        let train = parse_f64_slot(train_raw);
        let held_out_raw = hc.and_then(|h| h.get("held_out"));
        let (heldout_score, heldout_mean_delta, heldout_pairs, heldout_ci) = match held_out_raw {
            Some(Value::Object(ho)) => {
                let score_raw = ho
                    .get("score")
                    .filter(|v| !v.is_null())
                    .or_else(|| hc.and_then(|h| h.get("held_out_score")));
                let score = parse_f64_slot(score_raw);
                let delta = parse_f64_slot(ho.get("mean_delta"));
                let pairs = parse_u64_slot(ho.get("pairs"));
                let low_raw = ho.get("ci_low");
                let high_raw = ho.get("ci_high");
                let ci = if matches!(low_raw, None | Some(Value::Null))
                    && matches!(high_raw, None | Some(Value::Null))
                {
                    (None, MeasurementState::Unavailable)
                } else {
                    match (parse_f64_slot(low_raw).0, parse_f64_slot(high_raw).0, pairs.0) {
                        (Some(low), Some(high), Some(pair_count)) if low <= high && pair_count > 0 => {
                            (Some((low, high)), MeasurementState::Measured)
                        }
                        _ => (None, MeasurementState::Invalid),
                    }
                };
                (score, delta, pairs, ci)
            }
            None | Some(Value::Null) => (
                parse_f64_slot(hc.and_then(|h| h.get("held_out_score"))),
                (None, MeasurementState::Unavailable),
                (None, MeasurementState::Unavailable),
                (None, MeasurementState::Unavailable),
            ),
            Some(_) => (
                parse_f64_slot(hc.and_then(|h| h.get("held_out_score")).filter(|v| !v.is_null()))
                    .0
                    .map_or((None, MeasurementState::Invalid), |v| (Some(v), MeasurementState::Measured)),
                (None, MeasurementState::Invalid),
                (None, MeasurementState::Invalid),
                (None, MeasurementState::Invalid),
            ),
        };
        let (rollouts, _) = parse_u64_slot(hc.and_then(|h| h.get("rollouts_completed")));
        let reason = non_empty_text(hc.and_then(|h| h.get("reason")))
            .or_else(|| {
                non_empty_text(
                    hc.and_then(|h| h.get("failure_receipt"))
                        .and_then(Value::as_object)
                        .and_then(|receipt| receipt.get("detail")),
                )
            })
            .or_else(|| non_empty_text(root.and_then(|p| p.get("reason"))));
        Ok(Some(HillclimbState {
            seq,
            source_id,
            status,
            disposition,
            train,
            heldout_score,
            heldout_mean_delta,
            rollouts,
            heldout_pairs,
            heldout_ci,
            reason,
        }))
    }

    fn panel(&self, id: &str) -> Result<Observation> {
        // lane:visualizer2: real data progress and shape, read the way the badge reads them.
        Ok(match crate::agent_tools::panel::read_source(self.tx, self.run, id)? {
            None => self.observation(String::new(), Vec::new(), SourceStatus::Unknown),
            Some(reading) => {
                use crate::campaign_read::CampaignState;
                let status = match crate::campaign_read::source_lifecycle(self.tx, self.run, id)? {
                    Some(CampaignState::Completed | CampaignState::Cancelled) => SourceStatus::Finished,
                    Some(CampaignState::Failed | CampaignState::InDoubt) => SourceStatus::Failed,
                    _ => super::job_source::settled_status(self.tx, self.run, id)?.unwrap_or(SourceStatus::Running),
                };
                Observation {
                    shape: reading.shape,
                    ..self.observation(reading.progress.to_string(), Vec::new(), status)
                }
            },
        })
    }
    fn probe(
        &self,
        command: &str,
        stored: &StoredMonitor,
        pin: Option<&ProbeApprovalPin>,
        deadline: Option<std::time::Instant>,
    ) -> Result<Result<ObservedReading, ObservationRefused>> {
        if deadline.is_some_and(|pass_end| std::time::Instant::now() >= pass_end) {
            let budget_ms = u64::try_from(PROBE_PASS_BUDGET.as_millis()).unwrap_or(u64::MAX);
            return Ok(Err(ObservationRefused::ProbeFailed {
                error: ProbeObservationError::ProbePassBudgetExceeded { budget_ms },
            }));
        }
        let Some(workspace) = bound_workspace(self.tx)? else {
            return Ok(Err(ObservationRefused::ProbeFailed {
                error: ProbeObservationError::ProbeWorkspaceUnbound,
            }));
        };
        let mut config = ProbeRunnerConfig::new(workspace);
        config.pass_deadline = deadline;
        let auth = ProbeAuth { approval: stored.approval, pin };
        Ok(run_probe(command, auth, &config, self.observed_at).map(|reading| ObservedReading {
            observation: reading.observation,
            evidence_ref: reading.evidence_ref,
            cause_seq: None,
            unavailable_fields: reading.unavailable_fields,
        }))
    }

    fn file_reading(&self, glob: &str) -> Result<Result<ObservedReading, ObservationRefused>> {
        let Some(workspace) = bound_workspace(self.tx)? else {
            return Ok(Err(ObservationRefused::FileFailed {
                cause: "file_workspace_unbound".to_owned(),
            }));
        };
        Ok(crate::monitors::file_observer::observe_file(&workspace, glob, self.observed_at))
    }

    fn observe_reading(&self, source: &Source) -> Result<Result<ObservedReading, ObservationRefused>> {
        match source {
            Source::Journal { kind } => self.journal_reading(kind).map(Ok),
            Source::Job { id } => self.job_reading(id).map(Ok),
            Source::Panel { id } => self.panel(id).map(|obs| Ok(ObservedReading::from(obs))),
            Source::Glyph { stream } => Ok(crate::glyph_bridge::observe(self.tx, self.run, stream, self.observed_at)?.map(ObservedReading::from)),
            Source::Hillclimb { run } => self.hillclimb_reading(run).map(Ok), // lane:advisoragent
            Source::File { glob } => self.file_reading(glob),
            // Probes always require `observe_stored` so approval state and SHA-256 pin are verified.
            Source::Probe { .. } => Ok(Err(ObservationRefused::ProbeFailed {
                error: ProbeObservationError::ProbeNotApproved,
            })),
        }
    }
}

impl MonitorObserve for BudgetedSources<'_> {
    fn backlog(&mut self, source: &Source, field: &str, after: &str, max: usize) -> Result<crate::monitors::tick::Backlog> {
        self.inner.backlog(source, field, after, max)
    }

    fn observe_stored(
        &mut self,
        stored: &StoredMonitor,
        pin: Option<&ProbeApprovalPin>,
    ) -> Result<Result<ObservedReading, ObservationRefused>> {
        match &stored.monitor.spec.source {
            Source::Probe { command } => self.inner.probe(command, stored, pin, Some(self.probe_deadline)),
            other => self.inner.observe_reading(other),
        }
    }

    fn observe(&mut self, source: &Source) -> Result<Result<Observation, ObservationRefused>> {
        self.inner.observe(source)
    }
}

impl MonitorObserve for JournalSources<'_> {
    fn backlog(&mut self, source: &Source, field: &str, after: &str, max: usize) -> Result<crate::monitors::tick::Backlog> {
        match source {
            Source::Glyph { stream } if field == crate::glyph_bridge::JUDGMENT_FIELD => {
                crate::glyph_bridge::judgment_backlog(self.tx, self.run, stream, after, max)
            }
            _ => Ok(crate::monitors::tick::Backlog::default()),
        }
    }

    fn observe_stored(
        &mut self,
        stored: &StoredMonitor,
        pin: Option<&ProbeApprovalPin>,
    ) -> Result<Result<ObservedReading, ObservationRefused>> {
        match &stored.monitor.spec.source {
            Source::Probe { command } => self.probe(command, stored, pin, None),
            other => self.observe_reading(other),
        }
    }

    fn observe(&mut self, source: &Source) -> Result<Result<Observation, ObservationRefused>> {
        Ok(self.observe_reading(source)?.map(|reading| reading.observation))
    }
}

#[cfg(test)]
#[path = "ticker_tests.rs"]
mod tests; // lane:advfail
