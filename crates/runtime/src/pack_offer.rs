//! When Core may show the offer of a pack again after the owner answered it (SUB-328).
//!
//! A denied `enable_pack` card answers the offer for the work in hand. The same card is not shown
//! again until the owner writes, because only the owner can ask for it or change the work.
//!
//! Later is no denial, and it is remembered for the run: the owner's next message alone does not
//! bring the offer back. Core has to name why it asks again, and the owner has to have written
//! since. Another run has no answer yet, so it may offer the pack once more.

use anyhow::Result;
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, params};
use serde::Deserialize;

use crate::{files::Action, pack_activation};

/// Why Core offers a pack again after Later.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AskAgain {
    OwnerAsked,
    InputsChanged,
}

/// The owner's answer that still stands against showing the offer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum StandingAnswer {
    Declined,
    Later,
}

/// The packs Core may offer now: not ready in this run, and no answer stands against the offer.
pub(crate) fn offerable(db: &Connection, run: &str) -> Result<Vec<&'static str>> {
    let mut packs = Vec::new();
    for pack in pack_activation::offered_packs() {
        if !pack_activation::is_ready(db, run, pack)? && standing_answer(db, run, pack, None)?.is_none() {
            packs.push(pack);
        }
    }
    Ok(packs)
}

/// The answer that keeps `pack` from being offered now, if one does.
pub(crate) fn standing_answer(
    db: &Connection,
    run: &str,
    pack: &str,
    again: Option<AskAgain>,
) -> Result<Option<StandingAnswer>> {
    let written: i64 = db.query_row(
        "SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?1 AND kind='input.received'",
        [run],
        |row| row.get(0),
    )?;
    if answered_at(db, run, pack, EffectPhase::Denied)?.is_some_and(|at| at > written) {
        return Ok(Some(StandingAnswer::Declined));
    }
    let later = answered_at(db, run, pack, EffectPhase::Deferred)?;
    Ok(later
        .filter(|at| again.is_none() || *at > written)
        .map(|_| StandingAnswer::Later))
}

/// The journal position of the newest `enable_pack` card for `pack` that ended in `phase`.
fn answered_at(db: &Connection, run: &str, pack: &str, phase: EffectPhase) -> Result<Option<i64>> {
    Ok(db.query_row(
        "SELECT MAX(e.cursor) FROM effects e JOIN file_actions f USING(run,id)
         WHERE e.run=?1 AND e.name=?2 AND f.action=?3 AND e.phase=?4",
        params![
            run,
            format!("synth-plugin-{pack}.json"),
            serde_json::to_string(&Action::EnablePack)?,
            phase.as_str(),
        ],
        |row| row.get(0),
    )?)
}

#[cfg(test)]
#[path = "pack_offer_tests.rs"]
mod tests;
