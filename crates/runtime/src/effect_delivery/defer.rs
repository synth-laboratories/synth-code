//! Later, the owner's third answer to a pack offer (SUB-328).
//!
//! It closes the card as `effect.deferred`. Nothing is enabled, and nothing reads it as a denial.
//! Only an `enable_pack` card has this answer. When the offer may come back is `pack_offer`'s rule.

use anyhow::{Result, ensure};
use engine_core::lifecycle::{Effect, EffectChange};
use rusqlite::Transaction;

use super::{DeliveryReceipt, store::{FileEffect, append_change}};
use crate::{
    domain_refusal::DomainRefusalCode,
    files::Action,
    step_wake::{StepVerdict, WakeTurn, settle_step_effect},
};

pub(super) const DEFERRED: &str = "effect.deferred";

/// Close the open offer `id` in the caller's transaction. A repeat answers with the first receipt.
/// Wake the returned turn only after the commit.
pub(crate) fn defer(tx: &Transaction, run: &str, id: &str, digest: &str) -> Result<(DeliveryReceipt, Option<WakeTurn>)> {
    let effect = FileEffect::read(tx, run, id)?;
    ensure!(
        effect.digest == digest,
        DomainRefusalCode::ApprovalDigestConflict.required(Some(run), "effect_digest_matches")
    );
    ensure!(
        effect.action == Action::EnablePack,
        DomainRefusalCode::DeferNotOffered.required(Some(run), "effect_is_pack_offer")
    );
    let seq = match effect.state {
        Effect::Deferred => effect.cursor,
        Effect::Proposed => append_change(tx, &effect, &EffectChange::Defer, None)?,
        _ => return Err(DomainRefusalCode::ApprovalAlreadyAnswered.required(Some(run), "effect_awaits_decision").into()),
    };
    let wake = settle_step_effect(tx, run, id, StepVerdict::Deferred)?;
    Ok((DeliveryReceipt::Deferred { seq }, wake))
}

#[cfg(test)]
#[path = "defer_tests.rs"]
mod tests;
