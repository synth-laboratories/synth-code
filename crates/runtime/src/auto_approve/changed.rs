//! The files that agents of a run changed since the person's last message, by name. A command can run one of them, and
//! the reviewer sees only the command.
use anyhow::{Context, Result};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, params};
use serde::Serialize;

use crate::command_run::StoredCard;
use crate::effect_delivery::{READ_ONLY_COMMAND_ACTOR, REVIEWER_ACTOR};
use crate::files::Action;

#[derive(Clone, Copy, Debug, Serialize)]
#[cfg_attr(test, derive(serde::Deserialize))]
#[serde(rename_all = "snake_case")]
enum By {
    CreateFile,
    ReplaceFile,
    /// The command could write here. What it wrote is not known.
    Command,
}

#[derive(Clone, Copy, Debug, Serialize)]
#[cfg_attr(test, derive(serde::Deserialize))]
#[serde(rename_all = "snake_case")]
enum Allowed {
    Person,
    StandingApproval,
    Reviewer,
    AnotherRule,
}

impl Allowed {
    fn by(actor: &str) -> Self {
        match actor {
            "local_owner" => Self::Person,
            crate::approval_grants::GRANT_ACTOR => Self::StandingApproval,
            REVIEWER_ACTOR => Self::Reviewer,
            _ => Self::AnotherRule,
        }
    }
}

#[derive(Debug, Serialize)]
#[cfg_attr(test, derive(serde::Deserialize))]
pub(super) struct Changed {
    path: String,
    by: By,
    allowed_by: Allowed,
}

/// Oldest first. SINCE is the event of the person's last message.
pub(super) fn since(db: &Connection, run: &str, since: i64) -> Result<Vec<Changed>> {
    let rows = db
        .prepare_cached(
            "SELECT f.action,e.name,e.body,json_extract(v.payload,'$.actor') FROM events v
             JOIN effects e ON e.run=v.run AND e.id=json_extract(v.payload,'$.effect')
             JOIN file_actions f ON f.run=e.run AND f.id=e.id
             JOIN effect_delivery d ON d.run=e.run AND d.id=e.id
             WHERE v.run=?1 AND v.seq>?2 AND v.kind='effect.approved' AND d.turn IS NOT NULL
               AND e.phase NOT IN (?3,?4,?5) ORDER BY v.seq",
        )?
        .query_map(
            params![
                run,
                since,
                EffectPhase::Proposed.as_str(),
                EffectPhase::Denied.as_str(),
                EffectPhase::Refused.as_str(),
            ],
            |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?, row.get::<_, String>(3)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut found = Vec::new();
    for (action, name, body, actor) in rows {
        if actor == READ_ONLY_COMMAND_ACTOR {
            continue;
        }
        let allowed_by = Allowed::by(&actor);
        let mut add = |path, by| found.push(Changed { path, by, allowed_by });
        match serde_json::from_str(&action).context("invalid_stored_action")? {
            Action::Create => add(name, By::CreateFile),
            Action::Replace => add(name, By::ReplaceFile),
            Action::CommandRun => StoredCard::read(&body)?.writes.into_iter().for_each(|path| add(path, By::Command)),
            _ => {}
        }
    }
    Ok(found)
}
