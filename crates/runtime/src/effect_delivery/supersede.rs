//! A replaced proposal and a stale approval (07B).
//!
//! A proposal is replaced when a later `effect.proposed` writes the same file from the same
//! base (`before`) while it is still pending: both cannot apply. The replacing proposal settles
//! it at once as `effect.superseded {replaced_by, actor:"runtime"}` (no owner close needed: the
//! terminal closes a replaced card locally and sends nothing), and Core's pending call reads
//! `{"status":"superseded","replaced_by":…}`, never the owner's denial. A deny that races in
//! later writes nothing and replies with `replaced_by`. An approval the
//! runtime refuses because its proposal changed or was replaced is journaled once as
//! `effect.approval.refused`; the refusal returned to the caller is unchanged.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::json;

use std::cell::RefCell;

use engine_core::lifecycle::{Effect, EffectPhase};

use super::store::FileEffect;
use crate::files::Action;
use crate::step_wake::{StepVerdict, WakeTurn};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

pub(crate) const APPROVAL_REFUSED: &str = "effect.approval.refused";

/// The newest proposal that replaced effect `id`: same target, same base, proposed later.
pub(crate) fn replaced_by(tx: &Transaction, run: &str, id: &str) -> Result<Option<String>> {
    Ok(tx.query_row(
        "SELECT json_extract(n.payload,'$.effect') FROM events o JOIN events n
           ON n.run=o.run AND n.kind='effect.proposed' AND n.seq>o.seq
          AND json_extract(n.payload,'$.target')=json_extract(o.payload,'$.target')
          AND json_extract(n.payload,'$.before') IS json_extract(o.payload,'$.before')
          AND json_extract(n.payload,'$.effect')<>?2
         WHERE o.run=?1 AND o.kind='effect.proposed' AND json_extract(o.payload,'$.effect')=?2
         ORDER BY n.seq DESC LIMIT 1",
        params![run, id],
        |row| row.get(0),
    ).optional()?)
}

thread_local! {
    /// Parked turns whose call a proposal superseded: woken by the journal writer after the
    /// message that proposed commits, dropped if it failed (`take_wakes`).
    static WAKES: RefCell<Vec<WakeTurn>> = const { RefCell::new(Vec::new()) };
}

/// The writer's hook after each message: the wakes its transaction queued.
pub(crate) fn take_wakes() -> Vec<WakeTurn> {
    WAKES.with(|wakes| std::mem::take(&mut *wakes.borrow_mut()))
}

fn is_file_write(action: &str) -> bool {
    [Action::Create, Action::Replace]
        .iter()
        .any(|write| serde_json::to_string(write).is_ok_and(|encoded| encoded == action))
}

/// Settle every still-pending proposal that the new file write `effect` replaces: same file,
/// same base. Called in the proposing transaction, right after `effect.proposed`.
pub(crate) fn settle_replaced(
    tx: &Transaction, run: &str, effect: &str, action: &Action, name: &str, before: Option<&str>,
) -> Result<()> {
    if !matches!(action, Action::Create | Action::Replace) {
        return Ok(());
    }
    let older = {
        let mut statement = tx.prepare(
            "SELECT e.id,f.action FROM effects e JOIN file_actions f USING(run,id)
              WHERE e.run=?1 AND e.name=?2 AND f.before IS ?3 AND e.id<>?4 AND e.phase=?5
              ORDER BY e.cursor",
        )?;
        let rows = statement.query_map(
            params![run, name, before, effect, EffectPhase::Proposed.as_str()],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    for (id, older_action) in older {
        if !is_file_write(&older_action) {
            continue;
        }
        let previous = FileEffect::read(tx, run, &id)?;
        if previous.state != Effect::Proposed {
            continue;
        }
        super::store::append_superseded(tx, &previous, effect)?;
        let verdict = StepVerdict::Superseded { replaced_by: effect };
        if let Some(wake) = crate::step_wake::settle_step_effect(tx, run, &id, verdict)? {
            WAKES.with(|wakes| wakes.borrow_mut().push(wake));
        }
    }
    Ok(())
}

/// Migration step `effect_superseded_v1`: 0.0.6 journaled a replaced proposal as
/// `effect.superseded` but stored its phase as `denied`. The effect's cursor is its closing fact.
pub(crate) fn migrate_phase(tx: &Transaction<'_>) -> Result<()> {
    tx.execute(
        "UPDATE effects SET phase=?1 WHERE phase=?2 AND EXISTS(
            SELECT 1 FROM events e WHERE e.run=effects.run AND e.seq=effects.cursor AND e.kind='effect.superseded')",
        [EffectPhase::Superseded.as_str(), EffectPhase::Denied.as_str()],
    )?;
    Ok(())
}

/// The proposal that already superseded effect `id`, from its `effect.superseded` fact.
pub(crate) fn superseded_by(tx: &Transaction, run: &str, id: &str) -> Result<Option<String>> {
    Ok(tx.query_row(
        "SELECT json_extract(payload,'$.replaced_by') FROM events
          WHERE run=?1 AND kind='effect.superseded' AND json_extract(payload,'$.effect')=?2
          ORDER BY seq DESC LIMIT 1",
        params![run, id],
        |row| row.get(0),
    ).optional()?)
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum Reason {
    /// The card changed after the owner saw it (the digest no longer matches).
    Stale,
    /// A newer proposal replaced it.
    Superseded,
}

/// After the runtime refused an owner's approval of effect `id` with `digest`: record why,
/// once per (effect, digest). Nothing is applied. Unknown effects record nothing.
pub(crate) fn record_refused_approval(tx: &Transaction, run: &str, id: &str, digest: &str) -> Result<()> {
    let Ok(effect) = FileEffect::read(tx, run, id) else { return Ok(()) };
    let replacement = replaced_by(tx, run, id)?;
    let reason = match (&replacement, effect.digest == digest) {
        (Some(_), _) => Reason::Superseded,
        (None, false) => Reason::Stale,
        // A matching digest on an unreplaced proposal is some other refusal (already denied).
        (None, true) => return Ok(()),
    };
    let recorded: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND kind=?2
           AND json_extract(payload,'$.proposal')=?3 AND json_extract(payload,'$.digest')=?4)",
        params![run, APPROVAL_REFUSED, id, digest],
        |row| row.get(0),
    )?;
    if recorded {
        return Ok(());
    }
    crate::journal::append_explicit(
        tx, run, APPROVAL_REFUSED, i64::try_from(effect.cursor)?,
        json!({"proposal": id, "digest": digest, "reason": reason,
               "current": replacement.as_deref().unwrap_or(effect.digest.as_str()),
               "actor": "owner"}),
        FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::Effect(id),
            subject: SubjectId::Effect(id), turn: None, kind_version: 1,
        },
    )?;
    Ok(())
}

#[cfg(test)]
#[path = "supersede_tests.rs"]
mod tests;
