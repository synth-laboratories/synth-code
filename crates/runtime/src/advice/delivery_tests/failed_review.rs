//! A review that a grade started and that failed. Core learns once that it was not given, and why.
//! Nothing is sent and nobody is woken for it.
use super::*;
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
use crate::worker::AdapterOutcome;
use serde_json::Value;

const PROVIDER: &str = "inkling-2-mini";
const VIEW: &str = "Reviews of new results that were not given";

/// The person's words to Core; the context that the turn is dispatched with.
fn ask_core(db: &mut Connection, id: &str) -> Result<String> {
    command(db, json!({"op":"submit_input","id":id,"target":"core",
        "parts":[{"type":"text","text":"Go on."}],"expected_turn_id":null}))?;
    let Some(Claim::Dispatch { id: claimed, work, .. }) = crate::input_queue::claim(db)? else {
        anyhow::bail!("{id} did not dispatch");
    };
    ensure!(claimed == id, "{claimed} came before {id}");
    Ok(work.context().to_owned())
}

fn say(db: &mut Connection, id: &str, text: &str) -> Result<()> {
    let receipt = serde_json::from_value(json!({
        "provider":PROVIDER,"thread":"thread","turn":format!("provider-{id}"),
        "messages":[{"message_id":format!("reply-{id}"),"index":0,"phase":"final","text":text,"stream_final":true}]
    }))?;
    crate::turn_settlement::finish(db, RUN, id, AdapterOutcome::Complete(receipt))?;
    Ok(())
}

fn fail(db: &mut Connection, id: &str, code: FaultCode) -> Result<()> {
    let fault = EngineFault::new(PROVIDER, Stage::Provider, code, "worker_execution_uncertain", FaultIds::turn(RUN, id));
    crate::turn_settlement::finish(db, RUN, id, AdapterOutcome::failure(fault))?;
    Ok(())
}

/// The review of a new grade of `candidate`, already running.
fn review(db: &mut Connection, candidate: &str) -> Result<String> {
    let grade = paired_grade(db, candidate)?;
    tick(db)?;
    std::thread::sleep(WINDOW);
    let id = format!("wake-{grade}");
    ensure!(claim(db)? == Some(id.clone()), "the review of {grade} did not start");
    Ok(id)
}

/// The failed reviews that a turn of Core reads, as data.
fn told(context: &str) -> Result<Option<Value>> {
    let Some(line) = context.lines().find(|line| line.starts_with(VIEW)) else { return Ok(None) };
    let start = line.find('{').context("the view is not data")?;
    Ok(Some(serde_json::from_str(&line[start..])?))
}

fn not_given(why: &str) -> Value {
    json!({"asked_by":"engine","agent":"advisor","answer":{"status":"not_given","why":why}})
}

#[test]
fn core_learns_once_that_a_review_of_a_grade_failed_and_is_not_woken_for_it() -> Result<()> {
    if in_child("advice::delivery_tests::failed_review::core_learns_once_that_a_review_of_a_grade_failed_and_is_not_woken_for_it")? {
        return Ok(());
    }
    let dir = dir("failed-review")?;
    let mut db = started(&dir)?;
    let lost = review(&mut db, "c")?;
    fail(&mut db, &lost, FaultCode::AnswerLost)?;

    // The failure alone starts no turn and sends no message.
    tick(&mut db)?;
    ensure!(claim(&mut db)?.is_none(), "the failed review started a turn");
    ensure!(crate::composition::claim(&mut db)?.is_none(), "the failed review woke Core");
    ensure!(count(&db, "SELECT count(*) FROM turns WHERE run=? AND role='core'")? == 0);
    ensure!(count(&db, "SELECT count(*) FROM inbox WHERE run=?")? == 0);

    // An edit that Core finishes in between does not carry the news, so it does not count either.
    let tx = db.transaction()?;
    let edit = crate::journal::append_test_fact(&tx, RUN, crate::file_edit_facts::PROPOSED, latest(&tx)?, json!({}))?;
    tx.execute("INSERT INTO turns VALUES(?,'edit','core',?,'{}')", params![RUN, edit])?;
    tx.execute("INSERT INTO jobs VALUES(?,'edit',?,'rev',?,'complete')", params![RUN, edit, PROVIDER])?;
    tx.commit()?;

    // The whole row: whose review, that it was not given, and the words the person read. No number.
    let first = told(&ask_core(&mut db, "core-1")?)?;
    ensure!(first == Some(json!({"exchanges":[not_given("The model service lost the answer")]})), "{first:?}");
    // That turn failed, so nobody can say that Core has read it.
    fail(&mut db, "core-1", FaultCode::AnswerLost)?;
    ensure!(told(&ask_core(&mut db, "core-2")?)? == first, "a turn that failed does not count");
    say(&mut db, "core-2", "The review was lost.")?;
    ensure!(told(&ask_core(&mut db, "core-3")?)?.is_none(), "Core was told twice");
    say(&mut db, "core-3", "Done.")?;
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn core_reads_of_failed_reviews_only_and_of_an_earlier_result_as_such() -> Result<()> {
    if in_child("advice::delivery_tests::failed_review::core_reads_of_failed_reviews_only_and_of_an_earlier_result_as_such")? {
        return Ok(());
    }
    let dir = dir("failed-review-kinds")?;
    let mut db = started(&dir)?;
    // The review of `c` ends without an outcome, and a newer result of `c` has arrived by then.
    let overtaken = review(&mut db, "c")?;
    let waiting = paired_grade(&mut db, "c")?;
    say(&mut db, &overtaken, "Looks fine.")?;
    // The next one replaces the one that waits, and the person stops it.
    let stopped = review(&mut db, "c")?;
    ensure!(stopped != format!("wake-{waiting}"));
    command(&mut db, json!({"op":"cancel","id":stopped}))?;
    fail(&mut db, &stopped, FaultCode::CancelRequested)?;
    let refused = review(&mut db, "d")?;
    fail(&mut db, &refused, FaultCode::SignedOut)?;

    let shown = told(&ask_core(&mut db, "core-1")?)?.context("Core is not told")?;
    let mut earlier = not_given("Review incomplete");
    earlier["about"] = json!("an earlier result; a newer one has arrived since the review of it was asked for");
    ensure!(shown == json!({"exchanges":[earlier, not_given("Sign in required")]}), "{shown}");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}
