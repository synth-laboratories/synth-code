//! The journaled Inkling step loop (TEMPER_TOOL_LOOP.md §1-§6).
//!
//! A turn is a sequence of steps. Every step boundary is a journal commit, so the
//! loop resumes purely from `turn_steps::next_action`: a requested-but-unanswered
//! step is re-sent under its journaled idempotency key (the digest check refuses
//! drift), a settled effect is never redispatched, and a pending approval parks the
//! turn until `step_wake::settle_step_effect` records the owner's verdict.

use anyhow::Result;
use rusqlite::{Connection, params};
use serde::Serialize;
use serde_json::value::{RawValue, to_raw_value};

use crate::{
    roles::DispatchProvider,
    step_receipt::{AdmittedStep, ExpectedStep, StepReceipt, StepsTurnReceipt, admit_step},
    tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRegistry},
    turn_steps::{
        InputItem, NextAction, StepCall, StepFault, StepFaultCode, StepKey, close_step, next_action,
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

    const fn uses_tools(self) -> bool {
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
    pub(crate) effort: Option<&'a str>,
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
    kind: &'static str,
    provider: DispatchProvider,
    #[serde(skip_serializing_if = "Option::is_none")]
    model: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    effort: Option<&'a str>,
    role: StepRole,
    identity: &'a str,
    step: u32,
    instructions: &'a str,
    input: Vec<InputItem>,
    tools: Vec<FunctionTool>,
    tool_choice: &'static str,
    parallel_tool_calls: bool,
    max_output_tokens: u32,
}

/// Sends one step request to a fresh adapter process and returns its terminal
/// `step.receipt`. Streaming frames are surfaced by the implementation; a fault
/// frame is an `Err`. Cancellation kills the adapter and returns `Err`.
pub(crate) trait StepTransport {
    fn set_role(&mut self, _role: StepRole) {}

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

    /// Execute an already-approved effect off the journal writer (beta YOLO mode).
    ///
    /// Production `Journal` routes through `Command::Execute` on `EffectLanes` (dedicated
    /// effect worker thread, serialized per run). In-process test journals settle inline.
    /// A typed delivery refusal that already settled the step call returns `Ok(())`; any
    /// unsettled fault propagates as `Err`.
    #[cfg(not(feature = "public-edition"))]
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

#[cfg(not(feature = "public-edition"))]
pub(crate) fn step_call_settled(db: &Connection, run: &str, effect_id: &str) -> Result<bool> {
    use rusqlite::OptionalExtension as _;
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
    effort: Option<String>,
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
            effort: turn.effort.map(str::to_owned),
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
            effort: self.effort.as_deref(),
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
        let action = journal
            .transact(move |db| {
                let turn = shared.turn.view();
                let tx = db.transaction()?;
                let action = next_action(&tx, turn.run, turn.turn)?;
                tx.commit()?;
                Ok(action)
            })
            .await?;
        match action {
            NextAction::BuildNextStep { .. }
            | NextAction::SendStep { .. }
            | NextAction::DispatchCalls { .. }
            | NextAction::AwaitApproval { .. }
            | NextAction::AwaitHost { .. }
                if cancelled() =>
            {
                let shared = phase.clone();
                return journal.transact(move |db| cancel_turn(db, &shared.turn.view())).await;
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
                #[cfg(not(feature = "public-edition"))]
                if auto_approve_effects(journal, &phase, &effect_ids, cancelled).await? {
                    journal.calls_committed();
                    continue;
                }
                return Ok(StepLoopOutcome::AwaitingApproval { effect_ids });
            }
            // lane:mcpbridge: the MCP host runs between journal phases, never inside one.
            NextAction::AwaitHost { step, .. } => {
                crate::mcp_bridge::run_host_step(journal, phase.registry.mcp_host(), turn.run, turn.turn, step).await?;
                journal.calls_committed();
            }
            NextAction::Finished => {
                let shared = phase.clone();
                let receipt = journal.transact(move |db| assemble(db, &shared.turn.view())).await?;
                return Ok(StepLoopOutcome::Finished(receipt));
            }
            NextAction::StepBudgetExhausted { budget } => {
                return Err(StepFault {
                    code: StepFaultCode::BudgetExhausted,
                    run: turn.run.to_owned(),
                    turn: turn.turn.to_owned(),
                    step: budget,
                    cause: "the last step still asked for tools".to_owned(),
                }
                .into());
            }
        }
    }
}

/// Beta YOLO policy: when a direct Core user turn was reserved with `workspace_write == true`,
/// approve every pending effect of the step (`actor: "yolo_policy"`) and execute it off the
/// journal writer so the turn continues without pausing on approval modals.
#[cfg(not(feature = "public-edition"))]
async fn auto_approve_effects<J: StepJournal>(
    journal: &J,
    phase: &Phase,
    effect_ids: &[String],
    cancelled: &(dyn Fn() -> bool + Sync),
) -> Result<bool> {
    let shared = phase.clone();
    let ids = effect_ids.to_vec();
    let granted = journal
        .transact(move |db| {
            let turn = shared.turn.view();
            if !turn_workspace_write(db, &turn)? {
                return Ok(false);
            }
            let tx = db.transaction()?;
            for effect_id in &ids {
                crate::effect_delivery::approve_yolo(&tx, turn.run, effect_id)?;
            }
            tx.commit()?;
            Ok(true)
        })
        .await?;
    if !granted {
        return Ok(false);
    }
    let run = phase.turn.view().run.to_owned();
    for effect_id in effect_ids {
        if cancelled() {
            break;
        }
        journal.execute_effect(&run, effect_id).await?;
    }
    Ok(true)
}

#[cfg(not(feature = "public-edition"))]
fn turn_workspace_write(db: &Connection, turn: &StepTurn<'_>) -> Result<bool> {
    use rusqlite::OptionalExtension as _;
    if turn.role != StepRole::Core || turn.actor != "core" {
        return Ok(false);
    }
    let granted: Option<bool> = db
        .query_row(
            "SELECT json_extract(payload,'$.workspace_write')=1 FROM events
             WHERE run=?1 AND seq=?2 AND kind='turn.reserved'",
            params![turn.run, turn.cause],
            |row| row.get(0),
        )
        .optional()?;
    Ok(granted.unwrap_or(false))
}

/// Deny every approval the turn still awaits, as a run cancel would. Committed
/// effects and step history are left as they are.
fn cancel_turn(db: &mut Connection, turn: &StepTurn<'_>) -> Result<StepLoopOutcome> {
    let tx = db.transaction()?;
    let pending: Vec<String> = {
        let mut statement = tx.prepare(
            "SELECT effect_id FROM turn_step_calls
             WHERE run=?1 AND turn=?2 AND state=?3 AND effect_id IS NOT NULL
             ORDER BY step,call_id",
        )?;
        statement
            .query_map(params![turn.run, turn.turn, CallState::AwaitingApproval.as_str()], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?
    };
    for effect_id in &pending {
        crate::effect_delivery::deny_for_run_cancel(
            &tx,
            turn.run,
            effect_id,
            turn.cause,
            STEP_CANCEL_OPERATION,
        )?;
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
    let (request, requested) = journal.transact(move |db| {
        let turn = shared.turn.view();
        let registry = &shared.registry;
        let key = StepKey { run: turn.run, turn: turn.turn, step };
        let tx = db.transaction()?;
        let identity = key.identity(&tx)?;
        // lane:steerstep: a fresh Core/delegate step >= 1 journals the actor's queued inbox rows (SYN-6469).
        let drained = if turn.role.uses_tools() {
            crate::step_inbox::drain(&tx, &key, turn.actor)?
        } else {
            crate::step_inbox::Drained::none()
        };
        let input = rebuild_input(&tx, turn.run, turn.turn, turn.user_input.to_owned())?;
        // A side step stays tool-less unless its class is granted agent tools.
        let tools = if turn.role.uses_tools() {
            registry.step_definitions(&tx, &key, turn.actor)?
        } else {
            registry.side_definitions(&tx, turn.run, turn.actor)?
        };
        // lane:mcpinteg: the turn's journaled MCP server line (host empty-query search; replays read the copy).
        let servers = if tools.iter().any(|tool| crate::mcp_bridge::is_bridge_tool(tool.name)) { crate::mcp_bridge::servers_line::journaled(&tx, turn.run, turn.turn)? } else { None }; // lane:mcpinteg
        let tools = crate::mcp_bridge::servers_line::offered(tools, servers.as_deref()); // lane:fixgate
        let tool_choice = if tools.is_empty() { "none" } else { "auto" };
        let instructions = servers.map_or_else(|| turn.instructions.to_owned(), |line| format!("{}\n\n{line}", turn.instructions));
        let wire_model = match turn.provider {
            DispatchProvider::Inkling if turn.model == crate::step_receipt::STEP_MODEL => None,
            _ => Some(turn.model),
        };
        let request = to_raw_value(&StepRequest {
            version: STEP_REQUEST_VERSION,
            kind: "step",
            provider: turn.provider,
            model: wire_model,
            effort: turn.effort,
            role: turn.role,
            identity: &identity,
            step,
            instructions: &instructions,
            input,
            tools,
            tool_choice,
            parallel_tool_calls: false,
            max_output_tokens: turn.role.max_output_tokens(),
        })?;
        // A replay re-derives the same bytes; a digest mismatch is `step_request_drift`.
        let requested = record_requested(&tx, &key, turn.cause, &request)?;
        crate::step_inbox::consume(&tx, &key, turn.actor, &drained, requested.seq)?; // lane:steerstep
        crate::delegation::retire_delivered_wake(&tx, &key, turn.actor, &drained, requested.seq)?; // lane:wakefix
        crate::model_io::capture(&tx, &key, turn.cause, crate::model_io::Body::Request, request.get().as_bytes())?; // lane:traces
        tx.commit()?;
        Ok((request, requested))
    })
    .await?;
    let turn = phase.turn.view();
    transport.set_role(turn.role);
    let receipt = transport.send(&request, &requested.idempotency_key).await?;
    let admitted = admit_step(
        receipt,
        &ExpectedStep {
            provider: turn.provider,
            model: turn.model.to_owned(),
            step,
            request_idempotency_key: requested.idempotency_key,
            byte_limit: turn.byte_limit,
        },
    )?;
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
            crate::model_io::capture(&tx, &key, turn.cause, crate::model_io::Body::Response, admitted.canonical.get().as_bytes())?; // lane:traces
            if !answered.replayed {
                record_workspace_tools_started(&tx, &key, turn.actor, turn.cause, &calls)?;
            }
            tx.commit()?;
            Ok(())
        })
        .await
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
        } else if !crate::agent_tools::is_agent_or_lane_tool(&call.name) && !crate::mcp_bridge::is_bridge_tool(&call.name) {
            Some(crate::tool_registry::ToolRefusalCode::ToolUnavailable)
        } else if !crate::agent_tools::side_tools(&tx, turn.run, turn.actor)?.contains(&call.name) {
            Some(crate::tool_registry::ToolRefusalCode::ToolNotGranted)
        } else {
            None
        };
        let dispatch = match side_refusal {
            None => registry.dispatch(
                &tx,
                &context,
                &ToolCall { call_id: &call.call_id, name: &call.name, arguments: &call.arguments },
            )?,
            Some(code) => ToolDispatch::Refused { code },
        };
        match &dispatch {
            ToolDispatch::AwaitingApproval { effect_id, .. } => {
                record_awaiting_approval(&tx, &key, &call.call_id, effect_id)?;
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
