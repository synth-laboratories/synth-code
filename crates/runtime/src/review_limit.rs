//! How many reviews of one side agent may wait at once (SUB-684).
//!
//! Every agent has the runtime's limit, `limits.waiting_wakes_per_node` of `synth-code.toml`. A
//! project file changes it for all of them and an agent's own profile (`wake.review_limit`) for
//! that agent, both up to a generated maximum. At the limit the wake keeps its place and fires
//! after a waiting review starts. The owner's own question to an agent is never held.

use anyhow::Result;
use engine_core::lifecycle::{Input, Job as JobLifecycle, Wake as WakeLifecycle};
use rusqlite::{Connection, params};
use serde::Serialize;

use crate::{
    profile_agents::{RoleClass, store},
    temper_config,
    wakes::{Condition, SignalSource, WAKE_FIRED},
};

/// Which setting decides an agent's limit.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum LimitSource {
    Runtime,
    Project,
    Profile,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct ReviewLimit {
    pub(crate) value: u64,
    pub(crate) source: LimitSource,
}

impl ReviewLimit {
    /// `profile` is the agent's own `wake.review_limit`, checked when the profile was stored.
    pub(crate) fn resolve(config: &temper_config::TemperConfig, profile: Option<u64>) -> Self {
        let (runtime, value) = (config.shipped_waiting_wakes(), config.limits().waiting_wakes_per_node);
        match profile {
            Some(value) => Self { value, source: LimitSource::Profile },
            None if value == runtime => Self { value, source: LimitSource::Runtime },
            None => Self { value, source: LimitSource::Project },
        }
    }
}

/// The limit of `role`, or `None` when the active profile has no such side agent.
pub(crate) fn of(db: &Connection, run: &str, role: &str) -> Result<Option<ReviewLimit>> {
    let Some(set) = store::active(db, run)? else { return Ok(None) };
    let Some(entry) = set.agents.iter().find(|entry| entry.role == RoleClass::Side && entry.name == role) else {
        return Ok(None);
    };
    Ok(Some(ReviewLimit::resolve(&temper_config::load(db)?, entry.wake.review_limit)))
}

/// Whether `role` already has as many waiting reviews as it may, so this wake keeps its place.
pub(crate) fn holds(db: &Connection, run: &str, role: &str, key: &str, condition: &Condition) -> Result<bool> {
    let replaces = match condition {
        Condition::Signal { source: SignalSource::UserAsked { .. } } => return Ok(false),
        // A due deadline replaces its own waiting wake, so it adds none.
        Condition::Deadline { .. } => Some(key),
        Condition::Signal { .. } => None,
    };
    match of(db, run, role)? {
        Some(limit) => Ok(count(db, run, role, replaces)? >= limit.value),
        None => Ok(false),
    }
}

/// Wakes of `role` that no turn has started: the queued ones and those of other agents' messages.
pub(crate) fn waiting(db: &Connection, run: &str, role: &str) -> Result<u64> {
    count(db, run, role, None)
}

fn count(db: &Connection, run: &str, role: &str, except: Option<&str>) -> Result<u64> {
    Ok(db.query_row(
        "SELECT (SELECT count(*) FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
                 WHERE q.run=?1 AND q.target=?2 AND q.status=?3 AND e.kind=?4
                   AND (?8 IS NULL OR json_extract(e.payload,'$.key')<>?8))
              + (SELECT count(*) FROM module_jobs WHERE run=?1 AND role=?2 AND state IN (?5,?6,?7))",
        params![
            run,
            role,
            Input::Queued.phase(),
            WAKE_FIRED,
            JobLifecycle::Ready.phase(),
            JobLifecycle::Paused.phase(),
            WakeLifecycle::Blocked.phase(),
            except,
        ],
        |row| row.get(0),
    )?)
}

#[cfg(test)]
#[path = "review_limit_tests.rs"]
mod tests;
