//! A message that met a provider pause is answered after the resume: once, in its place, and only if the
//! owner still wants it. On a real journal, through the queue, the settlement and the owner's commands.

use super::shared_conversation::{self, view};
use super::{initialize, request};
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
use crate::worker::AdapterOutcome;
use anyhow::{Context, Result};
use rusqlite::{Connection, params};
use serde_json::{Value, json};

const RUN: &str = "routing";
const PROVIDER: &str = "inkling-2-mini";
const FIRST: &str = "Compare the new policy with the old one on seed 4.";
const SECOND: &str = "Now run seeds 5 to 9.";

fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::provider_pause::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

pub(super) fn fixture(db: Connection) -> Result<Connection> {
    let mut db = initialize(db)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual","advisor":false}}))?;
    Ok(db)
}

pub(super) fn send(db: &mut Connection, id: &str, text: &str) -> Result<Value> {
    request(db, json!({"op":"submit_input","id":id,"target":"core",
        "parts":[{"type":"text","text":text}],"expected_turn_id":null}))
}

/// The turn that the runtime starts now, and the context it is sent with.
pub(super) fn next(db: &mut Connection) -> Result<Option<(String, String)>> {
    match crate::input_queue::claim(db)? {
        Some(crate::advice::jobs::Claim::Dispatch { id, work, .. }) => Ok(Some((id, work.context().to_owned()))),
        Some(_) => anyhow::bail!("expected a dispatched claim or none"),
        None => Ok(None),
    }
}

pub(super) fn started(db: &mut Connection) -> Result<(String, String)> {
    next(db)?.context("a message waits, and no turn took it")
}

pub(super) fn fail(db: &mut Connection, turn: &str, code: FaultCode) -> Result<()> {
    let fault = EngineFault::new(PROVIDER, Stage::Provider, code, "scripted", FaultIds::turn(RUN, turn));
    crate::turn_settlement::finish(db, RUN, turn, AdapterOutcome::failure(fault))?;
    Ok(())
}

pub(super) fn answer(db: &mut Connection, turn: &str, text: &str) -> Result<()> {
    let receipt = serde_json::from_value(json!({
        "provider":PROVIDER,"thread":"thread","turn":format!("provider-{turn}"),
        "messages":[{"message_id":format!("reply-{turn}"),"index":0,"phase":"final","text":text,"stream_final":true}]
    }))?;
    crate::turn_settlement::finish(db, RUN, turn, AdapterOutcome::Complete(receipt))?;
    Ok(())
}

pub(super) fn resume(db: &mut Connection) -> Result<()> {
    let reply = request(db, json!({"op":"resume_provider","provider":PROVIDER}))?;
    assert_eq!(reply, json!({"paused":false,"provider":PROVIDER}));
    Ok(())
}

pub(super) fn status(db: &mut Connection, id: &str) -> Result<String> {
    let read = request(db, json!({"op":"get_input","id":id}))?;
    Ok(read["status"].as_str().context("input status")?.to_owned())
}

/// One finished step of `turn`, with its result.
pub(super) fn settled_step(db: &Connection, turn: &str) -> Result<()> {
    db.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
         VALUES(?,?,0,'d','k','closed',1)",
        params![RUN, turn],
    )?;
    db.execute(
        r#"INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,output)
           VALUES(?,?,0,0,'c1','read_file','{"path":"seed4.csv"}','settled','{"status":"complete","output":"0.71"}')"#,
        params![RUN, turn],
    )?;
    Ok(())
}

/// Every Core turn of the run, in the order in which it started.
pub(super) fn turns(db: &Connection) -> Result<Vec<String>> {
    Ok(db
        .prepare("SELECT id FROM turns WHERE run=? AND role='core' ORDER BY rowid")?
        .query_map([RUN], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

#[test]
fn messages_that_met_a_pause_are_answered_once_and_in_order() -> Result<()> {
    if in_child("messages_that_met_a_pause_are_answered_once_and_in_order")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    send(&mut db, "first", FIRST)?;
    let (turn, _) = started(&mut db)?;
    assert_eq!(turn, "first");
    // The second one was typed while the first ran: its place is behind it, also after the pause.
    send(&mut db, "second", SECOND)?;
    fail(&mut db, "first", FaultCode::Quota)?;
    assert_eq!((status(&mut db, "first")?, status(&mut db, "second")?), ("queued".into(), "queued".into()));
    let (kind, cause, bound): (String, String, String) = db.query_row(
        "SELECT e.kind,was.kind,m.turn FROM events e JOIN events was ON was.run=e.run AND was.seq=e.cause
         JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq WHERE e.run=? ORDER BY e.seq DESC LIMIT 1",
        [RUN],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    assert_eq!((&*kind, &*cause, &*bound), ("input.queued", "input.admitted", "first"));
    // Whoever waits for the result reads why there is none yet.
    let waiting = request(&mut db, json!({"op":"get_input_result","id":"first"}))?;
    assert_eq!((&waiting["input"]["status"], &waiting["result"]["reason"]), (&json!("queued"), &json!("quota")));
    assert!(next(&mut db)?.is_none(), "nothing goes to a provider that is paused");

    resume(&mut db)?;
    let (again, context) = started(&mut db)?;
    assert!(again.starts_with(crate::input_queue::pause::AGAIN_PREFIX), "{again}");
    assert!(context.ends_with(&format!("):\n{FIRST}")), "the owner's request: {context}");
    assert_eq!(context.matches(FIRST).count(), 1, "{context}");
    assert!(!context.contains("You began this request before"), "nothing had been done: {context}");
    assert!(request(&mut db, json!({"op":"get_input_result","id":"first"}))?["result"].is_null());
    assert!(next(&mut db)?.is_none(), "one Core turn at a time");
    // A second resume, and the same message sent again by a client that reconnected, change nothing.
    resume(&mut db)?;
    assert_eq!(send(&mut db, "first", FIRST)?["turn"], json!(again));
    assert!(next(&mut db)?.is_none());
    answer(&mut db, &again, "The new policy is better.")?;

    let (second, context) = started(&mut db)?;
    assert_eq!(second, "second");
    assert!(context.contains(&format!("Owner: {FIRST}\nYou: The new policy is better.\n")), "{context}");
    assert_eq!(context.matches(FIRST).count(), 1, "one request, one exchange: {context}");
    answer(&mut db, "second", "Seeds 5 to 9 are done.")?;
    resume(&mut db)?;
    assert!(next(&mut db)?.is_none());
    assert_eq!(turns(&db)?, ["first", &again, "second"]);
    Ok(())
}

#[test]
fn a_resume_that_meets_the_same_pause_leaves_the_message_waiting() -> Result<()> {
    if in_child("a_resume_that_meets_the_same_pause_leaves_the_message_waiting")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    send(&mut db, "first", FIRST)?;
    started(&mut db)?;
    fail(&mut db, "first", FaultCode::Quota)?;
    resume(&mut db)?;
    let (again, _) = started(&mut db)?;
    fail(&mut db, &again, FaultCode::UsageLimitExceeded)?;
    assert_eq!(status(&mut db, "first")?, "queued");
    assert!(next(&mut db)?.is_none(), "the provider is paused again");
    resume(&mut db)?;
    let (third, context) = started(&mut db)?;
    assert_ne!(third, again);
    assert_eq!(context.matches(FIRST).count(), 1, "{context}");
    answer(&mut db, &third, "Better.")?;
    resume(&mut db)?;
    assert!(next(&mut db)?.is_none());
    assert_eq!(turns(&db)?, ["first", &again, &third]);
    Ok(())
}

#[test]
fn a_restart_between_pause_and_resume_neither_loses_nor_repeats_the_message() -> Result<()> {
    if in_child("a_restart_between_pause_and_resume_neither_loses_nor_repeats_the_message")? {
        return Ok(());
    }
    let path = std::env::temp_dir().join(format!("sc-provider-pause-{}.sqlite", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let mut db = fixture(Connection::open(&path)?)?;
    send(&mut db, "first", FIRST)?;
    started(&mut db)?;
    fail(&mut db, "first", FaultCode::Quota)?;
    drop(db);

    let mut db = initialize(Connection::open(&path)?)?;
    crate::turn_settlement::recover(&mut db)?;
    assert!(next(&mut db)?.is_none(), "the pause outlives the runtime");
    resume(&mut db)?;
    let (again, _) = started(&mut db)?;
    answer(&mut db, &again, "Better.")?;
    drop(db);

    let mut db = initialize(Connection::open(&path)?)?;
    crate::turn_settlement::recover(&mut db)?;
    resume(&mut db)?;
    assert!(next(&mut db)?.is_none());
    assert_eq!(turns(&db)?, ["first", &again]);
    drop(db);
    std::fs::remove_file(&path)?;
    Ok(())
}

#[test]
fn a_message_that_the_owner_took_back_is_not_sent() -> Result<()> {
    if in_child("a_message_that_the_owner_took_back_is_not_sent")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    send(&mut db, "first", FIRST)?;
    started(&mut db)?;
    fail(&mut db, "first", FaultCode::Quota)?;
    send(&mut db, "second", SECOND)?;
    assert_eq!(request(&mut db, json!({"op":"withdraw_input","id":"first"}))?["status"], json!("withdrawn"));
    resume(&mut db)?;
    assert_eq!(started(&mut db)?.0, "second");
    answer(&mut db, "second", "Done.")?;
    assert!(next(&mut db)?.is_none());
    assert_eq!(turns(&db)?, ["first", "second"]);
    Ok(())
}

#[test]
fn only_a_pause_puts_a_message_back() -> Result<()> {
    if in_child("only_a_pause_puts_a_message_back")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    send(&mut db, "limited", FIRST)?;
    started(&mut db)?;
    fail(&mut db, "limited", FaultCode::RateLimitExceeded)?;
    assert_eq!(status(&mut db, "limited")?, "admitted");
    assert!(next(&mut db)?.is_none(), "an ordinary failure ends the turn");

    // The owner stopped the turn, and then the provider refused it.
    send(&mut db, "stopped", SECOND)?;
    started(&mut db)?;
    request(&mut db, json!({"op":"cancel","id":"stopped"}))?;
    fail(&mut db, "stopped", FaultCode::Quota)?;
    assert_eq!(status(&mut db, "stopped")?, "admitted");
    assert!(next(&mut db)?.is_none(), "a stopped turn does not come back");

    // The number of a new turn cannot be taken by a message.
    let refused = send(&mut db, "again-7", FIRST).err().context("a reserved id was accepted")?;
    assert!(refused.to_string().contains("reserved_turn_identity"), "{refused}");
    Ok(())
}

#[test]
fn a_message_lost_by_an_older_runtime_stays_as_it_was() -> Result<()> {
    if in_child("a_message_lost_by_an_older_runtime_stays_as_it_was")? {
        return Ok(());
    }
    let path = std::env::temp_dir().join(format!("sc-provider-pause-old-{}.sqlite", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let mut db = fixture(Connection::open(&path)?)?;
    send(&mut db, "first", FIRST)?;
    started(&mut db)?;
    let admitted: (String, i64) = db.query_row(
        "SELECT entry,status_seq FROM input_queue WHERE run=? AND id='first'", [RUN],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    fail(&mut db, "first", FaultCode::Quota)?;
    // As 0.0.6 left it: the turn failed, the provider paused, and the input stayed admitted.
    db.execute(
        "UPDATE input_queue SET entry=?,status_seq=? WHERE run=? AND id='first'",
        params![admitted.0, admitted.1, RUN],
    )?;
    drop(db);

    let mut db = initialize(Connection::open(&path)?)?;
    crate::turn_settlement::recover(&mut db)?;
    resume(&mut db)?;
    assert!(next(&mut db)?.is_none());
    assert_eq!((status(&mut db, "first")?, turns(&db)?), ("admitted".into(), vec!["first".to_owned()]));
    drop(db);
    std::fs::remove_file(&path)?;
    Ok(())
}

#[test]
fn a_request_taken_again_carries_what_was_done_and_what_the_owner_added() -> Result<()> {
    if in_child("a_request_taken_again_carries_what_was_done_and_what_the_owner_added")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    send(&mut db, "first", FIRST)?;
    started(&mut db)?;
    shared_conversation::used_a_tool(&mut db, "first")?;
    db.execute(
        "INSERT INTO steering(run,id,operation,message,seq,phase) VALUES(?1,'first','add','Use the test split.',1,?2)",
        params![RUN, crate::turn_settlement::SteeringPhase::Delivered.as_str()],
    )?;
    fail(&mut db, "first", FaultCode::Quota)?;
    resume(&mut db)?;
    let (again, context) = started(&mut db)?;
    let line = context
        .lines()
        .find(|line| line.starts_with("You began this request before"))
        .with_context(|| format!("no word about the earlier turn: {context}"))?;
    let begun: Value = serde_json::from_str(&line[line.find('{').context("the note is not data")?..])?;
    assert_eq!(begun, json!({"steps":[{"tool":"read","outcome":"completed"}],"owner_added":["Use the test split."]}));
    answer(&mut db, &again, "Better.")?;
    Ok(())
}

#[test]
fn a_request_that_waited_out_a_pause_is_one_exchange_for_every_agent() -> Result<()> {
    if in_child("a_request_that_waited_out_a_pause_is_one_exchange_for_every_agent")? {
        return Ok(());
    }
    let mut db = shared_conversation::fixture()?;
    let review = "Review the comparison.";
    for (id, target, text, reply) in [("ask", "core", FIRST, "Better."), ("review", "side", review, "Too few seeds.")] {
        request(&mut db, json!({"op":"submit_input","id":id,"target":target,
            "parts":[{"type":"text","text":text}],"expected_turn_id":null}))?;
        assert_eq!(started(&mut db)?.0, id);
        fail(&mut db, id, FaultCode::Quota)?;
        resume(&mut db)?;
        let (again, context) = started(&mut db)?;
        if target == "side" {
            let shown = view(&context, "The owner's conversation with Core")?;
            assert_eq!(shown["exchanges"].as_array().map(Vec::len), Some(1), "{shown}");
            assert_eq!(shown["exchanges"][0]["answer"], json!({"status":"given","text":"Better."}));
        }
        answer(&mut db, &again, reply)?;
    }
    send(&mut db, "next", "Go on.")?;
    let (_, context) = started(&mut db)?;
    assert_eq!(context.matches(FIRST).count(), 1, "{context}");
    let shown = view(&context, "What the owner asked side agents directly")?;
    assert_eq!(shown["exchanges"].as_array().map(Vec::len), Some(1), "{shown}");
    assert_eq!(shown["exchanges"][0]["answer"], json!({"status":"given","text":"Too few seeds."}));
    Ok(())
}

/// The next turn's work as the provider's worker receives it.
fn dispatched(db: &mut Connection) -> Result<Value> {
    match crate::input_queue::claim(db)? {
        Some(crate::advice::jobs::Claim::Dispatch { work, .. }) => Ok(serde_json::to_value(&work)?),
        _ => anyhow::bail!("a message waits, and no turn took it"),
    }
}

#[test]
fn a_waiting_message_goes_to_another_provider_only_when_the_owner_chooses_it() -> Result<()> {
    if in_child("a_waiting_message_goes_to_another_provider_only_when_the_owner_chooses_it")? {
        return Ok(());
    }
    let path = std::env::temp_dir().join(format!("sc-provider-pause-choice-{}.sqlite", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let mut db = fixture(Connection::open(&path)?)?;
    send(&mut db, "first", FIRST)?;
    assert_eq!(dispatched(&mut db)?["provider"], json!(PROVIDER));
    fail(&mut db, "first", FaultCode::Quota)?;
    // By itself nothing leaves the paused provider, also not after a restart.
    assert!(next(&mut db)?.is_none());
    drop(db);
    let mut db = initialize(Connection::open(&path)?)?;
    crate::turn_settlement::recover(&mut db)?;
    assert!(next(&mut db)?.is_none(), "a restart chose another provider");

    // The owner's choice is enough: no resume of the old provider is needed.
    let chosen = "chatgpt-subscription";
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":chosen,"side":PROVIDER,"wake":"manual","advisor":false}}))?;
    let work = dispatched(&mut db)?;
    assert_eq!((&work["provider"], &work["model"]), (&json!(chosen), &json!("gpt-6.3-astra")));
    let context = work["context"].as_str().context("turn context")?;
    assert_eq!(context.matches(FIRST).count(), 1, "{context}");
    assert!(!context.contains(PROVIDER), "the old model is still named: {context}");
    let paused: Vec<String> = db.prepare("SELECT provider FROM provider_pauses WHERE run=?")?
        .query_map([RUN], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
    assert_eq!(paused, [PROVIDER], "the old provider waits for its own resume");
    assert!(next(&mut db)?.is_none(), "the message was sent twice");
    drop(db);
    std::fs::remove_file(&path)?;
    Ok(())
}

#[test]
fn another_model_of_the_paused_provider_takes_the_message_after_the_resume() -> Result<()> {
    if in_child("another_model_of_the_paused_provider_takes_the_message_after_the_resume")? {
        return Ok(());
    }
    let provider = "chatgpt-subscription";
    let choose = |model: &str| json!({"op":"set_model","role":"core","provider":provider,"model":model});
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":provider,"side":provider,"wake":"manual","advisor":false}}))?;
    request(&mut db, choose("gpt-5.4"))?;
    send(&mut db, "first", FIRST)?;
    assert_eq!(dispatched(&mut db)?["model"], json!("gpt-5.4"));
    fail(&mut db, "first", FaultCode::Quota)?;
    request(&mut db, choose("gpt-6-luna"))?;
    assert!(next(&mut db)?.is_none(), "the pause is the provider's, not the model's");
    request(&mut db, json!({"op":"resume_provider","provider":provider}))?;
    let work = dispatched(&mut db)?;
    assert_eq!((&work["provider"], &work["model"]), (&json!(provider), &json!("gpt-6-luna")));
    assert!(!work["context"].as_str().context("turn context")?.contains("gpt-5.4"), "{work}");
    Ok(())
}

/// A lost answer is asked again by the owner alone, and what the turn had done is not lost with it.
#[test]
fn a_message_after_a_lost_answer_carries_the_steps_and_their_results() -> Result<()> {
    if in_child("a_message_after_a_lost_answer_carries_the_steps_and_their_results")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    send(&mut db, "first", FIRST)?;
    started(&mut db)?;
    settled_step(&db, "first")?;
    fail(&mut db, "first", FaultCode::AnswerLost)?;
    assert!(next(&mut db)?.is_none(), "the service may have charged for it: nothing asks again by itself");

    send(&mut db, "second", FIRST)?;
    let (_, context) = started(&mut db)?;
    let line = context
        .lines()
        .find(|line| line.starts_with("Your last turns failed"))
        .with_context(|| format!("no word about the failed turn: {context}"))?;
    let done: Value = serde_json::from_str(&line[line.find('[').context("the note is not data")?..])?;
    assert_eq!(done, json!([{"why":"Answer lost","steps":[{"tool":"read_file",
        "arguments":"{\"path\":\"seed4.csv\"}","result":"{\"status\":\"complete\",\"output\":\"0.71\"}"}]}]));
    answer(&mut db, "second", "Better.")?;

    send(&mut db, "third", SECOND)?;
    let (_, context) = started(&mut db)?;
    assert!(!context.contains("Your last turns failed"), "answered since: {context}");
    Ok(())
}
