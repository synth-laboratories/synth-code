//! The journaled Inkling step loop (TEMPER_TOOL_LOOP.md §1-§6).
//!
//! A turn is a sequence of steps. Every step boundary is a journal commit, so the
//! loop resumes purely from `turn_steps::next_action`: a requested-but-unanswered
//! step is re-sent under its journaled idempotency key (the digest check refuses
//! drift), a settled effect is never redispatched, and a pending approval parks the
//! turn until `step_wake::settle_step_effect` records the owner's verdict.

use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::value::{RawValue, to_raw_value};
use std::collections::BTreeSet;

use crate::{
    checkpoint_text::StepPurpose,
    effort_policy::TurnEffort,
    model_catalog::ReasoningEffort,
    roles::DispatchProvider,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    step_receipt::{AdmittedStep, ExpectedStep, StepReceipt, StepsTurnReceipt, admit_step},
    tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRegistry},
    turn_steps::{
        InputItem, NextAction, StepCall, StepKey, close_step, next_action,
        CallState, rebuild_input, record_answered, record_awaiting_approval, record_call_settled,
        record_requested, record_workspace_tools_started, unsettled_calls,
    },
};

/// Every role's output cap (§6); equals `shoal.py`'s `STEP_OUTPUT_TOKENS`. Inkling spends
/// reasoning tokens from the same budget, so no role gets a lower provider cap: a side
/// reply is kept brief by its instructions and bounded by the turn's `byte_limit`.
const STEP_MAX_OUTPUT_TOKENS: u32 = engine_core::limits::STEP_OUTPUT_TOKENS;
/// The step frame protocol version Rust sends (§2).
const STEP_REQUEST_VERSION: u8 = 3;

/// The fixed Temper system preamble of every stepped turn. The turn's dispatch
/// context travels as the user message, so a rebuilt request is byte-identical.
pub(crate) const STEP_INSTRUCTIONS: &str = "You are a Synth Code agent working in the owner's workspace. \
Use the workspace tools to read and change files. Every edit is proposed to the owner and runs only after \
approval. A tool output with status denied or refused means the owner or the engine declined that call: \
do not retry the same edit; adjust the plan or explain. When the work is done, reply with a short summary.";

/// The fixed Temper system preamble of a side step. A side agent observes and advises:
/// it has no tools, and its dispatch context states the reply format it must return.
pub(crate) const SIDE_STEP_INSTRUCTIONS: &str = "You are a Synth Code side agent. You observe the owner's \
run and advise; you do not change the workspace. Reply with exactly the format the context asks for.";

/// Every agent role runs Temper steps. Core and delegates use the tool loop; a side
/// step is tool-less and answers in one bounded step (shoal.py `StepRole`).
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum StepRole {
    Core,
    Delegate,
    Side,
}

impl StepRole {
    pub(crate) const fn instructions(self) -> &'static str {
        match self {
            Self::Core | Self::Delegate => STEP_INSTRUCTIONS,
            Self::Side => SIDE_STEP_INSTRUCTIONS,
        }
    }

    pub(crate) const fn uses_tools(self) -> bool {
        !matches!(self, Self::Side)
    }

    const fn max_output_tokens(self) -> u32 {
        STEP_MAX_OUTPUT_TOKENS
    }
}

/// The fixed facts of one stepped turn the loop drives.
pub(crate) struct StepTurn<'a> {
    pub(crate) run: &'a str,
    pub(crate) turn: &'a str,
    pub(crate) actor: &'a str,
    pub(crate) role: StepRole,
    pub(crate) provider: DispatchProvider,
    pub(crate) model: &'a str,
    pub(crate) effort: Option<TurnEffort>,
    pub(crate) instructions: &'a str,
    pub(crate) user_input: &'a RawValue,
    /// The fact sequence that caused this turn. Every `step.requested` of the turn
    /// carries it (turn_steps tests pin the same turn cause for steps > 0); the
    /// per-step chain is `step.answered`, which causes each dispatch.
    pub(crate) cause: i64,
    pub(crate) byte_limit: usize,
}

/// One `kind:"step"` request line (§2).
#[derive(Serialize)]
struct StepRequest<'a> {
    version: u8,
    #[serde(skip_serializing_if = "Option::is_none")]
    advisor_ceiling_micros: Option<u64>,
    kind: &'static str,
    provider: DispatchProvider,
    #[serde(skip_serializing_if = "Option::is_none")]
    model: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    effort: Option<ReasoningEffort>,
    /// The effort in use, when it is not the request-level one.
    #[serde(skip_serializing_if = "Option::is_none")]
    effort_update: Option<ReasoningEffort>,
    role: StepRole,
    identity: &'a str,
    step: u32,
    instructions: &'a str,
    input: Vec<InputItem>,
    tools: Vec<FunctionTool>,
    tool_choice: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    checkpoint_request: Option<bool>,
    /// Core delegated this turn and its subagents have not reported: an empty step is a clean end.
    #[serde(skip_serializing_if = "Option::is_none")]
    awaiting_wake: Option<bool>,
    parallel_tool_calls: bool,
    max_output_tokens: u32,
}

/// Sends one step request to a fresh adapter process and returns its terminal
/// `step.receipt`. Streaming frames are surfaced by the implementation; a fault
/// frame is an `Err`. Cancellation kills the adapter and returns `Err`.
pub(crate) trait StepTransport {
    fn set_role(&mut self, _role: StepRole) {}

    fn set_core_model(&mut self, _model: Option<&str>) {}

    /// The identity of the turn that delegated this one.
    fn set_started_by(&mut self, _turn: Option<String>) {}
    /// The other projects whose text the run was shown (`crate::read_projects`).
    fn set_read_projects(&mut self, _projects: BTreeSet<std::path::PathBuf>) {}

    /// The package that the run was made from (`agent_box::approved`).
    fn set_lab_package(&mut self, _digest: Option<String>) {}

    /// The strictest file that the run read (`session_label`).
    fn set_session_label(&mut self, _label: crate::project_rules::Label) {}
    /// The lines that the next request may not take off this Mac (`turn_context::security_md`).
    fn set_this_mac_only(&mut self, _lines: Vec<String>) {}

    /// What the next send is for: a checkpoint's text is not shown.
    fn set_purpose(&mut self, _purpose: StepPurpose) {}

    /// Cancel handle for the in-flight step, when supported by the transport.
    fn step_cancel(&self) -> Option<crate::step_transport::StepCancel> {
        None
    }

    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt>;
}

/// Short journal phases. `drive` never holds a connection across an await: every
/// DB phase is an owned closure that runs to commit on the journal writer
/// (`JournalMessage::Transact`), and only the transport is awaited between phases.
pub(crate) trait StepJournal {
    async fn transact<R: Send + 'static>(
        &self,
        work: impl FnOnce(&mut Connection) -> Result<R> + Send + 'static,
    ) -> Result<R>;

    /// A step's calls committed: work they scheduled (delegated subagents, wakes) is
    /// claimable now, while this turn keeps stepping (SYN-6299).
    fn calls_committed(&self) {
        crate::claim_nudge::nudge();
    }

    /// Execute an already-approved effect off the journal writer: a read-only command (both
    /// editions), or a beta YOLO or session-grant approval.
    ///
    /// Production `Journal` routes through `Command::Execute` on `EffectLanes` (dedicated
    /// effect worker thread, serialized per run). In-process test journals settle inline.
    /// A typed delivery refusal that already settled the step call returns `Ok(())`; any
    /// unsettled fault propagates as `Err`.
    async fn execute_effect(&self, run: &str, effect: &str) -> Result<()> {
        let run = run.to_owned();
        let effect = effect.to_owned();
        self.transact(move |db| {
            let step = crate::effect_delivery::execute(db, &run, &effect, &|| {})?;
            match crate::effect_worker::settle_inline(
                db,
                crate::effect_worker::Step::file(step),
                &|| {},
            ) {
                Ok(_) => Ok(()),
                Err(_error) if step_call_settled(db, &run, &effect)? => Ok(()),
                Err(error) => Err(error),
            }
        })
        .await
    }
}

pub(crate) fn step_call_settled(db: &Connection, run: &str, effect_id: &str) -> Result<bool> {
    let state: Option<String> = db
        .query_row(
            "SELECT state FROM turn_step_calls WHERE run=?1 AND effect_id=?2 LIMIT 1",
            params![run, effect_id],
            |row| row.get(0),
        )
        .optional()?;
    Ok(state.as_deref() == Some(CallState::Settled.as_str()))
}

impl StepJournal for std::sync::Mutex<Connection> {
    async fn transact<R: Send + 'static>(
        &self,
        work: impl FnOnce(&mut Connection) -> Result<R> + Send + 'static,
    ) -> Result<R> {
        let mut db = self
            .lock()
            .map_err(|_| anyhow::anyhow!("step_journal_poisoned: a prior step phase panicked"))?;
        work(&mut db)
    }
}

/// An owned copy of a [`StepTurn`], moved into each `'static` journal phase.
pub(crate) struct OwnedStepTurn {
    run: String,
    turn: String,
    actor: String,
    role: StepRole,
    provider: DispatchProvider,
    model: String,
    effort: Option<TurnEffort>,
    instructions: String,
    user_input: Box<RawValue>,
    cause: i64,
    byte_limit: usize,
}

impl OwnedStepTurn {
    pub(crate) fn new(turn: &StepTurn<'_>) -> Self {
        Self {
            run: turn.run.to_owned(),
            turn: turn.turn.to_owned(),
            actor: turn.actor.to_owned(),
            role: turn.role,
            provider: turn.provider,
            model: turn.model.to_owned(),
            effort: turn.effort,
            instructions: turn.instructions.to_owned(),
            user_input: turn.user_input.to_owned(),
            cause: turn.cause,
            byte_limit: turn.byte_limit,
        }
    }

    pub(crate) fn view(&self) -> StepTurn<'_> {
        StepTurn {
            run: &self.run,
            turn: &self.turn,
            actor: &self.actor,
            role: self.role,
            provider: self.provider,
            model: &self.model,
            effort: self.effort,
            instructions: &self.instructions,
            user_input: &self.user_input,
            cause: self.cause,
            byte_limit: self.byte_limit,
        }
    }
}

/// The shared owned turn and registry every phase closure clones.
#[derive(Clone)]
struct Phase {
    turn: std::sync::Arc<OwnedStepTurn>,
    registry: ToolRegistry,
}

/// Where the loop stopped.
pub(crate) enum StepLoopOutcome {
    /// The last step asked for no tools: settle the turn with this receipt.
    Finished(StepsTurnReceipt),
    /// Every unsettled call waits for an owner decision; the turn is parked.
    AwaitingApproval { effect_ids: Vec<String> },
    /// The owner cancelled between steps: nothing further was sent or dispatched,
    /// committed effects and step history are untouched, and every approval the
    /// turn still awaited was denied with run-cancel semantics.
    Cancelled { denied_effect_ids: Vec<String> },
}

/// The operation name journaled on effects denied by a between-steps cancel.
const STEP_CANCEL_OPERATION: &str = "step_loop.cancel";

const ADVISOR_REVIEW_RETRY: &str = "advisor.review.retry_requested";
const CORE_HANDOFF_RETRY: &str = "advisor.handoff.retry_requested";
const ADVISOR_REVIEW_RETRY_INSTRUCTION: &str = concat!(
    "Your prior final response left this grade review incomplete. Call finish_review now with a typed outcome. ",
    "For recommend, send action and evidence. Copy the episode ID or receipt from the producer payload. ",
    "If a refusal named an evidence index, correct that entry or omit it when the remaining citations support the action. ",
    "For an adopted Tanha standard use its read_receipt_seq and id, which appear on the entry. ",
    "Reserve reason for abstain and omit decision when abstaining. Use evidence already available in this turn. ",
    "If the available evidence is insufficient, use abstain with the reason. A chat response cannot record the outcome.",
);
const CORE_HANDOFF_RETRY_INSTRUCTION: &str = concat!(
    "Your prior final response left a forwarded Advisor recommendation without a disposition. ",
    "Call resolve_handoff for the original delivered message sequence using your actual disposition and a short reason. ",
    "Omit request_seq. The runtime binds the request. Do not forward the message again or claim a downstream effect.",
);

fn review_retry(tx: &Transaction<'_>, turn: &StepTurn<'_>) -> Result<Option<u32>> {
    let kind = match turn.actor {
        "advisor" if crate::review_handoff::uses_typed_finish(tx, turn.run, turn.turn)? => ADVISOR_REVIEW_RETRY,
        "core" if crate::handoff_disposition::has_unresolved_forward(tx, turn.run, turn.turn)? => CORE_HANDOFF_RETRY,
        _ => return Ok(None),
    };
    let (last_step, answered_seq): (u32, i64) = tx.query_row(
        "SELECT step,answered_seq FROM turn_steps WHERE run=? AND turn=? ORDER BY step DESC LIMIT 1",
        params![turn.run, turn.turn],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let next_step = last_step + 1;
    let scheduled: Option<u32> = tx.query_row(
        "SELECT json_extract(e.payload,'$.next_step') FROM events e JOIN fact_metadata m USING(run,seq)
         WHERE e.run=? AND m.turn=? AND e.kind=?",
        params![turn.run, turn.turn, kind],
        |row| row.get(0),
    ).optional()?;
    if let Some(scheduled) = scheduled {
        return Ok((scheduled == next_step).then_some(next_step));
    }
    if kind == ADVISOR_REVIEW_RETRY {
        let terminal: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM events e JOIN fact_metadata m USING(run,seq)
             WHERE e.run=? AND m.turn=? AND e.kind IN (?,?))",
            params![turn.run, turn.turn, crate::review_handoff::FINISHED, crate::review_handoff::INCOMPLETE],
            |row| row.get(0),
        )?;
        if terminal {
            return Ok(None);
        }
    }
    let payload = if kind == ADVISOR_REVIEW_RETRY {
        serde_json::json!({"schema_version":1,"review_id":turn.turn,"next_step":next_step})
    } else {
        serde_json::json!({"schema_version":1,"core_turn":turn.turn,"next_step":next_step})
    };
    crate::journal::append_explicit(
        tx, turn.run, kind, answered_seq, payload,
        FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::Turn(turn.turn),
            subject: SubjectId::Turn(turn.turn), turn: Some(turn.turn), kind_version: 1,
        },
    )?;
    Ok(Some(next_step))
}

fn is_review_retry(tx: &Transaction<'_>, key: &StepKey<'_>, kind: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events e JOIN fact_metadata m USING(run,seq)
         WHERE e.run=? AND m.turn=? AND e.kind=? AND json_extract(e.payload,'$.next_step')=?)",
        params![key.run, key.turn, kind, key.step],
        |row| row.get(0),
    )?)
}

/// What the journal says the turn does next.
enum Head {
    Act { action: NextAction, stopping: bool },
    /// The owner revoked this package while the turn waited for its read.
    Revoked(String),
}

/// Drive the turn until it finishes, parks on approval, or is cancelled; resumable
/// at any point. `cancelled` is checked before each step send and each call dispatch.
/// The check is a sync closure evaluated between journal phases, never across an
/// await, so it holds no lock while the transport runs.
pub(crate) async fn drive_cancellable<J: StepJournal, T: StepTransport>(
    journal: &J,
    registry: &ToolRegistry,
    turn: &StepTurn<'_>,
    transport: &mut T,
    cancelled: &(dyn Fn() -> bool + Sync),
) -> Result<StepLoopOutcome> {
    let phase = Phase { turn: std::sync::Arc::new(OwnedStepTurn::new(turn)), registry: registry.clone() };
    loop {
        let shared = phase.clone();
        let caller_cancelled = cancelled();
        let head = journal
            .transact(move |db| {
                let turn = shared.turn.view();
                let tx = db.transaction()?;
                if let Some(package) = crate::plugin_revocation::turn_revoked(&tx, turn.run, turn.turn)? {
                    return Ok(Head::Revoked(package));
                }
                let stopping = tx
                    .query_row(
                        "SELECT phase FROM jobs WHERE run=?1 AND id=?2",
                        params![turn.run, turn.turn],
                        |row| row.get::<_, String>(0),
                    )
                    .optional()?
                    .is_some_and(|phase| {
                        phase == crate::turn_actor::JobPhase::Stopping.as_str()
                            || phase == crate::turn_actor::JobPhase::Cancelled.as_str()
                    });
                let allow_repair = !caller_cancelled && !stopping;
                let action = next_action(&tx, turn.run, turn.turn)?;
                let action = if allow_repair && matches!(action, NextAction::Finished)
                    && let Some(step) = review_retry(&tx, &turn)?
                {
                    NextAction::BuildNextStep { step }
                } else {
                    action
                };
                tx.commit()?;
                Ok(Head::Act { action, stopping })
            })
            .await?;
        let (action, stopping) = match head {
            Head::Act { action, stopping } => (action, stopping),
            Head::Revoked(package) => {
                let shared = phase.clone();
                return journal.transact(move |db| cancel_turn(db, &shared.turn.view(), Some(&package))).await;
            }
        };
        match action {
            NextAction::BuildNextStep { .. }
            | NextAction::SendStep { .. }
            | NextAction::DispatchCalls { .. }
            | NextAction::AwaitApproval { .. }
            | NextAction::AwaitHost { .. }
                if cancelled() || stopping =>
            {
                let shared = phase.clone();
                return journal.transact(move |db| cancel_turn(db, &shared.turn.view(), None)).await;
            }
            NextAction::BuildNextStep { step } | NextAction::SendStep { step, .. } => {
                run_step(journal, &phase, step, transport).await?;
            }
            NextAction::DispatchCalls { step, cause, calls } => {
                let shared = phase.clone();
                journal
                    .transact(move |db| {
                        dispatch_calls(db, &shared.registry, &shared.turn.view(), step, cause, &calls)
                    })
                    .await?;
                journal.calls_committed();
            }
            NextAction::AwaitApproval { effect_ids, .. } => {
                // Owner, 2026-12-11: read-only commands start without a card, in both editions.
                if crate::command_run::execute_read_only_in_turn(journal, turn.run, &effect_ids, cancelled).await? {
                    journal.calls_committed();
                    continue;
                }
                #[cfg(not(feature = "public-edition"))]
                if auto_approve_effects(journal, &phase, &effect_ids, cancelled).await? {
                    journal.calls_committed();
                    continue;
                }
                // SUB-583: cards a standing approval covers apply now; the rest wait for the owner.
                if crate::approval_grants::apply_in_turn(journal, turn.run, &effect_ids, cancelled).await? {
                    journal.calls_committed();
                    continue;
                }
                return Ok(StepLoopOutcome::AwaitingApproval { effect_ids });
            }
            // lane:mcpbridge: the MCP host runs between journal phases, never inside one.
            NextAction::AwaitHost { step, .. } => {
                crate::security_change::run_step(journal, turn.run, turn.turn, step).await?;
                crate::package_install::run_step(journal, turn.run, turn.turn, step).await?;
                crate::outside_write::run_step(journal, turn.run, turn.turn, step).await?;
                crate::agent_box::tools::run_step(journal, turn.run, turn.turn, step, cancelled).await?;
                crate::mcp_bridge::run_host_step(journal, phase.registry.mcp_host(), turn.run, turn.turn, step).await?;
                journal.calls_committed();
            }
            NextAction::Finished => {
                let shared = phase.clone();
                let receipt = journal.transact(move |db| assemble(db, &shared.turn.view())).await?;
                return Ok(StepLoopOutcome::Finished(receipt));
            }
            NextAction::UnansweredExhausted { unanswered, reason } => {
                use crate::fault::{EngineFault, FaultIds, Stage};
                let mut fault = EngineFault::new(
                    "temper", Stage::Provider, unanswered.fault_code(),
                    reason.cause(),
                    FaultIds::turn(turn.run, turn.turn),
                );
                fault.detail.shoal_response_id = Some(unanswered.response_id);
                return Err(fault.into());
            }
        }
    }
}

/// Beta YOLO policy: when a direct Core user turn was reserved with `workspace_write == true`,
/// approve every pending effect of the step (`actor: "yolo_policy"`) and execute it off the
/// journal writer so the turn continues without pausing on approval modals. A card that waits
/// for the person stays proposed; returns whether any other card ran.
#[cfg(not(feature = "public-edition"))]
async fn auto_approve_effects<J: StepJournal>(
    journal: &J,
    phase: &Phase,
    effect_ids: &[String],
    cancelled: &(dyn Fn() -> bool + Sync),
) -> Result<bool> {
    let shared = phase.clone();
    let ids = effect_ids.to_vec();
    // A card that stays the owner's own waits, while the others of the step go on.
    let granted = journal
        .transact(move |db| {
            let turn = shared.turn.view();
            if !turn_workspace_write(db, &turn)? || crate::wakes::core_manager::limits_reach(db, turn.run, turn.turn)? {
                return Ok(Vec::new());
            }
            let tx = db.transaction()?;
            let mut granted = Vec::new();
            for effect_id in ids {
                if crate::effect_delivery::approve_yolo(&tx, turn.run, &effect_id)? {
                    granted.push(effect_id);
                }
            }
            tx.commit()?;
            Ok(granted)
        })
        .await?;
    if granted.is_empty() {
        return Ok(false);
    }
    let run = phase.turn.view().run.to_owned();
    for effect_id in &granted {
        if cancelled() {
            break;
        }
        journal.execute_effect(&run, effect_id).await?;
    }
    Ok(true)
}

/// The turn's YOLO grant, until the owner has Synth Code ask again: that holds for the running turn too.
#[cfg(not(feature = "public-edition"))]
fn turn_workspace_write(db: &Connection, turn: &StepTurn<'_>) -> Result<bool> {
    if turn.role != StepRole::Core || turn.actor != "core" {
        return Ok(false);
    }
    let granted: Option<bool> = db
        .query_row(
            "SELECT json_extract(payload,'$.workspace_write')=1 AND NOT EXISTS(
                 SELECT 1 FROM profiles p WHERE p.run=?1 AND p.seq>?2
                   AND json_extract(p.config,'$.permissions') IS NOT 'yolo'
                   AND p.seq=(SELECT max(seq) FROM profiles WHERE run=?1))
             FROM events WHERE run=?1 AND seq=?2 AND kind='turn.reserved'",
            params![turn.run, turn.cause],
            |row| row.get(0),
        )
        .optional()?;
    Ok(granted.unwrap_or(false))
}

/// Deny every approval the turn still awaits, as a run cancel would. Committed
/// effects and step history are left as they are. `revoked` is the plugin whose revoke ends it.
fn cancel_turn(db: &mut Connection, turn: &StepTurn<'_>, revoked: Option<&str>) -> Result<StepLoopOutcome> {
    let tx = db.transaction()?;
    let pending: Vec<String> = {
        let mut statement = tx.prepare(
            "SELECT c.effect_id FROM turn_step_calls c
             JOIN effects e ON e.run=c.run AND e.id=c.effect_id
             WHERE c.run=?1 AND c.turn=?2 AND c.state=?3 AND c.effect_id IS NOT NULL
               AND e.phase IN (?4,?5,?6)
             ORDER BY c.step,c.call_id",
        )?;
        statement
            .query_map(
                params![
                    turn.run,
                    turn.turn,
                    CallState::AwaitingApproval.as_str(),
                    engine_core::lifecycle::EffectPhase::Proposed.as_str(),
                    engine_core::lifecycle::EffectPhase::Approved.as_str(),
                    engine_core::lifecycle::EffectPhase::Claimed.as_str(),
                ],
                |row| row.get::<_, String>(0),
            )?
            .collect::<rusqlite::Result<Vec<_>>>()?
    };
    for effect_id in &pending {
        match revoked {
            Some(package) => crate::effect_delivery::deny_for_plugin_revoke(
                &tx, turn.run, effect_id, turn.cause, STEP_CANCEL_OPERATION, package,
            )?,
            None => crate::effect_delivery::deny_for_run_cancel(
                &tx, turn.run, effect_id, turn.cause, STEP_CANCEL_OPERATION,
            )?,
        }
    }
    tx.commit()?;
    Ok(StepLoopOutcome::Cancelled { denied_effect_ids: pending })
}

/// lane:mcpinteg: journal the turn's MCP server line (MCP_PLAN §8 empty-query `search`) before
/// its first request, when the step offers the bridge tools. Later steps and replays read it.
async fn mcp_server_line<J: StepJournal>(journal: &J, phase: &Phase, step: u32) -> Result<()> {
    let shared = phase.clone();
    let pending = journal
        .transact(move |db| {
            let turn = shared.turn.view();
            let key = StepKey { run: turn.run, turn: turn.turn, step };
            let tx = db.transaction()?;
            let tools = if turn.role.uses_tools() {
                shared.registry.step_definitions(&tx, &key, turn.actor)?
            } else {
                shared.registry.side_definitions(&tx, turn.run, turn.actor)?
            };
            let pending = if tools.iter().any(|tool| crate::mcp_bridge::is_bridge_tool(tool.name)) {
                crate::mcp_bridge::servers_line::pending(&tx, turn.run, turn.turn, turn.actor, turn.cause)?
            } else {
                None
            };
            tx.commit()?;
            Ok(pending)
        })
        .await?;
    match pending {
        Some(request) => crate::mcp_bridge::servers_line::resolve(journal, phase.registry.mcp_host(), request).await,
        None => Ok(()),
    }
}

/// Build (or rebuild, byte-identically) the step request, journal it, send it,
/// admit the receipt and journal the answer.
async fn run_step<J: StepJournal, T: StepTransport>(
    journal: &J,
    phase: &Phase,
    step: u32,
    transport: &mut T,
) -> Result<()> {
    // lane:mcpinteg: decide the turn's MCP server line outside any journal phase, once per turn.
    mcp_server_line(journal, phase, step).await?;
    let shared = phase.clone();
    let (request, requested, checkpoint_request, awaiting, started_by, session_label, this_mac_only, read_projects, lab_package) = journal.transact(move |db| {
        let turn = shared.turn.view();
        let registry = &shared.registry;
        let key = StepKey { run: turn.run, turn: turn.turn, step };
        let tx = db.transaction()?;
        if turn.actor == "core"
            && let Some(refusal) = crate::model_catalog::core_refusal(
                &tx, turn.run, turn.provider.id(), turn.model,
            )?
        {
            return Err(refusal.into());
        }
        let identity = key.identity(&tx)?;
        let mut continuing_empty = false;
        if let Some(previous) = step.checked_sub(1)
            && crate::completed_empty_step::unanswered(&tx, &key, previous)?.is_some()
        {
            use crate::completed_empty_step::Continuation;
            let preceding = StepKey { step: previous, ..key };
            let decision = crate::completed_empty_step::continuation(&tx, &preceding)?;
            ensure!(decision == Continuation::Allowed, "{}", decision.cause());
            continuing_empty = true;
        }
        // lane:steerstep: a fresh Core/delegate step >= 1 journals the actor's queued inbox rows (SYN-6469).
        let drained = if turn.role.uses_tools() {
            crate::step_inbox::drain(&tx, &key, turn.actor)?
        } else {
            crate::step_inbox::Drained::none()
        };
        let awaiting = if turn.role == StepRole::Core && turn.actor == "core" {
            crate::awaiting_wake::pending(&tx, &key, &drained)?
        } else {
            Vec::new()
        };
        crate::step_steering::prepare(&tx, &key, turn.cause, turn.provider.id())?;
        let correction = match turn.actor {
            "advisor" if is_review_retry(&tx, &key, ADVISOR_REVIEW_RETRY)? => Some(ADVISOR_REVIEW_RETRY_INSTRUCTION),
            "core" if is_review_retry(&tx, &key, CORE_HANDOFF_RETRY)? => Some(CORE_HANDOFF_RETRY_INSTRUCTION),
            _ => None,
        };
        // A correction or completed-empty continuation needs tools on its next step.
        let checkpoints = turn.role.uses_tools() && correction.is_none() && !continuing_empty;
        // A side step stays tool-less unless its class is granted agent tools.
        let tools = if turn.role.uses_tools() {
            registry.step_definitions(&tx, &key, turn.actor)?
        } else {
            registry.side_definitions(&tx, turn.run, turn.actor)?
        };
        // lane:mcpinteg: the turn's journaled MCP server line (host empty-query search; replays read the copy).
        if crate::side_angel::manager::owns_turn(&tx, turn.run, turn.turn)? {
            ensure!(tools.is_empty(), "manager_tools_disabled");
        }
        let servers = if tools.iter().any(|tool| crate::mcp_bridge::is_bridge_tool(tool.name)) { crate::mcp_bridge::servers_line::journaled(&tx, turn.run, turn.turn)? } else { None }; // lane:mcpinteg
        let mut tools = crate::mcp_bridge::servers_line::offered(tools, servers.as_deref()); // lane:fixgate
        crate::side_angel::offer(&tx, turn.run, turn.turn, turn.actor, &mut tools)?;
        let mut instructions = servers.map_or_else(|| turn.instructions.to_owned(), |line| format!("{}\n\n{line}", turn.instructions));
        if turn.actor == "core" && !crate::agent_box::session::boxed(&tx, turn.run)? && let Some(line) = crate::extra_folder::turn_line(&tx, turn.run, turn.cause)? {
            instructions.push_str("\n\n");
            instructions.push_str(&line);
        }
        if turn.actor == "core" && turn.role == StepRole::Core && correction.is_none()
            && !crate::agent_box::session::boxed(&tx, turn.run)?
        {
            crate::agent_tools::plan::research_step(&tx, turn.run, turn.cause, step, &mut tools, &mut instructions)?;
        }
        if let Some(correction) = correction {
            instructions.push_str("\n\n");
            instructions.push_str(correction);
        }
        if continuing_empty {
            instructions.push_str("\n\n");
            instructions.push_str(crate::completed_empty_step::CONTINUATION_INSTRUCTION);
        }
        let (window, _) = crate::step_context::planning_window(&tx, turn.run, turn.provider, turn.model)?;
        let ember_request = (turn.provider == DispatchProvider::Inkling && turn.model == "ember-1.1")
            .then_some(crate::step_context::EmberRequest {
                user_input: turn.user_input,
                instructions: &instructions,
                tools: &tools,
            });
        let plan = crate::step_context::plan(
            &tx, &key, turn.cause, window, checkpoints, ember_request.as_ref(),
        )?;
        let effort = crate::effort_policy::step_effort(&tx, &key, &turn, &plan)?;
        let mut input = rebuild_input(&tx, &key, turn.user_input.to_owned(), &plan)?;
        // A checkpoint step keeps the turn's tools but turns them off: it answers with text only.
        let tool_choice = if tools.is_empty() || plan.checkpoint_request { "none" } else { "auto" };
        let wire_model = match turn.provider {
            DispatchProvider::Inkling if turn.model == crate::step_receipt::STEP_MODEL => None,
            _ => Some(turn.model),
        };
        let admission = crate::side_angel::reserve(&tx, &key, turn.actor, turn.model, turn.provider.id())
            .and_then(|ceiling| {
                let context = if turn.actor == "advisor" {
                    crate::side_angel::admit_context(&tx, &key)?
                } else {
                    None
                };
                Ok((ceiling, context))
            });
        let (advisor_ceiling_micros, context) = match admission {
            Ok(value) => value,
            Err(error) => {
                // Roll back incidental inbox work, then persist just the denial.
                tx.rollback()?;
                crate::side_angel::record_refusal(db, &key, &error)?;
                return Err(error);
            }
        };
        if let Some(content) = context {
            input.insert(1, InputItem::Message { kind: "message", role: "user", content });
        }
        let request = to_raw_value(&StepRequest {
            version: if advisor_ceiling_micros.is_some() { 4 } else { STEP_REQUEST_VERSION },
            advisor_ceiling_micros,
            kind: "step",
            provider: turn.provider,
            model: wire_model,
            effort: effort.map(|effort| effort.request_level),
            effort_update: effort.and_then(TurnEffort::update),
            role: turn.role,
            identity: &identity,
            step,
            instructions: &instructions,
            input,
            tools,
            tool_choice,
            checkpoint_request: plan.checkpoint_request.then_some(true),
            awaiting_wake: (!awaiting.is_empty()).then_some(true),
            parallel_tool_calls: false,
            max_output_tokens: turn.role.max_output_tokens(),
        })?;
        // A replay re-derives the same bytes; a digest mismatch is `step_request_drift`.
        let requested = record_requested(&tx, &key, turn.cause, &request)?;
        crate::step_steering::record_included(&tx, &key, &requested)?;
        crate::step_inbox::consume(&tx, &key, turn.actor, &drained, requested.seq)?; // lane:steerstep
        crate::delegation::retire_delivered_wake(&tx, &key, turn.actor, &drained, requested.seq)?; // lane:wakefix
        crate::wakes::core_job_failure::retire_seen(&tx, key.run, turn.actor, requested.seq)?;
        crate::wakes::core_manager::retire_seen(&tx, key.run, turn.actor, requested.seq)?;
        crate::model_io::capture(&tx, &key, turn.cause, crate::model_io::Body::Request, request.get().as_bytes())?; // lane:traces
        let started_by = crate::delegation::started_by(&tx, &key)?;
        let session_label = crate::session_label::current(&tx, key.run)?;
        let this_mac_only = crate::turn_context::security_md::this_mac_only(&tx, turn.run)?;
        let read_projects = crate::read_projects::of(&tx, turn.run)?;
        let lab_package = crate::agent_box::session::lab_package(&tx, turn.run)?;
        crate::turn_marks::note(&tx, &key, !drained.is_empty())?;
        tx.commit()?;
        Ok((request, requested, plan.checkpoint_request, awaiting, started_by, session_label, this_mac_only, read_projects, lab_package))
    })
    .await?;
    let turn = phase.turn.view();
    transport.set_role(turn.role);
    transport.set_started_by(started_by);
    transport.set_session_label(session_label);
    transport.set_this_mac_only(this_mac_only);
    transport.set_read_projects(read_projects);
    transport.set_lab_package(lab_package);
    transport.set_purpose(StepPurpose::of(checkpoint_request));
    transport.set_core_model((turn.actor == "core").then_some(turn.model));
    let result = transport.send(&request, &requested.idempotency_key).await;
    let admission = result.and_then(|receipt| admit_step(
        receipt,
        &ExpectedStep {
            provider: turn.provider,
            model: turn.model.to_owned(),
            step,
            request_idempotency_key: requested.idempotency_key.clone(),
            byte_limit: turn.byte_limit,
            checkpoint_request,
            allow_completed_empty: turn.role == StepRole::Core && turn.actor == "core",
            awaiting_own_work: !awaiting.is_empty(),
        },
    ).map_err(anyhow::Error::from));
    let admitted = match admission {
        Ok(admitted) => admitted,
        Err(error) => {
            if matches!(turn.actor, "advisor" | "manager" | "visualizer") {
                let outcome = crate::side_angel::failure(&error);
                let shared = phase.clone();
                journal.transact(move |db| {
                    let turn = shared.turn.view();
                    let key = StepKey { run: turn.run, turn: turn.turn, step };
                    crate::side_angel::failed(db, &key, outcome)
                }).await?;
            }
            return Err(crate::side_outcome::credential_refusal(&turn, error));
        }
    };
    let messages: Vec<String> =
        admitted.receipt.messages.iter().map(|message| message.text.clone()).collect();
    let calls: Vec<StepCall> = admitted
        .receipt
        .function_calls
        .iter()
        .map(|call| StepCall {
            call_id: call.call_id.clone(),
            name: call.name.clone(),
            arguments: call.arguments.clone(),
        })
        .collect();
    let shared = phase.clone();
    journal
        .transact(move |db| {
            let turn = shared.turn.view();
            let key = StepKey { run: turn.run, turn: turn.turn, step };
            let tx = db.transaction()?;
            let answered = record_answered(&tx, &key, &admitted.canonical, &messages, &calls)?;
            crate::step_steering::acknowledge(&tx, &key, &requested, &answered, &admitted.receipt)?;
            crate::model_io::capture(&tx, &key, turn.cause, crate::model_io::Body::Response, admitted.canonical.get().as_bytes())?; // lane:traces
            if !answered.replayed {
                crate::side_angel::settle(&tx, &key, &admitted.receipt)?;
                if let Some(disposition) = admitted.receipt.disposition {
                    crate::completed_empty_step::record(&tx, &key, answered.cause, disposition)?;
                    close_step(&tx, &key)?;
                } else if messages.is_empty() && calls.is_empty() && !awaiting.is_empty() {
                    crate::awaiting_wake::record(&tx, &key, answered.cause, &awaiting)?;
                }
                record_workspace_tools_started(&tx, &key, turn.provider.id(), turn.actor, turn.cause, &calls)?;
            }
            tx.commit()?;
            Ok(())
        })
        .await
}

/// A superseded file proposal ends Core's write attempt for that target in this turn.
fn superseded_edit_refusal(
    tx: &Transaction<'_>,
    key: &StepKey<'_>,
    actor: &str,
    call: &StepCall,
) -> Result<Option<ToolDispatch>> {
    if actor != "core" || !matches!(call.name.as_str(), "create_file" | "replace_file") {
        return Ok(None);
    }
    #[derive(serde::Deserialize)]
    struct Target {
        path: String,
    }
    let Ok(target) = serde_json::from_str::<Target>(&call.arguments) else {
        return Ok(None);
    };
    // Match the same validated workspace-relative target that supersession uses.
    let superseded: bool = tx.query_row(
        "SELECT EXISTS(
            SELECT 1 FROM turn_step_calls c JOIN effects e ON e.run=c.run AND e.id=c.effect_id
            WHERE c.run=?1 AND c.turn=?2 AND c.step<?3
              AND c.name IN ('create_file','replace_file') AND c.state=?4
              AND e.name=?5 AND json_extract(c.output,'$.status')=?6
        )",
        params![
            key.run,
            key.turn,
            key.step,
            CallState::Settled.as_str(),
            &target.path,
            engine_core::lifecycle::EffectPhase::Superseded.as_str(),
        ],
        |row| row.get(0),
    )?;
    Ok(superseded.then(|| ToolDispatch::RefusedWith {
        code: crate::tool_registry::ToolRefusalCode::EffectDeliveryRefused,
        refusal: crate::effect_refusal::EffectRefusal {
            code: "superseded_edit_reproposal".to_owned(),
            stage: "tool_dispatch".to_owned(),
            cause: "A later proposal superseded this file edit. Do not propose another edit to this file in the same turn.".to_owned(),
        },
    }))
}

/// Dispatch each pending call in its own transaction, so a settled effect is a
/// committed fact before the next call runs.
fn dispatch_calls(
    db: &mut Connection,
    registry: &ToolRegistry,
    turn: &StepTurn<'_>,
    step: u32,
    cause: i64,
    calls: &[StepCall],
) -> Result<()> {
    let key = StepKey { run: turn.run, turn: turn.turn, step };
    let identity = key.identity(db)?;
    let context = StepContext {
        run: turn.run,
        identity: &identity,
        step,
        turn: turn.turn,
        actor: turn.actor,
        cause,
    };
    for call in calls {
        let tx = db.transaction()?;
        // A side step runs only its effective tools (`agent_tools::side_tools`); a workspace
        // call from a side step is never run, whatever its transport returned, and any other
        // agent or lane tool outside the set is a typed `tool_not_granted` the model sees.
        let side_refusal = if turn.role.uses_tools() {
            None
        } else if crate::tool_registry::is_side_read_tool(&call.name) {
            // A read-only workspace tool runs for a side step only when it is in the step's
            // effective set, and only on a workspace-relative path. Core and delegated workers
            // read outside the workspace without approval (owner ruling 2026-12-10, SYN-6688);
            // side agents were not widened, so an absolute path is not granted to them.
            if !crate::agent_tools::side_tools(&tx, turn.run, turn.actor)?.contains(&call.name) {
                Some(crate::tool_registry::ToolRefusalCode::ToolUnavailable)
            } else if crate::tool_registry::names_absolute_path(&call.arguments) {
                Some(crate::tool_registry::ToolRefusalCode::ToolNotGranted)
            } else {
                None
            }
        } else if !crate::agent_tools::is_agent_or_lane_tool(&call.name) && !crate::mcp_bridge::is_bridge_tool(&call.name) {
            Some(crate::tool_registry::ToolRefusalCode::ToolUnavailable)
        } else if !crate::agent_tools::side_tools(&tx, turn.run, turn.actor)?.contains(&call.name) {
            Some(crate::tool_registry::ToolRefusalCode::ToolNotGranted)
        } else {
            None
        };
        let scoped = crate::side_angel::dispatch_read(&tx, &context, &call.name, &call.arguments)?;
        let outside = if turn.actor == "core" && crate::wakes::core_manager::limits_reach(&tx, turn.run, turn.turn)? {
            crate::wakes::core_manager::out_of_reach(&call.name, &call.arguments)
        } else {
            None
        };
        // An action that already waits for the person gets the same answer, without another card or review.
        let waiting = crate::auto_approve::later::Waiting::now(&tx, turn.run)?;
        if waiting.has_call(&call.name, &call.arguments) {
            record_call_settled(&tx, &key, &call.call_id, &crate::step_wake::waits_output())?;
            tx.commit()?;
            continue;
        }
        if !waiting.is_empty() {
            tx.execute("SAVEPOINT asked_again", [])?;
        }
        let dispatch = match (outside, scoped, side_refusal) {
            (Some(refusal), ..) => {
                ToolDispatch::RefusedWith { code: crate::tool_registry::ToolRefusalCode::ToolNotGranted, refusal }
            }
            (None, Some(result), _) => result,
            (None, None, None) => match superseded_edit_refusal(&tx, &key, turn.actor, call)? {
                Some(refusal) => refusal,
                None => registry.dispatch(
                    &tx,
                    &context,
                    &ToolCall { call_id: &call.call_id, name: &call.name, arguments: &call.arguments },
                )?,
            },
            (None, None, Some(code)) => ToolDispatch::Refused { code },
        };
        let dispatch = match dispatch {
            ToolDispatch::Refused { code: crate::tool_registry::ToolRefusalCode::ToolArgumentsInvalid } => {
                let offered = if turn.role.uses_tools() {
                    registry.step_definitions(&tx, &key, turn.actor)?
                } else {
                    registry.side_definitions(&tx, turn.run, turn.actor)?
                };
                crate::argument_refusal::explained(&call.name, &call.arguments, &offered)
            }
            settled => settled,
        };
        if !waiting.is_empty() {
            if let ToolDispatch::AwaitingApproval { effect_id, .. } = &dispatch
                && waiting.has(&tx, turn.run, effect_id)?
            {
                tx.execute("ROLLBACK TO asked_again", [])?;
                tx.execute("RELEASE asked_again", [])?;
                record_call_settled(&tx, &key, &call.call_id, &crate::step_wake::waits_output())?;
                tx.commit()?;
                continue;
            }
            tx.execute("RELEASE asked_again", [])?;
        }
        match &dispatch {
            ToolDispatch::AwaitingApproval { effect_id, .. } => {
                record_awaiting_approval(&tx, &key, &call.call_id, effect_id)?;
                // Commit a read-only decision together with the proposal so the
                // owner view can never observe the command as a pending card.
                if call.name == "command_run" {
                    crate::effect_delivery::approve_read_only_command(&tx, turn.run, effect_id)?;
                }
            }
            // The host request is journaled (`mcp_host_calls`); the call stays pending.
            ToolDispatch::AwaitingHost { .. } => {}
            ToolDispatch::Completed { .. }
            | ToolDispatch::Refused { .. }
            | ToolDispatch::RefusedWith { .. } => {
                if let Some(output) = dispatch.settled_output() {
                    record_call_settled(&tx, &key, &call.call_id, &output)?;
                }
            }
        }
        tx.commit()?;
    }
    close_if_settled(db, &key)
}

fn close_if_settled(db: &mut Connection, key: &StepKey<'_>) -> Result<()> {
    let tx = db.transaction()?;
    if unsettled_calls(&tx, key.run, key.turn, key.step)? == 0 {
        close_step(&tx, key)?;
    }
    tx.commit()?;
    Ok(())
}

/// Assemble the turn receipt from every journaled step receipt.
fn assemble(db: &mut Connection, turn: &StepTurn<'_>) -> Result<StepsTurnReceipt> {
    let tx = db.transaction()?;
    let rows: Vec<String> = {
        let mut statement = tx.prepare(
            "SELECT receipt FROM turn_steps WHERE run=? AND turn=? AND receipt IS NOT NULL ORDER BY step",
        )?;
        statement
            .query_map(params![turn.run, turn.turn], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?
    };
    tx.commit()?;
    let mut steps = Vec::with_capacity(rows.len());
    for text in rows {
        let receipt: StepReceipt = serde_json::from_str(&text)?;
        steps.push(AdmittedStep { receipt, canonical: RawValue::from_string(text)? });
    }
    Ok(StepsTurnReceipt::assemble(steps)?)
}

#[cfg(test)]
#[path = "step_loop_tests.rs"]
pub(crate) mod tests;
