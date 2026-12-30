//! How a long turn stays inside the model's context window (owner, 2026-12-11).
//!
//! A turn has no step limit, so its input, rebuilt from its own steps
//! (`turn_steps::rebuild_input`), grows until it no longer fits. Two stages keep it working,
//! with any provider:
//!
//! 1. **Old tool outputs are hidden.** Once a step's reported input reaches
//!    `TURN_CONTEXT_HIDE_FROM_PERCENT` of the window, each tool output larger than
//!    `TURN_CONTEXT_HIDE_OUTPUT_BYTES_MIN` from a step older than the last
//!    `TURN_CONTEXT_KEEP_WHOLE_STEPS` becomes a one-line stub in the model's input. The boundary
//!    advances in blocks of `TURN_CONTEXT_HIDE_BLOCK_STEPS` steps and never moves back, so the
//!    request prefix, and the provider's prefix cache, is stable between blocks. The journal
//!    keeps every output whole.
//! 2. **A checkpoint when that is not enough.** When the next input is projected to reach
//!    `TURN_CONTEXT_CHECKPOINT_AT_PERCENT` of the window, that step asks the model, with tools
//!    off, for a checkpoint of its work. The steps after it start from the prompt, the owner's
//!    steering messages and that checkpoint. If even the checkpoint request would not fit, it
//!    hides every large output first.
//!
//! Each step's decision is a `turn_step_context` row written in the transaction that journals its
//! `step.requested`, so a resend rebuilds the same bytes. A step requested before this table
//! existed has no row and rebuilds whole, as it was first sent. Every change is a fact:
//! `step.outputs_hidden`, `step.checkpoint_requested`, `step.checkpoint_applied`.
//!
//! An input that still does not fit (one tool output larger than the window) ends the turn as
//! `context_window_exceeded`: Shoal refuses it before dispatch.

use anyhow::Result;
use engine_core::limits;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::{Value, json, value::RawValue};

use crate::journal::append_explicit;
use crate::roles::DispatchProvider;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::tool_registry::FunctionTool;
use crate::turn_steps::{InputItem, StepKey, close_step, rebuild_input};

/// Migration step `step_context_v1`: one row per step requested with a context plan.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS turn_step_context(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL CHECK(step >= 0),
    base INTEGER NOT NULL CHECK(base >= 0 AND base <= step),
    checkpoint INTEGER CHECK(checkpoint IS NULL OR checkpoint < base),
    hidden_through INTEGER NOT NULL CHECK(hidden_through >= base AND hidden_through <= step),
    checkpoint_request INTEGER NOT NULL CHECK(checkpoint_request IN (0,1)),
    PRIMARY KEY(run,turn,step)
);";

pub(crate) const OUTPUTS_HIDDEN: &str = "step.outputs_hidden";
pub(crate) const CHECKPOINT_REQUESTED: &str = "step.checkpoint_requested";
pub(crate) const CHECKPOINT_APPLIED: &str = "step.checkpoint_applied";

/// The last input item of a checkpoint step. Its tools are offered with `tool_choice` none.
pub(crate) const CHECKPOINT_INSTRUCTION: &str = concat!(
    "Context checkpoint. This turn's context is nearly full, so its earlier steps will be removed. ",
    "Do not call tools now. Write a checkpoint that lets you continue without them: the goal and the ",
    "owner's instructions, what you tried and found (with file paths and numbers), the current hypothesis, ",
    "anything still running or waiting, and your next actions.",
);

const CHECKPOINT_PREFIX: &str = concat!(
    "Context checkpoint: the earlier steps of this turn were removed to fit the model's context window. ",
    "Your checkpoint of them follows. Continue the task from it.\n\n",
);

/// What one step's input carries.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct ContextPlan {
    /// The first step rendered as steps; a checkpoint stands in for the ones before it.
    pub(crate) base: u32,
    /// The checkpoint step whose text stands in for the steps before `base`.
    pub(crate) checkpoint: Option<u32>,
    /// Large outputs of steps in `[base, hidden_through)` are stubs.
    pub(crate) hidden_through: u32,
    /// This step asks the model for a checkpoint, with tools off.
    pub(crate) checkpoint_request: bool,
}

impl ContextPlan {
    /// Every step whole, no checkpoint: a turn's first step, and a step requested before plans existed.
    pub(crate) const WHOLE: Self = Self { base: 0, checkpoint: None, hidden_through: 0, checkpoint_request: false };

    /// Whether the output of `step`, `bytes` long, is a stub in this step's input.
    pub(crate) fn hides(&self, step: u32, bytes: usize) -> bool {
        (self.base..self.hidden_through).contains(&step) && bytes > limits::TURN_CONTEXT_HIDE_OUTPUT_BYTES_MIN
    }
}

/// The token-based planning window. Ember uses the conservative default because its Shoal
/// catalog bound is measured separately, in bytes of the rendered request.
pub(crate) fn window_tokens(provider: DispatchProvider, model: &str) -> u64 {
    match provider {
        DispatchProvider::Inkling if model == crate::step_receipt::STEP_MODEL => limits::INKLING_CONTEXT_WINDOW_TOKENS,
        DispatchProvider::Inkling
        | DispatchProvider::Retired
        | DispatchProvider::ChatGptSubscription
        | DispatchProvider::MorphSubscription
        | DispatchProvider::ReflectionSubscription
        | DispatchProvider::OnDevice
        | DispatchProvider::Swarms => limits::DEFAULT_CONTEXT_WINDOW_TOKENS,
    }
}

/// The planning window of a model whose own window the account's list reports. A small one leaves
/// room for a whole answer beside an input at the checkpoint mark; a large one adds nothing.
pub(crate) fn listed_window_tokens(planned: u64, listed: Option<u64>) -> u64 {
    let Some(listed) = listed else { return planned };
    let input = listed.saturating_sub(u64::from(limits::STEP_OUTPUT_TOKENS));
    planned.min(input.saturating_mul(100) / limits::TURN_CONTEXT_CHECKPOINT_AT_PERCENT)
}

/// One source of truth for the sender and the owner's context display.
pub(crate) fn planning_window(
    db: &rusqlite::Connection, run: &str, provider: DispatchProvider, model: &str,
) -> Result<(u64, Option<u64>)> {
    let planned = window_tokens(provider, model);
    let listed = if matches!(provider, DispatchProvider::MorphSubscription | DispatchProvider::OnDevice) {
        crate::model_lists::listed_context(db, run, provider.id(), model)?
    } else {
        None
    };
    Ok((listed_window_tokens(planned, listed), listed))
}

/// Request fields that contribute to the hosted Ember admission estimate.
pub(crate) struct EmberRequest<'a> {
    pub(crate) user_input: &'a RawValue,
    pub(crate) instructions: &'a str,
    pub(crate) tools: &'a [FunctionTool],
}

impl EmberRequest<'_> {
    fn measure(&self, tx: &Transaction, key: &StepKey<'_>, plan: &ContextPlan) -> Result<u64> {
        let input = rebuild_input(tx, key, self.user_input.to_owned(), plan)?;
        ember_request_bytes(self.instructions, input, self.tools)
    }
}

/// Estimate Shoal 60c6227b's rendered JSON size. Keeping consecutive assistant messages separate
/// counts their framing individually, conservatively relative to Shoal's merging.
fn ember_request_bytes(
    instructions: &str,
    input: Vec<InputItem>,
    tools: &[FunctionTool],
) -> Result<u64> {
    let mut messages = vec![json!({"role": "system", "content": instructions})];
    for item in input {
        let message = match item {
            // Keeping the extra Responses type field counts at least the rendered user message.
            InputItem::User(raw) => serde_json::from_str(raw.get())?,
            InputItem::Message { role, content, .. } => json!({"role": role, "content": content}),
            InputItem::FunctionCall { call_id, name, arguments, .. } => json!({
                "role": "assistant",
                "tool_calls": [{
                    "index": 0, "id": call_id, "type": "function",
                    "function": {"name": name, "arguments": arguments}
                }]
            }),
            InputItem::FunctionCallOutput { call_id, output, .. } => {
                json!({"role": "tool", "tool_call_id": call_id, "content": output})
            }
        };
        messages.push(message);
    }
    let functions = tools
        .iter()
        .map(|tool| {
            let parameters: Value = serde_json::from_str(tool.parameters.get())?;
            Ok(json!({
                "type": "function",
                "function": {
                    "name": tool.name, "description": tool.description,
                    "parameters": parameters, "strict": tool.strict
                }
            }))
        })
        .collect::<Result<Vec<_>>>()?;
    let compact = serde_json::to_vec(&json!({"messages": messages, "tools": functions}))?;
    // Python's json.dumps uses a space after separators, and ensure_ascii=False keeps UTF-8.
    let mut in_string = false;
    let mut escaped = false;
    let mut spacing = 0;
    for byte in &compact {
        match *byte {
            _ if escaped => escaped = false,
            b'\\' if in_string => escaped = true,
            b'"' => in_string = !in_string,
            b':' | b',' if !in_string => spacing += 1,
            _ => {}
        }
    }
    Ok(u64::try_from(compact.len())? + spacing + limits::EMBER_SHOAL_FRAMING_BYTES)
}

/// The stub that stands in for a hidden output. The `function_call` before it still names the
/// tool and its arguments.
pub(crate) fn stub(step: u32, bytes: usize) -> String {
    serde_json::json!({
        "hidden": true,
        "step": step,
        "bytes": bytes,
        "note": "Output hidden to fit the context window. Call the tool again if you need it.",
    })
    .to_string()
}

/// The user message that carries a checkpoint into the steps after it.
pub(crate) fn checkpoint_message(text: &str) -> String {
    format!("{CHECKPOINT_PREFIX}{text}")
}

/// The plan for `key.step`: the journaled one on a resend, whole for a step requested before
/// plans existed, else a new one, journaled now with its facts. `checkpoints` is false for a
/// role that never uses tools (a side step answers in one step).
pub(crate) fn plan(
    tx: &Transaction,
    key: &StepKey<'_>,
    cause: i64,
    window: u64,
    checkpoints: bool,
    ember_request: Option<&EmberRequest<'_>>,
) -> Result<ContextPlan> {
    if let Some(plan) = journaled(tx, key.run, key.turn, key.step)? {
        return Ok(plan);
    }
    let requested: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=? AND turn=? AND step=?)",
        params![key.run, key.turn, key.step],
        |row| row.get(0),
    )?;
    if requested {
        return Ok(ContextPlan::WHOLE);
    }
    let plan = decide(tx, key, cause, window, checkpoints, ember_request)?;
    tx.execute(
        "INSERT INTO turn_step_context(run,turn,step,base,checkpoint,hidden_through,checkpoint_request)
         VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![
            key.run,
            key.turn,
            key.step,
            plan.base,
            plan.checkpoint,
            plan.hidden_through,
            plan.checkpoint_request
        ],
    )?;
    Ok(plan)
}

/// Whether `step` was sent as a checkpoint request. Its call-less answer continues the turn.
pub(crate) fn requested_checkpoint(tx: &Transaction, run: &str, turn: &str, step: u32) -> Result<bool> {
    Ok(journaled(tx, run, turn, step)?.is_some_and(|plan| plan.checkpoint_request))
}

/// The text a checkpoint step answered with, if any.
pub(crate) fn checkpoint_text(tx: &Transaction, run: &str, turn: &str, step: u32) -> Result<Option<String>> {
    let messages: Option<Option<String>> = tx
        .query_row(
            "SELECT messages FROM turn_steps WHERE run=? AND turn=? AND step=?",
            params![run, turn, step],
            |row| row.get(0),
        )
        .optional()?;
    let messages: Vec<String> = serde_json::from_str(messages.flatten().as_deref().unwrap_or("[]"))?;
    let text = messages.join("\n\n");
    Ok((!text.trim().is_empty()).then_some(text))
}

fn journaled(tx: &rusqlite::Connection, run: &str, turn: &str, step: u32) -> Result<Option<ContextPlan>> {
    Ok(tx
        .query_row(
            "SELECT base,checkpoint,hidden_through,checkpoint_request FROM turn_step_context
             WHERE run=? AND turn=? AND step=?",
            params![run, turn, step],
            |row| {
                Ok(ContextPlan {
                    base: row.get(0)?,
                    checkpoint: row.get(1)?,
                    hidden_through: row.get(2)?,
                    checkpoint_request: row.get(3)?,
                })
            },
        )
        .optional()?)
}

/// What the previous step measured: its reported input and visible output tokens, and the bytes
/// its tool outputs add to the next input.
struct Measured {
    input_tokens: u64,
    visible_output_tokens: u64,
    output_bytes: u64,
}

fn measured(tx: &rusqlite::Connection, run: &str, turn: &str, step: u32) -> Result<Option<Measured>> {
    let usage: Option<(Option<u64>, Option<u64>, Option<u64>)> = tx
        .query_row(
            "SELECT json_extract(receipt,'$.usage.input_tokens'),json_extract(receipt,'$.usage.output_tokens'),
                    json_extract(receipt,'$.usage.output_tokens_details.reasoning_tokens')
             FROM turn_steps WHERE run=? AND turn=? AND step=?",
            params![run, turn, step],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let Some((Some(input_tokens), output, reasoning)) = usage else {
        return Ok(None);
    };
    let output_bytes: u64 = tx.query_row(
        "SELECT COALESCE(SUM(length(CAST(output AS BLOB))),0) FROM turn_step_calls
         WHERE run=? AND turn=? AND step=?",
        params![run, turn, step],
        |row| row.get(0),
    )?;
    Ok(Some(Measured {
        input_tokens,
        visible_output_tokens: output.unwrap_or(0).saturating_sub(reasoning.unwrap_or(0)),
        output_bytes,
    }))
}

/// The count and bytes of outputs larger than the stub floor from steps in `[from, to)`.
fn large_outputs(tx: &rusqlite::Connection, run: &str, turn: &str, from: u32, to: u32) -> Result<(u64, u64)> {
    let floor = u64::try_from(limits::TURN_CONTEXT_HIDE_OUTPUT_BYTES_MIN)?;
    Ok(tx.query_row(
        "SELECT COUNT(*),COALESCE(SUM(length(CAST(output AS BLOB))),0) FROM turn_step_calls
         WHERE run=? AND turn=? AND step>=? AND step<? AND length(CAST(output AS BLOB))>?",
        params![run, turn, from, to, floor],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?)
}

/// Whether a step at or after `from` was sent as a checkpoint request.
fn requested_since(tx: &rusqlite::Connection, run: &str, turn: &str, from: u32) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_step_context WHERE run=? AND turn=? AND step>=? AND checkpoint_request=1)",
        params![run, turn, from],
        |row| row.get(0),
    )?)
}

/// Whether any step in `[from, to)` reported an input of at least `tokens`.
fn reached(tx: &rusqlite::Connection, run: &str, turn: &str, from: u32, to: u32, tokens: u64) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=? AND turn=? AND step>=? AND step<?
         AND CAST(json_extract(receipt,'$.usage.input_tokens') AS INTEGER)>=?)",
        params![run, turn, from, to, tokens],
        |row| row.get(0),
    )?)
}

fn metadata<'a>(key: &'a StepKey<'a>) -> FactMetadata<'a> {
    FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::Turn(key.turn),
        subject: SubjectId::Turn(key.turn),
        turn: Some(key.turn),
        kind_version: 1,
    }
}

#[derive(Serialize)]
struct HiddenFact {
    step: u32,
    base: u32,
    hidden_through: u32,
    outputs: u64,
    bytes: u64,
}

#[derive(Serialize)]
struct CheckpointRequestedFact {
    step: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    projected_input_tokens: Option<u64>,
    window_tokens: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    projected_input_bytes: Option<u64>,
    hides_every_large_output: bool,
}

#[derive(Serialize)]
struct CheckpointAppliedFact {
    step: u32,
    checkpoint_step: u32,
    checkpoint_bytes: usize,
}

fn hidden_limit(
    db: &rusqlite::Connection, key: &StepKey<'_>, previous: &ContextPlan, window: u64, byte_limit_reached: bool,
) -> Result<u32> {
    let (step, base) = (key.step, previous.base);
    let threshold = window * limits::TURN_CONTEXT_HIDE_FROM_PERCENT / 100;
    let active = byte_limit_reached || reached(db, key.run, key.turn, base, step, threshold)?;
    let block = match (step - base).checked_sub(limits::TURN_CONTEXT_KEEP_WHOLE_STEPS) {
        Some(older) if active => base + older / limits::TURN_CONTEXT_HIDE_BLOCK_STEPS * limits::TURN_CONTEXT_HIDE_BLOCK_STEPS,
        _ => base,
    };
    Ok(block.max(previous.hidden_through.min(step)).max(base))
}

/// A new plan for `key.step`, from the previous step's plan and the journaled measurements.
fn decide(
    tx: &Transaction,
    key: &StepKey<'_>,
    cause: i64,
    window: u64,
    checkpoints: bool,
    ember_request: Option<&EmberRequest<'_>>,
) -> Result<ContextPlan> {
    let Some(previous_step) = key.step.checked_sub(1) else {
        return Ok(ContextPlan::WHOLE);
    };
    let (run, turn, step) = (key.run, key.turn, key.step);
    let previous = journaled(tx, run, turn, previous_step)?.unwrap_or(ContextPlan::WHOLE);
    // A checkpoint the model answered with text restarts the input after it.
    let applied = match previous.checkpoint_request {
        true => {
            close_step(tx, &StepKey { run, turn, step: previous_step })?;
            checkpoint_text(tx, run, turn, previous_step)?
        }
        false => None,
    };
    let (base, checkpoint, previously_hidden) = match &applied {
        Some(text) => {
            append_explicit(
                tx,
                run,
                CHECKPOINT_APPLIED,
                cause,
                CheckpointAppliedFact { step, checkpoint_step: previous_step, checkpoint_bytes: text.len() },
                metadata(key),
            )?;
            (step, Some(previous_step), step)
        }
        None => (previous.base, previous.checkpoint, previous.hidden_through.max(previous.base)),
    };
    let since = step - base;
    let preview = ContextPlan {
        base,
        checkpoint,
        hidden_through: previously_hidden,
        checkpoint_request: false,
    };
    let byte_projection = ember_request
        .map(|request| request.measure(tx, key, &preview))
        .transpose()?;
    let byte_window = limits::EMBER_SHOAL_CONTEXT_BYTES;
    let hide_at = limits::TURN_CONTEXT_HIDE_FROM_PERCENT;
    let byte_limit_reached = byte_projection.is_some_and(|bytes| bytes >= byte_window * hide_at / 100);
    let mut hidden_through = hidden_limit(tx, key, &preview, window, byte_limit_reached)?;
    let byte_projection = if hidden_through == previously_hidden {
        byte_projection
    } else {
        let preview = ContextPlan { hidden_through, ..preview };
        ember_request
            .map(|request| request.measure(tx, key, &preview))
            .transpose()?
    };
    let projected = projected_input(tx, key, base, previously_hidden, hidden_through)?;
    let checkpoint_at = limits::TURN_CONTEXT_CHECKPOINT_AT_PERCENT;
    let needs_checkpoint = projected.is_some_and(|tokens| tokens >= window * checkpoint_at / 100)
        || byte_projection.is_some_and(|bytes| bytes >= byte_window * checkpoint_at / 100);
    // A checkpoint answered with no text leaves the base in place; the next may come only after
    // the same minimum number of steps, so an empty answer cannot repeat a near-full request.
    let automatic = needs_checkpoint && since >= limits::TURN_CONTEXT_CHECKPOINT_STEPS_MIN
        && !requested_since(tx, run, turn, (step + 1).saturating_sub(limits::TURN_CONTEXT_CHECKPOINT_STEPS_MIN))?;
    let checkpoint_request = checkpoints && (automatic || crate::settings_boundary::forced(tx, run, turn)?.is_some());
    // The checkpoint request must itself fit: if it would not, it hides every large output.
    let reserved_output_tokens = u64::from(limits::STEP_OUTPUT_TOKENS);
    let checkpoint_bytes = if checkpoint_request {
        let preview = ContextPlan { hidden_through, checkpoint_request, ..preview };
        ember_request
            .map(|request| request.measure(tx, key, &preview))
            .transpose()?
    } else {
        None
    };
    let hides_every_large_output = checkpoint_request
        && (projected.is_some_and(|tokens| tokens + reserved_output_tokens > window)
            || checkpoint_bytes.is_some_and(|bytes| bytes + reserved_output_tokens > byte_window));
    if hides_every_large_output {
        hidden_through = step;
    }
    if hidden_through > previously_hidden {
        let (outputs, bytes) = large_outputs(tx, run, turn, base, hidden_through)?;
        append_explicit(tx, run, OUTPUTS_HIDDEN, cause, HiddenFact { step, base, hidden_through, outputs, bytes }, metadata(key))?;
    }
    if checkpoint_request {
        append_explicit(
            tx,
            run,
            CHECKPOINT_REQUESTED,
            cause,
            CheckpointRequestedFact {
                step,
                projected_input_tokens: projected,
                window_tokens: window,
                projected_input_bytes: byte_projection,
                hides_every_large_output,
            },
            metadata(key),
        )?;
    }
    Ok(ContextPlan { base, checkpoint, hidden_through, checkpoint_request })
}

/// The next input's projected size: the previous step's reported input, plus what it added
/// (visible output and tool output bytes), less the bytes this plan newly hides. `None` when
/// the previous step reported no usage (fixtures) or was sent before the current base.
fn projected_input(
    tx: &rusqlite::Connection,
    key: &StepKey<'_>,
    base: u32,
    previously_hidden: u32,
    hidden_through: u32,
) -> Result<Option<u64>> {
    let previous_step = key.step - 1;
    if previous_step < base {
        return Ok(None);
    }
    let Some(last) = measured(tx, key.run, key.turn, previous_step)? else {
        return Ok(None);
    };
    let (outputs, bytes) = large_outputs(tx, key.run, key.turn, previously_hidden, hidden_through)?;
    let stub_bytes = outputs * u64::try_from(stub(0, 0).len())?;
    let per_token = limits::TURN_CONTEXT_OUTPUT_BYTES_PER_TOKEN;
    let owner_bytes = crate::step_steering::new_bytes(tx, key)?;
    // Budget one token per raw owner byte plus message framing before provider tokenization.
    let owner_tokens = if owner_bytes == 0 { 0 } else { owner_bytes + 64 };
    let added = last.visible_output_tokens + last.output_bytes / per_token + owner_tokens;
    let removed = bytes.saturating_sub(stub_bytes) / per_token;
    Ok(Some((last.input_tokens + added).saturating_sub(removed)))
}

/// A single Core input, never the sum of a multi-step turn. The projection uses the
/// sender's estimate and hiding boundary. A running command can still change its size.
#[derive(Serialize)]
pub(crate) struct Meter {
    #[serde(flatten)]
    target: crate::settings_boundary::CompactTarget,
    phase: String,
    model: String,
    provider: String,
    last_input_tokens: Option<u64>,
    projected_input_tokens: Option<u64>,
    window_tokens: u64,
    listed_tokens: Option<u64>,
    checkpoint_at_tokens: u64,
    checkpoint_at_bytes: Option<u64>,
    checkpoint_percent: u64,
    steps: u32,
    minimum_steps: u32,
    steps_remaining: u32,
    hidden_steps: u32,
    checkpoint_pending: bool,
    summarizing: bool,
    checkpoint_step: Option<u32>,
}

pub(crate) fn meter(db: &rusqlite::Connection, run: &str) -> Result<Option<Meter>> {
    let latest = db.query_row(
        "SELECT j.id,j.provider,j.phase,json_extract(e.payload,'$.model'),j.seq
         FROM jobs j JOIN turns t USING(run,id) JOIN events e ON e.run=j.run AND e.seq=j.seq
         WHERE j.run=? AND t.role='core' ORDER BY j.seq DESC LIMIT 1",
        [run], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?,
                         row.get::<_, Option<String>>(3)?, row.get::<_, i64>(4)?)),
    ).optional()?;
    let Some((turn, provider, phase, Some(model), reservation)) = latest else { return Ok(None) };
    // Older sessions may name a retired provider. History must stay readable.
    let Ok(route) = DispatchProvider::from_assignment(&provider) else { return Ok(None) };
    let target = crate::settings_boundary::CompactTarget::current(db, run, &turn, reservation)?;
    let (window_tokens, listed_tokens) = planning_window(db, run, route, &model)?;
    let checkpoint_percent = limits::TURN_CONTEXT_CHECKPOINT_AT_PERCENT;
    let checkpoint_at_tokens = window_tokens * checkpoint_percent / 100;
    let checkpoint_at_bytes = (route == DispatchProvider::Inkling && model == "ember-1.1")
        .then_some(limits::EMBER_SHOAL_CONTEXT_BYTES * checkpoint_percent / 100);
    let previous = db.query_row(
        "SELECT step,answered_seq FROM turn_steps WHERE run=? AND turn=? ORDER BY step DESC LIMIT 1",
        params![run, turn], |row| Ok((row.get::<_, u32>(0)?, row.get::<_, Option<i64>>(1)?)),
    ).optional()?;
    let (last, answered) = previous.unwrap_or((0, None));
    let current = journaled(db, run, &turn, last)?.unwrap_or(ContextPlan::WHOLE);
    let next = last + u32::from(answered.is_some());
    let active = matches!(phase.as_str(), "running" | "awaiting_approval");
    let summarizing = active && current.checkpoint_request;
    let checkpoint_pending = crate::settings_boundary::forced(db, run, &turn)?.is_some();
    let stale = !active && db.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND kind='context.checkpoint' AND seq>?)",
        params![run, reservation], |row| row.get::<_, bool>(0),
    )?;
    if stale && matches!(target, crate::settings_boundary::CompactTarget::Context { .. }) {
        return Ok(None);
    }
    let steps = if active { next.saturating_sub(current.base) } else { 0 };
    let minimum_steps = limits::TURN_CONTEXT_CHECKPOINT_STEPS_MIN;
    let mut steps_remaining = minimum_steps.saturating_sub(steps);
    if active && let Some(recent) = db.query_row(
        "SELECT MAX(step) FROM turn_step_context WHERE run=? AND turn=? AND checkpoint_request=1",
        params![run, turn], |row| row.get::<_, Option<u32>>(0),
    )? {
        steps_remaining = steps_remaining.max((recent + minimum_steps).saturating_sub(next));
    }
    let mut last_input_tokens = None;
    let mut projected_input_tokens = None;
    if !stale && next > current.base {
        let previous_step = next - 1;
        // Read only the token count for a finished turn. Scanning tool output is
        // necessary to project a future step, not to display a saved measurement.
        last_input_tokens = db.query_row(
            "SELECT receipt -> '$.usage.input_tokens' FROM turn_steps WHERE run=? AND turn=? AND step=?",
            params![run, turn, previous_step], |row| row.get::<_, Option<String>>(0),
        ).optional()?.flatten().and_then(|value| value.parse().ok());
        if active && !summarizing && last_input_tokens.is_some() {
            let prior = journaled(db, run, &turn, previous_step)?.unwrap_or(ContextPlan::WHOLE);
            let key = StepKey { run, turn: &turn, step: next };
            let hidden = if answered.is_none() {
                current.hidden_through
            } else {
                hidden_limit(db, &key, &current, window_tokens, false)?
            };
            projected_input_tokens = projected_input(db, &key, current.base, prior.hidden_through, hidden)?;
        }
    }
    Ok(Some(Meter {
        target, phase, model, provider, last_input_tokens, projected_input_tokens,
        window_tokens, listed_tokens, checkpoint_at_tokens, checkpoint_at_bytes, checkpoint_percent,
        steps, minimum_steps, steps_remaining, hidden_steps: current.hidden_through - current.base,
        checkpoint_pending, summarizing, checkpoint_step: current.checkpoint,
    }))
}

#[cfg(test)]
#[path = "step_context_tests.rs"]
mod tests;
