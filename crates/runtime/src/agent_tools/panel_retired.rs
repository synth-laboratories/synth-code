//! A closed panel's registration, kept so an undo that brings the panel back restores it
//! exactly (09B): the `side_panels_v1` row (name source, kind, bindings) and the panel's
//! monitors as they were. Without it a reopen showed ids instead of names and dropped the
//! panel from the count. Closing still ends the monitors (each with `monitor.removed`); the
//! reopen re-creates them with the same identity (spec revision, pause, state), so an owner
//! control bound before the close still matches, and journals the panel's `panel.updated
//! {op:"mounted", restored:true}` with the call that mounted it: the shape every client reads.

use anyhow::Result;
use engine_core::view_state::Mount;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::monitors::model::Monitor;
use crate::monitors::store;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS side_panels_retired_v1(
    run TEXT NOT NULL, panel_id TEXT NOT NULL, owner_role TEXT NOT NULL, source TEXT NOT NULL,
    view_spec TEXT NOT NULL, stalled_at_seq INTEGER, monitors TEXT NOT NULL,
    PRIMARY KEY(run,panel_id))";

/// One archived panel monitor; rows written before identities were kept hold the bare monitor.
#[derive(Deserialize, Serialize)]
#[serde(untagged)]
enum Kept {
    Exact { monitor: Monitor, incarnation: store::Incarnation },
    Bare(Monitor),
}

/// Keep panel `id`'s registration and monitors before the close deletes them.
pub(super) fn archive(tx: &Transaction<'_>, run: &str, id: &str, monitor_ids: &[String]) -> Result<()> {
    tx.execute_batch(SCHEMA)?;
    let mut monitors = Vec::new();
    for monitor in monitor_ids {
        if let Some(stored) = store::load(tx, run, monitor)? {
            monitors.push(match store::incarnation(tx, run, monitor)? {
                Some(incarnation) => Kept::Exact { monitor: stored.monitor, incarnation },
                None => Kept::Bare(stored.monitor),
            });
        }
    }
    tx.execute(
        "INSERT OR REPLACE INTO side_panels_retired_v1
         SELECT run,panel_id,owner_role,source,view_spec,stalled_at_seq,?3 FROM side_panels_v1
         WHERE run=?1 AND panel_id=?2",
        params![run, id, serde_json::to_string(&monitors)?],
    )?;
    Ok(())
}

/// Restore each closed panel that `mounts` shows again with its exact source and view.
pub(crate) fn restore_reattached(tx: &Transaction<'_>, run: &str, mounts: &[Mount]) -> Result<()> {
    tx.execute_batch(SCHEMA)?;
    let retired: Vec<(String, String, String, String, String)> = tx
        .prepare(
            "SELECT panel_id,owner_role,source,json_extract(view_spec,'$.view'),monitors
             FROM side_panels_retired_v1 r WHERE run=?1
               AND NOT EXISTS(SELECT 1 FROM side_panels_v1 p WHERE p.run=r.run AND p.panel_id=r.panel_id)
             ORDER BY panel_id",
        )?
        .query_map([run], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?)))?
        .collect::<rusqlite::Result<_>>()?;
    for (id, owner, source, view, monitors) in retired {
        let Some(mount) = mounts.iter().find(|mount| {
            mount.id.as_str() == id && mount.source_id.as_str() == source && mount.view_id.as_str() == view
        }) else {
            continue;
        };
        tx.execute(
            "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec,stalled_at_seq)
             SELECT run,panel_id,owner_role,source,view_spec,stalled_at_seq FROM side_panels_retired_v1
             WHERE run=?1 AND panel_id=?2",
            params![run, id],
        )?;
        tx.execute("DELETE FROM side_panels_retired_v1 WHERE run=?1 AND panel_id=?2", params![run, id])?;
        let mut restored = Vec::new();
        for kept in serde_json::from_str::<Vec<Kept>>(&monitors)? {
            let (monitor, incarnation) = match kept {
                Kept::Exact { monitor, incarnation } => (monitor, Some(incarnation)),
                Kept::Bare(monitor) => (monitor, None),
            };
            if store::create(tx, run, &monitor)?.is_ok() {
                if let Some(incarnation) = &incarnation {
                    store::reinstate(tx, run, &monitor.id, incarnation)?;
                }
                restored.push(monitor.id);
            }
        }
        super::arm_ended(tx, run, &owner, &id, &mount.source_id)?;
        journal_restored(tx, run, &id, &source, &restored)?;
    }
    Ok(())
}

/// The restored panel's `panel.updated`, in the mount shape clients already read. A panel no
/// agent call ever mounted has no truthful `call`, so nothing is journaled for it.
fn journal_restored(tx: &Transaction<'_>, run: &str, id: &str, source: &str, monitors: &[String]) -> Result<()> {
    let call: Option<String> = tx
        .query_row(
            "SELECT json_extract(payload,'$.call') FROM events WHERE run=?1 AND kind='panel.updated'
               AND json_extract(payload,'$.panel_id')=?2 AND json_extract(payload,'$.op')<>'retired'
               AND json_extract(payload,'$.call') IS NOT NULL ORDER BY seq DESC LIMIT 1",
            params![run, id], |row| row.get(0),
        )
        .optional()?;
    let Some(call) = call else { return Ok(()) };
    let (spec, stalled): (String, bool) = tx.query_row(
        "SELECT view_spec,stalled_at_seq IS NOT NULL FROM side_panels_v1 WHERE run=?1 AND panel_id=?2",
        params![run, id], |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let spec: super::ViewSpec = serde_json::from_str(&spec)?;
    let cause: i64 = tx
        .query_row("SELECT max(seq) FROM events WHERE run=?1", [run], |row| row.get(0))
        .optional()?
        .unwrap_or(1);
    crate::journal::append_explicit(
        tx, run, "panel.updated", cause,
        json!({"op": "mounted", "restored": true, "panel_id": id, "source": source, "view_spec": spec,
               "monitors": monitors, "stalled": stalled, "call": call, "actor": "owner"}),
        FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("panel_reopened"),
            subject: SubjectId::Source(source), turn: None, kind_version: 1,
        },
    )?;
    Ok(())
}
