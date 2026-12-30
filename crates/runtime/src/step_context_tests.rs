//! Long-turn context plans (owner, 2026-12-11): old outputs hide in stable blocks, a full turn
//! checkpoints and continues, and every plan replays byte-identically.

use super::*;
use crate::journal::append_test_fact;
use crate::turn_steps::{NextAction, StepCall, next_action, rebuild_input, record_answered, record_call_settled, record_requested};
use anyhow::{Result, ensure};
use rusqlite::Connection;
use serde_json::Value;
use serde_json::value::RawValue;
use std::path::PathBuf;

const RUN: &str = "ctx-run";
const TURN: &str = "turn-1";
const WINDOW: u64 = limits::INKLING_CONTEXT_WINDOW_TOKENS;

#[derive(Serialize)]
struct Empty {}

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
        "step-context-{label}-{}-{}",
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

fn user() -> Result<Box<RawValue>> {
    Ok(RawValue::from_string(r#"{"type":"message","role":"user","content":"go"}"#.to_owned())?)
}

/// Plan, request and answer `step` the way `run_step` does: the plan and `step.requested` in one
/// transaction. Returns the plan and the request input.
fn request(tx: &Transaction, cause: i64, step: u32, checkpoints: bool) -> Result<(ContextPlan, String)> {
    let plan = plan(tx, &key(step), cause, WINDOW, checkpoints, None)?;
    let input = serde_json::to_string(&rebuild_input(tx, &key(step), user()?, &plan)?)?;
    let body = RawValue::from_string(serde_json::json!({"step": step, "input": input}).to_string())?;
    record_requested(tx, &key(step), cause, &body)?;
    Ok((plan, input))
}

/// Answer `step` reporting `input_tokens`, with one large and one small output.
fn answer_with_outputs(tx: &Transaction, step: u32, input_tokens: u64) -> Result<()> {
    let receipt = format!(r#"{{"turn":"resp_{step}","usage":{{"input_tokens":{input_tokens},"output_tokens":40}}}}"#);
    let calls = [
        StepCall { call_id: format!("big{step}"), name: "read_file".to_owned(), arguments: "{}".to_owned() },
        StepCall { call_id: format!("small{step}"), name: "count_bytes".to_owned(), arguments: "{}".to_owned() },
    ];
    record_answered(tx, &key(step), &RawValue::from_string(receipt)?, &[format!("step {step}")], &calls)?;
    record_call_settled(tx, &key(step), &format!("big{step}"), &"x".repeat(3000))?;
    record_call_settled(tx, &key(step), &format!("small{step}"), "small")?;
    close_step(tx, &key(step))?;
    Ok(())
}

fn answer_text(tx: &Transaction, step: u32, text: &str) -> Result<()> {
    let receipt = format!(r#"{{"turn":"resp_{step}","usage":{{"input_tokens":1000,"output_tokens":900}}}}"#);
    record_answered(tx, &key(step), &RawValue::from_string(receipt)?, &[text.to_owned()], &[])?;
    Ok(())
}

fn items(input: &str) -> Result<Vec<Value>> {
    Ok(serde_json::from_str(input)?)
}

fn facts(tx: &Transaction, kind: &str) -> Result<Vec<Value>> {
    let mut statement = tx.prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?;
    let rows = statement.query_map(params![RUN, kind], |row| row.get::<_, String>(0))?;
    rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect()
}

fn hidden_outputs(items: &[Value]) -> Vec<String> {
    items
        .iter()
        .filter(|item| item["type"] == "function_call_output")
        .filter(|item| item["output"].as_str().is_some_and(|output| output.contains("\"hidden\":true")))
        .map(|item| item["call_id"].as_str().unwrap_or_default().to_owned())
        .collect()
}

/// A turn under a quarter of the window is sent whole, however many steps it runs.
#[test]
fn a_small_turn_is_sent_whole() -> Result<()> {
    let mut journal = journal("small")?;
    let tx = journal.db.transaction()?;
    for step in 0..40 {
        let (plan, input) = request(&tx, journal.cause, step, true)?;
        ensure!(plan == ContextPlan::WHOLE, "step {step}: {plan:?}");
        ensure!(hidden_outputs(&items(&input)?).is_empty());
        answer_with_outputs(&tx, step, 20_000)?;
    }
    ensure!(facts(&tx, OUTPUTS_HIDDEN)?.is_empty());
    Ok(())
}

/// Once a step's input reaches a quarter of the window, large outputs older than the last 8
/// steps hide in blocks of 16; small outputs and every call/output pair stay; a resend is
/// byte-identical; the boundary never moves back.
#[test]
fn old_large_outputs_hide_in_stable_blocks() -> Result<()> {
    let mut journal = journal("hide")?;
    let tx = journal.db.transaction()?;
    let mut inputs = Vec::new();
    for step in 0..42 {
        let (plan, input) = request(&tx, journal.cause, step, true)?;
        let expected = match step {
            0..24 => 0,
            24..40 => 16,
            _ => 32,
        };
        ensure!(plan.hidden_through == expected && plan.base == 0 && !plan.checkpoint_request, "step {step}: {plan:?}");
        let items = items(&input)?;
        let hidden = hidden_outputs(&items);
        ensure!(hidden == (0..expected).map(|s| format!("big{s}")).collect::<Vec<_>>(), "step {step}: {hidden:?}");
        let calls = items.iter().filter(|item| item["type"] == "function_call").count();
        let outputs = items.iter().filter(|item| item["type"] == "function_call_output").count();
        ensure!(calls == outputs && calls == 2 * step as usize, "pairs at step {step}: {calls}/{outputs}");
        inputs.push(input);
        answer_with_outputs(&tx, step, 70_000)?;
    }
    // A resend reads the journaled plan and rebuilds the same bytes.
    for step in [10, 24, 41] {
        let plan = plan(&tx, &key(step), journal.cause, WINDOW, true, None)?;
        let again = serde_json::to_string(&rebuild_input(&tx, &key(step), user()?, &plan)?)?;
        // The resend sees later steps too; the request's own prefix is what must not drift.
        ensure!(again.starts_with(inputs[step as usize].trim_end_matches(']')), "step {step} drifted");
    }
    let hidden = facts(&tx, OUTPUTS_HIDDEN)?;
    ensure!(hidden.len() == 2, "{hidden:?}");
    ensure!(hidden[0]["step"] == 24 && hidden[0]["hidden_through"] == 16 && hidden[0]["outputs"] == 16);
    ensure!(hidden[0]["bytes"] == 16 * 3000);
    Ok(())
}

/// A step requested before plans existed has no row and rebuilds whole, as first sent.
#[test]
fn a_step_requested_before_plans_rebuilds_whole() -> Result<()> {
    let mut journal = journal("upgrade")?;
    let tx = journal.db.transaction()?;
    for step in 0..30 {
        request(&tx, journal.cause, step, true)?;
        if step < 29 {
            answer_with_outputs(&tx, step, 70_000)?;
        }
    }
    tx.execute("DELETE FROM turn_step_context WHERE step=29", [])?;
    ensure!(plan(&tx, &key(29), journal.cause, WINDOW, true, None)? == ContextPlan::WHOLE);
    Ok(())
}

/// Near the window the turn asks for a checkpoint with the instruction last; the call-less
/// answer continues the turn; the next input is the prompt, the owner's steering verbatim, and
/// the checkpoint; the turn then runs and finishes normally.
#[test]
fn a_checkpoint_restarts_the_input_and_continues_the_turn() -> Result<()> {
    let mut journal = journal("checkpoint")?;
    let tx = journal.db.transaction()?;
    for step in 0..10 {
        if step == 3 {
            tx.execute(
                "INSERT INTO turn_step_inbox(run,turn,step,events,content) VALUES(?,?,3,'[]','owner: use seed 7')",
                params![RUN, TURN],
            )?;
        }
        let (plan, _) = request(&tx, journal.cause, step, true)?;
        ensure!(!plan.checkpoint_request, "step {step}");
        answer_with_outputs(&tx, step, if step == 9 { 200_000 } else { 90_000 })?;
    }
    let (plan, input) = request(&tx, journal.cause, 10, true)?;
    ensure!(plan.checkpoint_request && plan.base == 0, "{plan:?}");
    let last = items(&input)?.pop().unwrap_or_default();
    ensure!(last["role"] == "user" && last["content"] == CHECKPOINT_INSTRUCTION);
    let requested = facts(&tx, CHECKPOINT_REQUESTED)?;
    ensure!(requested.len() == 1 && requested[0]["hides_every_large_output"] == false, "{requested:?}");

    answer_text(&tx, 10, "Goal: win. Found: seed 7 scores 0.4. Next: run seed 8.")?;
    ensure!(next_action(&tx, RUN, TURN)? == NextAction::BuildNextStep { step: 11 });

    let (plan, input) = request(&tx, journal.cause, 11, true)?;
    ensure!(plan == ContextPlan { base: 11, checkpoint: Some(10), hidden_through: 11, checkpoint_request: false });
    let items = items(&input)?;
    let contents: Vec<&str> = items.iter().map(|item| item["content"].as_str().unwrap_or_default()).collect();
    ensure!(items.len() == 3, "{items:?}");
    ensure!(contents[0] == "go" && contents[1] == "owner: use seed 7");
    ensure!(contents[2] == checkpoint_message("Goal: win. Found: seed 7 scores 0.4. Next: run seed 8."));
    ensure!(items.iter().all(|item| item["role"] == "user"));
    let applied = facts(&tx, CHECKPOINT_APPLIED)?;
    ensure!(applied.len() == 1 && applied[0]["checkpoint_step"] == 10, "{applied:?}");
    let state: String =
        tx.query_row("SELECT state FROM turn_steps WHERE run=? AND turn=? AND step=10", params![RUN, TURN], |row| row.get(0))?;
    ensure!(state == "closed");

    // The steps after the checkpoint render as usual; a call-less answer finishes the turn.
    answer_with_outputs(&tx, 11, 3_000)?;
    let (plan, input) = request(&tx, journal.cause, 12, true)?;
    ensure!(plan.base == 11 && !plan.checkpoint_request);
    let ids: Vec<String> = serde_json::from_str::<Vec<Value>>(&input)?
        .iter()
        .filter_map(|item| item["call_id"].as_str().map(str::to_owned))
        .collect();
    ensure!(ids == ["big11", "small11", "big11", "small11"], "{ids:?}");
    answer_text(&tx, 12, "done")?;
    ensure!(next_action(&tx, RUN, TURN)? == NextAction::Finished);
    Ok(())
}

/// A checkpoint request that would itself overflow hides every large output first.
#[test]
fn a_checkpoint_that_would_not_fit_hides_every_large_output() -> Result<()> {
    let mut journal = journal("checkpoint-full")?;
    let tx = journal.db.transaction()?;
    for step in 0..10 {
        request(&tx, journal.cause, step, true)?;
        answer_with_outputs(&tx, step, if step == 9 { 255_000 } else { 90_000 })?;
    }
    let (plan, input) = request(&tx, journal.cause, 10, true)?;
    ensure!(plan.checkpoint_request && plan.hidden_through == 10, "{plan:?}");
    ensure!(hidden_outputs(&items(&input)?).len() == 10);
    ensure!(facts(&tx, CHECKPOINT_REQUESTED)?[0]["hides_every_large_output"] == true);
    Ok(())
}

/// A role without tools never checkpoints, and a turn whose steps report no usage (fixtures)
/// never hides or checkpoints.
#[test]
fn no_checkpoint_without_tools_or_without_usage() -> Result<()> {
    let mut journal = journal("no-checkpoint")?;
    let tx = journal.db.transaction()?;
    for step in 0..12 {
        let (plan, _) = request(&tx, journal.cause, step, false)?;
        ensure!(!plan.checkpoint_request, "step {step}");
        answer_with_outputs(&tx, step, 250_000)?;
    }
    let mut journal = journal_without_usage()?;
    let tx = journal.db.transaction()?;
    for step in 0..30 {
        let (plan, _) = request(&tx, journal.cause, step, true)?;
        ensure!(plan == ContextPlan::WHOLE, "step {step}: {plan:?}");
        let receipt = RawValue::from_string(r#"{"turn":"resp"}"#.to_owned())?;
        let call = StepCall { call_id: format!("c{step}"), name: "read_file".to_owned(), arguments: "{}".to_owned() };
        record_answered(&tx, &key(step), &receipt, &[], &[call])?;
        record_call_settled(&tx, &key(step), &format!("c{step}"), &"x".repeat(9000))?;
        close_step(&tx, &key(step))?;
    }
    Ok(())
}

/// A checkpoint answered with no text leaves the input in place; the turn does not ask again
/// until the minimum number of steps has passed.
#[test]
fn an_empty_checkpoint_is_not_asked_for_again_at_once() -> Result<()> {
    let mut journal = journal("checkpoint-empty")?;
    let tx = journal.db.transaction()?;
    for step in 0..10 {
        request(&tx, journal.cause, step, true)?;
        answer_with_outputs(&tx, step, if step == 9 { 200_000 } else { 90_000 })?;
    }
    ensure!(request(&tx, journal.cause, 10, true)?.0.checkpoint_request);
    answer_text(&tx, 10, "   ")?;
    ensure!(next_action(&tx, RUN, TURN)? == NextAction::BuildNextStep { step: 11 });
    let mut asked = Vec::new();
    for step in 11..20 {
        let (plan, _) = request(&tx, journal.cause, step, true)?;
        ensure!(plan.base == 0 && plan.checkpoint.is_none(), "step {step}: {plan:?}");
        if plan.checkpoint_request {
            asked.push(step);
            answer_text(&tx, step, "Goal: win.")?;
            break;
        }
        answer_with_outputs(&tx, step, 200_000)?;
    }
    ensure!(asked == [18], "{asked:?}");
    ensure!(facts(&tx, CHECKPOINT_APPLIED)?.is_empty());
    Ok(())
}

fn journal_without_usage() -> Result<Journal> {
    journal("no-usage")
}

#[test]
fn only_inkling_2_mini_has_a_known_window() {
    assert_eq!(window_tokens(DispatchProvider::Inkling, "inkling-2-mini"), 262_144);
    assert_eq!(window_tokens(DispatchProvider::Inkling, "ember-1.1"), limits::DEFAULT_CONTEXT_WINDOW_TOKENS);
    assert_eq!(window_tokens(DispatchProvider::ChatGptSubscription, "gpt-6.2-sol"), limits::DEFAULT_CONTEXT_WINDOW_TOKENS);
    assert!(stub(41, 35_000).len() < 160);
}

#[test]
fn a_small_listed_window_leaves_room_for_the_answer_and_a_large_one_changes_nothing() {
    let planned = limits::DEFAULT_CONTEXT_WINDOW_TOKENS;
    assert_eq!(listed_window_tokens(planned, None), planned);
    assert_eq!(listed_window_tokens(planned, Some(131_072)), planned);
    assert_eq!(listed_window_tokens(planned, Some(1_000_000)), planned);
    let small = listed_window_tokens(planned, Some(65_536));
    let asked = small * limits::TURN_CONTEXT_CHECKPOINT_AT_PERCENT / 100 + u64::from(limits::STEP_OUTPUT_TOKENS);
    assert!(small < planned && asked <= 65_536, "{small}");
}

#[test]
fn ember_budget_counts_rendered_utf8_and_tool_framing() -> Result<()> {
    let input = vec![
        InputItem::FunctionCall {
            kind: "function_call",
            call_id: "call".to_owned(),
            name: "read".to_owned(),
            arguments: r#"{"path":"é"}"#.to_owned(),
        },
        InputItem::FunctionCallOutput {
            kind: "function_call_output",
            call_id: "call".to_owned(),
            output: crate::call_output::CallOutput::Text("雪,\nclear".to_owned()),
        },
    ];
    let tools = [FunctionTool {
        kind: "function",
        name: "read",
        description: "Read a file.",
        parameters: Box::leak(RawValue::from_string(
            r#"{"type":"object","properties":{"path":{"type":"string"}}}"#.to_owned(),
        )?),
        strict: true,
    }];
    // Shoal's pinned renderer and Python json.dumps(ensure_ascii=False) give 473 bytes.
    assert_eq!(ember_request_bytes(r#"Réponds: "oui""#, input, &tools)?, 473 + limits::EMBER_SHOAL_FRAMING_BYTES);
    Ok(())
}
