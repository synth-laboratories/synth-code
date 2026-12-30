//! One session's monitors in a ticker pass: evaluate them, record what they saw, wake their owners.
use anyhow::Result;
use std::collections::BTreeMap;

use super::{BudgetedSources, JournalSources, reconcile_occurrences, source_identity};
use crate::monitors::evaluate::{comparison_key, evidence_digest};
use crate::monitors::facts;
use crate::monitors::model::{ObservationRefused, ProducerDisposition, Source};
use crate::monitors::store::{self, NewOccurrence};
use crate::monitors::tick::{FiredMonitor, TickOutcome};
use crate::set_aside::{self, Row, RowKind};
use crate::wakes::{FiredWake, MonitorPayload, Pass, fire_monitor_with_input, fire_probe_failure};

type Tx<'a> = rusqlite::Transaction<'a>;

/// One session's share of the pass. A monitor, an occurrence or a fire that fails stands aside
/// alone; what the session's monitors share stands aside with the session.
pub(super) fn pass(
    tx: &Tx<'_>, run: &str, observed_ms: i64, probe_deadline: std::time::Instant, pass: &mut Pass,
) -> Result<()> {
    let observed_at = u64::try_from(observed_ms).unwrap_or(0);
    reconcile_occurrences(tx, run, observed_ms, observed_at, pass)?;
    let mut own = Pass::default();
    let done = set_aside::guard(tx, Row::new(RowKind::SessionMonitors, run, run), observed_ms, || {
        let mut observer = BudgetedSources { inner: JournalSources { tx, run, observed_at }, probe_deadline };
        let outcome = crate::monitors::tick::tick(tx, run, observed_at, &mut observer)?;
        record_probes(tx, run, &outcome, observed_ms, &mut own)?;
        for truncated in &outcome.truncated {
            facts::record_backlog_truncated(tx, run, truncated, observed_at)?; // lane:glyphdur2
        }
        let waking = crate::agent_tools::panel::after_monitor_tick(tx, run, outcome.fired)?; // lane:visualizer
        for fired in crate::automations::tick::checks_fired(tx, run, waking, observed_ms, &mut own)? {
            let id = fired.monitor.id.clone();
            let row = Row::new(RowKind::MonitorFire, run, &id);
            if let Some(Some(wake)) = set_aside::guard(tx, row, observed_ms, || wake_owner(tx, run, fired, observed_ms))? {
                own.fired.push(wake);
            }
        }
        Ok(())
    })?;
    if done.is_some() {
        pass.absorb(own);
    }
    Ok(())
}

fn record_probes(tx: &Tx<'_>, run: &str, outcome: &TickOutcome, observed_ms: i64, pass: &mut Pass) -> Result<()> {
    let observed_at = u64::try_from(observed_ms).unwrap_or(0);
    let first_probe_failures: BTreeMap<_, _> =
        outcome.first_probe_failures.iter().map(|notice| (notice.monitor_id.as_str(), notice)).collect();
    for (monitor_id, refusal) in &outcome.refused {
        let first = first_probe_failures.get(monitor_id.as_str()).copied();
        let fact_seq = match (refusal, first) {
            (ObservationRefused::ProbeFailed { error }, _) if !error.is_pass_deferred() => {
                facts::record_probe_refused(tx, run, monitor_id, error, observed_at)?
            }
            (_, Some(notice)) => facts::record_probe_refused(tx, run, monitor_id, &notice.failure, observed_at)?,
            _ => continue,
        };
        if let Some(notice) = first
            && let Some(wake) = fire_probe_failure(tx, run, notice, fact_seq, observed_ms)?
        {
            pass.fired.push(wake);
        }
    }
    for quarantined in &outcome.quarantined {
        let fact_seq = facts::record_probe_quarantined(tx, run, quarantined, observed_at)?;
        if let Some(wake) = fire_probe_failure(tx, run, quarantined, fact_seq, observed_ms)? {
            pass.fired.push(wake);
        }
    }
    Ok(())
}

/// Journal one fire and queue its owner's wake.
fn wake_owner(tx: &Tx<'_>, run: &str, fired: FiredMonitor, observed_ms: i64) -> Result<Option<FiredWake>> {
    let occurrence_id =
        store::next_occurrence_id(tx, run, &fired.monitor.owner_role, &fired.monitor.id, fired.spec_revision)?;
    let monitor_fact_seq = facts::record_fired(tx, run, &fired, &occurrence_id)?; // lane:probes
    if let Source::Hillclimb { run: source_run } = &fired.monitor.spec.source
        && matches!(fired.snapshot.producer_disposition, Some(ProducerDisposition::Failed))
    {
        let superseded = crate::input_queue::supersede_queued_in_doubt_monitor_wakes(
            tx,
            run,
            &fired.monitor.owner_role,
            source_run,
        )?;
        store::mark_occurrences_superseded_by_inputs(tx, run, &superseded)?;
    }
    let monitor = fired.monitor.clone();
    let snapshot = fired.snapshot.clone();
    let spec_revision = fired.spec_revision;
    let comp_key = if fired.comparison_key.is_empty() {
        comparison_key(&monitor.spec.condition, &snapshot)
    } else {
        fired.comparison_key.clone()
    };
    let mut payload: MonitorPayload = fired.into();
    payload.occurrence_id = Some(occurrence_id.clone());
    payload.monitor_fact_seq = Some(monitor_fact_seq);
    payload.evidence_revision = Some(1);
    let Some((wake, input_id)) =
        fire_monitor_with_input(tx, run, &monitor.owner_role, &monitor.id, payload, observed_ms)?
    else {
        return Ok(None);
    };
    if let Some(input_id) = input_id {
        store::record_occurrence(
            tx,
            run,
            &NewOccurrence {
                occurrence_id: &occurrence_id,
                monitor: &monitor,
                spec_revision,
                source_id: source_identity(&monitor.spec.source),
                monitor_fact_seq,
                wake_seq: wake.seq,
                input_id: &input_id,
                evidence_digest: &evidence_digest(&snapshot),
                comparison_key: &comp_key,
                snapshot: &snapshot,
                observed_at_ms: u64::try_from(observed_ms).unwrap_or(0),
            },
        )?;
    }
    Ok(Some(wake))
}
