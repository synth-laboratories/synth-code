//! A Manager request queued to Core reaches Core exactly once: the open turn at its next step,
//! else one new Core turn whose `turn.reserved` consumes it (run `code-qfn32`, message seq 49).
use super::core_job_failure::{
    PROVIDER, RUN, bind, claim, finish_core_turn, notices, queued_core, request_core_step, settle,
};
use super::{initialize, request, reserve_provider_turn};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;

const WORKSPACE: &str = "/owner/workspace";

/// A run with the shipped side agents seeded and their wakes armed (Manager included).
fn managed() -> Result<Connection> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual","subagents":"on"}}),
    )?;
    db.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?1)", [WORKSPACE])?;
    crate::wakes::policy::seed(&db, RUN)?;
    let tx = db.transaction()?;
    crate::wakes::tick(&tx, 1)?;
    tx.commit()?;
    reserve_provider_turn(&mut db, "core-turn", "core", PROVIDER)?;
    Ok(db)
}

fn manager_queue(db: &mut Connection, text: &str) -> Result<i64> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    let receipt = crate::messaging::queue_to(&tx, RUN, "manager", cause, "manager-review", "core", text)?;
    tx.commit()?;
    let message: i64 = db.query_row(
        "SELECT max(seq) FROM events WHERE run=? AND kind='agent.message'", [RUN], |row| row.get(0),
    )?;
    drop(receipt);
    Ok(message)
}

fn manager_wakes(db: &Connection) -> Result<i64> {
    Ok(db.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='wake.fired'
           AND json_extract(payload,'$.role')='core' AND json_extract(payload,'$.key')='message:manager'",
        [RUN],
        |row| row.get(0),
    )?)
}

fn consumed(db: &Connection, message: i64) -> Result<Option<i64>> {
    Ok(db.query_row(
        "SELECT consumed FROM inbox WHERE run=? AND seq=? AND recipient='core'",
        rusqlite::params![RUN, message],
        |row| row.get(0),
    )?)
}

fn reran_with_provider(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::core_manager_wake::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        // Other tests move this process into folders that they remove afterwards.
        .current_dir(std::env::temp_dir())
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

#[test]
fn manager_request_after_cores_last_step_starts_one_core_turn_that_reserves_it() -> Result<()> {
    if reran_with_provider("manager_request_after_cores_last_step_starts_one_core_turn_that_reserves_it")? {
        return Ok(());
    }
    let mut db = managed()?;
    request_core_step(&mut db, 1)?;
    let message = manager_queue(&mut db, "The regional DAG job failed with exit 3; repair or ask the owner.")?;
    assert_eq!(claim(&mut db)?, None, "a busy Core keeps the request queued");
    finish_core_turn(&mut db)?;
    assert_eq!(queued_core(&db)?.len(), 1);
    let (turn, role) = claim(&mut db)?.context("Core's turn for the Manager request")?;
    assert_eq!(role, "core");
    assert!(crate::wakes::core_manager::limits_reach(&db, RUN, &turn)?);
    assert!(!crate::wakes::core_manager::limits_reach(&db, RUN, "core-turn")?, "the owner's turn keeps its reach");
    let reserved: i64 = db.query_row(
        "SELECT e.seq FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
         WHERE e.run=? AND e.kind='turn.reserved' AND m.turn=?",
        [RUN, turn.as_str()],
        |row| row.get(0),
    )?;
    // The verifier's delivery predicate: the inbox row is consumed at that turn's reservation.
    assert_eq!(consumed(&db, message)?, Some(reserved));
    assert!(reserved > message);
    assert_eq!(manager_wakes(&db)?, 1);
    // Only the owner's steer lifts the limit: a second Manager request during the turn does not.
    manager_queue(&mut db, "Still failing.")?;
    assert!(crate::wakes::core_manager::limits_reach(&db, RUN, &turn)?);
    Ok(())
}

#[test]
fn manager_request_during_an_open_turn_reaches_its_next_step_and_starts_no_second_turn() -> Result<()> {
    if reran_with_provider("manager_request_during_an_open_turn_reaches_its_next_step_and_starts_no_second_turn")? {
        return Ok(());
    }
    let mut db = managed()?;
    request_core_step(&mut db, 1)?;
    let message = manager_queue(&mut db, "The job failed; check the input.")?;
    let step = request_core_step(&mut db, 2)?;
    assert_eq!(consumed(&db, message)?, Some(step));
    assert!(queued_core(&db)?.is_empty(), "the step that read the request retired the wake");
    // Replay determinism: retiring again for the same step changes nothing.
    let tx = db.transaction()?;
    crate::wakes::core_manager::retire_seen(&tx, RUN, "core", step)?;
    tx.commit()?;
    finish_core_turn(&mut db)?;
    assert_eq!(claim(&mut db)?, None);
    assert_eq!(manager_wakes(&db)?, 1);
    Ok(())
}

#[test]
fn two_manager_requests_before_cores_turn_start_one_turn() -> Result<()> {
    if reran_with_provider("two_manager_requests_before_cores_turn_start_one_turn")? {
        return Ok(());
    }
    let mut db = managed()?;
    finish_core_turn(&mut db)?;
    let first = manager_queue(&mut db, "First failure.")?;
    let second = manager_queue(&mut db, "Second failure.")?;
    assert_eq!(queued_core(&db)?.len(), 1, "the newer wake supersedes the queued one");
    let (_, role) = claim(&mut db)?.context("one Core turn")?;
    assert_eq!(role, "core");
    assert!(consumed(&db, first)?.is_some() && consumed(&db, second)?.is_some());
    assert_eq!(claim(&mut db)?, None);
    Ok(())
}

#[test]
fn advisor_advice_to_an_idle_core_starts_no_turn() -> Result<()> {
    let mut db = managed()?;
    finish_core_turn(&mut db)?;
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    crate::messaging::advice(&tx, RUN, cause, "Consider a smaller sample.")?;
    tx.commit()?;
    let delivered: i64 = db.query_row(
        "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL", [RUN], |row| row.get(0),
    )?;
    assert_eq!(delivered, 1, "the advice waits in Core's inbox");
    assert!(queued_core(&db)?.is_empty());
    assert_eq!(manager_wakes(&db)?, 0);
    Ok(())
}

#[test]
fn manager_request_waits_out_an_approval_hold_and_a_provider_pause() -> Result<()> {
    if reran_with_provider("manager_request_waits_out_an_approval_hold_and_a_provider_pause")? {
        return Ok(());
    }
    let mut db = managed()?;
    db.execute("UPDATE jobs SET phase='awaiting_approval' WHERE run=? AND id='core-turn'", [RUN])?;
    manager_queue(&mut db, "The job failed.")?;
    assert_eq!(claim(&mut db)?, None, "a turn held on an approval keeps the request queued");
    db.execute("UPDATE jobs SET phase='running' WHERE run=? AND id='core-turn'", [RUN])?;
    finish_core_turn(&mut db)?;
    db.execute("INSERT INTO provider_pauses VALUES(?1,?2,1)", [RUN, PROVIDER])?;
    assert_eq!(claim(&mut db)?, None, "a paused provider starts no Core turn");
    assert_eq!(queued_core(&db)?.len(), 1);
    db.execute("DELETE FROM provider_pauses WHERE run=?1", [RUN])?;
    let (_, role) = claim(&mut db)?.context("Core's turn after resume")?;
    assert_eq!(role, "core");
    Ok(())
}

#[test]
fn core_job_failure_with_manager_armed_leaves_core_to_the_manager() -> Result<()> {
    let mut db = managed()?;
    let tx = db.transaction()?;
    assert!(crate::wakes::core_job_failure::manager_armed(&tx, RUN)?, "the shipped Manager arms signal:job.failed");
    drop(tx);
    let job = bind(&mut db, "temper-dag-east", 0x7a)?;
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    assert!(notices(&db)?.is_empty(), "no direct runtime notice to Core");
    let direct: i64 = db.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='wake.fired'
           AND json_extract(payload,'$.role')='core' AND json_extract(payload,'$.key')='signal:job.failed'",
        [RUN],
        |row| row.get(0),
    )?;
    assert_eq!(direct, 0);
    assert!(queued_core(&db)?.is_empty());
    Ok(())
}

#[test]
fn a_manager_request_whose_turn_met_a_pause_is_read_again_after_the_resume() -> Result<()> {
    if reran_with_provider("a_manager_request_whose_turn_met_a_pause_is_read_again_after_the_resume")? {
        return Ok(());
    }
    let mut db = managed()?;
    finish_core_turn(&mut db)?;
    let message = manager_queue(&mut db, "The regional DAG job failed with exit 3; repair or ask the owner.")?;
    let (first, _) = claim(&mut db)?.context("Core's turn for the Manager request")?;
    assert!(consumed(&db, message)?.is_some());
    super::provider_pause::fail(&mut db, &first, crate::fault::FaultCode::Quota)?;
    assert_eq!(consumed(&db, message)?, None, "nobody has answered the request");
    super::provider_pause::resume(&mut db)?;
    let (second, role) = claim(&mut db)?.context("the request was lost")?;
    assert_eq!(role, "core");
    assert!(second != first && consumed(&db, message)?.is_some(), "{second}");
    assert!(crate::wakes::core_manager::limits_reach(&db, RUN, &second)?, "a second try stays limited");
    Ok(())
}
