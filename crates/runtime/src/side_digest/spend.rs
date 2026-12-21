//! Run spend from journaled step receipts, and where it stands against the profile's
//! budget. `budget.threshold` is journaled once per role and milestone. Manager's 80% warning
//! and 95% wrap-up are separate decisions (M-H5).

use anyhow::Result;
use rusqlite::{Connection, Transaction, params};
use serde_json::json;

use super::{Budget, BudgetState, Spend};
use crate::journal::append_explicit;
use crate::profile_agents::SpendBudget;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

/// One fact per run, role and spend milestone.
pub(crate) const BUDGET_THRESHOLD: &str = "budget.threshold";
const PERCENT: u64 = 100;
const MANAGER_NOTICE: u8 = 80;
const MANAGER_WRAP_UP: u8 = 95;

fn wrap_up(role: &str, threshold_percent: u8, used_percent: u64) -> bool {
    role == "manager" && threshold_percent == MANAGER_NOTICE && used_percent >= u64::from(MANAGER_WRAP_UP)
}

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
pub(crate) fn state(role: &str, spend: Spend) -> BudgetState {
    match spend {
        Spend::Reported { budget: Budget::Tokens { threshold_percent, used_percent, .. }, .. } => {
            if wrap_up(role, threshold_percent, used_percent) {
                BudgetState::Crossed { threshold_percent: MANAGER_WRAP_UP }
            } else if used_percent >= u64::from(threshold_percent) {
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
    if used_percent < u64::from(threshold_percent) {
        return Ok(());
    }
    let record = |threshold_percent: u8| -> Result<()> {
        let recorded: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND kind=?
                   AND json_extract(payload,'$.role')=? AND json_extract(payload,'$.threshold_percent')=?)",
            params![run, BUDGET_THRESHOLD, role, threshold_percent],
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
    };
    record(threshold_percent)?;
    if wrap_up(role, threshold_percent, used_percent) {
        record(MANAGER_WRAP_UP)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn status(role: &str, threshold_percent: u8, used_percent: u64) -> BudgetState {
        state(role, Spend::Reported {
            steps: 1,
            input_tokens: used_percent,
            output_tokens: 0,
            total_tokens: used_percent,
            budget: Budget::Tokens { total_tokens: PERCENT, threshold_percent, used_percent },
        })
    }

    #[test]
    fn manager_wrap_up_changes_the_digest_once_and_respects_custom_thresholds() {
        assert_eq!(status("manager", 80, 79), BudgetState::Under);
        let warning = BudgetState::Crossed { threshold_percent: 80 };
        let wrap_up = BudgetState::Crossed { threshold_percent: 95 };
        assert_eq!(status("manager", 80, 80), warning);
        assert_eq!(status("manager", 80, 94), warning);
        assert_eq!(status("manager", 80, 95), wrap_up);
        assert_eq!(status("manager", 80, 125), wrap_up);
        assert_eq!(status("advisor", 80, 95), warning);
        assert_eq!(status("manager", 99, 95), BudgetState::Under);
    }
}
