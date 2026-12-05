//! Owner steers to a stepped (Inkling) turn: accepted at submission, then
//! refused with `active_turn_not_steerable` and kept as input, never lost.

use super::step_park::{RUN, TURN, fixture, locked};
use crate::{
    advice::jobs::Claim,
    journal_reply::CommandReply,
    step_steering::{STEER_REFUSED, refuse},
    turn_actor::{JobPhase, Steering},
};
use anyhow::{Context, Result, bail};
use engine_core::{
    EntityId,
    input_queue::{Part, Submission},
};
use rusqlite::{Connection, params};
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RefusedFact {
    turn: String,
    operation: String,
    code: String,
    requeued_as: Option<String>,
}

/// Queue an owner input that steers the running step turn.
fn steer_input(db: &mut Connection, id: &str, text: &str) -> Result<()> {
    crate::input_queue::submit(
        db,
        RUN,
        Submission {
            id: EntityId(id.to_owned()),
            target: EntityId("core".to_owned()),
            parts: vec![Part::Text { text: text.to_owned() }],
            expected_turn_id: Some(EntityId(TURN.to_owned())),
            cause_seq: None,
        },
    )?;
    let steered: Option<String> = db.query_row(
        "SELECT steer_turn FROM input_queue WHERE run=? AND id=?",
        params![RUN, id],
        |row| row.get(0),
    )?;
    assert_eq!(steered.as_deref(), Some(TURN), "input {id} must steer the step turn");
    Ok(())
}

/// The pulse claim the step loop performs after each step.
fn claim_steer(db: &mut Connection) -> Result<Option<Steering>> {
    let CommandReply::ControlBatch(batch) = crate::turn_settlement::update(db, RUN, TURN, None)? else {
        bail!("test_expected_control_batch");
    };
    Ok(batch.steering)
}

fn refused_facts(db: &Connection) -> Result<Vec<RefusedFact>> {
    db.prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?
        .query_map(params![RUN, STEER_REFUSED], |row| row.get::<_, String>(0))?
        .map(|payload| Ok(serde_json::from_str(&payload?)?))
        .collect()
}

fn input_status(db: &Connection, id: &str) -> Result<String> {
    Ok(db.query_row("SELECT status FROM input_queue WHERE run=? AND id=?", params![RUN, id], |row| row.get(0))?)
}

/// End the step turn so the core node can take its next queued input.
fn finish_turn(db: &mut Connection) -> Result<()> {
    db.execute(
        "UPDATE jobs SET phase=? WHERE run=? AND id=?",
        params![JobPhase::Complete.as_str(), RUN, TURN],
    )?;
    Ok(())
}

/// The input id the next queue claim dispatches, if any.
fn next_dispatch(db: &mut Connection) -> Result<Option<String>> {
    Ok(match crate::input_queue::claim(db)? {
        Some(Claim::Dispatch { id, .. }) => Some(id),
        _ => None,
    })
}

fn input_text(db: &Connection, id: &str) -> Result<String> {
    Ok(db.query_row("SELECT entry FROM input_queue WHERE run=? AND id=?", params![RUN, id], |row| row.get(0))?)
}

/// Queue dispatch reserves a provider turn, which needs an interpreter path;
/// re-run the named test in a child process with one set (as the routing
/// tests do) rather than mutate this process's environment.
fn rerun_with_interpreter(test: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let _cwd = crate::step_loop::tests::CWD
        .lock()
        .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
    let status = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", &format!("journal::routing_tests::step_steer::{test}")])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "step steer test {test} failed");
    Ok(true)
}

#[test]
fn queue_steer_to_step_turn_is_refused_and_requeued() -> Result<()> {
    if rerun_with_interpreter("queue_steer_to_step_turn_is_refused_and_requeued")? {
        return Ok(());
    }
    let fixture = fixture("steer-queue")?;
    locked(&fixture.db, |db| {
        steer_input(db, "steer-a", "look at notes first")?;
        let steering = claim_steer(db)?.context("queue steer claimed")?;
        assert_eq!(steering.operation, "input:steer-a");
        refuse(db, RUN, TURN, &steering.operation, &steering.message)?;

        let facts = refused_facts(db)?;
        assert_eq!(facts.len(), 1);
        assert_eq!(
            (facts[0].turn.as_str(), facts[0].operation.as_str(), facts[0].code.as_str()),
            (TURN, "input:steer-a", "active_turn_not_steerable")
        );
        assert_eq!(facts[0].requeued_as, None);
        assert_eq!(input_status(db, "steer-a")?, "queued");

        finish_turn(db)?;
        assert_eq!(next_dispatch(db)?.as_deref(), Some("steer-a"));
        Ok(())
    })
}

#[test]
fn table_steer_to_step_turn_is_refused_and_submitted_as_input() -> Result<()> {
    if rerun_with_interpreter("table_steer_to_step_turn_is_refused_and_submitted_as_input")? {
        return Ok(());
    }
    let fixture = fixture("steer-table")?;
    locked(&fixture.db, |db| {
        crate::turn_settlement::steer(db, RUN, TURN, "op-1", "prefer small edits")?;
        let steering = claim_steer(db)?.context("table steer claimed")?;
        assert_eq!(steering.operation, "op-1");
        refuse(db, RUN, TURN, &steering.operation, &steering.message)?;

        let facts = refused_facts(db)?;
        assert_eq!(facts.len(), 1);
        assert_eq!(facts[0].code, "active_turn_not_steerable");
        let requeued = facts[0].requeued_as.clone().context("table steer requeued")?;
        let phase: String = db.query_row(
            "SELECT phase FROM steering WHERE run=? AND id=? AND operation=?",
            params![RUN, TURN, "op-1"],
            |row| row.get(0),
        )?;
        assert_eq!(phase, "rejected");
        assert_eq!(input_status(db, &requeued)?, "queued");
        assert!(input_text(db, &requeued)?.contains("prefer small edits"));

        finish_turn(db)?;
        assert_eq!(next_dispatch(db)?, Some(requeued));
        Ok(())
    })
}

#[test]
fn several_pending_steers_to_step_turn_are_all_kept() -> Result<()> {
    if rerun_with_interpreter("several_pending_steers_to_step_turn_are_all_kept")? {
        return Ok(());
    }
    let fixture = fixture("steer-many")?;
    locked(&fixture.db, |db| {
        steer_input(db, "steer-1", "first")?;
        steer_input(db, "steer-2", "second")?;
        crate::turn_settlement::steer(db, RUN, TURN, "op-a", "third")?;
        crate::turn_settlement::steer(db, RUN, TURN, "op-b", "fourth")?;
        let mut refused = 0;
        while let Some(steering) = claim_steer(db)? {
            refuse(db, RUN, TURN, &steering.operation, &steering.message)?;
            refused += 1;
        }
        assert_eq!(refused, 4);
        let facts = refused_facts(db)?;
        assert_eq!(facts.len(), 4);
        assert!(facts.iter().all(|fact| fact.code == "active_turn_not_steerable"));

        let mut kept: Vec<String> = vec!["steer-1".to_owned(), "steer-2".to_owned()];
        kept.extend(facts.iter().filter_map(|fact| fact.requeued_as.clone()));
        assert_eq!(kept.len(), 4);
        for id in &kept {
            assert_eq!(input_status(db, id)?, "queued", "input {id} kept");
        }
        let texts = kept.iter().map(|id| input_text(db, id)).collect::<Result<Vec<_>>>()?.join("\n");
        for message in ["first", "second", "third", "fourth"] {
            assert!(texts.contains(message), "message {message} kept");
        }

        finish_turn(db)?;
        assert_eq!(next_dispatch(db)?.as_deref(), Some("steer-1"));
        Ok(())
    })
}
