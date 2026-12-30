//! A failed job launched during Core's work reaches Core exactly once: the open turn at its
//! next step (run `code-qfn4`), else one new Core turn (run `code-qfn32`); plus idle,
//! coalesced, replayed, timed-out, succeeded and provider-paused settlements.
use super::{initialize, request, reserve_provider_turn};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;
use sha2::{Digest, Sha256};

pub(super) const PROVIDER: &str = "inkling-2-mini";
pub(super) const RUN: &str = "routing";
const WORKSPACE: &str = "/owner/workspace";
const SETTLED_NS: u64 = 1_700_000_000_000_000_001;

/// A run with no side agents: no Manager is armed, so the runtime's direct notice is the path.
pub(super) fn fixture() -> Result<Connection> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual","advisor":false}}),
    )?;
    db.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?1)", [WORKSPACE])?;
    reserve_provider_turn(&mut db, "core-turn", "core", PROVIDER)?;
    Ok(db)
}

/// Bind `operation` the way the owner's launcher does; the job id.
pub(super) fn bind(db: &mut Connection, operation: &str, witness: u8) -> Result<String> {
    let job = crate::job_launch_custody::job_identity(RUN, WORKSPACE, operation)?;
    let mut command = json!({
        "op":"job.launch.bind", "job":job, "operation":operation, "workspace":WORKSPACE,
        "request_sha256":"b".repeat(64),
        "custody_sha256":format!("{:x}", Sha256::digest([witness; 32])),
    });
    if operation.starts_with("temper-dag") {
        command["node"] = json!({"node_id":"east_import","attempt":1});
    }
    request(db, command)?;
    Ok(job)
}

pub(super) fn settle(db: &mut Connection, job: &str, witness: u8, state: &str, exit_code: Option<i32>) -> Result<()> {
    request(db, json!({
        "op":"job.launch.settle", "job":job, "request_sha256":"b".repeat(64),
        "custody":format!("{witness:02x}").repeat(32),
        "terminal":{"state":state, "exit_code":exit_code, "settled_at_ns":SETTLED_NS},
    }))?;
    Ok(())
}

/// Core's still-queued inputs, as their entry text.
pub(super) fn queued_core(db: &Connection) -> Result<Vec<String>> {
    Ok(db
        .prepare("SELECT entry FROM input_queue WHERE run=? AND target='core' AND status='queued' ORDER BY rowid")?
        .query_map([RUN], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

/// Core's inbox failure notices: (message, consumed).
pub(super) fn notices(db: &Connection) -> Result<Vec<(String, Option<i64>)>> {
    Ok(db
        .prepare(
            "SELECT i.message,i.consumed FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
             WHERE i.run=? AND i.recipient='core' AND e.kind IN ('job.failed','job.launch.settled') ORDER BY i.seq",
        )?
        .query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?)
}

/// The open Core turn requests provider step `step` the way `step_loop` does: journal the
/// request, drain the inbox into it, consume, then retire what it delivered.
pub(super) fn request_core_step(db: &mut Connection, step: u32) -> Result<i64> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    let key = crate::turn_steps::StepKey { run: RUN, turn: "core-turn", step };
    let drained = crate::step_inbox::drain(&tx, &key, "core")?;
    let requested = crate::journal::append_test_fact(&tx, RUN, "step.requested", cause, json!({"step":step}))?;
    crate::step_inbox::consume(&tx, &key, "core", &drained, requested)?;
    crate::wakes::core_job_failure::retire_seen(&tx, RUN, "core", requested)?;
    crate::wakes::core_manager::retire_seen(&tx, RUN, "core", requested)?;
    tx.commit()?;
    Ok(requested)
}

pub(super) fn core_wakes(db: &Connection) -> Result<i64> {
    Ok(db.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='wake.fired'
           AND json_extract(payload,'$.role')='core' AND json_extract(payload,'$.key')='signal:job.failed'",
        [RUN],
        |row| row.get(0),
    )?)
}

pub(super) fn completed(text: &str) -> Result<crate::worker::AdapterOutcome> {
    Ok(crate::worker::AdapterOutcome::Complete(serde_json::from_value(json!({
        "provider":PROVIDER,"thread":"thread","turn":"provider-turn",
        "messages":[{"message_id":"reply","index":0,"phase":"final","text":text,"stream_final":true}]
    }))?))
}

pub(super) fn finish_core_turn(db: &mut Connection) -> Result<()> {
    crate::turn_settlement::finish(db, RUN, "core-turn", completed("Started the DAG.")?)?;
    Ok(())
}

/// The next claimed turn and its role, as the supervisor claims after a commit.
pub(super) fn claim(db: &mut Connection) -> Result<Option<(String, String)>> {
    match crate::input_queue::claim(db)? {
        Some(crate::advice::jobs::Claim::Dispatch { id, .. }) => {
            let role = db.query_row("SELECT role FROM turns WHERE run=? AND id=?", [RUN, id.as_str()], |r| r.get(0))?;
            Ok(Some((id, role)))
        }
        Some(_) => anyhow::bail!("expected a dispatched claim or none"),
        None => Ok(None),
    }
}

/// Claiming reserves a provider turn, which needs `SYNTH_CODE_PROVIDER_PYTHON`.
fn reran_with_provider(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::core_job_failure::{name}");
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
fn core_job_failure_mid_turn_queues_one_core_input_that_runs_after_turn_finished() -> Result<()> {
    if reran_with_provider("core_job_failure_mid_turn_queues_one_core_input_that_runs_after_turn_finished")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let job = bind(&mut db, "temper-dag-regional", 0x7a)?;
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    // Core is mid-turn: the wake waits for the turn boundary, no interruption.
    assert_eq!(claim(&mut db)?, None);
    finish_core_turn(&mut db)?;
    let queued = queued_core(&db)?;
    assert_eq!(queued.len(), 1, "{queued:?}");
    assert!(queued[0].contains("signal:job.failed"), "{}", queued[0]);
    let pending = notices(&db)?;
    assert_eq!(pending.len(), 1);
    for needle in [job.as_str(), "east_import", "\"exit_code\":3", "Runtime notice"] {
        assert!(pending[0].0.contains(needle), "{needle} missing from {}", pending[0].0);
    }
    let (turn, role) = claim(&mut db)?.context("Core's failure turn")?;
    assert_eq!(role, "core");
    assert!(turn.starts_with("woken-"), "{turn}");
    assert_eq!(core_wakes(&db)?, 1);
    // The new turn's start delivered the failure from the inbox.
    assert!(notices(&db)?[0].1.is_some());
    Ok(())
}

#[test]
fn core_job_failure_during_an_open_turn_reaches_that_turn_and_starts_no_second_turn() -> Result<()> {
    if reran_with_provider("core_job_failure_during_an_open_turn_reaches_that_turn_and_starts_no_second_turn")? {
        return Ok(());
    }
    let mut db = fixture()?;
    request_core_step(&mut db, 1)?;
    let job = bind(&mut db, "temper-dag-regional", 0x7a)?;
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    assert_eq!(queued_core(&db)?.len(), 1, "the wake waits while the turn may still step");
    let step = request_core_step(&mut db, 2)?;
    assert_eq!(notices(&db)?[0].1, Some(step), "the open turn's next step carried the failure");
    assert!(queued_core(&db)?.is_empty(), "the step that saw the failure retired the wake");
    // Replaying the settlement and finishing the turn start no second turn.
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    finish_core_turn(&mut db)?;
    assert_eq!(claim(&mut db)?, None);
    assert_eq!(core_wakes(&db)?, 1);
    let content: String = db.query_row(
        "SELECT content FROM turn_step_inbox WHERE run=? AND turn='core-turn' AND step=2", [RUN], |row| row.get(0),
    )?;
    assert!(content.contains(&job) && content.contains("\"from\":\"engine\""), "{content}");
    Ok(())
}

#[test]
fn core_job_failure_while_core_is_idle_starts_one_core_turn() -> Result<()> {
    if reran_with_provider("core_job_failure_while_core_is_idle_starts_one_core_turn")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let job = bind(&mut db, "research-east", 0x7a)?;
    finish_core_turn(&mut db)?;
    assert_eq!(claim(&mut db)?, None);
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    let (_, role) = claim(&mut db)?.context("Core's failure turn")?;
    assert_eq!(role, "core");
    assert!(queued_core(&db)?.is_empty());
    assert_eq!(claim(&mut db)?, None, "one failure starts one turn");
    Ok(())
}

#[test]
fn core_job_failures_before_the_next_turn_coalesce_into_one_wake_listing_both() -> Result<()> {
    let mut db = fixture()?;
    let east = bind(&mut db, "temper-dag-east", 0x7a)?;
    let west = bind(&mut db, "research-west", 0x6b)?;
    settle(&mut db, &east, 0x7a, "failed", Some(3))?;
    settle(&mut db, &west, 0x6b, "launch_failed", None)?;
    let queued = queued_core(&db)?;
    assert_eq!(queued.len(), 1, "{queued:?}");
    assert_eq!(core_wakes(&db)?, 1);
    let pending = notices(&db)?;
    assert_eq!(pending.len(), 2);
    assert!(pending[0].0.contains(&east) && pending[1].0.contains(&west), "{pending:?}");
    assert!(pending[1].0.contains("launch_failed"), "{pending:?}");
    Ok(())
}

#[test]
fn core_job_timeout_reaches_core_like_a_failure() -> Result<()> {
    let mut db = fixture()?;
    let job = bind(&mut db, "temper-dag-east", 0x7a)?;
    settle(&mut db, &job, 0x7a, "timed_out", None)?;
    assert_eq!(core_wakes(&db)?, 1);
    let pending = notices(&db)?;
    assert_eq!(pending.len(), 1);
    assert!(pending[0].0.contains("timed_out") && pending[0].0.contains(&job), "{pending:?}");
    Ok(())
}

#[test]
fn core_job_failure_replayed_settlement_adds_no_wake() -> Result<()> {
    let mut db = fixture()?;
    let job = bind(&mut db, "temper-dag-east", 0x7a)?;
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    assert_eq!(core_wakes(&db)?, 1);
    assert_eq!(queued_core(&db)?.len(), 1);
    assert_eq!(notices(&db)?.len(), 1);
    Ok(())
}

#[test]
fn core_job_success_and_owner_launched_failure_do_not_wake_core() -> Result<()> {
    let mut db = fixture()?;
    let done = bind(&mut db, "temper-dag-east", 0x7a)?;
    settle(&mut db, &done, 0x7a, "succeeded", Some(0))?;
    finish_core_turn(&mut db)?;
    // Bound while Core is idle: the owner's own launch; the Manager reviews its failure.
    let owner = bind(&mut db, "owner-export", 0x6b)?;
    settle(&mut db, &owner, 0x6b, "failed", Some(1))?;
    assert_eq!(core_wakes(&db)?, 0);
    assert!(queued_core(&db)?.is_empty());
    assert!(notices(&db)?.is_empty());
    Ok(())
}

#[test]
fn core_job_failure_waits_out_a_provider_pause() -> Result<()> {
    if reran_with_provider("core_job_failure_waits_out_a_provider_pause")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let job = bind(&mut db, "temper-dag-east", 0x7a)?;
    finish_core_turn(&mut db)?;
    db.execute("INSERT INTO provider_pauses VALUES(?1,?2,1)", [RUN, PROVIDER])?;
    settle(&mut db, &job, 0x7a, "failed", Some(3))?;
    assert_eq!(claim(&mut db)?, None, "a paused provider starts no Core turn");
    assert_eq!(queued_core(&db)?.len(), 1);
    db.execute("DELETE FROM provider_pauses WHERE run=?1", [RUN])?;
    let (_, role) = claim(&mut db)?.context("Core's failure turn after resume")?;
    assert_eq!(role, "core");
    Ok(())
}
