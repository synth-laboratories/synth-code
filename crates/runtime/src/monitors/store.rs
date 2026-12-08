//! The `monitors_v1` journal table: durable monitors with their evaluator state.
//!
//! Rows survive restarts; [`clear_run_end`] removes run-scoped rows when a run ends.
//! A probe source is stored `pending` and never evaluated until [`approve`] runs.
use super::evaluate::MonitorState;
use super::model::{Monitor, MonitorSpec, Retention, SpecInvalid};
use anyhow::{Context, Result};
use engine_core::limits::MONITORS_LIVE_PER_AGENT_MAX;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;

/// Migration step `monitors_v1` (append-only; applied idempotently on every open).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS monitors_v1(
    run TEXT NOT NULL, id TEXT NOT NULL, owner_role TEXT NOT NULL,
    spec TEXT NOT NULL, state TEXT NOT NULL, approval TEXT NOT NULL,
    retention TEXT NOT NULL, PRIMARY KEY(run,id));";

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
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct StoredMonitor {
    pub(crate) monitor: Monitor,
    pub(crate) state: MonitorState,
    pub(crate) approval: Approval,
}

pub(crate) fn create(tx: &Transaction, run: &str, monitor: &Monitor) -> Result<Result<(), MonitorRefusal>> {
    if let Err(cause) = monitor.spec.validate() {
        return Ok(Err(MonitorRefusal::Invalid { cause }));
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

/// Replace a monitor's spec. Its evaluator state resets; a new probe source needs approval again.
/// `manage_others`: the caller's `manage_monitors` grant; without it only the owner may change it.
pub(crate) fn update(
    tx: &Transaction,
    run: &str,
    actor: &str,
    manage_others: bool,
    id: &str,
    spec: &MonitorSpec,
) -> Result<Result<(), MonitorRefusal>> {
    if let Err(cause) = spec.validate() {
        return Ok(Err(MonitorRefusal::Invalid { cause }));
    }
    let Some(stored) = load(tx, run, id)? else { return Ok(Err(MonitorRefusal::NotFound)) };
    if stored.monitor.owner_role != actor && !manage_others {
        return Ok(Err(MonitorRefusal::NotOwner));
    }
    let keeps_approval = stored.approval == Approval::Approved && stored.monitor.spec.source == spec.source;
    let approval = if spec.source.needs_approval() && !keeps_approval { Approval::Pending } else { Approval::Approved };
    tx.execute(
        "UPDATE monitors_v1 SET spec=?3,state=?4,approval=?5,retention=?6 WHERE run=?1 AND id=?2",
        params![
            run,
            id,
            serde_json::to_string(spec)?,
            serde_json::to_string(&MonitorState::default())?,
            approval.as_str(),
            retention_str(spec.retention),
        ],
    )?;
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
    remove(tx, run, id)?;
    Ok(Ok(()))
}

/// The user's approval of a pending probe monitor.
pub(crate) fn approve(tx: &Transaction, run: &str, id: &str) -> Result<Result<(), MonitorRefusal>> {
    let changed = tx.execute("UPDATE monitors_v1 SET approval='approved' WHERE run=?1 AND id=?2", params![run, id])?;
    Ok(if changed == 0 { Err(MonitorRefusal::NotFound) } else { Ok(()) })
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
    tx.execute("DELETE FROM monitors_v1 WHERE run=?1 AND id=?2", params![run, id])?;
    Ok(())
}

/// Run end: drop every run-scoped monitor; pinned ones stay. Returns the count removed.
pub(crate) fn clear_run_end(tx: &Transaction, run: &str) -> Result<usize> {
    Ok(tx.execute("DELETE FROM monitors_v1 WHERE run=?1 AND retention='run_scoped'", [run])?)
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
