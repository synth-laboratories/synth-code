//! The journaled Temper step state machine: one row per `(run, turn, step)`.
//!
//! Contract: `docs/engine-v2/TEMPER_TOOL_LOOP.md` sections 1 and 5. Every boundary between
//! "model asked" and "effect performed" is a committed row plus a journal fact, so a restart
//! rebuilds the next action and the next request from SQLite alone. These are pure transaction
//! functions; the step loop in `turn_actor.rs` (lane L1b) is the caller.
#![cfg_attr(not(test), allow(dead_code))]

use crate::adapter_frames::{Tool, ToolOutcome};
use crate::journal::append_explicit;
use crate::turn_facts::{AdapterFact, TurnFacts};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Result, ensure};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};
use std::fmt;

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS turn_steps(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL CHECK(step >= 0),
    request_digest TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('requested','answered','closed')),
    requested_seq INTEGER NOT NULL,
    answered_seq INTEGER,
    receipt TEXT,
    messages TEXT,
    PRIMARY KEY(run,turn,step)
);
CREATE TABLE IF NOT EXISTS turn_step_calls(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    name TEXT NOT NULL,
    arguments TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','awaiting_approval','settled')),
    effect_id TEXT,
    output TEXT,
    PRIMARY KEY(run,turn,step,call_id),
    UNIQUE(run,turn,step,ordinal),
    FOREIGN KEY(run,turn,step) REFERENCES turn_steps(run,turn,step)
);";

/// Steps one turn may take before it fails with `step_budget_exhausted` (contract section 6).
pub(crate) const STEP_BUDGET: u32 = 32;

pub(crate) const STEP_REQUESTED: &str = "step.requested";
pub(crate) const STEP_ANSWERED: &str = "step.answered";
pub(crate) const STEP_CLOSED: &str = "step.closed";
pub(crate) const TOOL_APPROVAL_PENDING: &str = "tool.approval_pending";
pub(crate) const TOOL_SETTLED: &str = "tool.settled";

/// Typed step-loop faults; each is a stable wire code plus the step it names.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum StepFaultCode {
    /// A replayed request's digest differs from the journaled one; it is never sent.
    RequestDrift,
    /// The turn reached `STEP_BUDGET` steps.
    BudgetExhausted,
    /// A step was requested before the previous step closed, or out of sequence.
    OutOfOrder,
    /// A transition named a step or call the journal does not hold in the required state.
    StateInvalid,
}

impl StepFaultCode {
    pub(crate) fn label(self) -> &'static str {
        match self {
            Self::RequestDrift => "step_request_drift",
            Self::BudgetExhausted => "step_budget_exhausted",
            Self::OutOfOrder => "step_out_of_order",
            Self::StateInvalid => "step_state_invalid",
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct StepFault {
    pub(crate) code: StepFaultCode,
    pub(crate) run: String,
    pub(crate) turn: String,
    pub(crate) step: u32,
    pub(crate) cause: String,
}

impl fmt::Display for StepFault {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{} service=temper stage=turn_steps run={} turn={} step={} cause={}",
            self.code.label(),
            self.run,
            self.turn,
            self.step,
            self.cause
        )
    }
}

impl std::error::Error for StepFault {}

/// The address of one step.
#[derive(Clone, Copy, Debug)]
pub(crate) struct StepKey<'a> {
    pub(crate) run: &'a str,
    pub(crate) turn: &'a str,
    pub(crate) step: u32,
}

impl StepKey<'_> {
    /// `<run>/<turn>`: the step request identity (contract section 2), the
    /// Shoal identity and effect-id namespace. The one source: the request
    /// builder and the journaled `idempotency_key` both derive from it.
    pub(crate) fn identity(&self) -> String {
        format!("{}/{}", self.run, self.turn)
    }

    fn fault(&self, code: StepFaultCode, cause: impl Into<String>) -> anyhow::Error {
        anyhow::Error::new(StepFault {
            code,
            run: self.run.to_owned(),
            turn: self.turn.to_owned(),
            step: self.step,
            cause: cause.into(),
        })
    }

    fn metadata<'a>(&'a self, subject: SubjectId<'a>) -> FactMetadata<'a> {
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(self.turn),
            subject,
            turn: Some(self.turn),
            kind_version: 1,
        }
    }
}

/// `sha256(identity + "\x1f" + step)`; equals `shoal.py`'s step idempotency key.
pub(crate) fn idempotency_key(identity: &str, step: u32) -> String {
    hex(format!("{identity}\x1f{step}").as_bytes())
}

/// `sha256` of the canonical (sorted-key) request JSON.
pub(crate) fn request_digest(request: &RawValue) -> Result<String> {
    Ok(hex(crate::provider_receipt::canonical(&request)?.get().as_bytes()))
}

fn hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// One `function_call` from a step receipt, as journaled.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct StepCall {
    pub(crate) call_id: String,
    pub(crate) name: String,
    pub(crate) arguments: String,
}

/// The journaled request of one step.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Requested {
    pub(crate) idempotency_key: String,
    pub(crate) request_digest: String,
    /// The `step.requested` fact sequence.
    pub(crate) seq: i64,
    /// True when the step was already journaled: the caller re-sends under the same key.
    pub(crate) replayed: bool,
}

/// The journaled answer of one step.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Answered {
    /// The `step.answered` sequence: the `StepContext::cause` for every dispatch of this step,
    /// identical on replay so `propose` recognizes a replayed effect.
    pub(crate) cause: i64,
    pub(crate) replayed: bool,
}

/// Project real workspace calls through the same durable tool history used by the terminal.
pub(crate) fn record_workspace_tools_started(
    tx: &Transaction, key: &StepKey<'_>, role: &str, reservation: i64, calls: &[StepCall],
) -> Result<()> {
    let facts = TurnFacts {
        tx, run: key.run, turn: key.turn, reservation, provider: "inkling-2-mini", role,
    };
    for call in calls {
        let kind = match call.name.as_str() {
            "read_file" | "count_bytes" => "read",
            "create_file" | "replace_file" => "patch",
            _ => continue,
        };
        // Older providers may use a call identity the transcript cannot display.
        // Leave the step receipt and dispatch unchanged in that case.
        if !crate::adapter_frames::identity(&call.call_id) {
            continue;
        }
        facts.adapter_update(AdapterFact::ToolStarted(workspace_tool(&call.call_id, kind, &call.name)))?;
    }
    Ok(())
}

fn workspace_tool(call_id: &str, kind: &str, target: &str) -> Tool {
    Tool {
        tool_id: call_id.to_owned(), tool_kind: kind.to_owned(), target: target.to_owned(),
        actions: Vec::new(), parent_tool_id: None, outcome: None, exit_code: None,
        duration_ms: None, preview: Vec::new(), omitted_lines: 0, touched: Vec::new(), inferred: false,
    }
}

#[derive(Deserialize)]
struct WorkspaceToolStart {
    kind: String,
    target: String,
    role: String,
}

#[derive(Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
enum WorkspaceToolResult {
    Complete,
    Denied,
    Refused,
    Unknown,
}

fn finish_workspace_tool(
    tx: &Transaction, key: &StepKey<'_>, call_id: &str, output_json: &str,
) -> Result<()> {
    let start = tx.query_row(
        "SELECT e.cause, e.payload FROM fact_metadata f JOIN events e USING(run,seq)
         WHERE f.run=?1 AND f.turn=?2 AND e.kind='tool.started'
         AND json_extract(e.payload,'$.tool_id')=?3
         AND json_extract(f.actor,'$.id')='inkling-2-mini'",
        params![key.run, key.turn, call_id],
        |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
    ).optional()?;
    // Journals written before tool history was added have no anchor for pending effects.
    let Some((reservation, start)) = start else { return Ok(()) };
    let start: WorkspaceToolStart = serde_json::from_str(&start)?;
    let mut tool = workspace_tool(call_id, &start.kind, &start.target);
    let (outcome, preview) = match serde_json::from_str(output_json)? {
        WorkspaceToolResult::Complete => (ToolOutcome::Completed, "Workspace call completed"),
        WorkspaceToolResult::Denied => (ToolOutcome::Declined, "Owner declined workspace change"),
        WorkspaceToolResult::Refused => (ToolOutcome::Declined, "Engine refused workspace call"),
        WorkspaceToolResult::Unknown => (ToolOutcome::Failed, "Workspace change outcome unknown"),
    };
    tool.outcome = Some(outcome);
    tool.preview.push(preview.to_owned());
    TurnFacts {
        tx, run: key.run, turn: key.turn, reservation, provider: "inkling-2-mini", role: &start.role,
    }.adapter_update(AdapterFact::ToolFinished(tool))
}

/// What the loop (or restart resume) does next for a turn.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum NextAction {
    /// Build and record the request for `step`.
    BuildNextStep { step: u32 },
    /// `step` is requested but unanswered: (re-)send under its journaled idempotency key.
    SendStep { step: u32, request_needs_resend: bool },
    /// Dispatch these still-pending calls of `step`, in call order.
    DispatchCalls { step: u32, cause: i64, calls: Vec<StepCall> },
    /// Every unsettled call waits for an owner decision; nothing is redispatched.
    AwaitApproval { step: u32, effect_ids: Vec<String> },
    /// The last step returned no function calls.
    Finished,
    /// The turn used `STEP_BUDGET` steps and the last one still asked for tools.
    StepBudgetExhausted,
}

#[derive(Serialize)]
struct RequestedFact<'a> {
    step: u32,
    idempotency_key: &'a str,
    request_digest: &'a str,
}

#[derive(Serialize)]
struct AnsweredFact<'a> {
    step: u32,
    receipt: &'a RawValue,
    function_calls: &'a [StepCall],
}

#[derive(Serialize)]
struct CallFact<'a> {
    step: u32,
    call_id: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    effect_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    output_digest: Option<String>,
}

#[derive(Serialize)]
struct ClosedFact {
    step: u32,
}

/// Journal the request of `key.step`. Idempotent on the same digest; a different digest is
/// `step_request_drift` and must never be sent.
pub(crate) fn record_requested(
    tx: &Transaction,
    key: &StepKey<'_>,
    cause: i64,
    request: &RawValue,
) -> Result<Requested> {
    let digest = request_digest(request)?;
    let existing = tx
        .query_row(
            "SELECT request_digest,idempotency_key,requested_seq FROM turn_steps
             WHERE run=? AND turn=? AND step=?",
            params![key.run, key.turn, key.step],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?)),
        )
        .optional()?;
    if let Some((journaled, idempotency_key, seq)) = existing {
        if journaled != digest {
            return Err(key.fault(
                StepFaultCode::RequestDrift,
                format!("journaled={journaled} replayed={digest}"),
            ));
        }
        return Ok(Requested { idempotency_key, request_digest: digest, seq, replayed: true });
    }
    if key.step >= STEP_BUDGET {
        return Err(key.fault(StepFaultCode::BudgetExhausted, format!("budget={STEP_BUDGET}")));
    }
    let last = last_step(tx, key.run, key.turn)?;
    let in_order = match last {
        None => key.step == 0,
        Some((step, ref state)) => key.step == step + 1 && step_settled(tx, key.run, key.turn, step, state)?,
    };
    if !in_order {
        return Err(key.fault(StepFaultCode::OutOfOrder, format!("last={last:?}")));
    }
    let idempotency_key = idempotency_key(&key.identity(), key.step);
    let seq = append_explicit(
        tx,
        key.run,
        STEP_REQUESTED,
        cause,
        RequestedFact { step: key.step, idempotency_key: &idempotency_key, request_digest: &digest },
        key.metadata(SubjectId::Turn(key.turn)),
    )?;
    tx.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
         VALUES(?,?,?,?,?,'requested',?)",
        params![key.run, key.turn, key.step, digest, idempotency_key, seq],
    )?;
    Ok(Requested { idempotency_key, request_digest: digest, seq, replayed: false })
}

/// Journal the step receipt and its function calls. A replay returns the original cause.
pub(crate) fn record_answered(
    tx: &Transaction,
    key: &StepKey<'_>,
    receipt: &RawValue,
    messages: &[String],
    calls: &[StepCall],
) -> Result<Answered> {
    let (state, requested_seq, answered_seq) = step_row(tx, key)?;
    if let Some(cause) = answered_seq {
        return Ok(Answered { cause, replayed: true });
    }
    ensure_state(key, &state, "requested")?;
    let cause = append_explicit(
        tx,
        key.run,
        STEP_ANSWERED,
        requested_seq,
        AnsweredFact { step: key.step, receipt, function_calls: calls },
        key.metadata(SubjectId::Turn(key.turn)),
    )?;
    tx.execute(
        "UPDATE turn_steps SET state='answered',answered_seq=?,receipt=?,messages=?
         WHERE run=? AND turn=? AND step=?",
        params![cause, receipt.get(), serde_json::to_string(messages)?, key.run, key.turn, key.step],
    )?;
    for (ordinal, call) in calls.iter().enumerate() {
        tx.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state)
             VALUES(?,?,?,?,?,?,?,'pending')",
            params![key.run, key.turn, key.step, ordinal, call.call_id, call.name, call.arguments],
        )?;
    }
    Ok(Answered { cause, replayed: false })
}

/// The `step.answered` sequence of a step, if answered: the dispatch cause on replay.
pub(crate) fn answered_cause(tx: &Transaction, key: &StepKey<'_>) -> Result<Option<i64>> {
    Ok(tx
        .query_row(
            "SELECT answered_seq FROM turn_steps WHERE run=? AND turn=? AND step=?",
            params![key.run, key.turn, key.step],
            |r| r.get::<_, Option<i64>>(0),
        )
        .optional()?
        .flatten())
}

/// A pending call proposed an effect that waits for approval. Idempotent on the same effect.
pub(crate) fn record_awaiting_approval(
    tx: &Transaction,
    key: &StepKey<'_>,
    call_id: &str,
    effect_id: &str,
) -> Result<()> {
    let (state, effect, _) = call_row(tx, key, call_id)?;
    if state == "awaiting_approval" && effect.as_deref() == Some(effect_id) {
        return Ok(());
    }
    ensure_call_state(key, call_id, &state, "pending")?;
    let cause = answered_seq(tx, key)?;
    append_explicit(
        tx,
        key.run,
        TOOL_APPROVAL_PENDING,
        cause,
        CallFact { step: key.step, call_id, effect_id: Some(effect_id), output_digest: None },
        key.metadata(SubjectId::Tool(call_id)),
    )?;
    tx.execute(
        "UPDATE turn_step_calls SET state='awaiting_approval',effect_id=?
         WHERE run=? AND turn=? AND step=? AND call_id=?",
        params![effect_id, key.run, key.turn, key.step, call_id],
    )?;
    Ok(())
}

/// Settle a call with its `function_call_output`. Idempotent on the same output.
pub(crate) fn record_call_settled(
    tx: &Transaction,
    key: &StepKey<'_>,
    call_id: &str,
    output_json: &str,
) -> Result<()> {
    let (state, effect, output) = call_row(tx, key, call_id)?;
    if state == "settled" {
        ensure!(
            output.as_deref() == Some(output_json),
            key.fault(StepFaultCode::StateInvalid, format!("call={call_id} settled_output_differs"))
        );
        return Ok(());
    }
    let cause = answered_seq(tx, key)?;
    append_explicit(
        tx,
        key.run,
        TOOL_SETTLED,
        cause,
        CallFact {
            step: key.step,
            call_id,
            effect_id: effect.as_deref(),
            output_digest: Some(hex(output_json.as_bytes())),
        },
        key.metadata(SubjectId::Tool(call_id)),
    )?;
    tx.execute(
        "UPDATE turn_step_calls SET state='settled',output=?
         WHERE run=? AND turn=? AND step=? AND call_id=?",
        params![output_json, key.run, key.turn, key.step, call_id],
    )?;
    finish_workspace_tool(tx, key, call_id, output_json)?;
    Ok(())
}

/// Close an answered step whose calls are all settled. Idempotent.
pub(crate) fn close_step(tx: &Transaction, key: &StepKey<'_>) -> Result<()> {
    let (state, _, answered) = step_row(tx, key)?;
    if state == "closed" {
        return Ok(());
    }
    ensure_state(key, &state, "answered")?;
    let open: i64 = tx.query_row(
        "SELECT COUNT(*) FROM turn_step_calls WHERE run=? AND turn=? AND step=? AND state<>'settled'",
        params![key.run, key.turn, key.step],
        |r| r.get(0),
    )?;
    ensure!(open == 0, key.fault(StepFaultCode::StateInvalid, format!("unsettled_calls={open}")));
    append_explicit(
        tx,
        key.run,
        STEP_CLOSED,
        answered.unwrap_or_default(),
        ClosedFact { step: key.step },
        key.metadata(SubjectId::Turn(key.turn)),
    )?;
    tx.execute(
        "UPDATE turn_steps SET state='closed' WHERE run=? AND turn=? AND step=?",
        params![key.run, key.turn, key.step],
    )?;
    Ok(())
}

/// The loop's next move, derived from journal rows alone (also the restart resume point).
pub(crate) fn next_action(tx: &Transaction, run: &str, turn: &str) -> Result<NextAction> {
    let Some((step, state)) = last_step(tx, run, turn)? else {
        return Ok(NextAction::BuildNextStep { step: 0 });
    };
    if state == "requested" {
        return Ok(NextAction::SendStep { step, request_needs_resend: true });
    }
    let key = StepKey { run, turn, step };
    let calls = calls(tx, &key)?;
    let pending: Vec<StepCall> =
        calls.iter().filter(|row| row.state == "pending").map(|row| row.call.clone()).collect();
    if !pending.is_empty() {
        return Ok(NextAction::DispatchCalls { step, cause: answered_seq(tx, &key)?, calls: pending });
    }
    let effect_ids: Vec<String> = calls
        .iter()
        .filter(|row| row.state == "awaiting_approval")
        .filter_map(|row| row.effect_id.clone())
        .collect();
    if !effect_ids.is_empty() {
        return Ok(NextAction::AwaitApproval { step, effect_ids });
    }
    if calls.is_empty() {
        return Ok(NextAction::Finished);
    }
    if step + 1 >= STEP_BUDGET {
        return Ok(NextAction::StepBudgetExhausted);
    }
    Ok(NextAction::BuildNextStep { step: step + 1 })
}

/// One Responses input item, in the exact wire shape.
#[derive(Debug, Serialize)]
#[serde(untagged)]
pub(crate) enum InputItem {
    /// The turn's user input, verbatim.
    User(Box<RawValue>),
    Message {
        #[serde(rename = "type")]
        kind: &'static str,
        role: &'static str,
        content: String,
    },
    FunctionCall {
        #[serde(rename = "type")]
        kind: &'static str,
        call_id: String,
        name: String,
        arguments: String,
    },
    FunctionCallOutput {
        #[serde(rename = "type")]
        kind: &'static str,
        call_id: String,
        output: String,
    },
}

/// The next request's `input`: user input, then per answered step its assistant messages,
/// its `function_call` items and their settled `function_call_output` items, in call order.
pub(crate) fn rebuild_input(
    tx: &Transaction,
    run: &str,
    turn: &str,
    user_input: Box<RawValue>,
) -> Result<Vec<InputItem>> {
    let mut items = vec![InputItem::User(user_input)];
    let mut statement = tx.prepare(
        "SELECT step,messages FROM turn_steps WHERE run=? AND turn=? AND state<>'requested'
         ORDER BY step",
    )?;
    let steps = statement
        .query_map(params![run, turn], |r| Ok((r.get::<_, u32>(0)?, r.get::<_, Option<String>>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (step, messages) in steps {
        let messages: Vec<String> = serde_json::from_str(messages.as_deref().unwrap_or("[]"))?;
        items.extend(messages.into_iter().map(|content| InputItem::Message {
            kind: "message",
            role: "assistant",
            content,
        }));
        let calls = calls(tx, &StepKey { run, turn, step })?;
        for row in &calls {
            items.push(InputItem::FunctionCall {
                kind: "function_call",
                call_id: row.call.call_id.clone(),
                name: row.call.name.clone(),
                arguments: row.call.arguments.clone(),
            });
        }
        for row in calls {
            if let Some(output) = row.output {
                items.push(InputItem::FunctionCallOutput {
                    kind: "function_call_output",
                    call_id: row.call.call_id,
                    output,
                });
            }
        }
    }
    Ok(items)
}

struct CallRow {
    call: StepCall,
    state: String,
    effect_id: Option<String>,
    output: Option<String>,
}

fn calls(tx: &Transaction, key: &StepKey<'_>) -> Result<Vec<CallRow>> {
    let mut statement = tx.prepare(
        "SELECT call_id,name,arguments,state,effect_id,output FROM turn_step_calls
         WHERE run=? AND turn=? AND step=? ORDER BY ordinal",
    )?;
    let rows = statement
        .query_map(params![key.run, key.turn, key.step], |r| {
            Ok(CallRow {
                call: StepCall { call_id: r.get(0)?, name: r.get(1)?, arguments: r.get(2)? },
                state: r.get(3)?,
                effect_id: r.get(4)?,
                output: r.get(5)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows)
}

fn last_step(tx: &Transaction, run: &str, turn: &str) -> Result<Option<(u32, String)>> {
    Ok(tx
        .query_row(
            "SELECT step,state FROM turn_steps WHERE run=? AND turn=? ORDER BY step DESC LIMIT 1",
            params![run, turn],
            |r| Ok((r.get::<_, u32>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?)
}

fn step_settled(tx: &Transaction, run: &str, turn: &str, step: u32, state: &str) -> Result<bool> {
    if state == "requested" {
        return Ok(false);
    }
    let open: i64 = tx.query_row(
        "SELECT COUNT(*) FROM turn_step_calls WHERE run=? AND turn=? AND step=? AND state<>'settled'",
        params![run, turn, step],
        |r| r.get(0),
    )?;
    Ok(open == 0)
}

fn step_row(tx: &Transaction, key: &StepKey<'_>) -> Result<(String, i64, Option<i64>)> {
    tx.query_row(
        "SELECT state,requested_seq,answered_seq FROM turn_steps WHERE run=? AND turn=? AND step=?",
        params![key.run, key.turn, key.step],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )
    .optional()?
    .ok_or_else(|| key.fault(StepFaultCode::StateInvalid, "step_not_requested"))
}

fn answered_seq(tx: &Transaction, key: &StepKey<'_>) -> Result<i64> {
    answered_cause(tx, key)?
        .ok_or_else(|| key.fault(StepFaultCode::StateInvalid, "step_not_answered"))
}

fn call_row(
    tx: &Transaction,
    key: &StepKey<'_>,
    call_id: &str,
) -> Result<(String, Option<String>, Option<String>)> {
    tx.query_row(
        "SELECT state,effect_id,output FROM turn_step_calls
         WHERE run=? AND turn=? AND step=? AND call_id=?",
        params![key.run, key.turn, key.step, call_id],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )
    .optional()?
    .ok_or_else(|| key.fault(StepFaultCode::StateInvalid, format!("unknown_call={call_id}")))
}

fn ensure_state(key: &StepKey<'_>, state: &str, required: &str) -> Result<()> {
    ensure!(
        state == required,
        key.fault(StepFaultCode::StateInvalid, format!("state={state} required={required}"))
    );
    Ok(())
}

fn ensure_call_state(key: &StepKey<'_>, call_id: &str, state: &str, required: &str) -> Result<()> {
    ensure!(
        state == required,
        key.fault(
            StepFaultCode::StateInvalid,
            format!("call={call_id} state={state} required={required}")
        )
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::append_test_fact;
    use rusqlite::Connection;
    use std::path::PathBuf;

    #[derive(Serialize)]
    struct Empty {}

    const RUN: &str = "step-run";
    const TURN: &str = "turn-1";

    struct Journal {
        dir: PathBuf,
        db: Connection,
        cause: i64,
    }

    impl Drop for Journal {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn journal(label: &str) -> Result<Journal> {
        let dir = std::env::temp_dir().join(format!(
            "turn-steps-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
        tx.commit()?;
        Ok(Journal { dir, db, cause })
    }

    fn key(step: u32) -> StepKey<'static> {
        StepKey { run: RUN, turn: TURN, step }
    }

    fn raw(text: &str) -> Result<Box<RawValue>> {
        Ok(RawValue::from_string(text.to_owned())?)
    }

    fn call(id: &str, name: &str) -> StepCall {
        StepCall { call_id: id.to_owned(), name: name.to_owned(), arguments: format!(r#"{{"path":"{id}.txt"}}"#) }
    }

    fn code(error: &anyhow::Error) -> Option<StepFaultCode> {
        error.downcast_ref::<StepFault>().map(|fault| fault.code)
    }

    fn refusal<T>(result: Result<T>) -> Option<StepFaultCode> {
        result.err().as_ref().and_then(code)
    }

    /// Request and answer `step` with `calls`.
    fn answer(tx: &Transaction, cause: i64, step: u32, calls: &[StepCall]) -> Result<Answered> {
        let request = raw(&format!(r#"{{"step":{step},"input":[]}}"#))?;
        record_requested(tx, &key(step), cause, &request)?;
        let receipt = raw(r#"{"turn":"resp_1"}"#)?;
        record_answered(tx, &key(step), &receipt, &[format!("thinking {step}")], calls)
    }

    /// An RC3 journal is already `user_version=2` but predates `turn_steps`/`turn_step_calls`;
    /// reopening must create them instead of skipping schema setup on the version match.
    #[test]
    fn reopen_creates_tables_missing_from_rc3_journal() -> Result<()> {
        let mut journal = journal("rc3-reopen")?;
        journal.db.execute_batch("DROP TABLE turn_step_calls; DROP TABLE turn_steps;")?;
        let version: u64 = journal.db.pragma_query_value(None, "user_version", |row| row.get(0))?;
        assert_eq!(version, crate::history_startup::JOURNAL_VERSION);
        journal.db = crate::journal::open(&journal.dir)?;
        let tables: i64 = journal.db.query_row(
            "SELECT COUNT(*) FROM sqlite_schema WHERE type='table' AND name IN ('turn_steps','turn_step_calls')",
            [],
            |row| row.get(0),
        )?;
        assert_eq!(tables, 2);
        let tx = journal.db.transaction()?;
        let answered = answer(&tx, journal.cause, 0, &[call("c1", "write_file")])?;
        tx.commit()?;
        let calls: i64 =
            journal.db.query_row("SELECT COUNT(*) FROM turn_step_calls", [], |row| row.get(0))?;
        assert_eq!(calls, 1, "{answered:?}");
        // A second reopen of a complete journal is a no-op.
        journal.db = crate::journal::open(&journal.dir)?;
        Ok(())
    }

    #[test]
    fn idempotency_key_matches_python() {
        // python3: hashlib.sha256("run-a/turn-1\x1f3".encode()).hexdigest()
        assert_eq!(
            idempotency_key("run-a/turn-1", 3),
            "6bf414aa2169a7116672fbd70a3f35145b38808cdd565b1eb0edc6a94356c131"
        );
        assert_eq!(key(0).identity(), "step-run/turn-1");
    }

    #[test]
    fn rerecord_is_idempotent_and_drift_is_refused() -> Result<()> {
        let mut journal = journal("drift")?;
        let tx = journal.db.transaction()?;
        let first = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"b":1,"a":2}"#)?)?;
        assert!(!first.replayed);
        assert_eq!(first.idempotency_key, idempotency_key("step-run/turn-1", 0));
        // Key order is canonicalized: the same request replays.
        let again = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"a":2,"b":1}"#)?)?;
        assert!(again.replayed);
        assert_eq!((again.seq, &again.idempotency_key), (first.seq, &first.idempotency_key));
        let drift = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"a":3}"#)?);
        assert_eq!(refusal(drift), Some(StepFaultCode::RequestDrift));
        let facts: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind=?",
            params![RUN, STEP_REQUESTED],
            |r| r.get(0),
        )?;
        assert_eq!(facts, 1);
        Ok(())
    }

    #[test]
    fn resume_matrix() -> Result<()> {
        let mut journal = journal("resume")?;
        let tx = journal.db.transaction()?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 0 });
        // Requested only: resend under the same key.
        let requested = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"step":0}"#)?)?;
        assert_eq!(
            next_action(&tx, RUN, TURN)?,
            NextAction::SendStep { step: 0, request_needs_resend: true }
        );
        let resent = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"step":0}"#)?)?;
        assert_eq!(resent.idempotency_key, requested.idempotency_key);
        // Answered: dispatch pending calls with the answered cause; a replayed answer keeps it.
        let calls = [call("c1", "create_file"), call("c2", "read_file")];
        let receipt = raw(r#"{"turn":"resp_1"}"#)?;
        let answered = record_answered(&tx, &key(0), &receipt, &[], &calls)?;
        let replay = record_answered(&tx, &key(0), &receipt, &[], &calls)?;
        assert_eq!(replay, Answered { cause: answered.cause, replayed: true });
        assert_eq!(answered_cause(&tx, &key(0))?, Some(answered.cause));
        assert_eq!(
            next_action(&tx, RUN, TURN)?,
            NextAction::DispatchCalls { step: 0, cause: answered.cause, calls: calls.to_vec() }
        );
        // Awaiting approval: nothing is redispatched.
        record_awaiting_approval(&tx, &key(0), "c1", "effect-1")?;
        record_awaiting_approval(&tx, &key(0), "c1", "effect-1")?;
        record_call_settled(&tx, &key(0), "c2", r#"{"status":"complete"}"#)?;
        assert_eq!(
            next_action(&tx, RUN, TURN)?,
            NextAction::AwaitApproval { step: 0, effect_ids: vec!["effect-1".to_owned()] }
        );
        let early = record_requested(&tx, &key(1), journal.cause, &raw("{}")?);
        assert_eq!(refusal(early), Some(StepFaultCode::OutOfOrder));
        assert_eq!(refusal(close_step(&tx, &key(0))), Some(StepFaultCode::StateInvalid));
        // All settled: the next step.
        record_call_settled(&tx, &key(0), "c1", r#"{"status":"denied"}"#)?;
        record_call_settled(&tx, &key(0), "c1", r#"{"status":"denied"}"#)?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 1 });
        close_step(&tx, &key(0))?;
        close_step(&tx, &key(0))?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 1 });
        // A step with no calls finishes the turn.
        answer(&tx, journal.cause, 1, &[])?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::Finished);
        let settled: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind=?",
            params![RUN, TOOL_SETTLED],
            |r| r.get(0),
        )?;
        assert_eq!(settled, 2);
        Ok(())
    }

    #[test]
    fn rebuild_input_golden() -> Result<()> {
        let mut journal = journal("rebuild")?;
        let tx = journal.db.transaction()?;
        answer(&tx, journal.cause, 0, &[call("c1", "read_file"), call("c2", "count_bytes")])?;
        record_call_settled(&tx, &key(0), "c2", "out-2")?;
        record_call_settled(&tx, &key(0), "c1", "out-1")?;
        close_step(&tx, &key(0))?;
        answer(&tx, journal.cause, 1, &[call("c3", "create_file")])?;
        record_call_settled(&tx, &key(1), "c3", "out-3")?;
        let user = raw(r#"{"type":"message","role":"user","content":"hi"}"#)?;
        let items = rebuild_input(&tx, RUN, TURN, user)?;
        assert_eq!(
            serde_json::to_string(&items)?,
            concat!(
                r#"[{"type":"message","role":"user","content":"hi"},"#,
                r#"{"type":"message","role":"assistant","content":"thinking 0"},"#,
                r#"{"type":"function_call","call_id":"c1","name":"read_file","arguments":"{\"path\":\"c1.txt\"}"},"#,
                r#"{"type":"function_call","call_id":"c2","name":"count_bytes","arguments":"{\"path\":\"c2.txt\"}"},"#,
                r#"{"type":"function_call_output","call_id":"c1","output":"out-1"},"#,
                r#"{"type":"function_call_output","call_id":"c2","output":"out-2"},"#,
                r#"{"type":"message","role":"assistant","content":"thinking 1"},"#,
                r#"{"type":"function_call","call_id":"c3","name":"create_file","arguments":"{\"path\":\"c3.txt\"}"},"#,
                r#"{"type":"function_call_output","call_id":"c3","output":"out-3"}]"#,
            )
        );
        Ok(())
    }

    #[test]
    fn step_budget_is_enforced() -> Result<()> {
        let mut journal = journal("budget")?;
        let tx = journal.db.transaction()?;
        for step in 0..STEP_BUDGET {
            let id = format!("c{step}");
            answer(&tx, journal.cause, step, &[call(&id, "read_file")])?;
            record_call_settled(&tx, &key(step), &id, "out")?;
            close_step(&tx, &key(step))?;
        }
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::StepBudgetExhausted);
        let over = record_requested(&tx, &key(STEP_BUDGET), journal.cause, &raw("{}")?).err();
        assert_eq!(over.as_ref().and_then(code), Some(StepFaultCode::BudgetExhausted));
        let label = over.map(|error| error.to_string());
        assert_eq!(label.as_deref().and_then(|text| text.split(' ').next()), Some("step_budget_exhausted"));
        Ok(())
    }
}
