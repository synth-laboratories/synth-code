//! The `monitors_v1` journal table: durable monitors with their evaluator state.
//!
//! Rows survive restarts; [`clear_run_end`] removes run-scoped rows when a run ends.
//! A probe source is stored `pending` and never evaluated until [`approve`] runs.
use super::evaluate::{MonitorState, OccurrenceSummary};
use super::model::{
    Condition, Monitor, MonitorSpec, Observation, ProducerDisposition, Retention, Source,
    SpecInvalid,
};
use anyhow::{Context, Result};
use engine_core::limits::{MONITORS_LIVE_PER_AGENT_MAX, PENDING_GLOBAL_MAX};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::path::PathBuf;

/// Migration step `monitors_v1`, `probe_pins_v1` approval-digest pins (SYN-6465), and
/// `monitor_occurrences_v1` retained delivery/evidence-revision projection (v0.0.4 7.13).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS monitors_v1(
    run TEXT NOT NULL, id TEXT NOT NULL, owner_role TEXT NOT NULL,
    spec TEXT NOT NULL, state TEXT NOT NULL, approval TEXT NOT NULL,
    retention TEXT NOT NULL, PRIMARY KEY(run,id));
CREATE TABLE IF NOT EXISTS probe_pins_v1(
    run TEXT NOT NULL, id TEXT NOT NULL, command_sha256 TEXT NOT NULL,
    script_path TEXT, script_sha256 TEXT, PRIMARY KEY(run,id));
CREATE TABLE IF NOT EXISTS monitor_occurrences_v1(
    run TEXT NOT NULL,
    occurrence_id TEXT NOT NULL,
    monitor_id TEXT NOT NULL,
    owner_role TEXT NOT NULL,
    spec_revision INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    monitor_json TEXT NOT NULL,
    initial_monitor_fact_seq INTEGER NOT NULL,
    initial_wake_seq INTEGER NOT NULL,
    initial_snapshot TEXT NOT NULL,
    admitted_input_id TEXT,
    admitted_evidence_revision INTEGER,
    admitted_snapshot TEXT,
    active_wake_seq INTEGER NOT NULL,
    active_input_id TEXT NOT NULL,
    evidence_revision INTEGER NOT NULL,
    current_revision_seq INTEGER NOT NULL,
    current_evidence_digest TEXT NOT NULL,
    current_comparison_key TEXT NOT NULL,
    current_disposition TEXT,
    current_snapshot TEXT NOT NULL,
    resolution_delivered INTEGER NOT NULL DEFAULT 0,
    superseded INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(run, occurrence_id));
CREATE INDEX IF NOT EXISTS monitor_occurrences_active
    ON monitor_occurrences_v1(run, deleted, superseded, initial_monitor_fact_seq);
CREATE INDEX IF NOT EXISTS monitor_occurrences_input
    ON monitor_occurrences_v1(run, active_input_id);";

/// Immutable SHA-256 binding captured at owner approval and re-verified before every probe exec.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProbeApprovalPin {
    pub(crate) command_sha256: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) script_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) script_sha256: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Approval {
    Approved,
    Pending,
}

impl Approval {
    fn as_str(self) -> &'static str {
        match self {
            Self::Approved => "approved",
            Self::Pending => "pending",
        }
    }

    fn parse(raw: &str) -> Result<Self> {
        match raw {
            "approved" => Ok(Self::Approved),
            "pending" => Ok(Self::Pending),
            other => anyhow::bail!("monitor_approval_invalid value={other}"),
        }
    }
}

fn retention_str(retention: Retention) -> &'static str {
    match retention {
        Retention::RunScoped => "run_scoped",
        Retention::Pinned => "pinned",
    }
}

/// A typed refusal from a monitor write. Never an engine fault.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum MonitorRefusal {
    Invalid { cause: SpecInvalid },
    LimitReached { max: usize },
    AlreadyExists,
    NotFound,
    /// Only the owner, or an agent granted `manage_monitors`, may change or delete a monitor.
    NotOwner,
    /// The monitor is recorded as a pending proposal; it runs once the user approves.
    ProbeNeedsApproval { id: String },
    /// Probe command failed syntax, workspace-containment, or digest-pin validation.
    ProbeInvalid { cause: String },
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct StoredMonitor {
    pub(crate) monitor: Monitor,
    pub(crate) state: MonitorState,
    pub(crate) approval: Approval,
}

/// Durable delivery occurrence bound to the monitor spec that fired, retaining immutable initial
/// and admission snapshots alongside the latest reconciled evidence revision.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct MonitorOccurrence {
    pub(crate) occurrence_id: String,
    pub(crate) monitor_id: String,
    pub(crate) owner_role: String,
    pub(crate) spec_revision: u64,
    pub(crate) source_id: String,
    pub(crate) monitor: Monitor,
    pub(crate) initial_monitor_fact_seq: i64,
    pub(crate) initial_wake_seq: i64,
    pub(crate) initial_snapshot: Observation,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) admitted_input_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) admitted_evidence_revision: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) admitted_snapshot: Option<Observation>,
    pub(crate) active_wake_seq: i64,
    pub(crate) active_input_id: String,
    pub(crate) evidence_revision: u64,
    pub(crate) current_revision_seq: i64,
    pub(crate) current_evidence_digest: String,
    pub(crate) current_comparison_key: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) current_disposition: Option<ProducerDisposition>,
    pub(crate) current_snapshot: Observation,
    pub(crate) resolution_delivered: bool,
    pub(crate) superseded: bool,
    pub(crate) deleted: bool,
    pub(crate) updated_at_ms: u64,
}

/// Parameters required to insert a newly fired occurrence inside the ticker transaction.
pub(crate) struct NewOccurrence<'a> {
    pub(crate) occurrence_id: &'a str,
    pub(crate) monitor: &'a Monitor,
    pub(crate) spec_revision: u64,
    pub(crate) source_id: &'a str,
    pub(crate) monitor_fact_seq: i64,
    pub(crate) wake_seq: i64,
    pub(crate) input_id: &'a str,
    pub(crate) evidence_digest: &'a str,
    pub(crate) comparison_key: &'a str,
    pub(crate) snapshot: &'a Observation,
    pub(crate) observed_at_ms: u64,
}

/// A panel name can refer to a mounted snapshot even when it differs from the source name.
pub(crate) fn watches_mounted_snapshot(tx: &Transaction, run: &str, spec: &MonitorSpec) -> Result<bool> {
    let (Condition::Stale { .. }, Source::Panel { id }) = (&spec.condition, &spec.source) else {
        return Ok(false);
    };
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM side_panels_v1 WHERE run=?1 AND panel_id=?2 AND source=?3)",
        params![run, id, crate::surface::native::WORKSPACE_SCORE_SOURCE],
        |row| row.get(0),
    )?)
}

pub(crate) fn create(tx: &Transaction, run: &str, monitor: &Monitor) -> Result<Result<(), MonitorRefusal>> {
    if let Err(cause) = monitor.spec.validate() {
        return Ok(Err(MonitorRefusal::Invalid { cause }));
    }
    if watches_mounted_snapshot(tx, run, &monitor.spec)? {
        return Ok(Err(MonitorRefusal::Invalid { cause: SpecInvalid::SnapshotHasNoHeartbeat }));
    }
    if load(tx, run, &monitor.id)?.is_some() {
        return Ok(Err(MonitorRefusal::AlreadyExists));
    }
    let live: i64 = tx.query_row(
        "SELECT COUNT(*) FROM monitors_v1 WHERE run=?1 AND owner_role=?2",
        params![run, monitor.owner_role],
        |row| row.get(0),
    )?;
    if usize::try_from(live)? >= MONITORS_LIVE_PER_AGENT_MAX {
        return Ok(Err(MonitorRefusal::LimitReached { max: MONITORS_LIVE_PER_AGENT_MAX }));
    }
    let approval = if monitor.spec.source.needs_approval() { Approval::Pending } else { Approval::Approved };
    tx.execute(
        "INSERT INTO monitors_v1(run,id,owner_role,spec,state,approval,retention) VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![
            run,
            monitor.id,
            monitor.owner_role,
            serde_json::to_string(&monitor.spec)?,
            serde_json::to_string(&MonitorState::default())?,
            approval.as_str(),
            retention_str(monitor.spec.retention),
        ],
    )?;
    Ok(match approval {
        Approval::Approved => Ok(()),
        Approval::Pending => Err(MonitorRefusal::ProbeNeedsApproval { id: monitor.id.clone() }),
    })
}

/// Replace a monitor's spec after authorizing the caller.
/// - Identical specs are a strict no-op: stored state, approval, and probe pin stay untouched,
///   returning `Ok(())` for approved monitors and `ProbeNeedsApproval` for pending probes.
/// - Schedule, presentation, expiry, or retention edits keep evaluator state and delivery identity.
/// - Source or condition edits reset the evaluation baseline and recompute approval/probe pins.
pub(crate) fn update(
    tx: &Transaction,
    run: &str,
    actor: &str,
    manage_others: bool,
    id: &str,
    spec: &MonitorSpec,
) -> Result<Result<(), MonitorRefusal>> {
    update_with_cause(tx, run, actor, manage_others, id, spec, None)
}

/// Same as [`update`], recording `edit_cause` when a source or condition edit resets the baseline.
pub(crate) fn update_with_cause(
    tx: &Transaction,
    run: &str,
    actor: &str,
    manage_others: bool,
    id: &str,
    spec: &MonitorSpec,
    edit_cause: Option<i64>,
) -> Result<Result<(), MonitorRefusal>> {
    let Some(stored) = load(tx, run, id)? else { return Ok(Err(MonitorRefusal::NotFound)) };
    if stored.monitor.owner_role != actor && !manage_others {
        return Ok(Err(MonitorRefusal::NotOwner));
    }
    if let Err(cause) = spec.validate() {
        return Ok(Err(MonitorRefusal::Invalid { cause }));
    }
    if watches_mounted_snapshot(tx, run, spec)? {
        return Ok(Err(MonitorRefusal::Invalid { cause: SpecInvalid::SnapshotHasNoHeartbeat }));
    }
    if stored.monitor.spec.semantically_eq(spec) {
        return Ok(match stored.approval {
            Approval::Approved => Ok(()),
            Approval::Pending => Err(MonitorRefusal::ProbeNeedsApproval { id: id.to_owned() }),
        });
    }
    let keeps_approval = stored.approval == Approval::Approved && stored.monitor.spec.source == spec.source;
    let approval = if spec.source.needs_approval() && !keeps_approval { Approval::Pending } else { Approval::Approved };
    let next_state = if stored.monitor.spec.evaluation_basis_eq(spec) {
        stored.state
    } else {
        MonitorState {
            spec_revision: stored.state.spec_revision.saturating_add(1),
            edit_cause_seq: edit_cause.filter(|seq| *seq > 0),
            ..MonitorState::default()
        }
    };
    tx.execute(
        "UPDATE monitors_v1 SET spec=?3,state=?4,approval=?5,retention=?6 WHERE run=?1 AND id=?2",
        params![
            run,
            id,
            serde_json::to_string(spec)?,
            serde_json::to_string(&next_state)?,
            approval.as_str(),
            retention_str(spec.retention),
        ],
    )?;
    if !keeps_approval {
        tx.execute("DELETE FROM probe_pins_v1 WHERE run=?1 AND id=?2", params![run, id])?;
    }
    Ok(match approval {
        Approval::Approved => Ok(()),
        Approval::Pending => Err(MonitorRefusal::ProbeNeedsApproval { id: id.to_owned() }),
    })
}

pub(crate) fn delete(tx: &Transaction, run: &str, actor: &str, manage_others: bool, id: &str) -> Result<Result<(), MonitorRefusal>> {
    let Some(stored) = load(tx, run, id)? else { return Ok(Err(MonitorRefusal::NotFound)) };
    if stored.monitor.owner_role != actor && !manage_others {
        return Ok(Err(MonitorRefusal::NotOwner));
    }
    tx.execute(
        "UPDATE monitor_occurrences_v1 SET deleted=1 WHERE run=?1 AND monitor_id=?2",
        params![run, id],
    )?;
    remove(tx, run, id)?;
    Ok(Ok(()))
}

/// The journal's bound workspace root, or `None` when absent (e.g. schema-only unit test DBs).
pub(crate) fn bound_workspace(tx: &Transaction) -> Result<Option<PathBuf>> {
    let has_table: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='binding')",
        [],
        |row| row.get(0),
    )?;
    if !has_table {
        return Ok(None);
    }
    let target: Option<String> = tx
        .query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))
        .optional()?;
    Ok(target.filter(|path| !path.is_empty()).map(PathBuf::from))
}

/// The user's approval of a pending probe monitor; computes and persists its SHA-256 pin.
pub(crate) fn approve(tx: &Transaction, run: &str, id: &str) -> Result<Result<(), MonitorRefusal>> {
    let Some(stored) = load(tx, run, id)? else {
        return Ok(Err(MonitorRefusal::NotFound));
    };
    let pin = match &stored.monitor.spec.source {
        Source::Probe { command } => {
            let workspace = bound_workspace(tx)?;
            match super::probe_runner::compute_approval_pin(command, workspace.as_deref()) {
                Ok(pin) => Some(pin),
                Err(error) => {
                    return Ok(Err(MonitorRefusal::ProbeInvalid {
                        cause: error.code().to_owned(),
                    }));
                }
            }
        }
        _ => None,
    };
    let mut state = stored.state;
    state.probe_retry = None;
    tx.execute(
        "UPDATE monitors_v1 SET approval='approved', state=?3 WHERE run=?1 AND id=?2",
        params![run, id, serde_json::to_string(&state)?],
    )?;
    if let Some(pin) = pin {
        save_probe_pin(tx, run, id, &pin)?;
    }
    Ok(Ok(()))
}

/// Approve a probe monitor with an already-verified proposal pin (called by `probe::deliver`).
pub(crate) fn approve_pinned(
    tx: &Transaction,
    run: &str,
    id: &str,
    pin: &ProbeApprovalPin,
) -> Result<Result<(), MonitorRefusal>> {
    let Some(stored) = load(tx, run, id)? else {
        return Ok(Err(MonitorRefusal::NotFound));
    };
    let mut state = stored.state;
    state.probe_retry = None;
    tx.execute(
        "UPDATE monitors_v1 SET approval='approved', state=?3 WHERE run=?1 AND id=?2",
        params![run, id, serde_json::to_string(&state)?],
    )?;
    save_probe_pin(tx, run, id, pin)?;
    Ok(Ok(()))
}

pub(crate) fn load_probe_pin(tx: &Transaction, run: &str, id: &str) -> Result<Option<ProbeApprovalPin>> {
    tx.query_row(
        "SELECT command_sha256, script_path, script_sha256 FROM probe_pins_v1 WHERE run=?1 AND id=?2",
        params![run, id],
        |row| {
            Ok(ProbeApprovalPin {
                command_sha256: row.get(0)?,
                script_path: row.get(1)?,
                script_sha256: row.get(2)?,
            })
        },
    )
    .optional()
    .map_err(Into::into)
}

fn save_probe_pin(tx: &Transaction, run: &str, id: &str, pin: &ProbeApprovalPin) -> Result<()> {
    tx.execute(
        "INSERT OR REPLACE INTO probe_pins_v1(run,id,command_sha256,script_path,script_sha256)
         VALUES(?1,?2,?3,?4,?5)",
        params![run, id, pin.command_sha256, pin.script_path, pin.script_sha256],
    )?;
    Ok(())
}

pub(crate) fn list(tx: &Transaction, run: &str) -> Result<Vec<StoredMonitor>> {
    let mut statement = tx.prepare(
        "SELECT id,owner_role,spec,state,approval FROM monitors_v1 WHERE run=?1 ORDER BY owner_role,id",
    )?;
    let rows = statement.query_map([run], row_parts)?;
    rows.map(|row| decode(row?)).collect()
}

pub(crate) fn load(tx: &Transaction, run: &str, id: &str) -> Result<Option<StoredMonitor>> {
    tx.query_row(
        "SELECT id,owner_role,spec,state,approval FROM monitors_v1 WHERE run=?1 AND id=?2",
        params![run, id],
        row_parts,
    )
    .optional()?
    .map(decode)
    .transpose()
}

pub(crate) fn save_state(tx: &Transaction, run: &str, id: &str, state: &MonitorState) -> Result<()> {
    tx.execute(
        "UPDATE monitors_v1 SET state=?3 WHERE run=?1 AND id=?2",
        params![run, id, serde_json::to_string(state)?],
    )?;
    Ok(())
}

pub(crate) fn remove(tx: &Transaction, run: &str, id: &str) -> Result<()> {
    tx.execute("DELETE FROM probe_pins_v1 WHERE run=?1 AND id=?2", params![run, id])?;
    tx.execute("DELETE FROM monitors_v1 WHERE run=?1 AND id=?2", params![run, id])?;
    Ok(())
}

/// Run end: drop every run-scoped monitor and its probe pin; pinned ones stay. Returns the count removed.
pub(crate) fn clear_run_end(tx: &Transaction, run: &str) -> Result<usize> {
    tx.execute(
        "DELETE FROM probe_pins_v1 WHERE run=?1
         AND id IN (SELECT id FROM monitors_v1 WHERE run=?1 AND retention='run_scoped')",
        [run],
    )?;
    Ok(tx.execute("DELETE FROM monitors_v1 WHERE run=?1 AND retention='run_scoped'", [run])?)
}

/// Deterministic bounded occurrence identifier bound to `(run, owner_role, monitor_id, spec_revision)`.
pub(crate) fn next_occurrence_id(
    tx: &Transaction,
    run: &str,
    owner_role: &str,
    monitor_id: &str,
    spec_revision: u64,
) -> Result<String> {
    let existing: i64 = tx.query_row(
        "SELECT COUNT(*) FROM monitor_occurrences_v1 WHERE run=?1 AND monitor_id=?2",
        params![run, monitor_id],
        |row| row.get(0),
    )?;
    let ordinal = u64::try_from(existing).unwrap_or(u64::MAX).saturating_add(1);
    let mut hasher = Sha256::new();
    hasher.update(run.as_bytes());
    hasher.update([0]);
    hasher.update(owner_role.as_bytes());
    hasher.update([0]);
    hasher.update(monitor_id.as_bytes());
    let digest = format!("{:x}", hasher.finalize());
    Ok(format!("occ:{}-r{spec_revision}-{ordinal}", &digest[..16]))
}

/// Insert a fired occurrence and mark earlier non-superseded occurrences for the same monitor,
/// effective spec revision, and producer source as superseded.
pub(crate) fn record_occurrence(tx: &Transaction, run: &str, new: &NewOccurrence<'_>) -> Result<()> {
    let spec_revision = i64::try_from(new.spec_revision).unwrap_or(i64::MAX);
    let updated_at_ms = i64::try_from(new.observed_at_ms).unwrap_or(i64::MAX);
    let monitor_json = serde_json::to_string(new.monitor)?;
    let snapshot_json = serde_json::to_string(new.snapshot)?;
    let disposition_json = new
        .snapshot
        .producer_disposition
        .as_ref()
        .map(serde_json::to_string)
        .transpose()?;
    tx.execute(
        "UPDATE monitor_occurrences_v1 SET superseded=1
         WHERE run=?1 AND monitor_id=?2 AND spec_revision=?3 AND source_id=?4 AND superseded=0",
        params![run, new.monitor.id, spec_revision, new.source_id],
    )?;
    tx.execute(
        "INSERT INTO monitor_occurrences_v1(
            run, occurrence_id, monitor_id, owner_role, spec_revision, source_id, monitor_json,
            initial_monitor_fact_seq, initial_wake_seq, initial_snapshot,
            active_wake_seq, active_input_id, evidence_revision, current_revision_seq,
            current_evidence_digest, current_comparison_key, current_disposition, current_snapshot,
            resolution_delivered, superseded, deleted, updated_at_ms
         ) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,1,?13,?14,?15,?16,?17,0,0,0,?18)",
        params![
            run,
            new.occurrence_id,
            new.monitor.id,
            new.monitor.owner_role,
            spec_revision,
            new.source_id,
            monitor_json,
            new.monitor_fact_seq,
            new.wake_seq,
            snapshot_json,
            new.wake_seq,
            new.input_id,
            new.monitor_fact_seq,
            new.evidence_digest,
            new.comparison_key,
            disposition_json,
            snapshot_json,
            updated_at_ms,
        ],
    )?;
    let summary = OccurrenceSummary {
        occurrence_id: new.occurrence_id.to_owned(),
        monitor_fact_seq: new.monitor_fact_seq,
        evidence_revision: 1,
        producer_disposition: new.snapshot.producer_disposition.clone(),
        disposition_label: new.snapshot.disposition_label.clone(),
        source_evidence: new.snapshot.source_evidence.clone(),
        reason: new.snapshot.reason.clone(),
        admitted_evidence_revision: None,
        snapshot: new.snapshot.clone(),
    };
    sync_live_monitor_revision(tx, run, &new.monitor.id, new.spec_revision, &summary, None)?;
    Ok(())
}

/// Update an existing occurrence with a newer valid evidence revision while preserving its
/// immutable initial and admitted snapshots.
#[allow(clippy::too_many_arguments)]
pub(crate) fn update_occurrence_revision(
    tx: &Transaction,
    run: &str,
    occ: &MonitorOccurrence,
    next_revision: u64,
    revision_seq: i64,
    active_wake_seq: i64,
    active_input_id: &str,
    evidence_digest: &str,
    comparison_key: &str,
    snapshot: &Observation,
    resolution_delivered: bool,
    observed_at_ms: u64,
    sync_decision: bool,
) -> Result<()> {
    let disposition_json = snapshot
        .producer_disposition
        .as_ref()
        .map(serde_json::to_string)
        .transpose()?;
    let snapshot_json = serde_json::to_string(snapshot)?;
    tx.execute(
        "UPDATE monitor_occurrences_v1
         SET active_wake_seq=?3, active_input_id=?4, evidence_revision=?5, current_revision_seq=?6,
             current_evidence_digest=?7, current_comparison_key=?8, current_disposition=?9,
             current_snapshot=?10, resolution_delivered=?11, updated_at_ms=?12
         WHERE run=?1 AND occurrence_id=?2",
        params![
            run,
            occ.occurrence_id,
            active_wake_seq,
            active_input_id,
            i64::try_from(next_revision).unwrap_or(i64::MAX),
            revision_seq,
            evidence_digest,
            comparison_key,
            disposition_json,
            snapshot_json,
            i64::from(resolution_delivered),
            i64::try_from(observed_at_ms).unwrap_or(i64::MAX),
        ],
    )?;
    let summary = OccurrenceSummary {
        occurrence_id: occ.occurrence_id.clone(),
        monitor_fact_seq: occ.initial_monitor_fact_seq,
        evidence_revision: next_revision,
        producer_disposition: snapshot.producer_disposition.clone(),
        disposition_label: snapshot.disposition_label.clone(),
        source_evidence: snapshot.source_evidence.clone(),
        reason: snapshot.reason.clone(),
        admitted_evidence_revision: occ.admitted_evidence_revision,
        snapshot: snapshot.clone(),
    };
    let decision = sync_decision.then_some((snapshot.digest.as_str(), comparison_key));
    sync_live_monitor_revision(tx, run, &occ.monitor_id, occ.spec_revision, &summary, decision)?;
    Ok(())
}

/// Pin the occurrence's evidence snapshot when its queued wake input is first admitted to a turn.
pub(crate) fn mark_occurrence_admitted(tx: &Transaction, run: &str, input_id: &str) -> Result<()> {
    let matched: Option<(String, i64, i64)> = tx
        .query_row(
            "SELECT monitor_id, spec_revision, evidence_revision
             FROM monitor_occurrences_v1
             WHERE run=?1 AND active_input_id=?2 AND admitted_evidence_revision IS NULL",
            params![run, input_id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let Some((monitor_id, spec_revision, revision)) = matched else {
        return Ok(());
    };
    tx.execute(
        "UPDATE monitor_occurrences_v1
         SET admitted_input_id=?2,
             admitted_evidence_revision=evidence_revision,
             admitted_snapshot=current_snapshot
         WHERE run=?1 AND active_input_id=?2 AND admitted_evidence_revision IS NULL",
        params![run, input_id],
    )?;
    let spec_rev = u64::try_from(spec_revision).unwrap_or(0);
    let rev = u64::try_from(revision).unwrap_or(1);
    if let Some(mut stored) = load(tx, run, &monitor_id)?
        && stored.state.spec_revision == spec_rev
        && let Some(summary) = stored.state.latest_occurrence.as_mut()
    {
        summary.admitted_evidence_revision = Some(rev);
        save_state(tx, run, &monitor_id, &stored.state)?;
    }
    Ok(())
}

/// Mark occurrences whose active wake input matches any superseded input id as superseded.
pub(crate) fn mark_occurrences_superseded_by_inputs(tx: &Transaction, run: &str, input_ids: &[String]) -> Result<()> {
    for input_id in input_ids {
        tx.execute(
            "UPDATE monitor_occurrences_v1 SET superseded=1 WHERE run=?1 AND active_input_id=?2",
            params![run, input_id],
        )?;
    }
    Ok(())
}

fn sync_live_monitor_revision(
    tx: &Transaction,
    run: &str,
    monitor_id: &str,
    spec_revision: u64,
    summary: &OccurrenceSummary,
    decision: Option<(&str, &str)>,
) -> Result<()> {
    let Some(mut stored) = load(tx, run, monitor_id)? else {
        return Ok(());
    };
    if stored.state.spec_revision != spec_revision {
        return Ok(());
    }
    if let Some((digest, comparison_key)) = decision {
        stored.state.last_fired_digest = Some(digest.to_owned());
        stored.state.last_fired_comparison_key = Some(comparison_key.to_owned());
    }
    stored.state.latest_occurrence = Some(summary.clone());
    save_state(tx, run, monitor_id, &stored.state)
}

const OCCURRENCE_SELECT: &str = "
    SELECT occurrence_id, monitor_id, owner_role, spec_revision, source_id, monitor_json,
           initial_monitor_fact_seq, initial_wake_seq, initial_snapshot,
           admitted_input_id, admitted_evidence_revision, admitted_snapshot,
           active_wake_seq, active_input_id, evidence_revision, current_revision_seq,
           current_evidence_digest, current_comparison_key, current_disposition, current_snapshot,
           resolution_delivered, superseded, deleted, updated_at_ms
    FROM monitor_occurrences_v1";

pub(crate) fn list_active_occurrences(tx: &Transaction, run: &str) -> Result<Vec<MonitorOccurrence>> {
    let limit = i64::try_from(PENDING_GLOBAL_MAX).unwrap_or(i64::MAX);
    let mut statement = tx.prepare(&format!(
        "{OCCURRENCE_SELECT}
         WHERE run=?1 AND deleted=0 AND superseded=0
         ORDER BY initial_monitor_fact_seq ASC
         LIMIT ?2"
    ))?;
    let rows = statement.query_map(params![run, limit], decode_occurrence_row)?;
    rows.collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .collect()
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

type RowParts = (String, String, String, String, String);

fn row_parts(row: &rusqlite::Row<'_>) -> rusqlite::Result<RowParts> {
    Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?))
}

fn decode((id, owner_role, spec, state, approval): RowParts) -> Result<StoredMonitor> {
    let spec = serde_json::from_str(&spec).with_context(|| format!("monitor_spec_corrupt id={id}"))?;
    let state = serde_json::from_str(&state).with_context(|| format!("monitor_state_corrupt id={id}"))?;
    Ok(StoredMonitor { monitor: Monitor { id, owner_role, spec }, state, approval: Approval::parse(&approval)? })
}
