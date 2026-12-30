//! A quiet review of a finished command with no panel should not keep the model resident.
use super::{RUN, emit, fixture, request, skipped_facts, tick};
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Context, Result};
use rusqlite::{Connection, params};
use serde_json::json;

const ROLE: &str = "visualizer";
const SECOND: i64 = 1_805_000;

/// Use a real cadence deadline, turn linkage and completion receipt. No provider.
fn reviewed(custom: bool, outcome: &str, quiet: bool) -> Result<Connection> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    let mut agents = crate::profile_agents::defaults()?;
    for agent in &mut agents {
        agent.enabled = agent.name == ROLE;
        if agent.enabled && custom {
            agent.wake.signals.retain(|s| s.0 != "source.registered");
        }
    }
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini",
        "wake":"manual","subagents":"on","agents":agents
    }}))?;
    db.execute(
        "INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state,lifecycle)
         VALUES(?1,'a','unused',1,1,1,'ended','completed')",
        [RUN],
    )?;
    tick(&mut db, 1_000)?;
    let first = tick(&mut db, 901_000)?.fired.into_iter()
        .find(|wake| wake.role == ROLE && wake.key == "cadence")
        .context("review the first cadence even without a panel")?;
    let turn = format!("woken-{}", first.seq);
    let tx = db.transaction()?;
    tx.execute(
        "INSERT INTO turns(run,id,role,cause,result) VALUES(?1,?2,?3,?4,'{}')",
        params![RUN, turn, ROLE, first.seq],
    )?;
    let meta = || FactMetadata {
        actor: ActorRef::Engine, cause: CauseRef::System("wake_test"),
        subject: SubjectId::Turn(&turn), turn: Some(&turn), kind_version: 1,
    };
    if quiet {
        append_explicit(&tx, RUN, "side.outcome", first.seq,
            json!({"role":ROLE,"turn":turn,"outcome":"quiet"}), meta())?;
    }
    append_explicit(&tx, RUN, "turn.finished", first.seq,
        json!({"role":ROLE,"outcome":{"kind":outcome},"message_ids":[]}), meta())?;
    tx.commit()?;
    tick(&mut db, 905_000)?;
    Ok(db)
}

fn fired(db: &mut Connection, at: i64) -> Result<bool> {
    Ok(tick(db, at)?.fired.iter().any(|wake| wake.role == ROLE && wake.key == "cadence"))
}

#[test]
fn ended_streams_skip_repeatedly_then_resume_on_new_evidence() -> Result<()> {
    let mut db = reviewed(false, "completed", true)?;
    assert!(!fired(&mut db, SECOND)?);
    assert!(!fired(&mut db, SECOND)?);
    assert!(!fired(&mut db, SECOND + 900_000)?);
    let skipped = skipped_facts(&db)?;
    assert_eq!(skipped.len(), 2);
    assert!(skipped.iter().all(|e| e["reason"] == "idle_ended_streams"));
    let queued: i64 = db.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='input.queued'",
        [RUN], |r| r.get(0),
    )?;
    assert_eq!(queued, 1, "an idle skip created input");
    emit(&mut db, "glyph.event", json!({"stream":"a","kind":"metric"}))?;
    assert!(fired(&mut db, SECOND + 1_800_000)?);
    Ok(())
}

#[test]
fn an_explicit_review_still_reaches_an_idle_visualizer() -> Result<()> {
    let mut db = reviewed(false, "completed", true)?;
    assert!(!fired(&mut db, SECOND)?);
    emit(&mut db, "input.received", json!({
        "id":"look","from":"owner","target":ROLE,"parts":[{"type":"text","text":"Check again"}]
    }))?;
    assert!(tick(&mut db, SECOND + 1)?.fired.iter().any(|wake|
        wake.role == ROLE && wake.key == "signal:user.asked:visualizer"
    ));
    Ok(())
}

#[test]
fn idle_gate_preserves_work_failures_and_custom_reviews() -> Result<()> {
    for (custom, outcome, quiet) in [(true, "completed", true), (false, "failed", true), (false, "completed", false)] {
        assert!(fired(&mut reviewed(custom, outcome, quiet)?, SECOND)?);
    }
    for mutation in [
        "DELETE FROM glyph_sources",
        "UPDATE glyph_sources SET state='live'",
        "UPDATE glyph_sources SET lifecycle='failed'",
        "UPDATE glyph_sources SET lifecycle='in_doubt'",
        "UPDATE glyph_sources SET lifecycle=NULL",
        "UPDATE glyph_sources SET rejected=1",
        "UPDATE glyph_sources SET dropped=1",
        "INSERT INTO monitors_v1 VALUES('routing','watch','visualizer','{}','{}','{}','{}')",
        "INSERT INTO jobs(run,id,seq,revision,provider,phase)
         VALUES('routing','active',1,'r','inkling-2-mini','running')",
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES('routing','new','{}',1)",
    ] {
        let mut db = reviewed(false, "completed", true)?;
        db.execute(mutation, [])?;
        assert!(fired(&mut db, SECOND)?, "{mutation}");
    }
    for kind in ["research.comparison", "research.comparison.rejected", "job.failed"] {
        let mut db = reviewed(false, "completed", true)?;
        emit(&mut db, kind, json!({}))?;
        assert!(fired(&mut db, SECOND)?, "{kind}");
    }
    Ok(())
}

#[test]
fn a_completed_tool_after_the_review_is_new_work() -> Result<()> {
    let mut db = reviewed(false, "completed", true)?;
    db.execute(
        "INSERT INTO jobs(run,id,seq,revision,provider,phase)
         VALUES(?1,'read',1,'r','inkling-2-mini','complete')",
        [RUN],
    )?;
    super::super::shared_conversation::used_a_tool(&mut db, "read")?;
    assert!(fired(&mut db, SECOND)?);
    Ok(())
}
