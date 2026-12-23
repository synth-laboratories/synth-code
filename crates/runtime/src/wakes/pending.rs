//! The wakes a pass has to look at, read one at a time so one that cannot be read stands alone.
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};

use super::{Condition, WakeState};
use crate::set_aside::{self, RowKind};

/// What names a wake: its session, its agent and the agent's own key for it.
pub(super) struct Key {
    pub(super) run: String,
    pub(super) role: String,
    pub(super) key: String,
    id: String,
}

impl Key {
    pub(super) fn row(&self, kind: RowKind) -> set_aside::Row<'_> {
        set_aside::Row::new(kind, &self.run, &self.id)
    }
}

pub(super) struct Row {
    pub(super) run: String,
    pub(super) role: String,
    pub(super) key: String,
    pub(super) condition: Condition,
    pub(super) state: WakeState,
    pub(super) after_seq: i64,
    pub(super) due_ms: Option<i64>,
}

/// Every wake that is live or armed.
pub(super) fn keys(tx: &Transaction<'_>) -> Result<Vec<Key>> {
    in_states(tx, WakeState::Live, WakeState::Armed)
}

pub(super) fn fired(tx: &Transaction<'_>) -> Result<Vec<Key>> {
    in_states(tx, WakeState::Fired, WakeState::Fired)
}

fn in_states(tx: &Transaction<'_>, one: WakeState, other: WakeState) -> Result<Vec<Key>> {
    Ok(tx
        .prepare("SELECT run,role,key FROM wakes WHERE state IN (?1,?2) ORDER BY run,role,key")?
        .query_map(params![one.as_str(), other.as_str()], |row| {
            let (run, role, key): (String, String, String) = (row.get(0)?, row.get(1)?, row.get(2)?);
            Ok(Key { id: format!("{role}/{key}"), run, role, key })
        })?
        .collect::<rusqlite::Result<_>>()?)
}

/// The wake at `key`, or `None` once an earlier wake of this pass settled it.
pub(super) fn load(tx: &Transaction<'_>, key: &Key) -> Result<Option<Row>> {
    let stored: Option<(String, String, i64, Option<i64>)> = tx
        .query_row(
            "SELECT condition,state,after_seq,due_ms FROM wakes WHERE run=?1 AND role=?2 AND key=?3",
            params![key.run, key.role, key.key],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )
        .optional()?;
    let Some((condition, state, after_seq, due_ms)) = stored else { return Ok(None) };
    let state = if state == WakeState::Armed.as_str() {
        WakeState::Armed
    } else if state == WakeState::Live.as_str() {
        WakeState::Live
    } else {
        return Ok(None);
    };
    Ok(Some(Row {
        run: key.run.clone(),
        role: key.role.clone(),
        key: key.key.clone(),
        condition: Condition::decode(&condition)?,
        state,
        after_seq,
        due_ms,
    }))
}
