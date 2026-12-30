//! A waiting message that the owner gives to Core now is read once: by the turn that runs, or by a later one.
//! On a real journal, through the queue, the steps, the settlement and the owner's commands.

use super::provider_pause::{answer, fail, fixture, next, resume, send, settled_step, started};
use super::request;
use crate::fault::FaultCode;
use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

const RUN: &str = "routing";

fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::given_input::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

/// Core answers "first", and "second" and "third" wait behind it. TAKES: its model reads additions.
fn busy(takes: bool) -> Result<Connection> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    send(&mut db, "first", "Compare the two policies.")?;
    assert_eq!(started(&mut db)?.0, "first");
    db.execute(
        "UPDATE events SET payload=json_set(payload,'$.capabilities.owner_steering',?2)
         WHERE run=?1 AND kind='turn.reserved'",
        params![RUN, takes.then_some(crate::step_steering::CAPABILITY)],
    )?;
    send(&mut db, "second", "Plot seed 5.")?;
    send(&mut db, "third", "Leave out seed 9.")?;
    Ok(db)
}

fn give(db: &mut Connection, id: &str) -> Result<Value> {
    request(db, json!({"op":"give_input","id":id}))
}

fn waits_in_order(db: &mut Connection, ids: &[&str]) -> Result<()> {
    let mut read = 0;
    for id in ids {
        let (turn, context) = started(db)?;
        assert_eq!(&turn, id);
        // The turn that takes it reads it, and the later ones have it in their history.
        read |= usize::from(*id == "third");
        assert_eq!(context.matches("Leave out seed 9.").count(), read, "{context}");
        answer(db, &turn, "Done.")?;
    }
    assert!(next(db)?.is_none(), "a message was read twice");
    Ok(())
}

#[test]
fn where_the_model_takes_no_addition_the_message_goes_first_and_once() -> Result<()> {
    if in_child("where_the_model_takes_no_addition_the_message_goes_first_and_once")? {
        return Ok(());
    }
    let mut db = busy(false)?;
    let given = give(&mut db, "third")?;
    assert_eq!((&given["status"], &given["stopping"]), (&json!("queued"), &json!("first")));
    // The answer was lost and the owner presses again: nothing more happens.
    assert!(give(&mut db, "third")?["stopping"].is_null());
    let stops: i64 = db.query_row("SELECT count(*) FROM events WHERE kind='turn.cancel_requested'", [], |row| row.get(0))?;
    assert_eq!(stops, 1);
    fail(&mut db, "first", FaultCode::ProviderUnavailable)?;
    waits_in_order(&mut db, &["third", "second"])?;
    // Core has it, so it is not given again.
    assert_eq!(give(&mut db, "third")?["status"], "admitted");
    assert!(next(&mut db)?.is_none());
    Ok(())
}

#[test]
fn with_no_turn_the_message_goes_first() -> Result<()> {
    if in_child("with_no_turn_the_message_goes_first")? {
        return Ok(());
    }
    let mut db = busy(false)?;
    answer(&mut db, "first", "The new one.")?;
    assert!(give(&mut db, "third")?["stopping"].is_null());
    waits_in_order(&mut db, &["third", "second"])
}

#[test]
fn only_a_message_of_the_owner_that_still_waits_is_given() -> Result<()> {
    if in_child("only_a_message_of_the_owner_that_still_waits_is_given")? {
        return Ok(());
    }
    let mut db = busy(false)?;
    request(&mut db, json!({"op":"withdraw_input","id":"third"}))?;
    assert!(give(&mut db, "third").is_err() && give(&mut db, "unknown").is_err());
    waits_nothing_stopped(&db)
}

/// The conversation that `context` carries, without its heading.
fn history(context: &str) -> Option<&str> {
    Some(context.split_once("Conversation so far (oldest first, inline):\n")?.1.split_once("\n\nJournal context")?.0)
}

#[test]
fn the_history_follows_the_order_in_which_turns_ran() -> Result<()> {
    if in_child("the_history_follows_the_order_in_which_turns_ran")? {
        return Ok(());
    }
    let mut db = busy(false)?;
    answer(&mut db, "first", "The new one.")?;
    give(&mut db, "third")?;
    let mut expected = "Owner: Compare the two policies.\nYou: The new one.".to_owned();
    for (id, asked) in [("third", "Leave out seed 9."), ("second", "Plot seed 5."), ("fourth", "Add a legend.")] {
        if id == "fourth" {
            send(&mut db, id, asked)?;
        }
        let (turn, context) = started(&mut db)?;
        assert_eq!((turn.as_str(), history(&context)), (id, Some(expected.as_str())), "{context}");
        assert!(context.ends_with(asked), "the newest message stands last: {context}");
        answer(&mut db, id, &format!("Did {id}."))?;
        expected.push_str(&format!("\nOwner: {asked}\nYou: Did {id}."));
    }
    // A fork takes the same conversation over.
    let into = "branch";
    crate::turn_conversation::forked::fork(&mut db, RUN, into)?;
    let mut said = db.prepare("SELECT json_extract(payload,'$.source_turn') FROM events
        WHERE run=? AND kind=? AND json_extract(payload,'$.speaker')='core' ORDER BY seq")?;
    let said: Vec<String> = said.query_map([into, crate::turn_conversation::forked::CARRIED], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(said, ["first", "third", "second", "fourth"]);
    Ok(())
}

/// The steps of a failed turn go to the turn that runs after it, also when that turn's message is the older one.
#[test]
fn an_older_message_reads_what_the_failed_turn_before_it_had_done() -> Result<()> {
    if in_child("an_older_message_reads_what_the_failed_turn_before_it_had_done")? {
        return Ok(());
    }
    let mut db = busy(false)?;
    answer(&mut db, "first", "The new one.")?;
    give(&mut db, "third")?;
    assert_eq!(started(&mut db)?.0, "third");
    settled_step(&db, "third")?;
    fail(&mut db, "third", FaultCode::AnswerLost)?;
    let (turn, context) = started(&mut db)?;
    assert_eq!(turn, "second");
    assert!(context.contains("Your last turns failed before you could answer."), "{context}");
    Ok(())
}

/// Synth Code 0.0.7 refuses an entry with a field that it does not know, and orders the queue by the row.
#[test]
fn a_message_put_first_is_stored_as_0_0_7_reads_it() -> Result<()> {
    if in_child("a_message_put_first_is_stored_as_0_0_7_reads_it")? {
        return Ok(());
    }
    let mut db = busy(false)?;
    send(&mut db, "fourth", "Add a legend.")?;
    give(&mut db, "third")?;
    let stored = |db: &Connection| -> Result<Vec<(String, String)>> {
        let mut rows = db.prepare("SELECT id,(SELECT group_concat(key) FROM json_each(entry)) FROM input_queue
                                   WHERE run=? AND status='queued' ORDER BY rowid")?;
        Ok(rows.query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?)))?.collect::<rusqlite::Result<_>>()?)
    };
    let known = "submission,outcome,steering,rejected_steer_turn".to_owned();
    let expected = ["third", "second", "fourth"].map(|id| (id.to_owned(), known.clone()));
    assert_eq!(stored(&db)?, expected);
    // A provider pause puts it back where it was.
    fail(&mut db, "first", FaultCode::ProviderUnavailable)?;
    assert_eq!(started(&mut db)?.0, "third");
    fail(&mut db, "third", FaultCode::Quota)?;
    assert_eq!(stored(&db)?, expected);
    resume(&mut db)?;
    let (again, context) = started(&mut db)?;
    assert!(context.ends_with("Leave out seed 9."), "{context}");
    answer(&mut db, &again, "Done.")?;
    for id in ["second", "fourth"] {
        assert_eq!(started(&mut db)?.0, id);
        answer(&mut db, id, "Done.")?;
    }
    assert!(next(&mut db)?.is_none());
    Ok(())
}

fn waits_nothing_stopped(db: &Connection) -> Result<()> {
    let stops: i64 = db.query_row("SELECT count(*) FROM events WHERE kind='turn.cancel_requested'", [], |row| row.get(0))?;
    assert_eq!(stops, 0, "a refused message stopped the turn");
    Ok(())
}

/// Only the public edition's Core reads additions at its next step.
#[cfg(feature = "public-edition")]
mod next_step {
    use super::*;
    use super::super::provider_pause::status;
    use crate::turn_steps::StepKey;
    use anyhow::Context;

    const PROVIDER: &str = "inkling-2-mini";

    /// The messages that the request of step STEP of the turn "first" adds.
    fn step(db: &mut Connection, step: u32) -> Result<Vec<(u32, String)>> {
        let tx = db.transaction()?;
        let key = StepKey { run: RUN, turn: "first", step };
        let reservation = tx.query_row("SELECT seq FROM jobs WHERE run=? AND id='first'", [RUN], |row| row.get(0))?;
        crate::step_steering::prepare(&tx, &key, reservation, PROVIDER)?;
        let added = crate::step_steering::journaled(&tx, &key)?;
        tx.commit()?;
        Ok(added)
    }

    fn answered(db: &mut Connection, operation: &str) -> Result<()> {
        let tx = db.transaction()?;
        let seq = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
        crate::turn_settlement::steering::acknowledge_step(&tx, RUN, "first", operation, seq)?;
        tx.commit()?;
        Ok(())
    }

    #[test]
    fn a_turn_that_ends_first_leaves_the_message_in_its_old_place() -> Result<()> {
        if in_child("next_step::a_turn_that_ends_first_leaves_the_message_in_its_old_place")? {
            return Ok(());
        }
        for stopped in [false, true] {
            let mut db = busy(true)?;
            let given = give(&mut db, "third")?;
            assert_eq!((&given["status"], &given["steering"]["turn"]), (&json!("queued"), &json!("first")));
            assert_eq!(give(&mut db, "third")?["seq"], given["seq"], "asked again, it is given once");
            assert!(next(&mut db)?.is_none());
            if stopped {
                request(&mut db, json!({"op":"cancel","id":"first"}))?;
                fail(&mut db, "first", FaultCode::ProviderUnavailable)?;
            } else {
                answer(&mut db, "first", "The new one.")?;
            }
            waits_in_order(&mut db, &["second", "third"])?;
        }
        Ok(())
    }

    #[test]
    fn the_next_step_reads_the_whole_message_once() -> Result<()> {
        if in_child("next_step::the_next_step_reads_the_whole_message_once")? {
            return Ok(());
        }
        let mut db = busy(true)?;
        // Longer than the 8,192 bytes of one inline message.
        let end = "the last line\n".repeat(500);
        let part = request(&mut db, json!({"op":"put_input_blob","text":end}))?;
        request(&mut db, json!({"op":"submit_input","id":"long","target":"core","expected_turn_id":null,
            "parts":[{"type":"text","text":"Read this:"},part,part]}))?;
        // What the owner typed into the turn before that goes first.
        request(&mut db, json!({"op":"steer","id":"first","operation":"typed","message":"Be brief."}))?;
        give(&mut db, "long")?;
        assert_eq!(step(&mut db, 1)?, [(1, "Be brief.".to_owned())]);
        answered(&mut db, "typed")?;
        let whole = (2, format!("Read this:\n{end}\n{end}"));
        assert_eq!(step(&mut db, 2)?.last(), Some(&whole));
        assert_eq!(step(&mut db, 2)?.last(), Some(&whole), "the same request sent again reads the same");
        assert!(request(&mut db, json!({"op":"withdraw_input","id":"long"})).is_err(), "Core may have it already");
        answered(&mut db, "input:long")?;
        assert_eq!(status(&mut db, "long")?, "steered");
        assert_eq!(step(&mut db, 3)?.len(), 2, "read twice");
        answer(&mut db, "first", "Done.")?;
        assert_eq!(status(&mut db, "long")?, "steered");
        waits_in_order(&mut db, &["second", "third"])
    }

    #[test]
    fn a_message_in_a_lost_request_is_not_given_again_and_a_pause_keeps_it() -> Result<()> {
        if in_child("next_step::a_message_in_a_lost_request_is_not_given_again_and_a_pause_keeps_it")? {
            return Ok(());
        }
        let mut db = busy(true)?;
        give(&mut db, "third")?;
        step(&mut db, 1)?;
        fail(&mut db, "first", FaultCode::ProviderUnavailable)?;
        assert_eq!(status(&mut db, "third")?, "quarantined");
        waits_in_order(&mut db, &["second"])?;

        let mut db = busy(true)?;
        give(&mut db, "third")?;
        step(&mut db, 1)?;
        fail(&mut db, "first", FaultCode::Quota)?;
        resume(&mut db)?;
        let (again, context) = next(&mut db)?.context("the turn goes on")?;
        assert_eq!(context.matches("Leave out seed 9.").count(), 1, "{context}");
        answer(&mut db, &again, "Done.")?;
        waits_in_order(&mut db, &["second"])
    }

    #[test]
    fn after_a_pause_the_new_turn_reads_the_given_message_whole() -> Result<()> {
        if in_child("next_step::after_a_pause_the_new_turn_reads_the_given_message_whole")? {
            return Ok(());
        }
        for read in [false, true] {
            let mut db = busy(true)?;
            let end = "the last line\n".repeat(500);
            let part = request(&mut db, json!({"op":"put_input_blob","text":end}))?;
            request(&mut db, json!({"op":"submit_input","id":"long","target":"core","expected_turn_id":null,
                "parts":[{"type":"text","text":"Read this:"},part,part]}))?;
            give(&mut db, "long")?;
            step(&mut db, 1)?;
            if read {
                answered(&mut db, "input:long")?;
            }
            fail(&mut db, "first", FaultCode::Quota)?;
            resume(&mut db)?;
            let (_, context) = next(&mut db)?.context("the turn goes on")?;
            let whole = serde_json::to_string(&format!("Read this:\n{end}\n{end}"))?;
            assert_eq!((context.matches(&whole).count(), context.contains("[truncated")), (1, false), "read: {read}");
        }
        Ok(())
    }
}
