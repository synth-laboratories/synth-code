//! The ticker's journal pass (SIDE_AGENTS_SPEC.md §2): fire due wakes, then claim.
//! `run_supervisor` drives it; time enters only through [`Observe`].
use std::time::Duration;

use anyhow::Result;
use tokio::time::Instant;

use std::collections::BTreeMap;

use rusqlite::OptionalExtension;

use crate::monitors::model::{Observation, ObservationRefused, Source, SourceStatus};
use crate::monitors::tick::Observe as MonitorObserve;
use crate::{Journal, advice::jobs::Claim};
use crate::turn_actor::JobPhase; // lane:roles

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
    crate::campaign_read::notify_terminal(tx)?; // lane:hcread: a launched campaign's end wakes Core
    let mut pass = super::tick(tx, observed_ms)?;
    let observed_at = u64::try_from(observed_ms).unwrap_or(0);
    for run in monitor_runs(tx)? {
        let mut observer = JournalSources { tx, run: &run, observed_at };
        let outcome = crate::monitors::tick::tick(tx, &run, observed_at, &mut observer)?;
        for truncated in &outcome.truncated {
            crate::monitors::facts::record_backlog_truncated(tx, &run, truncated, observed_at)?; // lane:glyphdur2
        }
        let waking = crate::agent_tools::panel::after_monitor_tick(tx, &run, outcome.fired)?; // lane:visualizer
        for fired in waking {
            crate::monitors::facts::record_fired(tx, &run, &fired)?; // lane:probes
            let (owner, id) = (fired.monitor.owner_role.clone(), fired.monitor.id.clone());
            pass.fired.push(super::fire_monitor(
                tx,
                &run,
                &owner,
                &id,
                fired.into(),
                observed_ms,
            )?);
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

/// Whether any run has a monitor to evaluate or a Glyph source still being followed.
fn live_sources(tx: &rusqlite::Transaction<'_>) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM monitors_v1) OR EXISTS(SELECT 1 FROM glyph_sources WHERE state != ?1)",
        [crate::glyph_bridge::State::Ended.as_str()],
        |row| row.get(0),
    )?)
}

fn monitor_runs(tx: &rusqlite::Transaction<'_>) -> Result<Vec<String>> {
    let mut statement = tx.prepare("SELECT DISTINCT run FROM monitors_v1 ORDER BY run")?;
    let runs = statement.query_map([], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
    Ok(runs)
}

/// The lifecycle and optional Glyph-backed Hillclimb metrics read from a source's latest `state` fact.
struct HillclimbState {
    status: SourceStatus,
    train: Option<f64>,
    heldout: Option<f64>,
    rollouts: Option<u64>,
}

/// Canonical digest over score fields only so terminal lifecycle updates with unchanged scores
/// never change the digest or re-fire `regressed`/`new_best`.
fn hillclimb_metrics_digest(train: Option<f64>, heldout: Option<f64>) -> String {
    let bits = |value: f64| if value == 0.0 { 0.0_f64.to_bits() } else { value.to_bits() };
    match (train, heldout) {
        (None, None) => String::new(),
        (train, heldout) => format!(
            "t={}:h={}",
            train.map_or_else(String::new, |v| format!("{:016x}", bits(v))),
            heldout.map_or_else(String::new, |v| format!("{:016x}", bits(v))),
        ),
    }
}

/// Reads journal-backed monitor sources inside the ticker transaction.
struct JournalSources<'a> {
    tx: &'a rusqlite::Transaction<'a>,
    run: &'a str,
    observed_at: u64,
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
        }
    }

    fn journal(&self, kind: &str) -> Result<Observation> {
        let (count, last): (i64, Option<i64>) = self.tx.query_row(
            // lane:advfail: a journal kind is an event kind or a built-in (native) fact kind.
            "SELECT count(*), max(seq) FROM (SELECT seq FROM events WHERE run=?1 AND kind=?2
             UNION ALL SELECT seq FROM native_domain_events WHERE run=?1 AND kind=?2)",
            rusqlite::params![self.run, kind],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        let count = u64::try_from(count).unwrap_or(0);
        Ok(self.observation(last.unwrap_or(0).to_string(), vec![("events", count)], SourceStatus::Running))
    }

    fn job(&self, id: &str) -> Result<Observation> {
        let row: Option<(i64, String)> = self
            .tx
            .query_row(
                "SELECT seq, phase FROM jobs WHERE run=? AND id=?",
                rusqlite::params![self.run, id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        Ok(match row {
            None => self.observation(String::new(), Vec::new(), SourceStatus::Unknown),
            Some((seq, phase)) => {
                // lane:roles (SYN-6427): the jobs table holds the closed `JobPhase`, never
                // "finished"/"failed"; refused and unknown are failures (as in the side digest),
                // complete and cancelled settled without one.
                let status = match crate::turn_actor::JobPhase::from_storage(&phase)? {
                    JobPhase::Complete | JobPhase::Cancelled => SourceStatus::Finished,
                    JobPhase::Refused | JobPhase::Unknown => SourceStatus::Failed,
                    JobPhase::Running | JobPhase::AwaitingApproval | JobPhase::Stopping => SourceStatus::Running,
                };
                self.observation(format!("{seq}:{phase}"), Vec::new(), status)
            }
        })
    }

    /// A Hillclimb run (`run` is the launch target): one field per cohort, the latest scored
    /// candidate value graded on it (`regressed`/`new_best` on `heldout` read this). Grades are
    /// native facts (`source.fact` envelopes); one belongs to `run` when it was journaled under
    /// the registered source `run`, or when its numeric `campaign` is a revision seq of the
    /// campaign id `run` ([`crate::side_judge::HILLCLIMB_GRADES_OF`]). lane:advisoragent
    fn hillclimb(&self, target: &str) -> Result<Observation> {
        let of = crate::side_judge::HILLCLIMB_GRADES_OF;
        let (count, last): (u64, Option<i64>) = self.tx.query_row(
            &format!("SELECT count(*),max(seq) FROM events {of}"),
            rusqlite::params![self.run, target],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        // lane:advfail (SYN-6427): the lifecycle is the source's latest `state` fact, read even
        // before any grade, so a run that fails or finishes ungraded still settles its monitors.
        let state = self.hillclimb_state(target)?;
        let status = state.as_ref().map(|state| state.status);
        let Some(last) = last else {
            return Ok(self.hillclimb_glyph_observation(state));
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
        let status = status.unwrap_or(SourceStatus::Running);
        let mut observation = self.observation(last.to_string(), vec![("grades", count)], status);
        for (cohort, value) in latest {
            if let (Some(cohort), Some(value)) = (cohort, value) {
                observation.fields.insert(cohort, value);
            }
        }
        Ok(observation)
    }

    /// Observation for a Hillclimb source with no legacy `hillclimb.grade.recorded` facts:
    /// reads Glyph-backed `payload.hillclimb` metrics and lifecycle from its latest `state` fact.
    /// The digest encodes only the score values so a terminal lifecycle update with unchanged
    /// scores never re-fires `regressed`/`new_best`.
    fn hillclimb_glyph_observation(&self, state: Option<HillclimbState>) -> Observation {
        let Some(state) = state else {
            return self.observation(String::new(), Vec::new(), SourceStatus::Unknown);
        };
        let train = state.train.filter(|value| value.is_finite());
        let heldout = state.heldout.filter(|value| value.is_finite());
        let counts = state.rollouts.map_or_else(Vec::new, |rollouts| vec![("rollouts", rollouts)]);
        let mut observation = self.observation(hillclimb_metrics_digest(train, heldout), counts, state.status);
        if let Some(value) = train {
            observation.fields.insert("train".to_owned(), value);
        }
        if let Some(value) = heldout {
            observation.fields.insert("heldout".to_owned(), value);
        }
        observation
    }

    /// The lifecycle and optional Glyph metrics of Hillclimb source `target` from its latest
    /// `state` fact: prefers `payload.hillclimb.lifecycle` (Glyph-backed runs whose outer
    /// `payload.status` is `"idle"`) over `payload.status` (legacy Canvas status). `None` when
    /// it has no state fact; a state fact without a status or a live status is `Running`.
    fn hillclimb_state(&self, target: &str) -> Result<Option<HillclimbState>> {
        let row: Option<(Option<String>, Option<f64>, Option<f64>, Option<i64>)> = self
            .tx
            .query_row(
                "SELECT COALESCE(json_extract(e.payload,'$.payload.hillclimb.lifecycle'),
                                 json_extract(e.payload,'$.payload.status')),
                        COALESCE(json_extract(e.payload,'$.payload.hillclimb.selected_dev'),
                                 json_extract(e.payload,'$.payload.hillclimb.observed_dev')),
                        json_extract(e.payload,'$.payload.hillclimb.held_out.mean_delta'),
                        json_extract(e.payload,'$.payload.hillclimb.rollouts_completed')
                 FROM surface_fact_heads h
                 JOIN events e ON e.run=h.run AND e.seq=h.seq
                 WHERE h.run=?1 AND h.source=?2 AND h.kind=?3",
                rusqlite::params![self.run, target, HILLCLIMB_STATE_FACT],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()?;
        Ok(row.map(|(status, train, heldout, rollouts)| HillclimbState {
            status: match status.as_deref() {
                Some("completed" | "cancelled") => SourceStatus::Finished,
                Some("failed" | "in_doubt") => SourceStatus::Failed,
                _ => SourceStatus::Running,
            },
            train,
            heldout,
            rollouts: rollouts.and_then(|count| u64::try_from(count).ok()),
        }))
    }

    fn panel(&self, id: &str) -> Result<Observation> {
        // lane:visualizer2: real data progress and shape, read the way the badge reads them.
        Ok(match crate::agent_tools::panel::read_source(self.tx, self.run, id)? {
            None => self.observation(String::new(), Vec::new(), SourceStatus::Unknown),
            Some(reading) => Observation {
                shape: reading.shape,
                ..self.observation(reading.progress.to_string(), Vec::new(), SourceStatus::Running)
            },
        })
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

    fn observe(&mut self, source: &Source) -> Result<Result<Observation, ObservationRefused>> {
        let not_yet = |source| Ok(Err(ObservationRefused::SourceNotObservable { source }));
        match source {
            Source::Journal { kind } => self.journal(kind).map(Ok),
            Source::Job { id } => self.job(id).map(Ok),
            Source::Panel { id } => self.panel(id).map(Ok),
            Source::Glyph { stream } => crate::glyph_bridge::observe(self.tx, self.run, stream, self.observed_at),
            Source::Hillclimb { run } => self.hillclimb(run).map(Ok), // lane:advisoragent
            Source::File { .. } => not_yet("file"),
            Source::Probe { .. } => not_yet("probe"),
        }
    }
}

#[cfg(test)]
#[path = "ticker_tests.rs"]
mod tests; // lane:advfail
