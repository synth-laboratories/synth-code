//! A side grant is a signed-in person's word for the work of side agents, and for nothing else.
//!
//! It stands in place of Synth's account for an agent of the applied set, on Synth's own models. It never counts for
//! Core and its subagents, for Manager, or for a turn that an automation starts. While other work of the run waits
//! for a sign-in, the pause of Synth says that side work goes on ([`EXCEPTS`]); the end of the grant is a new pause
//! without those words. The adapter reads the grant for each call itself, so this only decides what may start.
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};

use super::SIGN_IN_REQUIRED;
use crate::{models::Provider, step_loop::StepRole};

/// In the payload of a pause that waits for a sign-in: side work goes on, a side grant pays for it.
pub(super) const EXCEPTS: &str = "side_grant_pays";
/// Manager speaks with the person and starts work in their name.
const MANAGER: &str = "manager";

/// A run that Manager started for the person has a session of its own.
const MANAGED_RUN: &str = "mgr-task-";

/// What a turn is started for.
#[derive(Clone, Copy, Debug)]
pub(crate) enum StartedBy {
    Automation,
    /// The message or the wake that the turn answers.
    Fact(i64),
}

/// Whether a side grant is an account for a turn of `role` on `provider`.
pub(super) fn covers(db: &Connection, run: &str, role: &str, provider: &str, by: StartedBy) -> Result<bool> {
    if provider != Provider::Inkling.id() || role == MANAGER || run.starts_with(MANAGED_RUN)
        || crate::step_surface::run_step_role(db, run, role)? != StepRole::Side
    {
        return Ok(false);
    }
    match by {
        StartedBy::Automation => Ok(false),
        StartedBy::Fact(seq) => Ok(!of_automation(db, run, seq)?),
    }
}

fn of_automation(db: &Connection, run: &str, seq: i64) -> Result<bool> {
    let key: Option<String> = db
        .query_row("SELECT json_extract(payload,'$.key') FROM events WHERE run=? AND seq=?", params![run, seq], |row| row.get(0))
        .optional()?
        .flatten();
    Ok(key.is_some_and(|key| key.starts_with(crate::automations::tick::MONITOR_PREFIX)))
}

/// Whether a pause of `provider` holds a turn of `role`. The wait of the others for a sign-in does not hold work
/// that a side grant pays for; every other pause holds all.
pub(crate) fn holds(db: &Connection, run: &str, role: &str, provider: &str, by: StartedBy) -> Result<bool> {
    let excepts: Option<bool> = db
        .query_row(
            "SELECT coalesce(json_extract(e.payload,'$.reason')=?3 AND json_extract(e.payload,?4)=1,0)
             FROM provider_pauses p LEFT JOIN events e ON e.run=p.run AND e.seq=p.seq WHERE p.run=?1 AND p.provider=?2",
            params![run, provider, SIGN_IN_REQUIRED, format!("$.{EXCEPTS}")],
            |row| row.get(0),
        )
        .optional()?;
    Ok(match excepts {
        None => false,
        Some(false) => true,
        Some(true) => !covers(db, run, role, provider, by)?,
    })
}
