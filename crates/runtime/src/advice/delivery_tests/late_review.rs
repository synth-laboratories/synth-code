//! A review that already runs when a newer result of its comparison arrives (film LR-01).
//! Its answer is kept. The person, Core and the journal learn that it is about an earlier result.
use super::*;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch};
use serde_json::Value;

const ADVISOR: &str = "advisor";

fn event(db: &Connection, seq: i64) -> Result<Value> {
    let raw: String =
        db.query_row("SELECT payload FROM events WHERE run=? AND seq=?", params![RUN, seq], |row| row.get(0))?;
    Ok(serde_json::from_str(&raw)?)
}

/// The review of `grade` recommends something with one citation; the message and the review it wrote.
fn recommend(db: &mut Connection, grade: i64, evidence: i64) -> Result<(i64, Value, Value)> {
    let tx = db.transaction()?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "step.answered", evidence, json!({}))?;
    let turn = format!("wake-{grade}");
    let step = StepContext { run: RUN, turn: &turn, actor: ADVISOR, cause, identity: &turn, step: 1 };
    let arguments = json!({"outcome":"recommend","action":"Keep the old policy: 5 against 7.",
        "evidence":[{"source":"scores","seq":evidence,"record":"seed-4"}]})
    .to_string();
    let call = ToolCall { call_id: "review", name: "finish_review", arguments: &arguments };
    let done = crate::review_handoff::finish_review(&tx, &step, &call)?;
    ensure!(matches!(done, ToolDispatch::Completed { .. }), "refused: {done:?}");
    let message: i64 = tx.query_row(
        "SELECT max(seq) FROM events WHERE run=? AND kind='agent.message'", [RUN], |row| row.get(0))?;
    let review: i64 = tx.query_row(
        "SELECT max(seq) FROM events WHERE run=? AND kind='advisor.review.finished'", [RUN], |row| row.get(0))?;
    tx.commit()?;
    Ok((message, event(db, message)?, event(db, review)?))
}

fn evidence(db: &mut Connection) -> Result<i64> {
    let tx = db.transaction()?;
    let cause = latest(&tx)?;
    let seq = crate::journal::append_test_fact(&tx, RUN, "source.fact", cause,
        json!({"source":"scores","kind":"evaluation","payload":{"episodes":[{"trial":"seed-4","points":93}]}}))?;
    tx.commit()?;
    Ok(seq)
}

/// What Core's next turn reads of its mailbox.
fn core_mail(db: &mut Connection) -> Result<Value> {
    let tx = db.transaction()?;
    Ok(serde_json::to_value(crate::node_actor::NodeActor { run: RUN, id: "core" }.pending(&tx)?)?)
}

/// What a step of Core that already runs reads of it.
fn step_mail(db: &mut Connection) -> Result<String> {
    let tx = db.transaction()?;
    let key = crate::turn_steps::StepKey { run: RUN, turn: "core-turn", step: 1 };
    crate::step_inbox::drain(&tx, &key, "core")?;
    Ok(tx.query_row("SELECT content FROM turn_step_inbox WHERE run=?", [RUN], |row| row.get(0))?)
}

fn running_review(db: &mut Connection, candidate: &str) -> Result<i64> {
    let grade = paired_grade(db, candidate)?;
    tick(db)?;
    std::thread::sleep(WINDOW);
    ensure!(claim(db)? == Some(format!("wake-{grade}")), "the review of {grade} did not start");
    Ok(grade)
}

#[test]
fn a_review_that_a_newer_result_overtook_is_kept_and_says_so() -> Result<()> {
    if in_child("advice::delivery_tests::late_review::a_review_that_a_newer_result_overtook_is_kept_and_says_so")? {
        return Ok(());
    }
    let dir = dir("late-review")?;
    let mut db = started(&dir)?;
    let scores = evidence(&mut db)?;
    let first = running_review(&mut db, "c")?;
    // Another comparison is no newer result of this one.
    paired_grade(&mut db, "d")?;
    let second = paired_grade(&mut db, "c")?;
    let third = paired_grade(&mut db, "c")?;

    let (message, sent, review) = recommend(&mut db, first, scores)?;
    ensure!(sent["newer_result_seq"] == third, "the message does not name the newest result: {sent}");
    ensure!(review["newer_result_seq"] == third, "the review does not name the newest result: {review}");
    ensure!(review["review_id"] == format!("wake-{first}"), "the record keeps the id: {review}");
    ensure!(sent["summary"] == "Keep the old policy: 5 against 7. Evidence: scores seed-4", "{sent}");

    let mail = core_mail(&mut db)?;
    ensure!(mail[0]["event"] == message, "{mail}");
    ensure!(mail[0]["newer_result_seq"] == third, "Core is not told: {mail}");
    ensure!(mail[0]["about"].as_str().is_some_and(|about| about.starts_with("an earlier result")), "{mail}");
    ensure!(mail[0]["evidence"] == json!([{"source":"scores","seq":scores,"record":"seed-4"}]), "{mail}");
    ensure!(mail[0]["answer_with"] == "resolve_handoff", "Core is not told how to answer it: {mail}");
    let step = step_mail(&mut db)?;
    ensure!(step.contains("an earlier result") && step.contains(&format!("\"newer_result_seq\":{third}")), "{step}");

    // The replaced review names its reason and whose it was.
    let replaced: String = db.query_row(
        "SELECT payload FROM events WHERE run=?1 AND kind='advice.completed'
         AND json_extract(payload,'$.job')=?2",
        params![RUN, format!("wake-{second}")],
        |row| row.get(0),
    )?;
    let replaced: Value = serde_json::from_str(&replaced)?;
    ensure!(replaced["reason"] == "grade_superseded" && replaced["role"] == ADVICE_ROLE, "{replaced}");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn a_review_of_the_newest_result_carries_no_mark() -> Result<()> {
    if in_child("advice::delivery_tests::late_review::a_review_of_the_newest_result_carries_no_mark")? {
        return Ok(());
    }
    let dir = dir("current-review")?;
    let mut db = started(&dir)?;
    let scores = evidence(&mut db)?;
    paired_grade(&mut db, "c")?;
    let newest = running_review(&mut db, "c")?;
    paired_grade(&mut db, "d")?;
    let (_, sent, review) = recommend(&mut db, newest, scores)?;
    let mail = core_mail(&mut db)?;
    for (place, row) in [("message", &sent), ("review", &review), ("mail", &mail[0])] {
        ensure!(row.get("newer_result_seq").is_none(), "{place}: {row}");
        ensure!(row.get("about").is_none(), "{place}: {row}");
    }
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}
