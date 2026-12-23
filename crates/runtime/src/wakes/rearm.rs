//! Re-arm by policy (SIDE_AGENTS_SPEC.md §2: "or by policy at the end of a turn").
//!
//! A fired wake whose woken turn has settled is re-registered from its agent's
//! `wake_policy` in the active profile: the cadence key as a `Deadline` at the
//! ticker's observed time plus the cadence, a policy signal as the same signal.
//! Anything the policy does not name stays fired. Time is the ticker's observation.
//!
//! **Advice wakes are never re-armed here (decision, SYN-6423 follow-up).** Every grade
//! re-registers its comparison's wake Live in `advice::enqueue` (`wakes::register_after`
//! upserts by key), so the next grade of a comparison is delivered without a re-arm. A
//! re-armed `grade.recorded` wake would instead fire on the next unrelated grade and drop
//! as `no_ready_row`. Their input id (`wake-{grade}`) is not a woken input, so the
//! settled-turn join below never selects them.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};

use super::{Condition, WAKE_FIRED, WOKEN_INPUT_PREFIX, WakeState, pending, register, register_after};
use crate::profile_agents::{Cadence, store};
use crate::set_aside::{self, RowKind};

/// The wake key an agent's cadence timer occupies. A mechanism name, not an agent.
pub(crate) const CADENCE_KEY: &str = "cadence";

const MS_PER_SECOND: i64 = 1_000;

struct Settled {
    run: String,
    role: String,
    key: String,
    condition: Condition,
    /// The seq the wake fired on (a delayed signal: its card). lane:followups
    after_seq: i64,
}

/// Re-register every fired wake whose woken turn has settled and whose agent's
/// policy names it. Returns how many wakes were re-armed.
pub(crate) fn settled(tx: &Transaction<'_>, observed_ms: i64) -> Result<usize> {
    let mut rearmed = 0;
    for key in pending::fired(tx)? {
        let row = key.row(RowKind::WakeRearm);
        rearmed += usize::from(set_aside::guard(tx, row, observed_ms, || rearm(tx, &key, observed_ms))?.unwrap_or(false));
    }
    Ok(rearmed)
}

fn rearm(tx: &Transaction<'_>, key: &pending::Key, observed_ms: i64) -> Result<bool> {
    let Some(wake) = settled_wake(tx, key)? else { return Ok(false) };
    let Some(next) = policy_condition(tx, &wake, observed_ms)? else { return Ok(false) };
    match &next {
        // lane:followups: a delayed signal resumes from the card it fired on, so a card
        // committed between that card and the turn's settle still arms it.
        Condition::Signal { source } if source.delay_ms().is_some() => {
            register_after(tx, &wake.run, &wake.role, &wake.key, &next, wake.after_seq)?;
        }
        _ => register(tx, &wake.run, &wake.role, &wake.key, &next)?,
    }
    Ok(true)
}

fn settled_wake(tx: &Transaction<'_>, key: &pending::Key) -> Result<Option<Settled>> {
    let stored: Option<(String, i64)> = tx.query_row(
        "SELECT w.condition,w.after_seq FROM wakes w
         WHERE w.state=?1 AND w.run=?4 AND w.role=?5 AND w.key=?6
         AND EXISTS(SELECT 1 FROM turns t WHERE t.run=w.run AND t.result IS NOT NULL
             AND t.id=?2 || (SELECT max(e.seq) FROM events e WHERE e.run=w.run AND e.kind=?3
                 AND json_extract(e.payload,'$.key')=w.key
                 AND json_extract(e.payload,'$.role')=w.role))",
        params![WakeState::Fired.as_str(), WOKEN_INPUT_PREFIX, WAKE_FIRED, key.run, key.role, key.key],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?;
    let Some((condition, after_seq)) = stored else { return Ok(None) };
    Ok(Some(Settled {
        run: key.run.clone(),
        role: key.role.clone(),
        key: key.key.clone(),
        condition: Condition::decode(&condition)?,
        after_seq,
    }))
}

fn policy_condition(
    tx: &Transaction<'_>,
    wake: &Settled,
    observed_ms: i64,
) -> Result<Option<Condition>> {
    let Some(active) = store::active(tx, &wake.run)? else {
        return Ok(None);
    };
    let Some(agent) = active
        .agents
        .iter()
        .find(|agent| agent.enabled && agent.name == wake.role)
    else {
        return Ok(None);
    };
    match (&wake.condition, agent.wake.cadence) {
        (Condition::Deadline { .. }, Cadence::Every { seconds }) if wake.key == CADENCE_KEY => {
            let every = i64::try_from(seconds)?.saturating_mul(MS_PER_SECOND);
            Ok(Some(Condition::Deadline {
                at_ms: observed_ms.saturating_add(every),
            }))
        }
        (Condition::Signal { source }, _) => {
            for signal in &agent.wake.signals {
                let parsed = signal
                    .parse(&agent.name)
                    .map_err(|refusal| anyhow::anyhow!(refusal.code()))?;
                if parsed == *source {
                    return Ok(Some(wake.condition.clone()));
                }
            }
            Ok(None)
        }
        _ => Ok(None),
    }
}
