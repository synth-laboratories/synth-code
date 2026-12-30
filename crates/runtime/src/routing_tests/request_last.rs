//! What a turn must do ends its message, and older questions stand above it. With the request first, a model read
//! "hello", then an older question and its answer below, and answered the older question again.
//! A delegated worker: `delegation::woken_turns_end_with_their_goal_and_no_evidence_path`.

use super::provider_pause::{answer, fail, fixture, resume, send, started};
use super::{request, shared_conversation};
use crate::fault::FaultCode;
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;

const RUN: &str = "routing";
const OLD: &str = "What do report.py and prices.py do?";
const OLD_ANSWER: &str = "report.py prints the mean of the prices that prices.py loads.";
const NEW: &str = "hello";

fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::request_last::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

fn conversation() -> Result<Connection> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    exchange(&mut db)?;
    Ok(db)
}

fn exchange(db: &mut Connection) -> Result<()> {
    send(db, "old", OLD)?;
    let (turn, _) = started(db)?;
    answer(db, &turn, OLD_ANSWER)
}

fn next_message(db: &mut Connection) -> Result<String> {
    send(db, "new", NEW)?;
    Ok(started(db)?.1)
}

/// The request ends the message, once, and all that is older or data stands above it.
fn assert_last(context: &str, heading: &str, request: &str, above: &[&str]) {
    assert!(context.ends_with(&format!("{heading}\n{request}")), "the request is not last: {context}");
    let asked = context.rfind(heading).unwrap_or_default();
    let mut from = 0;
    for part in above {
        let at = context[from..].find(part).map(|at| from + at);
        assert!(at.is_some_and(|at| at < asked), "{part:?} is not above the request, in order: {context}");
        from = at.unwrap_or_default();
    }
}

#[test]
fn a_core_request_stands_below_the_older_exchange() -> Result<()> {
    if in_child("a_core_request_stands_below_the_older_exchange")? {
        return Ok(());
    }
    let context = next_message(&mut conversation()?)?;
    let root = std::fs::canonicalize(".")?;
    assert_last(&context, "):", NEW, &[
        "Role core. ", "Never report an unattempted write", &format!("{} {}", crate::roles::WORKSPACE_ROOT_HEADING, root.display()),
        "Conversation so far (oldest first, inline):", OLD, OLD_ANSWER,
        "Journal context (reference data):", "Answer this now.", "Current owner request (routing/",
    ]);
    Ok(())
}

/// The whole text, so that a change of it is seen.
#[test]
fn the_message_of_a_core_turn_is_pinned() -> Result<()> {
    if in_child("the_message_of_a_core_turn_is_pinned")? {
        return Ok(());
    }
    let root = std::fs::canonicalize(".")?;
    let context = next_message(&mut conversation()?)?.replace(&root.display().to_string(), "/workspace");
    assert_eq!(context, include_str!("core_turn_message.txt").trim_end());
    Ok(())
}

/// A model server reuses equal text only from the start. Two turns share all but the newest exchange, the journal
/// data and the request, also when the conversation is longer than what a turn carries.
#[test]
fn two_turns_share_their_text_up_to_the_newest_exchange() -> Result<()> {
    if in_child("two_turns_share_their_text_up_to_the_newest_exchange")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    let mut messages = Vec::new();
    for turn in 0..12 {
        let id = format!("turn-{turn}");
        send(&mut db, &id, &format!("Question {turn}."))?;
        messages.push(started(&mut db)?.1);
        answer(&mut db, &id, &format!("Answer {turn}."))?;
    }
    let mut moved = Vec::new();
    for (turn, pair) in messages.windows(2).enumerate().skip(1) {
        let common = pair[0].bytes().zip(pair[1].bytes()).take_while(|(one, two)| one == two).count();
        if common + 1 < pair[0].find("Journal context").context("journal data")? {
            moved.push(turn);
        }
    }
    assert_eq!(moved, [7], "the turns after which the shared text ends inside the conversation");
    Ok(())
}

#[test]
fn a_request_after_a_compaction_is_last() -> Result<()> {
    if in_child("a_request_after_a_compaction_is_last")? {
        return Ok(());
    }
    let mut db = conversation()?;
    let tx = db.transaction()?;
    let blob = crate::blobs::put(&tx, RUN, b"The owner asked about two files.")?;
    tx.execute(
        "INSERT INTO role_compactions SELECT ?1,'core',1,MAX(rowid),?2,?3 FROM turns WHERE run=?1 AND role='core'",
        rusqlite::params![RUN, blob.sha256, blob.bytes],
    )?;
    tx.commit()?;
    assert_last(&next_message(&mut db)?, "):", NEW, &["Compacted context ", "Current owner request ("]);
    Ok(())
}

#[test]
fn a_request_in_a_fork_is_last() -> Result<()> {
    if in_child("a_request_in_a_fork_is_last")? {
        return Ok(());
    }
    let mut db = conversation()?;
    let in_fork = |db: &mut Connection, run: &str, command: serde_json::Value| -> Result<()> {
        super::apply(db, serde_json::from_value(json!({"version":2,"run":run,"command":command}))?)?;
        Ok(())
    };
    in_fork(&mut db, RUN, json!({"op":"fork","into":"other"}))?;
    in_fork(&mut db, "other", json!({"op":"submit_input","id":"new","target":"core",
        "parts":[{"type":"text","text":NEW}],"expected_turn_id":null}))?;
    assert_last(&started(&mut db)?.1, "):", NEW, &[OLD, OLD_ANSWER, "Current owner request (other/"]);
    Ok(())
}

#[test]
fn a_request_that_waited_out_a_pause_is_last() -> Result<()> {
    if in_child("a_request_that_waited_out_a_pause_is_last")? {
        return Ok(());
    }
    let mut db = conversation()?;
    next_message(&mut db)?;
    fail(&mut db, "new", FaultCode::Quota)?;
    resume(&mut db)?;
    assert_last(&started(&mut db)?.1, "):", NEW, &[OLD, OLD_ANSWER, "Current owner request ("]);
    Ok(())
}

#[test]
fn a_wake_is_last() -> Result<()> {
    if in_child("a_wake_is_last")? {
        return Ok(());
    }
    let mut db = conversation()?;
    let tx = db.transaction()?;
    crate::wakes::register(&tx, RUN, "core", "check", &crate::wakes::Condition::Deadline { at_ms: 1_000 })?;
    assert_eq!(crate::wakes::tick(&tx, 1_000)?.fired.len(), 1);
    tx.commit()?;
    let (_, context) = started(&mut db)?;
    let notice = context.rfind(crate::turn_context::ENGINE_INPUT_HEADING).context("engine notice")?;
    for above in [OLD, OLD_ANSWER, "Journal context", "Checkpoint "] {
        assert!(context.rfind(above).is_some_and(|at| at < notice), "{above:?} is not above the wake: {context}");
    }
    assert!(context.ends_with("before you report."), "{context}");
    Ok(())
}

#[test]
fn a_request_to_a_side_agent_is_last() -> Result<()> {
    if in_child("a_request_to_a_side_agent_is_last")? {
        return Ok(());
    }
    let mut db = shared_conversation::fixture()?;
    exchange(&mut db)?;
    // "side" is the Advisor's address.
    for agent in ["side", "manager"] {
        let ask = |db: &mut Connection, id: &str, text: &str| -> Result<String> {
            request(db, json!({"op":"submit_input","id":id,"target":agent,
                "parts":[{"type":"text","text":text}],"expected_turn_id":null}))?;
            Ok(started(db)?.1)
        };
        let (first, second) = (format!("{agent}-review"), format!("{agent}-new"));
        ask(&mut db, &first, "Review the plan.")?;
        answer(&mut db, &first, "The plan is sound.")?;
        let context = ask(&mut db, &second, NEW)?;
        answer(&mut db, &second, "Hello.")?;
        assert!(context.starts_with(&format!("Role {agent}. The current request stands last in this message;")), "{context}");
        assert_last(&context, "Current request:", NEW, &[
            "Review the plan.", "The plan is sound.", "Journal context", OLD_ANSWER, "Answer this now.",
        ]);
    }
    Ok(())
}
