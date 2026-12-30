//! Keep periodic Visualizer reviews quiet once their producers are terminal.
//! Scheduled, signal, monitor and owner wakes still use the ordinary delivery path.

use anyhow::Result;
use rusqlite::{Transaction, params};

use super::{Condition, Row, Trigger, WAKE_FIRED, WOKEN_INPUT_PREFIX, rearm::CADENCE_KEY, register_after, stale_card};
use crate::profile_agents::{AgentEntry, Cadence, store};
use super::stale_card::SkipReason;

const VISUALIZER: &str = "visualizer";
const MS_PER_SECOND: i64 = 1_000;

pub(super) fn skip(tx: &Transaction<'_>, row: &Row, trigger: &Trigger, observed_ms: i64) -> Result<bool> {
    if row.role != VISUALIZER || row.key != CADENCE_KEY || !matches!(trigger, Trigger::Deadline { .. }) {
        return Ok(false);
    }
    let Some(previous) = previous_cadence(tx, &row.run)? else {
        return Ok(false);
    };
    if has_new_evidence(tx, &row.run, previous)? {
        return Ok(false);
    }
    let Some(profile) = store::active(tx, &row.run)? else {
        return Ok(false);
    };
    let Some(agent) = profile.agents.iter()
        .find(|agent| agent.enabled && agent.name == row.role)
    else {
        return Ok(false);
    };
    let Cadence::Every { seconds } = agent.wake.cadence else { return Ok(false) };
    let Some(reason) = quiet_reason(tx, row, previous, agent)? else { return Ok(false) };
    let seq = stale_card::journal_skip(
        tx, &row.run, &row.role, &row.key, trigger, reason, observed_ms,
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

fn quiet_reason(
    tx: &Transaction<'_>, row: &Row, previous: i64, agent: &AgentEntry,
) -> Result<Option<SkipReason>> {
    let run = &row.run;
    let mut statement = tx.prepare(
        "SELECT DISTINCT source FROM side_panels_v1 WHERE run=?1 AND owner_role=?2"
    )?;
    let sources = statement.query_map(params![run, VISUALIZER], |row| row.get::<_, String>(0))?;
    let mut any = false;
    for source in sources {
        if !crate::campaign_read::source_terminal(tx, run, &source?)? {
            return Ok(None);
        }
        any = true;
    }
    if any {
        return Ok(Some(SkipReason::IdleTerminalPanels));
    }

    // An empty panel list alone says nothing about a watch. Keep custom roles
    // and first reviews intact. A quiet result is scoped to one cadence wake.
    if !crate::profile_agents::defaults()?.contains(agent)
        || !quiet_checkpoint(tx, row, previous)?
        || !streams_ended(tx, run)?
        || !only_manager_checks(tx, run, row.after_seq)?
    {
        return Ok(None);
    }
    Ok(Some(SkipReason::IdleEndedStreams))
}

/// Anchor the rearm to the actual successful review, or to our own last skip.
/// An unrelated turn or a manually replaced deadline cannot stand in for it.
fn quiet_checkpoint(tx: &Transaction<'_>, row: &Row, previous: i64) -> Result<bool> {
    let turn = format!("{WOKEN_INPUT_PREFIX}{previous}");
    Ok(tx.query_row(
        "SELECT EXISTS(
           SELECT 1 FROM events e JOIN fact_metadata m USING(run,seq)
           WHERE e.run=?1 AND e.seq=?2 AND json_extract(e.payload,'$.role')=?3 AND (
             (e.seq=?4 AND e.kind=?5 AND json_extract(e.payload,'$.reason')='idle_ended_streams')
             OR (e.kind='turn.finished' AND m.turn=?6
                 AND json_extract(e.payload,'$.outcome.kind')='completed'
                 AND json_array_length(e.payload,'$.message_ids')=0
                 AND EXISTS(
                   SELECT 1 FROM events a JOIN fact_metadata f USING(run,seq)
                   WHERE a.run=?1 AND a.seq>?4 AND a.seq<?2 AND f.turn=?6
                     AND a.kind='side.outcome' AND json_extract(a.payload,'$.outcome')='quiet'))))
         AND NOT EXISTS(
           SELECT 1 FROM events WHERE run=?1 AND seq>?4 AND seq<=?2 AND kind IN
             ('input.received','research.comparison','research.comparison.rejected','job.failed'))",
        params![row.run, row.after_seq, VISUALIZER, previous, stale_card::WAKE_SKIPPED, turn],
        |r| r.get(0),
    )?)
}

fn streams_ended(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM glyph_sources WHERE run=?1)
         AND NOT EXISTS(SELECT 1 FROM glyph_sources WHERE run=?1 AND
             (state<>?2 OR lifecycle IS NOT 'completed' OR rejected<>0 OR dropped<>0))
         AND NOT EXISTS(SELECT 1 FROM jobs WHERE run=?1 AND phase IS NOT ?3)
         AND NOT EXISTS(SELECT 1 FROM monitors_v1 WHERE run=?1)
         AND NOT EXISTS(SELECT 1 FROM surface_sources WHERE run=?1 AND
             (source<>'native-playbook' OR json_extract(registration,'$.dialect') IS NOT 'playbook'))",
        params![
            run,
            crate::glyph_bridge::State::Ended.as_str(),
            crate::turn_actor::JobPhase::Complete.as_str(),
        ],
        |r| r.get(0),
    )?)
}

/// The manager still checks its digest every two minutes. Anything beyond
/// routine, silent bookkeeping, including a tool, message or failure, wakes us.
fn only_manager_checks(tx: &Transaction<'_>, run: &str, since: i64) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT NOT EXISTS(
           SELECT 1 FROM events e LEFT JOIN fact_metadata m USING(run,seq)
           LEFT JOIN turns t ON t.run=e.run AND t.id=m.turn
           WHERE e.run=?1 AND e.seq>?2 AND NOT coalesce(
             (e.kind='wake.fired' AND json_extract(e.payload,'$.role')='manager'
                AND json_extract(e.payload,'$.key')=?3)
             OR (e.kind='input.queued' AND json_extract(e.payload,'$.target')='manager')
             OR (t.role='manager' AND t.result IS NOT NULL AND (
               e.kind IN ('input.admitted','turn.reserved','turn.started','side_digest.reviewed',
                          'side_digest.skipped_unchanged','step.requested','step.answered')
               OR (e.kind='side.outcome' AND json_extract(e.payload,'$.outcome')='quiet')
               OR (e.kind='turn.finished' AND json_extract(e.payload,'$.outcome.kind')='completed'
                   AND json_array_length(e.payload,'$.message_ids')=0))), 0))",
        params![run, since, CADENCE_KEY], |r| r.get(0),
    )?)
}
