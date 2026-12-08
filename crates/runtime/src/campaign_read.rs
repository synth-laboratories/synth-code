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
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::{
    files::Action,
    tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused},
};

pub(crate) const NAME: &str = "hillclimb_results";
const PACK: &str = "hillclimb";
const SCHEMA: &str = r#"{"type":"object","properties":{},"required":[],"additionalProperties":false}"#;
const DESCRIPTION: &str = "Read the status and results of the Hillclimb campaigns you launched in this session (no approval needed): lifecycle, held-out mean delta with its paired 95% CI and n, the selected vs seed policy, rollouts and spend. Call it after hillclimb_launch, and again later while the campaign is running; report only numbers it returns. A null held_out means no held-out measurement exists yet (never 0).";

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
struct Args {}

pub(crate) fn dispatch(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if step.actor != "core" {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    if serde_json::from_str::<Args>(call.arguments).is_err() {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    if !crate::pack_activation::is_ready(tx, step.run, PACK)? {
        return Ok(crate::research_actions::pack_disabled_refusal(PACK, "results"));
    }
    crate::agent_tools::once(tx, step, call, |_| complete(&Results { campaigns: campaigns(tx, step.run)? }))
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
            "cancelled" => Self::Cancelled,
            "in_doubt" => Self::InDoubt,
            _ => Self::Running,
        }
    }

    pub(crate) const fn terminal(self) -> bool {
        matches!(self, Self::Completed | Self::Failed | Self::Cancelled | Self::InDoubt)
    }
}

#[derive(Serialize)]
struct Results {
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
    reason: Option<String>,
    #[serde(default)]
    held_out: Option<HeldOut>,
    #[serde(default)]
    paired_policies: Option<PairedPolicies>,
    #[serde(default)]
    seed_score: Option<f64>,
    #[serde(default)]
    selected_dev: Option<f64>,
    #[serde(default)]
    rollouts_completed: Option<u64>,
    #[serde(default)]
    failures: Option<u64>,
    #[serde(default)]
    spend_micros: Option<u64>,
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

#[derive(Deserialize)]
struct Mounted {
    source: String,
    producer_run: String,
}

#[derive(Deserialize)]
struct FactEnvelope {
    payload: FactPayload,
}

#[derive(Deserialize)]
struct FactPayload {
    hillclimb: Progress,
}

fn campaigns(tx: &Transaction, run: &str) -> Result<Vec<Campaign>> {
    let launches: Vec<(String, String, String)> = {
        let mut statement = tx.prepare(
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
        .map(|(effect, request_sha256, phase)| campaign(tx, run, effect, request_sha256, &phase))
        .collect()
}

fn campaign(tx: &Transaction, run: &str, launch_effect: String, request_sha256: String, phase: &str) -> Result<Campaign> {
    let mounted: Option<Mounted> = tx
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind='view.mounted'
             AND json_extract(payload,'$.request_sha256')=?2 ORDER BY seq DESC LIMIT 1",
            params![run, request_sha256],
            |row| row.get::<_, String>(0),
        )
        .optional()?
        .map(|payload| serde_json::from_str(&payload))
        .transpose()?;
    let progress = match &mounted {
        Some(mounted) => latest_progress(tx, run, &mounted.source, &mounted.producer_run)?,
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
    Ok(Campaign { launch_effect, request_sha256, state, terminal: state.terminal(), producer_run, source, progress })
}

/// The latest journaled Hillclimb progress of `source` bound to `producer_run`.
fn latest_progress(tx: &Transaction, run: &str, source: &str, producer_run: &str) -> Result<Option<Progress>> {
    let row: Option<(i64, String)> = tx
        .query_row(
            "SELECT seq, payload FROM events WHERE run=?1 AND kind='source.fact'
             AND json_extract(payload,'$.source')=?2 AND json_extract(payload,'$.payload.run')=?3
             AND json_extract(payload,'$.payload.hillclimb.lifecycle') IS NOT NULL
             ORDER BY seq DESC LIMIT 1",
            params![run, source, producer_run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    row.map(|(seq, payload)| {
        let mut progress = serde_json::from_str::<FactEnvelope>(&payload)?.payload.hillclimb;
        progress.fact_seq = seq;
        Ok(progress)
    })
    .transpose()
}

/// Whether `source`'s latest journaled Hillclimb lifecycle is terminal: a finished campaign's
/// source stops changing by design, so it is never "data stalled" (`agent_tools::panel`).
pub(crate) fn source_terminal(tx: &Transaction, run: &str, source: &str) -> Result<bool> {
    let lifecycle: Option<String> = tx
        .query_row(
            "SELECT json_extract(payload,'$.payload.hillclimb.lifecycle') FROM events
             WHERE run=?1 AND kind='source.fact' AND json_extract(payload,'$.source')=?2
             AND json_extract(payload,'$.payload.hillclimb.lifecycle') IS NOT NULL
             ORDER BY seq DESC LIMIT 1",
            params![run, source],
            |row| row.get(0),
        )
        .optional()?;
    Ok(lifecycle.is_some_and(|lifecycle| CampaignState::from_lifecycle(&lifecycle).terminal()))
}

/// Migration step `campaign_terminal_v1` (lane:hcread): one Core notice per launched campaign.
pub(crate) const TERMINAL_SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS campaign_terminal_v1(
    run TEXT NOT NULL, launch_effect TEXT NOT NULL, notice_seq INTEGER NOT NULL,
    PRIMARY KEY(run,launch_effect));";

/// The journal kind a campaign's first terminal observation is recorded under.
pub(crate) const TERMINAL_FACT: &str = "research.campaign.terminal";
/// The prefix of the engine input that wakes Core for one terminal campaign.
const NOTICE_INPUT_PREFIX: &str = "campaign-terminal-";

#[derive(Serialize)]
struct TerminalNotice<'a> {
    launch_effect: &'a str,
    request_sha256: &'a str,
    producer_run: &'a str,
    source: &'a str,
    state: CampaignState,
    fact_seq: i64,
}

/// Ticker hook (`wakes::ticker::journal_pass`): when a campaign Core launched first shows a
/// terminal lifecycle, journal `research.campaign.terminal` and queue one engine input to Core
/// asking it to read `hillclimb_results` and report. Once per launch, in the ticker's commit.
pub(crate) fn notify_terminal(tx: &Transaction) -> Result<()> {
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
    for (run, effect, request_sha256) in pending {
        let campaign = campaign(tx, &run, effect, request_sha256, EffectPhase::Succeeded.as_str())?;
        let (Some(producer_run), Some(source), Some(progress)) = (&campaign.producer_run, &campaign.source, &campaign.progress)
        else {
            continue;
        };
        // The observer can journal `completed` a poll before Hillclimb's result lands; wake Core
        // only once the paired held-out result it will be asked to report exists.
        if !campaign.state.terminal() || (campaign.state == CampaignState::Completed && progress.held_out.is_none()) {
            continue;
        }
        let notice = TerminalNotice {
            launch_effect: &campaign.launch_effect,
            request_sha256: &campaign.request_sha256,
            producer_run,
            source,
            state: campaign.state,
            fact_seq: progress.fact_seq,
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
        let lifecycle = &progress.lifecycle;
        let text = format!(
            "The Hillclimb campaign you launched (request {}, producer run {producer_run}) has ended: lifecycle `{lifecycle}`. \
             Call hillclimb_results now and report its held-out mean delta, 95% CI and n, the selected vs seed policy, \
             and spend, then give your recommendation grounded only in those numbers.",
            &campaign.request_sha256[..campaign.request_sha256.len().min(16)],
        );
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
    Ok(())
}
