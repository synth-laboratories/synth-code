//! The engine's own notices to Core that met a provider pause: each waits, runs once after the resume,
//! yields to the owner's messages, and is dropped when it has nothing left to say.

use super::core_job_failure::{bind, notices, settle};
use super::monitors::{emit, pass, watch_for};
use super::provider_pause::{answer, fail, fixture, next, resume, send, started, status, turns};
use super::initialize;
use crate::fault::FaultCode;
use crate::input_queue::pause::AGAIN_PREFIX;
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;

const RUN: &str = "routing";
const REQUEST: &str = "Compare the new policy with the old one on seed 4.";

fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::notice_pause::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

/// A run in which jobs can be launched.
fn workspace(db: Connection) -> Result<Connection> {
    let db = fixture(db)?;
    db.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,'/owner/workspace')", [])?;
    Ok(db)
}

/// Core launches a job, ends its turn, and the job fails.
fn job_fails(db: &mut Connection) -> Result<String> {
    send(db, "launch", "Train on seed 4.")?;
    assert_eq!(started(db)?.0, "launch");
    let job = bind(db, "train-1", 1)?;
    answer(db, "launch", "Started the training job.")?;
    settle(db, &job, 1, "failed", Some(3))?;
    Ok(job)
}

/// A wake to Core for an event of its own, which no newer one replaces.
fn signal(db: &mut Connection, words: &str) -> Result<String> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    let fired = crate::wakes::fire_automation(&tx, RUN, "core", "signal:test", cause, 1, json!({"message":words}))?
        .context("automation wake unexpectedly skipped")?;
    tx.commit()?;
    Ok(format!("{}{}", crate::wakes::WOKEN_INPUT_PREFIX, fired.seq))
}

fn pause_monitor(db: &mut Connection) -> Result<()> {
    let tx = db.transaction()?;
    let monitor = crate::monitors::store::control_identity(&tx, RUN, "grades")?.context("the monitor")?;
    crate::monitors::store::set_paused(&tx, RUN, &monitor, true, 2_500)?
        .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    Ok(tx.commit()?)
}

/// The inputs that the journal says were not delivered, and why.
fn dropped(db: &Connection) -> Result<Vec<(String, String)>> {
    Ok(db
        .prepare("SELECT json_extract(payload,'$.id'),json_extract(payload,'$.reason') FROM events
                  WHERE run=? AND kind='input.not_delivered' ORDER BY seq")?
        .query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?)
}

fn superseded(input: &str) -> (String, String) {
    (input.to_owned(), "superseded".to_owned())
}

#[test]
fn a_notice_that_met_a_pause_runs_once_with_its_mail_after_restarts_and_a_second_quota_fault() -> Result<()> {
    if in_child("a_notice_that_met_a_pause_runs_once_with_its_mail_after_restarts_and_a_second_quota_fault")? {
        return Ok(());
    }
    let path = std::env::temp_dir().join(format!("sc-notice-pause-{}.sqlite", std::process::id()));
    let _ = std::fs::remove_file(&path);
    let mut db = workspace(Connection::open(&path)?)?;
    let job = job_fails(&mut db)?;
    let (first, context) = started(&mut db)?;
    assert!(context.contains(&job), "{context}");
    fail(&mut db, &first, FaultCode::Quota)?;
    assert_eq!(status(&mut db, &first)?, "queued");
    assert_eq!(notices(&db)?[0].1, None, "nobody has answered the failure, so it is unread");
    drop(db);

    let mut db = initialize(Connection::open(&path)?)?;
    crate::turn_settlement::recover(&mut db)?;
    assert!(next(&mut db)?.is_none(), "the pause outlives the runtime");
    resume(&mut db)?;
    let (second, _) = started(&mut db)?;
    assert!(second.starts_with(AGAIN_PREFIX), "{second}");
    fail(&mut db, &second, FaultCode::Quota)?;
    assert!(next(&mut db)?.is_none(), "the provider is paused again");
    resume(&mut db)?;
    resume(&mut db)?;
    let (third, context) = started(&mut db)?;
    assert!(context.contains(&job), "the failure is told again: {context}");
    answer(&mut db, &third, "The training job failed.")?;
    resume(&mut db)?;
    assert!(next(&mut db)?.is_none(), "the notice ran twice");
    drop(db);

    let mut db = initialize(Connection::open(&path)?)?;
    crate::turn_settlement::recover(&mut db)?;
    assert!(next(&mut db)?.is_none(), "a restart ran the notice again");
    assert_eq!(turns(&db)?, ["launch".to_owned(), first, second, third]);
    assert!(notices(&db)?[0].1.is_some());
    assert!(dropped(&db)?.is_empty());
    drop(db);
    std::fs::remove_file(&path)?;
    Ok(())
}

#[test]
fn a_notice_goes_on_from_what_its_first_turn_had_done() -> Result<()> {
    if in_child("a_notice_goes_on_from_what_its_first_turn_had_done")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    let notice = signal(&mut db, "Seed 4 is graded.")?;
    started(&mut db)?;
    super::shared_conversation::used_a_tool(&mut db, &notice)?;
    fail(&mut db, &notice, FaultCode::Quota)?;
    resume(&mut db)?;
    let (_, context) = started(&mut db)?;
    assert!(context.contains("Seed 4 is graded."), "{context}");
    assert!(context.contains(r#"{"tool":"read","outcome":"completed"}"#), "{context}");
    Ok(())
}

#[test]
fn two_fires_of_a_monitor_are_one_turn_and_two_events_are_two() -> Result<()> {
    if in_child("two_fires_of_a_monitor_are_one_turn_and_two_events_are_two")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    watch_for(&mut db, "core", "grades", crate::monitors::model::Condition::Changed {}, 0)?;
    pass(&mut db, 1_000)?;
    emit(&mut db)?;
    assert_eq!(pass(&mut db, 2_000)?.fired.len(), 1);
    let (older, _) = started(&mut db)?;
    // It fires again while the first turn runs, and then the provider pauses.
    emit(&mut db)?;
    assert_eq!(pass(&mut db, 3_000)?.fired.len(), 1);
    fail(&mut db, &older, FaultCode::Quota)?;
    assert_eq!(dropped(&db)?, [superseded(&older)]);
    let events = [signal(&mut db, "Seed 4 is graded.")?, signal(&mut db, "Seed 5 is graded.")?];
    resume(&mut db)?;
    let (newer, _) = started(&mut db)?;
    assert!(newer.starts_with(crate::wakes::WOKEN_INPUT_PREFIX) && newer != older, "{newer}");
    answer(&mut db, &newer, "Two grades.")?;
    for event in &events {
        assert_eq!(&started(&mut db)?.0, event);
        answer(&mut db, event, "Seen.")?;
    }
    assert!(next(&mut db)?.is_none());
    Ok(())
}

#[test]
fn two_events_of_the_same_kind_that_met_a_pause_both_run() -> Result<()> {
    if in_child("two_events_of_the_same_kind_that_met_a_pause_both_run")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    let first = signal(&mut db, "Seed 4 is graded.")?;
    let second = signal(&mut db, "Seed 5 is graded.")?;
    assert_eq!(started(&mut db)?.0, first);
    fail(&mut db, &first, FaultCode::Quota)?;
    resume(&mut db)?;
    let (again, context) = started(&mut db)?;
    assert!(again.starts_with(AGAIN_PREFIX) && context.contains("Seed 4 is graded."), "{again}: {context}");
    answer(&mut db, &again, "Seen.")?;
    assert_eq!(started(&mut db)?.0, second);
    assert!(dropped(&db)?.is_empty());
    Ok(())
}

#[test]
fn the_owners_message_goes_first_and_a_notice_that_it_answered_is_dropped() -> Result<()> {
    if in_child("the_owners_message_goes_first_and_a_notice_that_it_answered_is_dropped")? {
        return Ok(());
    }
    let mut db = workspace(Connection::open_in_memory()?)?;
    let job = job_fails(&mut db)?;
    let (failure, _) = started(&mut db)?;
    let event = signal(&mut db, "Seed 4 is graded.")?;
    fail(&mut db, &failure, FaultCode::Quota)?;
    send(&mut db, "ask", REQUEST)?;
    resume(&mut db)?;
    let (turn, context) = started(&mut db)?;
    assert_eq!(turn, "ask", "the owner waits behind a notice");
    assert!(context.contains(&job), "Core reads the failure in this turn: {context}");
    answer(&mut db, "ask", "Better, but the training job failed.")?;
    assert_eq!(started(&mut db)?.0, event, "an event that nobody has told Core still runs");
    assert_eq!(dropped(&db)?, [superseded(&failure)]);
    answer(&mut db, &event, "Seen.")?;
    assert!(next(&mut db)?.is_none());
    Ok(())
}

#[test]
fn without_a_pause_core_takes_its_inputs_in_the_order_of_arrival() -> Result<()> {
    if in_child("without_a_pause_core_takes_its_inputs_in_the_order_of_arrival")? {
        return Ok(());
    }
    let mut db = fixture(Connection::open_in_memory()?)?;
    let event = signal(&mut db, "Seed 4 is graded.")?;
    send(&mut db, "ask", REQUEST)?;
    assert_eq!(started(&mut db)?.0, event);
    answer(&mut db, &event, "Seen.")?;
    assert_eq!(started(&mut db)?.0, "ask");
    Ok(())
}

#[test]
fn a_notice_of_a_monitor_that_the_owner_paused_meanwhile_is_dropped() -> Result<()> {
    if in_child("a_notice_of_a_monitor_that_the_owner_paused_meanwhile_is_dropped")? {
        return Ok(());
    }
    for while_it_ran in [true, false] {
        let mut db = fixture(Connection::open_in_memory()?)?;
        watch_for(&mut db, "core", "grades", crate::monitors::model::Condition::Changed {}, 0)?;
        pass(&mut db, 1_000)?;
        emit(&mut db)?;
        pass(&mut db, 2_000)?;
        let (notice, _) = started(&mut db)?;
        if while_it_ran {
            pause_monitor(&mut db)?;
        }
        fail(&mut db, &notice, FaultCode::Quota)?;
        if !while_it_ran {
            pause_monitor(&mut db)?;
        }
        resume(&mut db)?;
        assert!(next(&mut db)?.is_none(), "a monitor that the owner paused started a turn");
        assert_eq!(dropped(&db)?, [superseded(&notice)]);
        assert_eq!(status(&mut db, &notice)?, "not_delivered");
    }
    Ok(())
}

#[test]
fn a_notice_stays_when_the_turn_that_read_its_mail_failed() -> Result<()> {
    if in_child("a_notice_stays_when_the_turn_that_read_its_mail_failed")? {
        return Ok(());
    }
    let mut db = workspace(Connection::open_in_memory()?)?;
    job_fails(&mut db)?;
    let (failure, _) = started(&mut db)?;
    fail(&mut db, &failure, FaultCode::Quota)?;
    send(&mut db, "ask", REQUEST)?;
    resume(&mut db)?;
    assert_eq!(started(&mut db)?.0, "ask");
    fail(&mut db, "ask", FaultCode::RateLimitExceeded)?;
    assert!(started(&mut db)?.0.starts_with(AGAIN_PREFIX), "nobody has told the owner of the failure");
    assert!(dropped(&db)?.is_empty());
    Ok(())
}
