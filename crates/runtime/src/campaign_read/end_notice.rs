//! The one notice that wakes Core when a Hillclimb campaign it launched ends.
use anyhow::Result;
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Transaction, params};
use serde::Serialize;

use super::{CampaignState, NAME, campaign};
use crate::{
    files::Action,
    set_aside::{self, Row, RowKind},
};

/// Migration step `campaign_terminal_v1`: one Core notice per launched campaign,
/// plus bounded first-seen tracking for `completed` non-AR campaigns awaiting held-out results.
pub(crate) const TERMINAL_SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS campaign_terminal_v1(
    run TEXT NOT NULL, launch_effect TEXT NOT NULL, notice_seq INTEGER NOT NULL,
    PRIMARY KEY(run,launch_effect));
CREATE TABLE IF NOT EXISTS campaign_terminal_wait_v1(
    run TEXT NOT NULL, launch_effect TEXT NOT NULL, first_completed_ms INTEGER NOT NULL,
    PRIMARY KEY(run,launch_effect));";

/// The journal kind a campaign's first terminal observation is recorded under.
pub(crate) const TERMINAL_FACT: &str = "research.campaign.terminal";
/// The prefix of the engine input that wakes Core for one terminal campaign.
const NOTICE_INPUT_PREFIX: &str = "campaign-terminal-";
/// Maximum driver-observed wait after a non-AR campaign first reports `completed` without a paired
/// held-out result before emitting an explicit `evidence unavailable` notice.
pub(crate) const HELDOUT_COMPLETION_WAIT_MS: i64 = 60_000;
const EVIDENCE_UNAVAILABLE_STATUS: &str = "evidence_unavailable";

#[derive(Serialize)]
struct TerminalNotice<'a> {
    launch_effect: &'a str,
    request_sha256: &'a str,
    producer_run: &'a str,
    source: &'a str,
    state: CampaignState,
    fact_seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    evidence_status: Option<&'a str>,
}

/// Build the Core wake prompt for a terminal campaign without assuming held-out results exist on
/// failed, cancelled/stopped, or in-doubt runs (SYN-6595), or when held-out arrival times out.
pub(super) fn terminal_notice_text(
    state: CampaignState,
    request_sha256: &str,
    producer_run: &str,
    lifecycle: &str,
    reason: Option<&str>,
    has_held_out: bool,
    held_out_unavailable: bool,
) -> Option<String> {
    let request_prefix = &request_sha256[..request_sha256.len().min(16)];
    let reason_suffix = reason
        .map(str::trim)
        .filter(|text| !text.is_empty())
        .map(|text| format!(" Reason: {text}."))
        .unwrap_or_default();
    let text = match state {
        CampaignState::Completed if held_out_unavailable => format!(
            "The campaign you launched (request {request_prefix}, producer run {producer_run}) reported lifecycle `{lifecycle}`, \
             but its paired held-out result did not arrive within {}s: evidence unavailable. \
             Call {NAME} to inspect recorded status, selected policy, and spend; \
             report held-out metrics as evidence unavailable (distinct from 0 and distinct from a measured failure).",
            HELDOUT_COMPLETION_WAIT_MS / 1_000,
        ),
        CampaignState::Completed => format!(
            "The campaign you launched (request {request_prefix}, producer run {producer_run}) has ended: lifecycle `{lifecycle}`. \
             Call {NAME} now and report its held-out mean delta, 95% CI and n, the selected vs seed policy, \
             and spend, then give your recommendation grounded only in those numbers."
        ),
        CampaignState::Failed if has_held_out => format!(
            "The campaign you launched (request {request_prefix}, producer run {producer_run}) failed: lifecycle `{lifecycle}`.{reason_suffix} \
             Report the failure and its recorded reason; partial status, spend, and any held-out receipt are available via {NAME}. \
             Treat absent measurements as unavailable (never 0)."
        ),
        CampaignState::Failed => format!(
            "The campaign you launched (request {request_prefix}, producer run {producer_run}) failed before held-out evaluation: lifecycle `{lifecycle}`.{reason_suffix} \
             Report the failure, its recorded reason, and stop without claiming held-out metrics or treating missing measurements as 0. \
             Recorded status, failure counts, and spend are available via {NAME}."
        ),
        CampaignState::Cancelled => format!(
            "The campaign you launched (request {request_prefix}, producer run {producer_run}) stopped before completion: lifecycle `{lifecycle}`.{reason_suffix} \
             Report that the run did not complete without expecting held-out metrics or treating missing measurements as 0. \
             Recorded partial status and spend are available via {NAME}."
        ),
        CampaignState::InDoubt => format!(
            "The campaign you launched (request {request_prefix}, producer run {producer_run}) ended with an uncertain outcome: lifecycle `{lifecycle}`.{reason_suffix} \
             Report that its status is in doubt and do not treat missing measurements as completed or 0. \
             The last recorded receipt and spend are available via {NAME}."
        ),
        CampaignState::LaunchPending
        | CampaignState::LaunchNotRun
        | CampaignState::AwaitingFirstFact
        | CampaignState::Running => return None,
    };
    Some(text)
}

fn held_out_wait_deadline(tx: &Transaction, run: &str, launch_effect: &str, observed_ms: i64) -> Result<i64> {
    tx.execute(
        "INSERT OR IGNORE INTO campaign_terminal_wait_v1(run,launch_effect,first_completed_ms) VALUES(?1,?2,?3)",
        params![run, launch_effect, observed_ms],
    )?;
    let first_completed_ms: i64 = tx.query_row(
        "SELECT first_completed_ms FROM campaign_terminal_wait_v1 WHERE run=?1 AND launch_effect=?2",
        params![run, launch_effect],
        |row| row.get(0),
    )?;
    Ok(first_completed_ms.saturating_add(HELDOUT_COMPLETION_WAIT_MS))
}

/// Ticker hook (`wakes::ticker::journal_pass`): when a campaign Core launched first shows a
/// terminal lifecycle, journal `research.campaign.terminal` and queue one engine input to Core
/// describing the lifecycle accurately. Once per launch, in the ticker's commit.
///
/// Returns the earliest pending held-out wait deadline so the driver wakes even when sources stop
/// polling and never leaves Core waiting indefinitely if the held-out result fails to arrive.
pub(crate) fn notify_terminal(tx: &Transaction, observed_ms: i64) -> Result<Option<i64>> {
    let pending: Vec<(String, String)> = {
        let mut statement = tx.prepare(
            "SELECT e.run, e.id
             FROM effects e JOIN file_actions f USING(run,id)
             WHERE f.action=?1 AND e.phase=?2 AND json_valid(e.body)
             AND NOT EXISTS(SELECT 1 FROM campaign_terminal_v1 c WHERE c.run=e.run AND c.launch_effect=e.id)",
        )?;
        statement
            .query_map(params![serde_json::to_string(&Action::HillclimbLaunch)?, EffectPhase::Succeeded.as_str()], |row| {
                Ok((row.get(0)?, row.get(1)?))
            })?
            .collect::<rusqlite::Result<_>>()?
    };
    let mut next_due_ms: Option<i64> = None;
    for (run, effect) in pending {
        let row = Row::new(RowKind::Campaign, &run, &effect);
        let due = set_aside::guard(tx, row, observed_ms, || notify_one(tx, &run, effect.clone(), observed_ms))?;
        next_due_ms = next_due_ms.into_iter().chain(due.flatten()).min();
    }
    Ok(next_due_ms)
}

/// Tell Core that one campaign ended, or return when to look at it again.
fn notify_one(tx: &Transaction, run: &str, effect: String, observed_ms: i64) -> Result<Option<i64>> {
    let request_sha256: String = tx.query_row(
        "SELECT json_extract(body,'$.arguments.request_sha256') FROM effects WHERE run=?1 AND id=?2",
        params![run, effect],
        |row| row.get(0),
    )?;
    let Some(campaign) = campaign(tx, run, effect, request_sha256, EffectPhase::Succeeded.as_str(), None)? else {
        return Ok(None);
    };
    let (Some(producer_run), Some(source), Some(progress)) = (&campaign.producer_run, &campaign.source, &campaign.progress)
    else {
        return Ok(None);
    };
    if !campaign.state.terminal() {
        return Ok(None);
    }
    // GEPA observers can journal `completed` a poll before Hillclimb's result lands; wait up to
    // `HELDOUT_COMPLETION_WAIT_MS` before emitting an explicit `evidence unavailable` notice.
    // AR-swarm/single receipts may omit held-out without waiting.
    let mut held_out_unavailable = false;
    if campaign.state == CampaignState::Completed && !progress.is_ar && progress.held_out.is_none() {
        let deadline_ms = held_out_wait_deadline(tx, run, &campaign.launch_effect, observed_ms)?;
        if observed_ms < deadline_ms {
            return Ok(Some(deadline_ms));
        }
        held_out_unavailable = true;
    }
    let Some(text) = terminal_notice_text(
        campaign.state,
        &campaign.request_sha256,
        producer_run,
        &progress.lifecycle,
        progress.reason.as_deref(),
        progress.held_out.is_some(),
        held_out_unavailable,
    ) else {
        return Ok(None);
    };
    let notice = TerminalNotice {
        launch_effect: &campaign.launch_effect,
        request_sha256: &campaign.request_sha256,
        producer_run,
        source,
        state: campaign.state,
        fact_seq: progress.fact_seq,
        evidence_status: held_out_unavailable.then_some(EVIDENCE_UNAVAILABLE_STATUS),
    };
    let seq = crate::journal::append_explicit(
        tx,
        run,
        TERMINAL_FACT,
        progress.fact_seq,
        serde_json::to_value(&notice)?,
        crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Engine,
            cause: crate::run_facts::CauseRef::Effect(&campaign.launch_effect),
            subject: crate::run_facts::SubjectId::Effect(&campaign.launch_effect),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO campaign_terminal_v1(run,launch_effect,notice_seq) VALUES(?1,?2,?3)",
        params![run, campaign.launch_effect, seq],
    )?;
    tx.execute(
        "DELETE FROM campaign_terminal_wait_v1 WHERE run=?1 AND launch_effect=?2",
        params![run, campaign.launch_effect],
    )?;
    crate::input_queue::enqueue_engine(
        tx,
        run,
        engine_core::input_queue::Submission {
            id: engine_core::lifecycle::EntityId(format!("{NOTICE_INPUT_PREFIX}{seq}")),
            target: engine_core::lifecycle::EntityId("core".to_owned()),
            parts: vec![engine_core::input_queue::Part::Text { text }],
            expected_turn_id: None,
            cause_seq: Some(seq),
        },
        seq,
    )?;
    Ok(None)
}
