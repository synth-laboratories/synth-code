//! The `monitor.fired` journal fact: one per fire, recorded in the ticker transaction just
//! before the owner's wake, so the wake is caused by it and history shows why the agent woke.
use super::tick::{BacklogTruncated, FiredMonitor};
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction};
use serde_json::json;

pub(crate) const MONITOR_FIRED: &str = "monitor.fired";
/// A monitor's backlog replay hit `rust_monitor_backlog_rows_max` (lane:glyphdur2).
pub(crate) const MONITOR_BACKLOG_TRUNCATED: &str = "monitor.backlog.truncated";

/// Record `{monitor_id, owner, condition, evidence}`; `evidence` is the observation that fired.
pub(crate) fn record_fired(tx: &Transaction<'_>, run: &str, fired: &FiredMonitor) -> Result<i64> {
    let cause = tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get::<_, Option<i64>>(0))
        .optional()?
        .flatten()
        .unwrap_or(0);
    let monitor = &fired.monitor;
    append_explicit(
        tx,
        run,
        MONITOR_FIRED,
        cause,
        json!({
            "monitor_id": monitor.id,
            "owner": monitor.owner_role,
            "condition": monitor.spec.condition,
            "evidence": fired.snapshot,
            "observed_at": fired.observed_at_ms,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("monitor_tick"),
            subject: SubjectId::Node(&monitor.owner_role),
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
