//! The `monitor.fired` journal fact: one per fire, recorded in the ticker transaction just
//! before the owner's wake, so the wake is caused by it and history shows why the agent woke.
use super::model::{Monitor, Observation, ProducerDisposition};
use super::store::MonitorOccurrence;
use super::tick::{BacklogTruncated, FiredMonitor, ProbeFailureNotice};
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction};
use serde::Serialize;
use serde_json::json;

pub(crate) const MONITOR_FIRED: &str = "monitor.fired";
/// An agent made a check of its own: where it stands in the conversation, and what it was once it is gone.
pub(crate) const MONITOR_CREATED: &str = "monitor.created";
/// A retained monitor occurrence received an amended valid evidence revision (v0.0.4 7.13).
pub(crate) const MONITOR_EVIDENCE_REVISED: &str = "monitor.evidence.revised";
/// A monitor's backlog replay hit `rust_monitor_backlog_rows_max` (lane:glyphdur2).
pub(crate) const MONITOR_BACKLOG_TRUNCATED: &str = "monitor.backlog.truncated";
/// An approved probe observation was refused fail-closed (SYN-6465).
pub(crate) const MONITOR_PROBE_REFUSED: &str = "monitor.probe.refused";
/// An approved probe just entered quarantine; its owner is woken once (SYN-6709).
pub(crate) const MONITOR_PROBE_QUARANTINED: &str = "monitor.probe.quarantined";

/// Closed delivery outcome recorded alongside each `monitor.evidence.revised` journal fact.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum RevisionDelivery {
    QueuedRefreshed,
    QueuedSupersededByResolution,
    ResolutionNotice,
    AmendedAfterAdmission,
}

fn latest_seq(tx: &Transaction<'_>, run: &str) -> Result<i64> {
    Ok(tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get::<_, Option<i64>>(0))
        .optional()?
        .flatten()
        .unwrap_or(0))
}

/// Record the whole monitor, because its row is deleted when it ends. Its purpose stands beside it, where a
/// version that does not know it passes over it.
pub(crate) fn record_created(tx: &Transaction<'_>, run: &str, monitor: &Monitor) -> Result<i64> {
    let mut payload = json!({"monitor": monitor});
    if let Some(purpose) = super::purpose::of(tx, run, &monitor.id, &monitor.spec)? {
        payload["purpose"] = json!(purpose);
    }
    append_explicit(
        tx, run, MONITOR_CREATED, latest_seq(tx, run)?, payload,
        FactMetadata {
            actor: ActorRef::Agent(&monitor.owner_role), cause: CauseRef::System("monitor_create"),
            subject: SubjectId::Config(&monitor.id), turn: None, kind_version: 1,
        },
    )
}

/// Record `{monitor_id, owner, condition, evidence}`; `evidence` is the observation that fired.
/// Uses the producer's exact supporting fact sequence as `cause` when reported, falling back to
/// the resetting operator edit cause and finally the run head.
pub(crate) fn record_fired(
    tx: &Transaction<'_>,
    run: &str,
    fired: &FiredMonitor,
    occurrence_id: &str,
) -> Result<i64> {
    let cause = match fired
        .cause_seq
        .filter(|seq| *seq > 0)
        .or_else(|| fired.edit_cause_seq.filter(|seq| *seq > 0))
    {
        Some(seq) => seq,
        None => latest_seq(tx, run)?,
    };
    let monitor = &fired.monitor;
    let mut payload = json!({
        "monitor_id": monitor.id,
        "owner": monitor.owner_role,
        "condition": monitor.spec.condition,
        "evidence": fired.snapshot,
        "observed_at": fired.observed_at_ms,
        "occurrence_id": occurrence_id,
        "evidence_revision": 1,
        "spec_revision": fired.spec_revision,
    });
    if let Some(map) = payload.as_object_mut() {
        if let Some(evidence_ref) = &fired.evidence_ref {
            map.insert("evidence_ref".to_owned(), json!(evidence_ref));
        }
        if let Some(source_evidence) = &fired.snapshot.source_evidence {
            map.insert("source_evidence".to_owned(), json!(source_evidence));
        }
        if let Some(disposition) = &fired.snapshot.producer_disposition {
            map.insert("producer_disposition".to_owned(), json!(disposition));
        }
        if let Some(label) = &fired.snapshot.disposition_label {
            map.insert("disposition_label".to_owned(), json!(label));
        }
        if let Some(edit_cause_seq) = fired.edit_cause_seq {
            map.insert("edit_cause_seq".to_owned(), json!(edit_cause_seq));
        }
        if !fired.unavailable_fields.is_empty() {
            map.insert("unavailable_fields".to_owned(), json!(fired.unavailable_fields));
        }
    }
    append_explicit(
        tx,
        run,
        MONITOR_FIRED,
        cause,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("monitor_tick"),
            subject: SubjectId::Node(&monitor.owner_role),
            turn: None,
            kind_version: 1,
        },
    )
}

/// Record an immutable evidence revision bound to an existing occurrence, leaving the originating
/// `monitor.fired` and any prior admission receipt untouched.
#[allow(clippy::too_many_arguments)]
pub(crate) fn record_evidence_revised(
    tx: &Transaction<'_>,
    run: &str,
    occ: &MonitorOccurrence,
    evidence_revision: u64,
    snapshot: &Observation,
    evidence_ref: Option<&str>,
    cause_seq: Option<i64>,
    previous_disposition: Option<&ProducerDisposition>,
    disposition_resolved: bool,
    delivery: RevisionDelivery,
    observed_at_ms: u64,
) -> Result<i64> {
    let cause = match cause_seq.filter(|seq| *seq > 0) {
        Some(seq) => seq,
        None => latest_seq(tx, run)?,
    };
    let mut payload = json!({
        "occurrence_id": occ.occurrence_id,
        "monitor_id": occ.monitor_id,
        "owner": occ.owner_role,
        "source_id": occ.source_id,
        "spec_revision": occ.spec_revision,
        "monitor_fact_seq": occ.initial_monitor_fact_seq,
        "evidence_revision": evidence_revision,
        "disposition_resolved": disposition_resolved,
        "delivery": delivery,
        "evidence": snapshot,
        "observed_at": observed_at_ms,
    });
    if let Some(map) = payload.as_object_mut() {
        if let Some(evidence_ref) = evidence_ref {
            map.insert("evidence_ref".to_owned(), json!(evidence_ref));
        }
        if let Some(source_evidence) = &snapshot.source_evidence {
            map.insert("source_evidence".to_owned(), json!(source_evidence));
        }
        if let Some(previous) = previous_disposition {
            map.insert("previous_disposition".to_owned(), json!(previous));
        }
        if let Some(disposition) = &snapshot.producer_disposition {
            map.insert("producer_disposition".to_owned(), json!(disposition));
        }
        if let Some(label) = &snapshot.disposition_label {
            map.insert("disposition_label".to_owned(), json!(label));
        }
        if let Some(admitted_rev) = occ.admitted_evidence_revision {
            map.insert("admitted_evidence_revision".to_owned(), json!(admitted_rev));
        }
    }
    append_explicit(
        tx,
        run,
        MONITOR_EVIDENCE_REVISED,
        cause,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("monitor_tick"),
            subject: SubjectId::Node(&occ.owner_role),
            turn: None,
            kind_version: 1,
        },
    )
}

/// Record `{monitor_id, field, replayed, skipped}`: the rows the backlog bound left unevaluated.
pub(crate) fn record_backlog_truncated(tx: &Transaction<'_>, run: &str, truncated: &BacklogTruncated, observed_at: u64) -> Result<i64> {
    let cause = tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get::<_, Option<i64>>(0))
        .optional()?
        .flatten()
        .unwrap_or(0);
    append_explicit(
        tx,
        run,
        MONITOR_BACKLOG_TRUNCATED,
        cause,
        json!({
            "monitor_id": truncated.monitor_id,
            "field": truncated.field,
            "replayed": truncated.replayed,
            "skipped": truncated.skipped,
            "observed_at": observed_at,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("monitor_tick"),
            subject: SubjectId::Node(&truncated.monitor_id),
            turn: None,
            kind_version: 1,
        },
    )
}

/// Record `{monitor_id, error, observed_at}` when a probe observation fails closed without firing.
pub(crate) fn record_probe_refused(
    tx: &Transaction<'_>,
    run: &str,
    monitor_id: &str,
    error: &impl Serialize,
    observed_at: u64,
) -> Result<i64> {
    let cause = tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get::<_, Option<i64>>(0))
        .optional()?
        .flatten()
        .unwrap_or(0);
    append_explicit(
        tx,
        run,
        MONITOR_PROBE_REFUSED,
        cause,
        json!({
            "monitor_id": monitor_id,
            "error": error,
            "observed_at": observed_at,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("monitor_tick"),
            subject: SubjectId::Node(monitor_id),
            turn: None,
            kind_version: 1,
        },
    )
}

/// Record `{monitor_id, owner_role, failure, wake_text, observed_at}` when a probe enters
/// quarantine. The owner's quarantine wake is caused by this fact (SYN-6709).
pub(crate) fn record_probe_quarantined(
    tx: &Transaction<'_>,
    run: &str,
    quarantined: &ProbeFailureNotice,
    observed_at: u64,
) -> Result<i64> {
    let cause = tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get::<_, Option<i64>>(0))
        .optional()?
        .flatten()
        .unwrap_or(0);
    append_explicit(
        tx,
        run,
        MONITOR_PROBE_QUARANTINED,
        cause,
        json!({
            "monitor_id": quarantined.monitor_id,
            "owner_role": quarantined.owner_role,
            "failure": quarantined.failure,
            "wake_text": quarantined.wake_message(),
            "observed_at": observed_at,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("monitor_tick"),
            subject: SubjectId::Node(&quarantined.monitor_id),
            turn: None,
            kind_version: 1,
        },
    )
}
