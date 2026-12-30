//! Durable owner lifecycle fences for an exact monitor incarnation and spec.

use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use super::model::Every;
use super::store::{self, MonitorRefusal, StoredMonitor};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct MonitorControlIdentity {
    pub(crate) monitor_id: String,
    pub(crate) owner_role: String,
    pub(crate) spec_revision: u64,
    pub(crate) spec_sha256: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum MonitorControlPhase {
    Active,
    Paused,
    Removed,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct MonitorControlReceipt {
    pub(crate) changed: bool,
    pub(crate) phase: MonitorControlPhase,
    pub(crate) next_eligible_at_ms: Option<u64>,
    pub(crate) seq: Option<i64>,
}

#[derive(Clone, Copy, Debug, Default)]
pub(super) struct ControlState {
    revision: u64,
    born_after_seq: i64,
    pub(super) paused: bool,
    pub(super) next_eligible_at_ms: Option<u64>,
}

pub(super) fn state(db: &Connection, run: &str, id: &str) -> Result<ControlState> {
    Ok(db.query_row(
        "SELECT spec_revision,born_after_seq,paused,next_eligible_at_ms
         FROM monitor_control_v1 WHERE run=?1 AND id=?2",
        params![run, id], |row| Ok(ControlState {
            revision: row.get(0)?,
            born_after_seq: row.get(1)?,
            paused: row.get(2)?,
            next_eligible_at_ms: row.get(3)?,
        }),
    ).optional()?.unwrap_or_default())
}

/// What a list shows of a monitor beside its spec and its evaluation.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Standing {
    pub(crate) paused: bool,
    /// The journal event after which it was made; 0 for one older than that record.
    pub(crate) born_after_seq: i64,
}

pub(crate) fn standing(db: &Connection, run: &str, id: &str) -> Result<Standing> {
    let state = state(db, run, id)?;
    Ok(Standing { paused: state.paused, born_after_seq: state.born_after_seq })
}

fn insert(tx: &Transaction, run: &str, id: &str, state: ControlState) -> Result<()> {
    tx.execute(
        "INSERT INTO monitor_control_v1(run,id,born_after_seq,paused,next_eligible_at_ms)
         VALUES(?1,?2,?3,?4,?5)",
        params![run, id, state.born_after_seq, state.paused, state.next_eligible_at_ms],
    )?;
    Ok(())
}

pub(super) fn initialize(tx: &Transaction, run: &str, id: &str) -> Result<()> {
    let has_events: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='events' AND type='table')",
        [], |row| row.get(0),
    )?;
    let born_after_seq = if has_events { latest_seq(tx, run)? } else { 0 };
    insert(tx, run, id, ControlState { born_after_seq, ..ControlState::default() })
}

pub(super) fn spec_changed(tx: &Transaction, run: &str, id: &str) -> Result<()> {
    let previous = state(tx, run, id)?;
    tx.execute("DELETE FROM monitor_control_v1 WHERE run=?1 AND id=?2", params![run, id])?;
    insert(tx, run, id, previous)
}

/// Read the identity from the current journal snapshot. The writer initializes
/// legacy incarnations during schema setup.
pub(crate) fn control_identity(db: &Connection, run: &str, id: &str) -> Result<Option<MonitorControlIdentity>> {
    let Some(stored) = store::load(db, run, id)? else { return Ok(None) };
    let state = state(db, run, id)?;
    if state.revision == 0 {
        return Ok(None);
    }
    Ok(Some(identity(&stored, state)?))
}

fn identity(stored: &StoredMonitor, state: ControlState) -> Result<MonitorControlIdentity> {
    Ok(MonitorControlIdentity {
        monitor_id: stored.monitor.id.clone(),
        owner_role: stored.monitor.owner_role.clone(),
        spec_revision: state.revision,
        spec_sha256: format!("{:x}", Sha256::digest(serde_json::to_vec(&stored.monitor.spec)?)),
    })
}

/// Apply the authorized owner operation to the exact bound monitor.
pub(crate) fn set_paused(
    tx: &Transaction, run: &str, expected: &MonitorControlIdentity, paused: bool, observed_at_ms: u64,
) -> Result<Result<MonitorControlReceipt, MonitorRefusal>> {
    let current = match corroborate(tx, run, expected)? {
        Ok(current) => current,
        Err(refusal) => return Ok(Err(refusal)),
    };
    let (stored, state) = current;
    if super::evaluate::expired(&stored.monitor, &stored.state, observed_at_ms) {
        return Ok(Err(MonitorRefusal::NotFound));
    }
    let phase = if paused { MonitorControlPhase::Paused } else { MonitorControlPhase::Active };
    if state.paused == paused {
        return Ok(Ok(MonitorControlReceipt {
            changed: false, phase, next_eligible_at_ms: state.next_eligible_at_ms, seq: None,
        }));
    }
    let next_eligible_at_ms = if paused {
        fence_deliveries(tx, run, expected, state)?;
        None
    } else {
        let delay = match stored.monitor.spec.every {
            Every::OnCommit => 1,
            Every::Interval { ms } => ms,
        };
        Some(observed_at_ms.checked_add(delay).filter(|at| i64::try_from(*at).is_ok())
            .ok_or_else(|| anyhow::anyhow!("monitor_resume_time_out_of_range"))?)
    };
    ensure!(tx.execute(
        "UPDATE monitor_control_v1 SET paused=?3,next_eligible_at_ms=?4
         WHERE run=?1 AND id=?2 AND spec_revision=?5",
        params![run, expected.monitor_id, paused, next_eligible_at_ms, expected.spec_revision],
    )? == 1, "monitor_control_revision_changed");
    finish(tx, run, expected, phase, observed_at_ms, next_eligible_at_ms)
}

/// Remove the exact bound monitor after fencing its pending deliveries.
pub(crate) fn remove_controlled(
    tx: &Transaction, run: &str, expected: &MonitorControlIdentity, observed_at_ms: u64,
) -> Result<Result<MonitorControlReceipt, MonitorRefusal>> {
    let (_, state) = match corroborate(tx, run, expected)? {
        Ok(current) => current,
        Err(refusal) => return Ok(Err(refusal)),
    };
    fence_deliveries(tx, run, expected, state)?;
    match store::delete(tx, run, &expected.owner_role, false, &expected.monitor_id)? {
        Ok(()) => finish(tx, run, expected, MonitorControlPhase::Removed, observed_at_ms, None),
        Err(refusal) => Ok(Err(refusal)),
    }
}

fn corroborate(
    tx: &Transaction, run: &str, expected: &MonitorControlIdentity,
) -> Result<Result<(StoredMonitor, ControlState), MonitorRefusal>> {
    let Some(stored) = store::load(tx, run, &expected.monitor_id)? else {
        return Ok(Err(MonitorRefusal::NotFound));
    };
    let state = state(tx, run, &expected.monitor_id)?;
    if state.revision == 0 || identity(&stored, state)? != *expected {
        return Ok(Err(MonitorRefusal::ControlIdentityChanged));
    }
    Ok(Ok((stored, state)))
}

/// Close the monitor's queued deliveries in the same writer transaction as the lifecycle change.
/// Owner rule (09B qsa39): Pause and Remove always take effect. A wake turn already admitted
/// cannot be withdrawn, so it finishes on its own; it never blocks the control. (It used to
/// refuse `monitor_control_in_flight` until that turn finished, which an owner saw as
/// `Remove refused · change pending` across whole turns.)
fn fence_deliveries(tx: &Transaction, run: &str, expected: &MonitorControlIdentity, state: ControlState) -> Result<()> {
    let mut statement = tx.prepare(
        "SELECT q.id FROM input_queue q JOIN events wake
           ON wake.run=q.run AND wake.seq=q.message_seq AND wake.kind='wake.fired'
         WHERE q.run=?1 AND q.target=?2 AND wake.seq>?4 AND q.status=?5 AND (
           (json_extract(wake.payload,'$.key')='monitor:'||?3
             AND json_extract(wake.payload,'$.trigger.monitor.monitor.id')=?3
             AND json_extract(wake.payload,'$.trigger.monitor.monitor.owner_role')=?2)
           OR (json_extract(wake.payload,'$.key')='probe_failed:'||?3
             AND json_extract(wake.payload,'$.trigger.signal.kind')='monitor.probe.refused')
           OR (json_extract(wake.payload,'$.key')='probe_quarantined:'||?3
             AND json_extract(wake.payload,'$.trigger.signal.kind')='monitor.probe.quarantined'))",
    )?;
    let queued = statement.query_map(
        params![
            run, expected.owner_role, expected.monitor_id, state.born_after_seq,
            engine_core::lifecycle::Input::Queued.phase(),
        ],
        |row| row.get::<_, String>(0),
    )?.collect::<rusqlite::Result<Vec<_>>>()?;
    let mut superseded = Vec::new();
    for input in queued {
        if crate::input_queue::supersede_input(tx, run, &input)? {
            superseded.push(input);
        }
    }
    store::mark_occurrences_superseded_by_inputs(tx, run, &superseded)?;
    tx.execute(
        "UPDATE monitor_occurrences_v1 SET superseded=1
         WHERE run=?1 AND monitor_id=?2 AND owner_role=?3 AND initial_wake_seq>?4 AND deleted=0",
        params![run, expected.monitor_id, expected.owner_role, state.born_after_seq],
    )?;
    Ok(())
}

fn latest_seq(tx: &Transaction, run: &str) -> Result<i64> {
    Ok(tx.query_row("SELECT coalesce(max(seq),0) FROM events WHERE run=?1", [run], |row| row.get(0))?)
}

fn finish(
    tx: &Transaction, run: &str, expected: &MonitorControlIdentity, phase: MonitorControlPhase,
    observed_at_ms: u64, next_eligible_at_ms: Option<u64>,
) -> Result<Result<MonitorControlReceipt, MonitorRefusal>> {
    let kind = match phase {
        MonitorControlPhase::Active => "monitor.resumed",
        MonitorControlPhase::Paused => "monitor.paused",
        MonitorControlPhase::Removed => "monitor.removed",
    };
    let seq = crate::journal::append_explicit(
        tx, run, kind, latest_seq(tx, run)?,
        json!({"identity":expected, "observed_at_ms":observed_at_ms,
               "next_eligible_at_ms":next_eligible_at_ms, "actor":"owner"}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("monitor_owner_control"),
            subject: SubjectId::Config(&expected.monitor_id),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(Ok(MonitorControlReceipt { changed: true, phase, next_eligible_at_ms, seq: Some(seq) }))
}

pub(super) fn first_observation_after_resume(tx: &Transaction, run: &str, id: &str) -> Result<()> {
    tx.execute(
        "UPDATE monitor_control_v1 SET next_eligible_at_ms=NULL WHERE run=?1 AND id=?2 AND paused=0",
        params![run, id],
    )?;
    Ok(())
}

/// Retire a panel's monitor when its panel leaves the layout (09B): delete it as
/// [`store::delete`] does and journal `monitor.removed {identity, actor:"runtime",
/// reason:"panel_closed", panel_id}`, so a close and reopen never drops a monitor silently.
pub(crate) fn retire_for_panel(
    tx: &Transaction, run: &str, owner: &str, id: &str, panel_id: &str,
) -> Result<Result<(), MonitorRefusal>> {
    let identity = control_identity(tx, run, id)?;
    let deleted = store::delete(tx, run, owner, false, id)?;
    if deleted.is_ok() {
        crate::journal::append_explicit(
            tx, run, "monitor.removed", latest_seq(tx, run)?,
            json!({"identity": identity, "monitor_id": id, "actor": "runtime",
                   "reason": "panel_closed", "panel_id": panel_id}),
            FactMetadata {
                actor: ActorRef::Engine, cause: CauseRef::System("panel_closed"),
                subject: SubjectId::Config(id), turn: None, kind_version: 1,
            },
        )?;
    }
    Ok(deleted)
}

/// One monitor incarnation as a closed panel left it (09B): the control row and evaluator state,
/// so a reopen re-creates the same identity and an owner control bound to it still matches.
#[derive(Clone, Debug, Deserialize, Serialize)]
pub(crate) struct Incarnation {
    spec_revision: u64,
    born_after_seq: i64,
    paused: bool,
    next_eligible_at_ms: Option<u64>,
    state: String,
}

pub(crate) fn incarnation(db: &Connection, run: &str, id: &str) -> Result<Option<Incarnation>> {
    Ok(db.query_row(
        "SELECT c.spec_revision,c.born_after_seq,c.paused,c.next_eligible_at_ms,m.state
         FROM monitor_control_v1 c JOIN monitors_v1 m USING(run,id) WHERE c.run=?1 AND c.id=?2",
        params![run, id], |row| Ok(Incarnation {
            spec_revision: row.get(0)?, born_after_seq: row.get(1)?, paused: row.get(2)?,
            next_eligible_at_ms: row.get(3)?, state: row.get(4)?,
        }),
    ).optional()?)
}

/// Give a re-created monitor its archived incarnation back: same spec revision, pause and state.
pub(crate) fn reinstate(tx: &Transaction, run: &str, id: &str, kept: &Incarnation) -> Result<()> {
    tx.execute("DELETE FROM monitor_control_v1 WHERE run=?1 AND id=?2", params![run, id])?;
    tx.execute(
        "INSERT INTO monitor_control_v1(spec_revision,run,id,born_after_seq,paused,next_eligible_at_ms)
         VALUES(?1,?2,?3,?4,?5,?6)",
        params![kept.spec_revision, run, id, kept.born_after_seq, kept.paused, kept.next_eligible_at_ms],
    )?;
    tx.execute("UPDATE monitors_v1 SET state=?3 WHERE run=?1 AND id=?2", params![run, id, kept.state])?;
    Ok(())
}
