//! Keep periodic Visualizer reviews quiet once their producer panels are terminal.
//! Scheduled, signal, monitor and owner wakes still use the ordinary delivery path.

use anyhow::Result;
use rusqlite::{Transaction, params};

use super::{Condition, Row, Trigger, WAKE_FIRED, rearm::CADENCE_KEY, register_after, stale_card};
use crate::profile_agents::{Cadence, store};

const VISUALIZER: &str = "visualizer";
const MS_PER_SECOND: i64 = 1_000;

pub(super) fn skip(tx: &Transaction<'_>, row: &Row, trigger: &Trigger, observed_ms: i64) -> Result<bool> {
    if row.role != VISUALIZER || row.key != CADENCE_KEY || !matches!(trigger, Trigger::Deadline { .. }) {
        return Ok(false);
    }
    let Some(previous) = previous_cadence(tx, &row.run)? else {
        return Ok(false);
    };
    if has_new_evidence(tx, &row.run, previous)? || !panels_quiet(tx, &row.run)? {
        return Ok(false);
    }
    let Some(profile) = store::active(tx, &row.run)? else {
        return Ok(false);
    };
    let Some(Cadence::Every { seconds }) = profile.agents.iter()
        .find(|agent| agent.enabled && agent.name == row.role)
        .map(|agent| agent.wake.cadence)
    else {
        return Ok(false);
    };
    let seq = stale_card::journal_skip(
        tx, &row.run, &row.role, &row.key, trigger,
        stale_card::SkipReason::IdleTerminalPanels, observed_ms,
    )?;
    let delay = i64::try_from(seconds)?.saturating_mul(MS_PER_SECOND);
    register_after(tx, &row.run, &row.role, &row.key, &Condition::Deadline {
        at_ms: observed_ms.saturating_add(delay),
    }, seq)?;
    Ok(true)
}

fn previous_cadence(tx: &Transaction<'_>, run: &str) -> Result<Option<i64>> {
    Ok(tx.query_row(
        "SELECT max(seq) FROM events WHERE run=?1 AND kind IN (?2,?3)
         AND json_extract(payload,'$.role')=?4 AND json_extract(payload,'$.key')=?5",
        params![run, WAKE_FIRED, stale_card::WAKE_SKIPPED, VISUALIZER, CADENCE_KEY],
        |row| row.get(0),
    )?)
}

fn has_new_evidence(tx: &Transaction<'_>, run: &str, since: i64) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND seq>?2 AND kind IN
         ('source.registered','source.fact','glyph.source.registered','glyph.event',
          'panel.updated','panel.fresh','view.mounted'))",
        params![run, since], |row| row.get(0),
    )?)
}

fn panels_quiet(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    let mut statement = tx.prepare(
        "SELECT DISTINCT source FROM side_panels_v1 WHERE run=?1 AND owner_role=?2"
    )?;
    let sources = statement.query_map(params![run, VISUALIZER], |row| row.get::<_, String>(0))?;
    let mut any = false;
    for source in sources {
        if !crate::campaign_read::source_terminal(tx, run, &source?)? {
            return Ok(false);
        }
        any = true;
    }
    Ok(any)
}
