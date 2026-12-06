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
        rebuild_input, record_answered, record_awaiting_approval, record_call_settled,
        record_requested, record_workspace_tools_started,
    },
};

/// Core/delegate steps carry file content in `arguments` (§6).
const TOOL_STEP_MAX_OUTPUT_TOKENS: u32 = 12_288;
/// The step frame protocol version Rust sends (§2).
const STEP_REQUEST_VERSION: u8 = 3;

/// The fixed Temper system preamble of every stepped turn. The turn's dispatch
/// context travels as the user message, so a rebuilt request is byte-identical.
pub(crate) const STEP_INSTRUCTIONS: &str = "You are a Synth Code agent working in the owner's workspace. \
Use the workspace tools to read and change files. Every edit is proposed to the owner and runs only after \
approval. A tool output with status denied or refused means the owner or the engine declined that call: \
do not retry the same edit; adjust the plan or explain. When the work is done, reply with a short summary.";

/// Roles that run the tool loop. The side role stays single-shot and tool-less.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum StepRole {
    Core,
    Delegate,
}

/// The fixed facts of one Inkling turn the loop drives.
pub(crate) struct StepTurn<'a> {
    pub(crate) run: &'a str,
    pub(crate) turn: &'a str,
    pub(crate) actor: &'a str,
    pub(crate) role: StepRole,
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
            }
            NextAction::AwaitApproval { effect_ids, .. } => {
                return Ok(StepLoopOutcome::AwaitingApproval { effect_ids });
            }
            NextAction::Finished => {
                let shared = phase.clone();
                let receipt = journal.transact(move |db| assemble(db, &shared.turn.view())).await?;
                return Ok(StepLoopOutcome::Finished(receipt));
            }
            NextAction::StepBudgetExhausted => {
                return Err(StepFault {
                    code: StepFaultCode::BudgetExhausted,
                    run: turn.run.to_owned(),
                    turn: turn.turn.to_owned(),
                    step: crate::turn_steps::STEP_BUDGET,
                    cause: "the last step still asked for tools".to_owned(),
                }
                .into());
            }
        }
    }
}

/// Deny every approval the turn still awaits, as a run cancel would. Committed
/// effects and step history are left as they are.
fn cancel_turn(db: &mut Connection, turn: &StepTurn<'_>) -> Result<StepLoopOutcome> {
    let tx = db.transaction()?;
    let pending: Vec<String> = {
        let mut statement = tx.prepare(
            "SELECT effect_id FROM turn_step_calls
             WHERE run=? AND turn=? AND state='awaiting_approval' AND effect_id IS NOT NULL
             ORDER BY step,call_id",
        )?;
        statement
            .query_map(params![turn.run, turn.turn], |row| row.get::<_, String>(0))?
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

/// Build (or rebuild, byte-identically) the step request, journal it, send it,
/// admit the receipt and journal the answer.
async fn run_step<J: StepJournal, T: StepTransport>(
    journal: &J,
    phase: &Phase,
    step: u32,
    transport: &mut T,
) -> Result<()> {
    let shared = phase.clone();
    let (request, requested) = journal.transact(move |db| {
        let turn = shared.turn.view();
        let registry = &shared.registry;
        let key = StepKey { run: turn.run, turn: turn.turn, step };
        let identity = key.identity();
        let tx = db.transaction()?;
        let input = rebuild_input(&tx, turn.run, turn.turn, turn.user_input.to_owned())?;
        let request = to_raw_value(&StepRequest {
            version: STEP_REQUEST_VERSION,
            kind: "step",
            provider: DispatchProvider::Inkling,
            role: turn.role,
            identity: &identity,
            step,
            instructions: turn.instructions,
            input,
            tools: registry.step_definitions(&tx, &key)?,
            tool_choice: "auto",
            parallel_tool_calls: false,
            max_output_tokens: TOOL_STEP_MAX_OUTPUT_TOKENS,
        })?;
        // A replay re-derives the same bytes; a digest mismatch is `step_request_drift`.
        let requested = record_requested(&tx, &key, turn.cause, &request)?;
        tx.commit()?;
        Ok((request, requested))
    })
    .await?;
    let turn = phase.turn.view();
    let receipt = transport.send(&request, &requested.idempotency_key).await?;
    let admitted = admit_step(
        receipt,
        &ExpectedStep {
            provider: DispatchProvider::Inkling,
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
    let identity = key.identity();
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
        let dispatch = registry.dispatch(
            &tx,
            &context,
            &ToolCall { call_id: &call.call_id, name: &call.name, arguments: &call.arguments },
        )?;
        match &dispatch {
            ToolDispatch::AwaitingApproval { effect_id, .. } => {
                record_awaiting_approval(&tx, &key, &call.call_id, effect_id)?;
            }
            ToolDispatch::Completed { .. } | ToolDispatch::Refused { .. } => {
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
    let open: i64 = tx.query_row(
        "SELECT COUNT(*) FROM turn_step_calls WHERE run=? AND turn=? AND step=? AND state<>'settled'",
        params![key.run, key.turn, key.step],
        |row| row.get(0),
    )?;
    if open == 0 {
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
