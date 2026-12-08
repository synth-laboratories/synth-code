//! Run spend from journaled step receipts, and where it stands against the profile's
//! budget. `budget.threshold` is journaled once per run when spend crosses the
//! profile-set percent (SYN-6426).

use anyhow::Result;
use rusqlite::{Connection, Transaction, params};
use serde_json::json;

use super::{Budget, BudgetState, Spend};
use crate::journal::append_explicit;
use crate::profile_agents::SpendBudget;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

/// The fact journaled once per run when spend crosses the budget threshold.
pub(crate) const BUDGET_THRESHOLD: &str = "budget.threshold";
const PERCENT: u64 = 100;

/// Sum the usage of every journaled step receipt of `run`.
pub(crate) fn read(db: &Connection, run: &str, budget: Option<SpendBudget>) -> Result<Spend> {
    let (steps, input_tokens, output_tokens, total_tokens): (u64, u64, u64, u64) = db.query_row(
        "SELECT count(*),coalesce(sum(json_extract(receipt,'$.usage.input_tokens')),0),
                coalesce(sum(json_extract(receipt,'$.usage.output_tokens')),0),
                coalesce(sum(json_extract(receipt,'$.usage.total_tokens')),0)
         FROM turn_steps WHERE run=? AND receipt IS NOT NULL
         AND json_type(receipt,'$.usage')='object'",
        [run],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
    )?;
    if steps == 0 {
        return Ok(Spend::NotJournaled);
    }
    let budget = budget.map_or(Budget::Unset, |b| Budget::Tokens {
        total_tokens: b.total_tokens,
        threshold_percent: b.threshold_percent,
        used_percent: total_tokens.saturating_mul(PERCENT).checked_div(b.total_tokens).unwrap_or(u64::MAX),
    });
    Ok(Spend::Reported { steps, input_tokens, output_tokens, total_tokens, budget })
}

/// The hashed budget state of `spend`.
pub(crate) fn state(spend: Spend) -> BudgetState {
    match spend {
        Spend::Reported { budget: Budget::Tokens { threshold_percent, used_percent, .. }, .. } => {
            if used_percent >= u64::from(threshold_percent) {
                BudgetState::Crossed { threshold_percent }
            } else {
                BudgetState::Under
            }
        }
        Spend::Reported { budget: Budget::Unset, .. } => BudgetState::Unset,
        Spend::NotJournaled => BudgetState::Unset,
    }
}

/// Journal `budget.threshold` the first time `role`'s digest sees spend crossed.
pub(crate) fn record_threshold(tx: &Transaction<'_>, run: &str, role: &str, cause: i64, spend: Spend) -> Result<()> {
    let Spend::Reported { total_tokens, budget: Budget::Tokens { total_tokens: limit, threshold_percent, used_percent }, .. } = spend else {
        return Ok(());
    };
    if !matches!(state(spend), BudgetState::Crossed { .. }) {
        return Ok(());
    }
    let recorded: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND kind=?)",
        params![run, BUDGET_THRESHOLD],
        |r| r.get(0),
    )?;
    if recorded {
        return Ok(());
    }
    append_explicit(
        tx,
        run,
        BUDGET_THRESHOLD,
        cause,
        json!({"role":role,"total_tokens":total_tokens,"budget_tokens":limit,
               "threshold_percent":threshold_percent,"used_percent":used_percent}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("side_digest"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(())
}
