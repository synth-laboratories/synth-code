//! `hillclimb_results` (SYN-6431, B7): Core's read-class view of the Hillclimb campaigns it
//! launched in this session.
//!
//! The read is a pure journal projection, never a subprocess or a file read:
//! - each `hillclimb_launch` effect of this run, with its approval phase;
//! - the `view.mounted` fact for the same `request_sha256` (the Glyph source and producer run);
//! - the latest `source.fact` of that source bound to that producer run and carrying the
//!   observer's `hillclimb` progress (lifecycle, held-out Δ/CI/n, selected policy, spend).
//!
//! It needs no approval card. A call settles once through `agent_tools::once`, so a replayed
//! call returns its recorded output, not a newer fact. Offered to Core only while the
//! hillclimb pack is enabled and ready; dispatch enforces the same gate.
use anyhow::Result;
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::{
    files::Action,
    tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused},
};

pub(crate) const NAME: &str = "hillclimb_results";
const PACK: &str = "hillclimb";
const SCHEMA: &str = r#"{"type":"object","properties":{"producer_run":{"type":"string"}},"required":[],"additionalProperties":false}"#;
const DESCRIPTION: &str = "Read the status and results of the Hillclimb campaigns you launched in this session (no approval needed): lifecycle, held-out mean delta with its paired 95% CI and n, the selected vs seed policy, rollouts and spend. Pass producer_run to select a mounted attempt by UUID. Call after hillclimb_launch and again while the campaign is running. Report only returned measurements. A null held_out means no held-out measurement was recorded for this attempt.";

/// The tool's definition, offered only to a Core step whose run has hillclimb ready.
pub(crate) fn definition(tx: &Transaction, run: &str) -> Result<Option<FunctionTool>> {
    if !crate::pack_activation::is_ready(tx, run, PACK)? {
        return Ok(None);
    }
    Ok(Some(FunctionTool {
        kind: "function",
        name: NAME,
        description: DESCRIPTION,
        parameters: serde_json::from_str(SCHEMA)?,
        strict: true,
    }))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    producer_run: Option<String>,
}

pub(crate) fn dispatch(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if step.actor != "core" {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    let Ok(args) = serde_json::from_str::<Args>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if !crate::pack_activation::is_ready(tx, step.run, PACK)? {
        return Ok(crate::research_actions::pack_disabled_refusal(PACK, "results"));
    }
    crate::agent_tools::once(tx, step, call, |_| {
        complete(&read(tx, step.run, args.producer_run.as_deref())?)
    })
}

/// How a campaign stands, from its launch phase and the observer's latest lifecycle.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum CampaignState {
    /// The launch card is proposed or approved but not yet delivered.
    LaunchPending,
    /// The owner denied the launch, or delivery refused it: no campaign runs.
    LaunchNotRun,
    /// Delivered, and the observer has journaled no Hillclimb progress yet.
    AwaitingFirstFact,
    /// The observer's last lifecycle is not terminal.
    Running,
    Completed,
    Failed,
    Cancelled,
    InDoubt,
}

impl CampaignState {
    /// The state a journaled observer lifecycle names (`hillclimb_glyph.py` `_TERMINAL`).
    pub(crate) fn from_lifecycle(lifecycle: &str) -> Self {
        match lifecycle {
            "completed" => Self::Completed,
            "failed" => Self::Failed,
            "cancelled" | "stopped" => Self::Cancelled,
            "in_doubt" => Self::InDoubt,
            _ => Self::Running,
        }
    }

    pub(crate) const fn terminal(self) -> bool {
        matches!(self, Self::Completed | Self::Failed | Self::Cancelled | Self::InDoubt)
    }
}

#[derive(Serialize)]
pub(crate) struct Results {
    campaigns: Vec<Campaign>,
}

#[derive(Serialize)]
struct Campaign {
    launch_effect: String,
    request_sha256: String,
    state: CampaignState,
    terminal: bool,
    /// Named absence: no `view.mounted` names this request.
    producer_run: Option<String>,
    source: Option<String>,
    /// The observer's projection, absent until it journals Hillclimb progress.
    progress: Option<Progress>,
}

/// The receipt fields of the observer's `hillclimb` progress; maps and curves are left out.
#[derive(Deserialize, Serialize)]
struct Progress {
    #[serde(default)]
    fact_seq: i64,
    lifecycle: String,
    #[serde(default)]
    cursor: Option<u64>,
    #[serde(default)]
    phase: Option<String>,
    #[serde(default)]
    last_observation: Option<OptimizerObservation>,
    /// The journal fact carrying the historical producer observation.
    #[serde(default)]
    last_observation_fact_seq: Option<i64>,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    failure_receipt: Option<FailureReceipt>,
    #[serde(default)]
    failure_receipt_refusal: Option<FailureReceiptRefusal>,
    #[serde(default)]
    held_out: Option<HeldOut>,
    #[serde(default)]
    paired_policies: Option<PairedPolicies>,
    #[serde(default)]
    seed_score: Option<f64>,
    #[serde(default)]
    best_score: Option<f64>,
    #[serde(default)]
    selected_dev: Option<f64>,
    #[serde(default)]
    rollouts_completed: Option<u64>,
    #[serde(default)]
    failures: Option<u64>,
    #[serde(default)]
    failed_attempts: Option<Vec<FailedAttempt>>,
    #[serde(default)]
    paired_worlds: Option<Vec<PairedWorld>>,
    #[serde(default)]
    observed_dev: Option<f64>,
    #[serde(default)]
    in_flight: Option<u64>,
    #[serde(default)]
    spend_state: Option<String>,
    #[serde(default)]
    unpriced_ops: Option<u64>,
    #[serde(default)]
    spend_micros: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    source_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    worker_count: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    evidence_counts: Option<EvidenceCounts>,
    #[serde(skip)]
    is_ar: bool,
}

/// Deduplicated attempt counts from AR evidence join (SYN-6607).
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
struct EvidenceCounts {
    total: u64,
    passed: u64,
    failed: u64,
    error: u64,
    cancelled: u64,
    pending: u64,
    in_doubt: u64,
    unavailable: u64,
    #[serde(default)]
    deduplicated_container_records: Option<u64>,
}

#[derive(Deserialize, Serialize)]
struct OptimizerObservation {
    event_seq: u64,
    observed_at: f64,
    phase: Option<String>,
    candidate: Option<String>,
    disposition: Option<String>,
}

#[derive(Deserialize, Serialize)]
struct HeldOut {
    mean_delta: f64,
    ci_low: Option<f64>,
    ci_high: Option<f64>,
    #[serde(default)]
    ci_method: Option<String>,
    pairs: u64,
}

#[derive(Deserialize, Serialize)]
struct PairedPolicies {
    seed: Option<String>,
    selected: Option<String>,
}

#[derive(Deserialize, Serialize)]
struct FailureReceipt {
    producer_run: String,
    effect_id: String,
    request_sha256: String,
    receipt_sha256: String,
    role: String,
    failure_class: String,
    attempts: u32,
    detail: Option<String>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum FailureReceiptRefusal {
    OperationIdentityMismatch,
    LedgerUnavailable,
    ReceiptUnavailable,
    ReceiptInvalid,
    ReceiptHashMismatch,
}

#[derive(Deserialize, Serialize)]
struct FailedAttempt {
    reason: String,
    candidate: Option<String>,
    world: Option<String>,
    rollout: Option<String>,
}

#[derive(Deserialize, Serialize)]
struct PairedWorld {
    world: String,
    delta: f64,
    champion: Option<f64>,
    seed: Option<f64>,
    rollout: Option<String>,
}

#[derive(Deserialize)]
struct Mounted {
    source: String,
    producer_run: String,
}

#[derive(Deserialize)]
struct ArCandidate {
    #[serde(default)]
    score: Option<f64>,
}

#[derive(Deserialize)]
struct ArSpend {
    #[serde(default)]
    state: Option<String>,
    #[serde(default)]
    receipt_micros: Option<u64>,
}

#[derive(Deserialize)]
struct ArHeldOut {
    #[serde(default)]
    mean_delta: Option<f64>,
    #[serde(default)]
    ci_low: Option<f64>,
    #[serde(default)]
    ci_high: Option<f64>,
    #[serde(default)]
    ci_method: Option<String>,
    #[serde(default)]
    pairs: Option<u64>,
}

impl ArHeldOut {
    fn into_measured(self) -> Option<HeldOut> {
        Some(HeldOut {
            mean_delta: self.mean_delta?,
            ci_low: self.ci_low,
            ci_high: self.ci_high,
            ci_method: self.ci_method,
            pairs: self.pairs?,
        })
    }
}

#[derive(Deserialize)]
struct ArSwarmSnapshot {
    lifecycle: String,
    #[serde(default)]
    shared_incumbent: Option<ArCandidate>,
    #[serde(default)]
    spend: Option<ArSpend>,
    #[serde(default)]
    held_out: Option<ArHeldOut>,
    #[serde(default)]
    source_id: Option<String>,
    #[serde(default)]
    evidence_counts: Option<EvidenceCounts>,
    #[serde(default)]
    workers: Option<Vec<serde_json::Value>>,
}

#[derive(Deserialize)]
struct ArSingleSnapshot {
    lifecycle: String,
    #[serde(default)]
    stage: Option<String>,
    #[serde(default)]
    incumbent: Option<ArCandidate>,
    #[serde(default)]
    held_out: Option<ArHeldOut>,
}

#[derive(Deserialize)]
struct FactEnvelope {
    payload: FactPayload,
}

#[derive(Deserialize)]
struct FactPayload {
    #[serde(default)]
    hillclimb: Option<Progress>,
    #[serde(default)]
    ar_swarm: Option<ArSwarmSnapshot>,
    #[serde(default)]
    ar_single: Option<ArSingleSnapshot>,
}

impl FactPayload {
    fn into_progress(self, seq: i64) -> Option<Progress> {
        if let Some(mut progress) = self.hillclimb {
            progress.fact_seq = seq;
            progress.is_ar = false;
            return Some(progress);
        }
        if let Some(swarm) = self.ar_swarm {
            let spend_micros = swarm.spend.and_then(|s| {
                (s.state.as_deref() == Some("measured")).then_some(s.receipt_micros).flatten()
            });
            let rollouts_completed = swarm.evidence_counts.as_ref().map(|c| {
                c.passed
                    .saturating_add(c.failed)
                    .saturating_add(c.error)
                    .saturating_add(c.cancelled)
            });
            let failures = swarm
                .evidence_counts
                .as_ref()
                .map(|c| c.failed.saturating_add(c.error));
            return Some(Progress {
                fact_seq: seq,
                lifecycle: swarm.lifecycle,
                cursor: None,
                phase: None,
                last_observation: None,
                last_observation_fact_seq: None,
                reason: None,
                failure_receipt: None,
                failure_receipt_refusal: None,
                held_out: swarm.held_out.and_then(ArHeldOut::into_measured),
                paired_policies: None,
                seed_score: None,
                best_score: None,
                selected_dev: swarm.shared_incumbent.and_then(|c| c.score),
                rollouts_completed,
                failures,
                failed_attempts: None,
                paired_worlds: None,
                observed_dev: None,
                in_flight: None,
                spend_state: None,
                unpriced_ops: None,
                spend_micros,
                source_id: swarm.source_id,
                worker_count: swarm.workers.map(|w| w.len() as u64),
                evidence_counts: swarm.evidence_counts,
                is_ar: true,
            });
        }
        let single = self.ar_single?;
        Some(Progress {
            fact_seq: seq,
            lifecycle: single.lifecycle,
            cursor: None,
            phase: single.stage,
            last_observation: None,
            last_observation_fact_seq: None,
            reason: None,
            failure_receipt: None,
            failure_receipt_refusal: None,
            held_out: single.held_out.and_then(ArHeldOut::into_measured),
            paired_policies: None,
            seed_score: None,
            best_score: None,
            selected_dev: single.incumbent.and_then(|c| c.score),
            rollouts_completed: None,
            failures: None,
            failed_attempts: None,
            paired_worlds: None,
            observed_dev: None,
            in_flight: None,
            spend_state: None,
            unpriced_ops: None,
            spend_micros: None,
            source_id: None,
            worker_count: None,
            evidence_counts: None,
            is_ar: true,
        })
    }
}

pub(crate) fn read(db: &Connection, run: &str, producer_run: Option<&str>) -> Result<Results> {
    let campaigns = campaigns(db, run, producer_run)?;
    Ok(Results { campaigns })
}

fn campaigns(db: &Connection, run: &str, producer_run: Option<&str>) -> Result<Vec<Campaign>> {
    let launches: Vec<(String, String, String)> = {
        let mut statement = db.prepare(
            "SELECT e.id, json_extract(e.body,'$.arguments.request_sha256'), e.phase
             FROM effects e JOIN file_actions f USING(run,id)
             WHERE e.run=?1 AND f.action=?2 AND json_valid(e.body)
             AND json_extract(e.body,'$.arguments.request_sha256') IS NOT NULL
             ORDER BY e.rowid",
        )?;
        statement
            .query_map(params![run, serde_json::to_string(&Action::HillclimbLaunch)?], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })?
            .collect::<rusqlite::Result<_>>()?
    };
    launches
        .into_iter()
        .filter_map(|(effect, request_sha256, phase)| {
            campaign(db, run, effect, request_sha256, &phase, producer_run).transpose()
        })
        .collect()
}

fn campaign(
    db: &Connection,
    run: &str,
    launch_effect: String,
    request_sha256: String,
    phase: &str,
    producer_run: Option<&str>,
) -> Result<Option<Campaign>> {
    let mounted: Option<Mounted> = db
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind='view.mounted'
             AND json_extract(payload,'$.request_sha256')=?2 ORDER BY seq DESC LIMIT 1",
            params![run, request_sha256],
            |row| row.get::<_, String>(0),
        )
        .optional()?
        .map(|payload| serde_json::from_str(&payload))
        .transpose()?;
    if let Some(producer_run) = producer_run {
        if mounted.as_ref().map(|mount| mount.producer_run.as_str()) != Some(producer_run) {
            return Ok(None);
        }
    }
    let progress = match &mounted {
        Some(mounted) => latest_progress(db, run, &mounted.source, &mounted.producer_run)?,
        None => None,
    };
    let state = if phase == EffectPhase::Succeeded.as_str() {
        progress.as_ref().map_or(CampaignState::AwaitingFirstFact, |p| CampaignState::from_lifecycle(&p.lifecycle))
    } else if [EffectPhase::Proposed, EffectPhase::Approved, EffectPhase::Claimed, EffectPhase::Dispatching, EffectPhase::InDoubt]
        .iter()
        .any(|pending| pending.as_str() == phase)
    {
        CampaignState::LaunchPending
    } else {
        CampaignState::LaunchNotRun
    };
    let (producer_run, source) = mounted.map_or((None, None), |m| (Some(m.producer_run), Some(m.source)));
    Ok(Some(Campaign { launch_effect, request_sha256, state, terminal: state.terminal(), producer_run, source, progress }))
}

/// The latest journaled Hillclimb (GEPA, AR-swarm, or AR-single) progress of `source` bound to `producer_run`.
fn latest_progress(db: &Connection, run: &str, source: &str, producer_run: &str) -> Result<Option<Progress>> {
    let row: Option<(i64, String)> = db
        .query_row(
            "SELECT seq, payload FROM events WHERE run=?1 AND kind='source.fact'
             AND json_extract(payload,'$.source')=?2 AND json_extract(payload,'$.payload.run')=?3
             AND (
                 json_extract(payload,'$.payload.hillclimb.lifecycle') IS NOT NULL
                 OR json_extract(payload,'$.payload.ar_swarm.lifecycle') IS NOT NULL
                 OR json_extract(payload,'$.payload.ar_single.lifecycle') IS NOT NULL
             )
             ORDER BY seq DESC LIMIT 1",
            params![run, source, producer_run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((seq, payload)) = row else {
        return Ok(None);
    };
    let Some(mut progress) = serde_json::from_str::<FactEnvelope>(&payload)?.payload.into_progress(seq) else {
        return Ok(None);
    };
    if !progress.is_ar {
        if progress.failure_receipt.as_ref().is_some_and(|receipt| {
            let reason = format!("wire cost unavailable for {}", receipt.effect_id);
            receipt.producer_run != producer_run || progress.reason.as_deref() != Some(reason.as_str())
        }) {
            progress.failure_receipt = None;
            progress.failure_receipt_refusal = Some(FailureReceiptRefusal::OperationIdentityMismatch);
        }
        progress.last_observation_fact_seq = None;
        if progress.last_observation.is_some() {
            progress.last_observation_fact_seq = Some(seq);
        } else if let Some((observed_seq, observation)) = prior_observation(db, run, source, producer_run, seq)? {
            progress.last_observation_fact_seq = Some(observed_seq);
            progress.last_observation = Some(observation);
        }
    }
    Ok(Some(progress))
}

/// Older observer versions omitted the last observation from terminal snapshots.
/// Recover only an already journaled observation of this producer, with its own source sequence.
fn prior_observation(
    db: &Connection,
    run: &str,
    source: &str,
    producer_run: &str,
    before: i64,
) -> Result<Option<(i64, OptimizerObservation)>> {
    let row: Option<(i64, String)> = db.query_row(
        "SELECT seq, json_extract(payload,'$.payload.hillclimb.last_observation') FROM events
         WHERE run=?1 AND kind='source.fact' AND json_extract(payload,'$.source')=?2
         AND json_extract(payload,'$.payload.run')=?3 AND seq<?4
         AND json_type(payload,'$.payload.hillclimb.last_observation')='object'
         ORDER BY seq DESC LIMIT 1",
        params![run, source, producer_run, before],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?;
    row.map(|(seq, observation)| Ok((seq, serde_json::from_str(&observation)?))).transpose()
}

/// Whether `source`'s latest journaled Hillclimb lifecycle is terminal: a finished campaign's
/// source stops changing by design, so it is never "data stalled" (`agent_tools::panel`).
pub(crate) fn source_terminal(tx: &Transaction, run: &str, source: &str) -> Result<bool> {
    Ok(source_lifecycle(tx, run, source)?.is_some_and(CampaignState::terminal))
}

pub(crate) fn source_lifecycle(tx: &Transaction, run: &str, source: &str) -> Result<Option<CampaignState>> {
    let lifecycle: Option<String> = tx
        .query_row(
            "SELECT COALESCE(
                 json_extract(payload,'$.payload.hillclimb.lifecycle'),
                 json_extract(payload,'$.payload.ar_swarm.lifecycle'),
                 json_extract(payload,'$.payload.ar_single.lifecycle')
             ) FROM events
             WHERE run=?1 AND kind='source.fact' AND json_extract(payload,'$.source')=?2
             AND json_extract(payload,'$.payload.run')=(
                 SELECT json_extract(payload,'$.producer_run') FROM events
                 WHERE run=?1 AND kind='view.mounted' AND json_extract(payload,'$.source')=?2
                 ORDER BY seq DESC LIMIT 1
             )
             AND (
                 json_extract(payload,'$.payload.hillclimb.lifecycle') IS NOT NULL
                 OR json_extract(payload,'$.payload.ar_swarm.lifecycle') IS NOT NULL
                 OR json_extract(payload,'$.payload.ar_single.lifecycle') IS NOT NULL
             )
             ORDER BY seq DESC LIMIT 1",
            params![run, source],
            |row| row.get(0),
        )
        .optional()?;
    Ok(lifecycle.as_deref().map(CampaignState::from_lifecycle))
}

/// Migration step `campaign_terminal_v1` (lane:hcread): one Core notice per launched campaign,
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
fn terminal_notice_text(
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
    let pending: Vec<(String, String, String)> = {
        let mut statement = tx.prepare(
            "SELECT e.run, e.id, json_extract(e.body,'$.arguments.request_sha256')
             FROM effects e JOIN file_actions f USING(run,id)
             WHERE f.action=?1 AND e.phase=?2 AND json_valid(e.body)
             AND NOT EXISTS(SELECT 1 FROM campaign_terminal_v1 c WHERE c.run=e.run AND c.launch_effect=e.id)",
        )?;
        statement
            .query_map(params![serde_json::to_string(&Action::HillclimbLaunch)?, EffectPhase::Succeeded.as_str()], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })?
            .collect::<rusqlite::Result<_>>()?
    };
    let mut next_due_ms: Option<i64> = None;
    for (run, effect, request_sha256) in pending {
        let Some(campaign) = campaign(tx, &run, effect, request_sha256, EffectPhase::Succeeded.as_str(), None)? else {
            continue;
        };
        let (Some(producer_run), Some(source), Some(progress)) = (&campaign.producer_run, &campaign.source, &campaign.progress)
        else {
            continue;
        };
        if !campaign.state.terminal() {
            continue;
        }
        // GEPA observers can journal `completed` a poll before Hillclimb's result lands; wait up to
        // `HELDOUT_COMPLETION_WAIT_MS` before emitting an explicit `evidence unavailable` notice.
        // AR-swarm/single receipts may omit held-out without waiting.
        let mut held_out_unavailable = false;
        if campaign.state == CampaignState::Completed && !progress.is_ar && progress.held_out.is_none() {
            let deadline_ms = held_out_wait_deadline(tx, &run, &campaign.launch_effect, observed_ms)?;
            if observed_ms < deadline_ms {
                next_due_ms = Some(next_due_ms.map_or(deadline_ms, |due| due.min(deadline_ms)));
                continue;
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
            continue;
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
            &run,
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
            &run,
            engine_core::input_queue::Submission {
                id: engine_core::lifecycle::EntityId(format!("{NOTICE_INPUT_PREFIX}{seq}")),
                target: engine_core::lifecycle::EntityId("core".to_owned()),
                parts: vec![engine_core::input_queue::Part::Text { text }],
                expected_turn_id: None,
                cause_seq: Some(seq),
            },
            seq,
        )?;
    }
    Ok(next_due_ms)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn terminal_notice_handles_non_completed_lifecycles_without_forcing_results_call() {
        let completed = terminal_notice_text(
            CampaignState::Completed,
            "0123456789abcdef0123",
            "run-1",
            "completed",
            None,
            true,
            false,
        );
        assert!(
            completed.as_deref().is_some_and(|t| t.contains("Call hillclimb_results now") && t.contains("`completed`")),
            "{completed:?}"
        );

        let unavailable = terminal_notice_text(
            CampaignState::Completed,
            "0123456789abcdef0123",
            "run-1b",
            "completed",
            None,
            false,
            true,
        );
        assert!(
            unavailable.as_deref().is_some_and(|t| {
                t.contains("`completed`")
                    && t.contains("evidence unavailable")
                    && t.contains("distinct from 0")
                    && t.contains("distinct from a measured failure")
            }),
            "{unavailable:?}"
        );

        let failed = terminal_notice_text(
            CampaignState::Failed,
            "0123456789abcdef0123",
            "run-2",
            "failed",
            Some("docker exited 137"),
            false,
            false,
        );
        assert!(
            failed.as_deref().is_some_and(|t| {
                t.contains("`failed`")
                    && t.contains("Reason: docker exited 137.")
                    && !t.contains("Call hillclimb_results now")
            }),
            "{failed:?}"
        );

        let stopped_state = CampaignState::from_lifecycle("stopped");
        assert_eq!(stopped_state, CampaignState::Cancelled);
        let stopped = terminal_notice_text(
            stopped_state,
            "0123456789abcdef0123",
            "run-3",
            "stopped",
            None,
            false,
            false,
        );
        assert!(
            stopped.as_deref().is_some_and(|t| t.contains("`stopped`") && !t.contains("Call hillclimb_results now")),
            "{stopped:?}"
        );

        let cancelled = terminal_notice_text(
            CampaignState::Cancelled,
            "0123456789abcdef0123",
            "run-4",
            "cancelled",
            Some("owner stopped"),
            false,
            false,
        );
        assert!(
            cancelled.as_deref().is_some_and(|t| {
                t.contains("`cancelled`")
                    && t.contains("Reason: owner stopped.")
                    && !t.contains("Call hillclimb_results now")
            }),
            "{cancelled:?}"
        );

        let in_doubt = terminal_notice_text(
            CampaignState::InDoubt,
            "0123456789abcdef0123",
            "run-5",
            "in_doubt",
            None,
            false,
            false,
        );
        assert!(
            in_doubt.as_deref().is_some_and(|t| t.contains("`in_doubt`") && !t.contains("Call hillclimb_results now")),
            "{in_doubt:?}"
        );

        // Negative control: non-terminal states never produce a wake prompt.
        assert_eq!(
            terminal_notice_text(CampaignState::Running, "0123456789abcdef", "run-6", "running", None, false, false),
            None
        );
    }

    #[test]
    fn notify_terminal_emits_evidence_unavailable_once_held_out_wait_expires() -> Result<()> {
        struct TempDir(std::path::PathBuf);
        impl Drop for TempDir {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        let dir = TempDir(std::env::temp_dir().join(format!(
            "campaign-read-deadline-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
        )));
        std::fs::create_dir_all(&dir.0)?;
        let mut db = crate::journal::open(&dir.0)?;
        let request_sha = "a".repeat(64);
        let producer = "019706d1-8700-7f1b-8d63-72403e18d999";
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES('r1')", [])?;
        tx.execute("INSERT INTO run_state VALUES('r1','active')", [])?;
        let launch_body = serde_json::json!({"arguments": {"request_sha256": request_sha}}).to_string();
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES('r1','eff-1','hillclimb_launch',?,'d',?,1)",
            params![launch_body, EffectPhase::Succeeded.as_str()],
        )?;
        tx.execute(
            "INSERT INTO file_actions(run,id,action,before,output) VALUES('r1','eff-1',?,NULL,NULL)",
            params![serde_json::to_string(&Action::HillclimbLaunch)?],
        )?;
        crate::journal::append_test_fact(
            &tx,
            "r1",
            "view.mounted",
            0,
            serde_json::json!({"plugin": "glyph", "source": "craftax-src", "producer_run": producer, "request_sha256": request_sha}),
        )?;
        crate::journal::append_test_fact(
            &tx,
            "r1",
            "source.fact",
            1,
            serde_json::json!({"source": "craftax-src", "plugin": "glyph", "kind": "state", "payload": {"run": producer, "hillclimb": {"lifecycle": "completed", "held_out": null}}}),
        )?;

        let start_ms = 10_000;
        let deadline_ms = start_ms + HELDOUT_COMPLETION_WAIT_MS;
        assert_eq!(notify_terminal(&tx, start_ms)?, Some(deadline_ms));
        assert_eq!(notify_terminal(&tx, deadline_ms - 1)?, Some(deadline_ms));
        let count_before: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run='r1' AND kind=?1",
            [TERMINAL_FACT],
            |row| row.get(0),
        )?;
        assert_eq!(count_before, 0, "notice emitted before held-out deadline");

        assert_eq!(notify_terminal(&tx, deadline_ms)?, None);
        assert_eq!(notify_terminal(&tx, deadline_ms + 5_000)?, None);
        let payload_raw: String = tx.query_row(
            "SELECT payload FROM events WHERE run='r1' AND kind=?1",
            [TERMINAL_FACT],
            |row| row.get(0),
        )?;
        let payload: serde_json::Value = serde_json::from_str(&payload_raw)?;
        assert_eq!(payload["state"], serde_json::json!("completed"));
        assert_eq!(payload["evidence_status"], serde_json::json!("evidence_unavailable"));
        let queued: String = tx.query_row(
            "SELECT entry FROM input_queue WHERE run='r1' AND target='core' AND id LIKE 'campaign-terminal-%'",
            [],
            |row| row.get(0),
        )?;
        assert!(queued.contains("evidence unavailable"), "{queued}");
        let remaining_waits: i64 = tx.query_row("SELECT COUNT(*) FROM campaign_terminal_wait_v1", [], |r| r.get(0))?;
        assert_eq!(remaining_waits, 0);
        Ok(())
    }

    #[test]
    fn ar_swarm_progress_preserves_unavailable_spend_and_deduplicated_counts() -> Result<()> {
        let mut db = rusqlite::Connection::open_in_memory()?;
        db.execute_batch("CREATE TABLE events(run TEXT, seq INTEGER, kind TEXT, payload TEXT);")?;
        let fact_unavailable = serde_json::json!({
            "source": "craftax-aaaaaaaaaaaaaaaa",
            "payload": {
                "run": "019706d1-8700-7f1b-8d63-72403e18d926",
                "ar_swarm": {
                    "lifecycle": "running",
                    "source_id": "craftax-aaaaaaaaaaaaaaaa",
                    "shared_incumbent": {"id": "s1", "score": 0.4},
                    "spend": {"state": "unknown", "receipt_micros": 999},
                    "workers": [{"id": "w1"}, {"id": "w2"}]
                }
            }
        });
        db.execute(
            "INSERT INTO events VALUES('r1', 0, 'view.mounted', ?1)",
            [serde_json::json!({
                "source": "craftax-aaaaaaaaaaaaaaaa",
                "producer_run": "019706d1-8700-7f1b-8d63-72403e18d926"
            }).to_string()],
        )?;
        db.execute(
            "INSERT INTO events VALUES('r1', 1, 'source.fact', ?1)",
            [fact_unavailable.to_string()],
        )?;
        let tx = db.transaction()?;
        assert!(!source_terminal(&tx, "r1", "craftax-aaaaaaaaaaaaaaaa")?);
        let running = latest_progress(
            &tx,
            "r1",
            "craftax-aaaaaaaaaaaaaaaa",
            "019706d1-8700-7f1b-8d63-72403e18d926",
        )?
        .ok_or_else(|| anyhow::anyhow!("missing running ar_swarm progress"))?;
        assert_eq!(running.lifecycle, "running");
        assert_eq!(running.spend_micros, None);
        assert_eq!(running.rollouts_completed, None);
        assert_eq!(running.failures, None);
        assert_eq!(running.worker_count, Some(2));
        assert!(running.is_ar);

        let fact_settled = serde_json::json!({
            "source": "craftax-aaaaaaaaaaaaaaaa",
            "payload": {
                "run": "019706d1-8700-7f1b-8d63-72403e18d926",
                "ar_swarm": {
                    "lifecycle": "completed",
                    "source_id": "craftax-aaaaaaaaaaaaaaaa",
                    "shared_incumbent": {"id": "s2", "score": 0.75},
                    "spend": {"state": "measured", "receipt_micros": 0},
                    "evidence_counts": {
                        "total": 2, "passed": 1, "failed": 1, "error": 0,
                        "cancelled": 0, "pending": 0, "in_doubt": 0, "unavailable": 0,
                        "deduplicated_container_records": 2
                    },
                    "workers": [{"id": "w1"}, {"id": "w2"}]
                }
            }
        });
        tx.execute(
            "INSERT INTO events VALUES('r1', 2, 'source.fact', ?1)",
            [fact_settled.to_string()],
        )?;
        assert!(source_terminal(&tx, "r1", "craftax-aaaaaaaaaaaaaaaa")?);
        let settled = latest_progress(
            &tx,
            "r1",
            "craftax-aaaaaaaaaaaaaaaa",
            "019706d1-8700-7f1b-8d63-72403e18d926",
        )?
        .ok_or_else(|| anyhow::anyhow!("missing settled ar_swarm progress"))?;
        assert_eq!(settled.lifecycle, "completed");
        assert_eq!(settled.spend_micros, Some(0));
        assert_eq!(settled.rollouts_completed, Some(2));
        assert_eq!(settled.failures, Some(1));
        assert_eq!(
            settled.evidence_counts.as_ref().and_then(|c| c.deduplicated_container_records),
            Some(2)
        );
        Ok(())
    }
}
