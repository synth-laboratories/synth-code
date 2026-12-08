//! The `agent.profile.applied {version, by}` fact: recorded once, by the first turn that runs
//! under a version a turn boundary applied (a staged change, never the seed).
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde_json::{Value, json};

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

pub(crate) const AGENT_PROFILE_APPLIED: &str = "agent.profile.applied";

/// After `turn` recorded its version: if that version was applied at this boundary, journal it.
/// Exactly once per version: a replayed turn, or a later turn under the same version, records
/// nothing. Returns the fact's seq when one was recorded.
pub(crate) fn record(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<i64>> {
    let Some(version) = super::store::version_for_turn(tx, run, turn)? else { return Ok(None) };
    let Some((actor, change)) = tx
        .query_row(
            "SELECT actor,change FROM agent_profile_versions WHERE run=? AND version=?",
            params![run, version],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?
    else {
        return Ok(None);
    };
    let change: Value = serde_json::from_str(&change)?;
    if change.get("op").and_then(Value::as_str) == Some("seed") {
        return Ok(None);
    }
    let recorded: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.version')=?)",
        params![run, AGENT_PROFILE_APPLIED, version],
        |row| row.get(0),
    )?;
    if recorded {
        return Ok(None);
    }
    let cause: i64 = tx.query_row("SELECT COALESCE(max(seq),0) FROM events WHERE run=?", [run], |row| row.get(0))?;
    let by: Value = serde_json::from_str(&actor)?;
    Ok(Some(append_explicit(
        tx,
        run,
        AGENT_PROFILE_APPLIED,
        cause,
        json!({"version": version, "by": by, "change": change, "turn": turn}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(turn),
            subject: SubjectId::Turn(turn),
            turn: Some(turn),
            kind_version: 1,
        },
    )?))
}
