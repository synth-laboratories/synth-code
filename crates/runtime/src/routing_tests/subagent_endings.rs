//! How a subagent ended, as Core reads it on a real journal: words, and never the code.

use super::{request, reserve_provider_turn};
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry, ToolSurface};
use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

const RUN: &str = "routing";
const PROVIDER: &str = "inkling-2-mini";

fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::subagent_endings::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

/// Core has handed `words` its work and answered; `words` runs. The connection and its turn.
fn working() -> Result<(Connection, String)> {
    let mut db = super::shared_conversation::fixture()?;
    reserve_provider_turn(&mut db, "core-turn", "core", PROVIDER)?;
    let cause: i64 = db.query_row("SELECT seq FROM jobs WHERE run=? AND id='core-turn'", [RUN], |row| row.get(0))?;
    let arguments = json!({"assignments":[{"id":"words","goal":"Count the words in notes/"}]}).to_string();
    let step = StepContext { run: RUN, identity: "routing/core-turn", step: 0, turn: "core-turn", actor: "core", cause };
    let call = ToolCall { call_id: "call-1", name: "delegate_subagents", arguments: &arguments };
    let tx = db.transaction()?;
    let opened = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(&tx, &step, &call)?;
    assert!(matches!(opened, ToolDispatch::Completed { .. }), "{opened:?}");
    tx.commit()?;
    let answered = serde_json::from_value(json!({"provider":PROVIDER,"thread":"thread","turn":"provider-turn",
        "messages":[{"message_id":"reply","index":0,"phase":"final","text":"Delegated.","stream_final":true}]}))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", crate::worker::AdapterOutcome::Complete(answered))?;
    let (turn, _) = claim(&mut db)?;
    Ok((db, turn))
}

fn claim(db: &mut Connection) -> Result<(String, String)> {
    let Some(crate::advice::jobs::Claim::Dispatch { id, work, .. }) = crate::composition::claim(db)? else {
        anyhow::bail!("no turn was ready");
    };
    Ok((id, work.context().to_owned()))
}

fn end(db: &mut Connection, turn: &str, code: FaultCode) -> Result<()> {
    let fault = EngineFault::new("engine", Stage::Provider, code, "test ending", FaultIds::turn(RUN, turn));
    crate::turn_settlement::finish(db, RUN, turn, crate::worker::AdapterOutcome::failure(fault))?;
    Ok(())
}

fn payload(db: &Connection, kind: &str) -> Result<Value> {
    let raw: String = db.query_row(
        "SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq DESC LIMIT 1",
        params![RUN, kind], |row| row.get(0))?;
    Ok(serde_json::from_str(&raw)?)
}

#[test]
fn core_is_told_that_the_owner_stopped_a_subagent_and_that_its_work_is_not_finished() -> Result<()> {
    if in_child("core_is_told_that_the_owner_stopped_a_subagent_and_that_its_work_is_not_finished")? {
        return Ok(());
    }
    let (mut db, turn) = working()?;
    request(&mut db, json!({"op":"cancel","id":turn}))?;
    end(&mut db, &turn, FaultCode::CancelRequested)?;
    let (wake, context) = claim(&mut db)?;
    assert!(wake.starts_with("delegation-"), "{wake}");
    assert!(
        context.contains("Subagent words did not finish: the owner stopped it. Its work is not finished."),
        "{context}"
    );
    assert!(context.contains("leave that work undone unless the owner asks for it"), "{context}");
    assert!(!context.contains("cancel_requested") && !context.contains("shutdown"), "{context}");
    // The codes stay where a program reads them.
    assert_eq!(payload(&db, "agent.message")?["settlement_cause"], json!("cancelled"));
    let code: String = db.query_row(
        "SELECT json_extract(e.payload,'$.fault.code') FROM events e JOIN fact_metadata m USING(run,seq)
         WHERE e.run=? AND e.kind='turn.finished' AND m.turn=?",
        params![RUN, turn], |row| row.get(0))?;
    assert_eq!(code, "cancel_requested");
    assert_eq!(payload(&db, "node.closed")?["summary"], json!(""), "its state word says it was stopped");
    Ok(())
}

#[test]
fn a_subagent_that_the_owner_closes_is_reported_as_stopped_without_the_closing_note() -> Result<()> {
    if in_child("a_subagent_that_the_owner_closes_is_reported_as_stopped_without_the_closing_note")? {
        return Ok(());
    }
    let (mut db, _) = working()?;
    request(&mut db, json!({"op":"close","id":"words","cancel":true,"result":"Cancelled by the owner"}))?;
    let report = payload(&db, "agent.message")?["summary"].clone();
    let report = report.as_str().unwrap_or_default();
    assert!(report.starts_with("Subagent words did not finish: the owner stopped it."), "{report}");
    assert!(!report.contains("What it had written"), "{report}");
    Ok(())
}

#[test]
fn every_other_ending_reaches_core_in_words() -> Result<()> {
    if in_child("every_other_ending_reaches_core_in_words")? {
        return Ok(());
    }
    // What Core reads, and what the closed node adds to its state word.
    for (code, said, closed) in [
        (FaultCode::Deadline, "it ran out of time.", ""),
        (FaultCode::OutputBudgetExceeded, "it reached its output limit.", ""),
        (FaultCode::DaemonRestarted, "Synth Code restarted while it ran.", ""),
        // The provider broke the turn off. Nobody stopped it.
        (FaultCode::Interrupted, "it failed (Provider interrupted the turn).", "Provider interrupted the turn"),
        (FaultCode::AccessDenied, "it was refused (Provider access denied).", "Provider access denied"),
        (FaultCode::RateLimitExceeded, "it failed (Provider rate limit reached).", "Provider rate limit reached"),
        (FaultCode::AnswerLost, "it failed (Answer lost).", "Answer lost"),
    ] {
        let (mut db, turn) = working()?;
        end(&mut db, &turn, code)?;
        let report = payload(&db, "agent.message")?["summary"].clone();
        assert_eq!(report, json!(format!("Subagent words did not finish: {said}")));
        assert_eq!(payload(&db, "node.closed")?["summary"], json!(closed), "{code:?}");
    }
    Ok(())
}

/// What a new runtime does with the journal before it takes work.
fn restart(db: &mut Connection) -> Result<()> {
    crate::turn_settlement::recover(db)?;
    crate::advice::recover(db)
}

/// Both halves of the owner's `/resume`.
fn resume(db: &mut Connection) -> Result<()> {
    request(db, json!({"op":"resume_provider","provider":PROVIDER}))?;
    request(db, json!({"op":"resume"}))?;
    Ok(())
}

/// The next turn as the supervisor takes it: inputs first, then the scheduled wakes.
fn next(db: &mut Connection) -> Result<Option<(String, String)>> {
    use crate::advice::jobs::Claim;
    loop {
        let claimed = match crate::input_queue::claim(db)? {
            Some(input) => Some(input),
            None => crate::composition::claim(db)?,
        };
        match claimed {
            Some(Claim::Dispatch { id, work, .. }) => return Ok(Some((id, work.context().to_owned()))),
            // A wake of the paused provider was set aside.
            Some(Claim::Retry { .. }) => {}
            Some(Claim::Deadline { .. }) | None => return Ok(None),
        }
    }
}

fn started(db: &mut Connection) -> Result<(String, String)> {
    next(db)?.ok_or_else(|| anyhow::anyhow!("no turn was ready"))
}

const ENDING: &str = "Subagent words did not finish: it ran out of time.";

#[test]
fn a_subagents_end_that_met_a_pause_reaches_core_once_after_the_resume() -> Result<()> {
    if in_child("a_subagents_end_that_met_a_pause_reaches_core_once_after_the_resume")? {
        return Ok(());
    }
    let (mut db, turn) = working()?;
    end(&mut db, &turn, FaultCode::Deadline)?;
    let (first, context) = started(&mut db)?;
    assert!(first.starts_with("delegation-") && context.contains(ENDING), "{first}: {context}");
    super::shared_conversation::used_a_tool(&mut db, &first)?;
    end(&mut db, &first, FaultCode::Quota)?;
    assert!(next(&mut db)?.is_none(), "nothing goes to a provider that is paused");
    restart(&mut db)?;
    assert!(next(&mut db)?.is_none(), "the pause outlives the runtime");
    resume(&mut db)?;
    let (second, context) = started(&mut db)?;
    assert!(second.starts_with("delegation-") && second != first, "{second}");
    assert!(context.contains(ENDING), "{context}");
    assert!(context.contains(r#"{"tool":"read","outcome":"completed"}"#), "{context}");
    // The same fault again, then the answer.
    end(&mut db, &second, FaultCode::Quota)?;
    resume(&mut db)?;
    let (third, context) = started(&mut db)?;
    assert!(context.contains(ENDING), "{context}");
    assert!(context.contains(r#"{"tool":"read","outcome":"completed"}"#), "two turns back: {context}");
    let answered = serde_json::from_value(json!({"provider":PROVIDER,"thread":"thread","turn":"provider-turn-3",
        "messages":[{"message_id":"reply-3","index":0,"phase":"final","text":"It ran out of time.","stream_final":true}]}))?;
    crate::turn_settlement::finish(&mut db, RUN, &third, crate::worker::AdapterOutcome::Complete(answered))?;
    resume(&mut db)?;
    assert!(next(&mut db)?.is_none(), "the ending was told twice");
    Ok(())
}

#[test]
fn a_subagents_end_that_the_owners_turn_already_read_starts_no_turn() -> Result<()> {
    if in_child("a_subagents_end_that_the_owners_turn_already_read_starts_no_turn")? {
        return Ok(());
    }
    let (mut db, turn) = working()?;
    end(&mut db, &turn, FaultCode::Deadline)?;
    let (first, _) = started(&mut db)?;
    end(&mut db, &first, FaultCode::Quota)?;
    request(&mut db, json!({"op":"submit_input","id":"ask","target":"core",
        "parts":[{"type":"text","text":"How far are you?"}],"expected_turn_id":null}))?;
    resume(&mut db)?;
    let (asked, context) = started(&mut db)?;
    assert_eq!(asked, "ask", "the owner goes first");
    assert!(context.contains(ENDING), "{context}");
    let answered = serde_json::from_value(json!({"provider":PROVIDER,"thread":"thread","turn":"provider-turn-3",
        "messages":[{"message_id":"reply-3","index":0,"phase":"final","text":"It ran out of time.","stream_final":true}]}))?;
    crate::turn_settlement::finish(&mut db, RUN, "ask", crate::worker::AdapterOutcome::Complete(answered))?;
    assert!(next(&mut db)?.is_none(), "Core was woken for what it had read");
    assert_eq!(payload(&db, "advice.completed")?["reason"], json!("delivered_to_turn"));
    Ok(())
}

#[test]
fn a_subagents_end_goes_to_the_provider_that_the_owner_chose_during_the_pause() -> Result<()> {
    if in_child("a_subagents_end_goes_to_the_provider_that_the_owner_chose_during_the_pause")? {
        return Ok(());
    }
    let (mut db, turn) = working()?;
    end(&mut db, &turn, FaultCode::Deadline)?;
    let (first, _) = claim(&mut db)?;
    end(&mut db, &first, FaultCode::Quota)?;
    assert!(next(&mut db)?.is_none(), "nothing goes to a provider that is paused");
    restart(&mut db)?;
    assert!(next(&mut db)?.is_none(), "the pause outlives the runtime");
    request(&mut db, json!({"op":"configure","profile":{"protocol":1,"core":"chatgpt-subscription","side":PROVIDER,
        "advisor":true,"wake":"manual","subagents":"on","agents":crate::profile_agents::defaults()?}}))?;
    let (second, context) = started(&mut db)?;
    assert!(second.starts_with("delegation-") && context.contains(ENDING), "{second}: {context}");
    let provider: String = db.query_row(
        "SELECT provider FROM jobs WHERE run=? AND id=?", [RUN, second.as_str()], |row| row.get(0))?;
    assert_eq!(provider, "chatgpt-subscription");
    resume(&mut db)?;
    assert!(next(&mut db)?.is_none(), "the ending was told twice");
    Ok(())
}
