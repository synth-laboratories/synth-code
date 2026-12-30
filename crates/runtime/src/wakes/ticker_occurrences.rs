//! Ticker queries and reconciliation for retained monitor occurrences.
use anyhow::Result;
use engine_core::lifecycle::Input;

use crate::monitors::evaluate::{comparison_key, evidence_digest, supporting_cause_seq};
use crate::monitors::facts::RevisionDelivery;
use crate::monitors::model::{Condition, MeasurementState, ProducerDisposition, Source, SourceStatus};
use crate::monitors::store::MonitorOccurrence;
use crate::set_aside::{self, Row, RowKind};
use crate::wakes::{MonitorPayload, Pass, revise_monitor_wake};

use super::JournalSources;

/// Reconcile retained non-deleted, non-superseded Hillclimb occurrences against their bound
/// producer source inside the ticker transaction. Keeps queued deliveries aligned with late
/// valid evidence (including across restart and after `after_fire` expiry), exposes post-admission
/// amendments without spawning telemetry-only turns, and settles `in_doubt` -> `failed` cleanly.
pub(super) fn reconcile_occurrences(
    tx: &rusqlite::Transaction<'_>,
    run: &str,
    observed_ms: i64,
    observed_at: u64,
    pass: &mut Pass,
) -> Result<()> {
    for id in crate::monitors::store::active_occurrence_ids(tx, run)? {
        let mut own = Pass::default();
        let row = Row::new(RowKind::MonitorOccurrence, run, &id);
        let done = set_aside::guard(tx, row, observed_ms, || {
            match crate::monitors::store::occurrence(tx, run, &id)? {
                Some(occurrence) => reconcile(tx, run, &occurrence, observed_ms, observed_at, &mut own),
                None => Ok(()),
            }
        })?;
        if done.is_some() {
            pass.absorb(own);
        }
    }
    Ok(())
}

fn reconcile(
    tx: &rusqlite::Transaction<'_>, run: &str, occ: &MonitorOccurrence, observed_ms: i64, observed_at: u64,
    pass: &mut Pass,
) -> Result<()> {
    let sources = JournalSources { tx, run, observed_at };
    let Source::Hillclimb { run: target } = &occ.monitor.spec.source else {
        return Ok(());
    };
    let reading = sources.hillclimb_reading(target)?;
    let mut obs = reading.observation;
    if obs.check().is_err() || obs.status == SourceStatus::Unknown {
        return Ok(());
    }
    if obs.measurement_state.get("held_out_ci") == Some(&MeasurementState::Invalid)
        && occ.current_snapshot.fields.contains_key("held_out_ci_low")
    {
        return Ok(());
    }
    let cause_seq = supporting_cause_seq(&occ.monitor.spec.condition, &obs).or(reading.cause_seq);
    if let (Some(seq), Some(source_evidence)) = (cause_seq, obs.source_evidence.as_mut()) {
        source_evidence.fact_seq = Some(seq);
    }
    let new_evidence_digest = evidence_digest(&obs);
    if new_evidence_digest == occ.current_evidence_digest {
        return Ok(());
    }
    let new_comparison_key = comparison_key(&occ.monitor.spec.condition, &obs);
    let is_failure_resolution = matches!(occ.monitor.spec.condition, Condition::Failed {})
        && matches!(occ.current_disposition, Some(ProducerDisposition::InDoubt))
        && matches!(obs.producer_disposition, Some(ProducerDisposition::Failed));
    if !is_failure_resolution && new_comparison_key != occ.current_comparison_key {
        return Ok(());
    }
    let queued = crate::input_queue::is_queued(tx, run, &occ.active_input_id)?;
    let (delivery, emit_wake, next_resolution_delivered) = if is_failure_resolution && queued {
        (RevisionDelivery::QueuedSupersededByResolution, true, true)
    } else if is_failure_resolution && !occ.resolution_delivered {
        (RevisionDelivery::ResolutionNotice, true, true)
    } else if queued {
        (RevisionDelivery::QueuedRefreshed, true, occ.resolution_delivered)
    } else {
        (RevisionDelivery::AmendedAfterAdmission, false, occ.resolution_delivered)
    };
    let next_revision = occ.evidence_revision.saturating_add(1);
    let revised_seq = crate::monitors::facts::record_evidence_revised(
        tx,
        run,
        occ,
        next_revision,
        &obs,
        reading.evidence_ref.as_deref(),
        cause_seq,
        occ.current_disposition.as_ref(),
        is_failure_resolution,
        delivery,
        observed_at,
    )?;
    let (active_wake_seq, active_input_id) = if emit_wake {
        let payload = MonitorPayload {
            monitor: occ.monitor.clone(),
            snapshot: obs.clone(),
            observed_at,
            occurrence_id: Some(occ.occurrence_id.clone()),
            monitor_fact_seq: Some(occ.initial_monitor_fact_seq),
            revision_fact_seq: Some(revised_seq),
            evidence_revision: Some(next_revision),
            supersedes_wake_seq: queued.then_some(occ.active_wake_seq),
            evidence_ref: reading.evidence_ref.clone(),
            edit_cause_seq: None,
            disposition_resolved: is_failure_resolution.then_some(true),
        };
        if let Some((wake, new_input_id)) = revise_monitor_wake(
            tx,
            run,
            &occ.owner_role,
            &occ.monitor_id,
            &occ.active_input_id,
            payload,
            observed_ms,
        )? {
            let wake_seq = wake.seq;
            pass.fired.push(wake);
            (wake_seq, new_input_id)
        } else {
            (occ.active_wake_seq, occ.active_input_id.clone())
        }
    } else {
        (occ.active_wake_seq, occ.active_input_id.clone())
    };
    crate::monitors::store::update_occurrence_revision(
        tx,
        run,
        occ,
        next_revision,
        revised_seq,
        active_wake_seq,
        &active_input_id,
        &new_evidence_digest,
        &new_comparison_key,
        &obs,
        next_resolution_delivered,
        observed_at,
        is_failure_resolution,
    )?;
    Ok(())
}

/// Whether any run has a monitor to evaluate, a queued occurrence awaiting evidence updates,
/// or a Glyph source still being followed.
pub(super) fn live_sources(tx: &rusqlite::Transaction<'_>) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM monitors_v1)
             OR EXISTS(
                 SELECT 1 FROM monitor_occurrences_v1 o
                 JOIN input_queue q ON q.run=o.run AND q.id=o.active_input_id
                 WHERE o.deleted=0 AND o.superseded=0 AND q.status=?2
                   AND NOT EXISTS(SELECT 1 FROM endings e WHERE e.run=o.run)
             )
             OR EXISTS(SELECT 1 FROM glyph_sources WHERE state != ?1)",
        rusqlite::params![crate::glyph_bridge::State::Ended.as_str(), Input::Queued.phase()],
        |row| row.get(0),
    )?)
}

pub(super) fn monitor_runs(tx: &rusqlite::Transaction<'_>) -> Result<Vec<String>> {
    let active_phase = engine_core::lifecycle::Run::Active.phase();
    let mut statement = tx.prepare(
        "SELECT m.run FROM monitors_v1 m
         WHERE NOT EXISTS(SELECT 1 FROM run_state rs WHERE rs.run=m.run AND rs.phase != ?1)
         UNION
         SELECT o.run FROM monitor_occurrences_v1 o
         WHERE o.deleted=0 AND o.superseded=0
           AND NOT EXISTS(SELECT 1 FROM endings e WHERE e.run=o.run)
           AND NOT EXISTS(SELECT 1 FROM run_state rs WHERE rs.run=o.run AND rs.phase != ?1)
         ORDER BY 1",
    )?;
    let runs = statement.query_map([active_phase], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
    Ok(runs)
}
