//! Read bounded monitor history and the live occurrences eligible for a wake.
use super::MonitorOccurrence;
use anyhow::{Context, Result};
use engine_core::limits::PENDING_GLOBAL_MAX;
use rusqlite::{OptionalExtension, Transaction, params};

const OCCURRENCE_SELECT: &str = "
    SELECT occurrence_id, monitor_id, owner_role, spec_revision, source_id, monitor_json,
           initial_monitor_fact_seq, initial_wake_seq, initial_snapshot,
           admitted_input_id, admitted_evidence_revision, admitted_snapshot,
           active_wake_seq, active_input_id, evidence_revision, current_revision_seq,
           current_evidence_digest, current_comparison_key, current_disposition, current_snapshot,
           resolution_delivered, superseded, deleted, updated_at_ms
    FROM monitor_occurrences_v1";

/// The ids of the occurrences that later evidence can still revise, readable or not.
pub(crate) fn active_occurrence_ids(tx: &Transaction, run: &str) -> Result<Vec<String>> {
    let limit = i64::try_from(PENDING_GLOBAL_MAX).unwrap_or(i64::MAX);
    Ok(tx.prepare(
        "SELECT occurrence_id FROM monitor_occurrences_v1
         WHERE run=?1 AND deleted=0 AND superseded=0
           AND NOT EXISTS(SELECT 1 FROM monitor_control_v1 c
                          WHERE c.run=monitor_occurrences_v1.run
                            AND c.id=monitor_occurrences_v1.monitor_id AND c.paused=1)
         ORDER BY initial_monitor_fact_seq ASC
         LIMIT ?2",
    )?
    .query_map(params![run, limit], |row| row.get(0))?
    .collect::<rusqlite::Result<_>>()?)
}

pub(crate) fn occurrence(tx: &Transaction, run: &str, id: &str) -> Result<Option<MonitorOccurrence>> {
    tx.query_row(
        &format!("{OCCURRENCE_SELECT} WHERE run=?1 AND occurrence_id=?2"),
        params![run, id],
        decode_occurrence_row,
    )
    .optional()?
    .transpose()
}

pub(crate) fn list_occurrences(tx: &Transaction, run: &str) -> Result<Vec<MonitorOccurrence>> {
    let limit = i64::try_from(PENDING_GLOBAL_MAX).unwrap_or(i64::MAX);
    let mut statement = tx.prepare(&format!(
        "{OCCURRENCE_SELECT}
         WHERE run=?1
         ORDER BY initial_monitor_fact_seq DESC
         LIMIT ?2"
    ))?;
    let mut items: Vec<MonitorOccurrence> = statement
        .query_map(params![run, limit], decode_occurrence_row)?
        .collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .collect::<Result<Vec<_>>>()?;
    items.reverse();
    Ok(items)
}

fn decode_occurrence_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<Result<MonitorOccurrence>> {
    let occurrence_id: String = row.get(0)?;
    let monitor_id: String = row.get(1)?;
    let owner_role: String = row.get(2)?;
    let spec_revision: i64 = row.get(3)?;
    let source_id: String = row.get(4)?;
    let monitor_json: String = row.get(5)?;
    let initial_monitor_fact_seq: i64 = row.get(6)?;
    let initial_wake_seq: i64 = row.get(7)?;
    let initial_snapshot_json: String = row.get(8)?;
    let admitted_input_id: Option<String> = row.get(9)?;
    let admitted_evidence_revision: Option<i64> = row.get(10)?;
    let admitted_snapshot_json: Option<String> = row.get(11)?;
    let active_wake_seq: i64 = row.get(12)?;
    let active_input_id: String = row.get(13)?;
    let evidence_revision: i64 = row.get(14)?;
    let current_revision_seq: i64 = row.get(15)?;
    let current_evidence_digest: String = row.get(16)?;
    let current_comparison_key: String = row.get(17)?;
    let current_disposition_json: Option<String> = row.get(18)?;
    let current_snapshot_json: String = row.get(19)?;
    let resolution_delivered: i64 = row.get(20)?;
    let superseded: i64 = row.get(21)?;
    let deleted: i64 = row.get(22)?;
    let updated_at_ms: i64 = row.get(23)?;
    Ok((|| -> Result<MonitorOccurrence> {
        let monitor = serde_json::from_str(&monitor_json)
            .with_context(|| format!("monitor_occurrence_monitor_corrupt id={occurrence_id}"))?;
        let initial_snapshot = serde_json::from_str(&initial_snapshot_json)
            .with_context(|| format!("monitor_occurrence_initial_corrupt id={occurrence_id}"))?;
        let admitted_snapshot = admitted_snapshot_json
            .as_deref()
            .map(serde_json::from_str)
            .transpose()
            .with_context(|| format!("monitor_occurrence_admitted_corrupt id={occurrence_id}"))?;
        let current_disposition = current_disposition_json
            .as_deref()
            .map(serde_json::from_str)
            .transpose()
            .with_context(|| format!("monitor_occurrence_disposition_corrupt id={occurrence_id}"))?;
        let current_snapshot = serde_json::from_str(&current_snapshot_json)
            .with_context(|| format!("monitor_occurrence_current_corrupt id={occurrence_id}"))?;
        Ok(MonitorOccurrence {
            occurrence_id,
            monitor_id,
            owner_role,
            spec_revision: u64::try_from(spec_revision).unwrap_or(0),
            source_id,
            monitor,
            initial_monitor_fact_seq,
            initial_wake_seq,
            initial_snapshot,
            admitted_input_id,
            admitted_evidence_revision: admitted_evidence_revision.and_then(|v| u64::try_from(v).ok()),
            admitted_snapshot,
            active_wake_seq,
            active_input_id,
            evidence_revision: u64::try_from(evidence_revision).unwrap_or(1),
            current_revision_seq,
            current_evidence_digest,
            current_comparison_key,
            current_disposition,
            current_snapshot,
            resolution_delivered: resolution_delivered != 0,
            superseded: superseded != 0,
            deleted: deleted != 0,
            updated_at_ms: u64::try_from(updated_at_ms).unwrap_or(0),
        })
    })())
}
