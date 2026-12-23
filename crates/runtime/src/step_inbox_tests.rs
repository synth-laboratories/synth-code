//! SYN-6469: queued messages reach an open stepped turn at the next step boundary.
//! lane:steerstep

use super::*;
use crate::node_actor::{MailboxMessage, NodeActor};
use engine_core::limits::{STEP_INBOX_BYTES, STEP_INBOX_MESSAGES};

const STEER: &str = "STEER-hold-promotion-collect-heldout";

fn call(id: &str) -> String {
    format!(r#"{{"call_id":"{id}","name":"no_such_tool","arguments":"{{}}"}}"#)
}

/// A scripted adapter keyed by the request's own `step`, so a resumed turn lines up.
/// It can queue inbox messages while a step is in flight, and fail one send once.
struct SteerAdapter<'a> {
    db: &'a std::sync::Mutex<Connection>,
    script: Vec<String>,
    queue_at: Vec<(u32, String, String)>,
    fail_at: Option<u32>,
    requests: Vec<(u32, String)>,
}

impl<'a> SteerAdapter<'a> {
    fn new(db: &'a std::sync::Mutex<Connection>, steps: u32) -> Self {
        let mut script: Vec<String> = (0..steps - 1).map(|n| call(&format!("c{n}"))).collect();
        script.push(String::new());
        Self { db, script, queue_at: Vec::new(), fail_at: None, requests: Vec::new() }
    }

    fn request(&self, step: u32) -> &str {
        self.requests.iter().rev().find(|(at, _)| *at == step).map(|(_, body)| body.as_str()).unwrap_or("")
    }
}

impl StepTransport for SteerAdapter<'_> {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let step: u32 = serde_json::from_str::<serde_json::Value>(request.get())?["step"]
            .as_u64()
            .ok_or_else(|| anyhow::anyhow!("request has no step"))? as u32;
        self.requests.push((step, request.get().to_owned()));
        // Each planned message is queued once, on the first send of its step.
        let (now, later): (Vec<_>, Vec<_>) = std::mem::take(&mut self.queue_at).into_iter().partition(|(at, ..)| *at == step);
        self.queue_at = later;
        for (_, from, text) in &now {
            locked(self.db, |db| queue(db, from, text))?;
        }
        if self.fail_at == Some(step) {
            self.fail_at = None;
            anyhow::bail!("adapter_exited: simulated crash after the request committed");
        }
        let calls = self.script.get(step as usize).cloned().unwrap_or_default();
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

/// The production queue path: an `agent.message` fact, then the recipient's mailbox.
fn queue(db: &mut Connection, from: &str, text: &str) -> Result<i64> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    let seq = append_test_fact(
        &tx,
        RUN,
        "agent.message",
        cause,
        serde_json::json!({"from":from,"to":"core","summary":text,"mode":"queue"}),
    )?;
    NodeActor { run: RUN, id: "core" }.deliver(&tx, seq, MailboxMessage::Queue { text })?;
    tx.commit()?;
    Ok(seq)
}

fn scalar(db: &std::sync::Mutex<Connection>, sql: &str) -> Result<i64> {
    locked(db, |db| Ok(db.query_row(sql, [RUN], |row| row.get(0))?))
}

fn occurrences(haystack: &str, needle: &str) -> usize {
    haystack.matches(needle).count()
}

/// What turn start would deliver to Core's next turn.
fn turn_start_mail(db: &std::sync::Mutex<Connection>) -> Result<String> {
    locked(db, |db| {
        let tx = db.transaction()?;
        let mail = NodeActor { run: RUN, id: "core" }.pending(&tx)?;
        Ok(serde_json::to_string(&mail)?)
    })
}

fn user() -> Result<Box<RawValue>> {
    Ok(RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?)
}

#[tokio::test]
async fn steer_queued_during_step_two_reaches_step_three_once() -> Result<()> {
    let journal = journal("steer-step")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = SteerAdapter::new(&journal.db, 4);
    adapter.queue_at.push((1, "advisor".into(), STEER.into()));
    let outcome = drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(occurrences(adapter.request(1), STEER), 0, "not before it was queued");
    let third = adapter.request(2);
    assert_eq!(occurrences(third, STEER), 1, "{third}");
    assert!(third.contains(r#"\"from\":\"advisor\""#), "attributed: {third}");
    assert!(third.contains(r#""type":"message","role":"user","content":"Delivered messages"#), "{third}");
    // Step 4 keeps it once, after step 2's outputs and before step 3's answer.
    let fourth = adapter.request(3);
    assert_eq!(occurrences(fourth, STEER), 1);
    let at = fourth.find(STEER).unwrap_or(0);
    assert!(fourth.find(r#""call_id":"c1","output""#).is_some_and(|o| o < at), "{fourth}");
    assert!(fourth.find("said 2").is_some_and(|s| s > at), "{fourth}");
    // Consumed by step 3's own `step.requested` fact; nothing is left for turn start.
    assert_eq!(
        scalar(&journal.db, "SELECT consumed FROM inbox WHERE run=?")?,
        scalar(&journal.db, "SELECT requested_seq FROM turn_steps WHERE run=? AND step=2")?
    );
    // That fact names the message, and no other step claims a delivery.
    let named = locked(&journal.db, |db| {
        Ok(db
            .prepare(
                "SELECT s.step,json_extract(e.payload,'$.inbox_events'),(SELECT '['||seq||']' FROM inbox WHERE run=e.run)
                 FROM turn_steps s JOIN events e ON e.run=s.run AND e.seq=s.requested_seq WHERE s.run=? ORDER BY s.step",
            )?
            .query_map([RUN], |row| {
                Ok((row.get::<_, u32>(0)?, row.get::<_, Option<String>>(1)?, row.get::<_, String>(2)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?)
    })?;
    assert_eq!(named.len(), 4);
    for (step, events, sent) in named {
        assert_eq!(events, (step == 2).then_some(sent), "step {step}");
    }
    assert_eq!(turn_start_mail(&journal.db)?, "[]");
    locked(&journal.db, |db| {
        queue(db, "advisor", "new recommendation still pending")?;
        let tx = db.transaction()?;
        let core = NodeActor { run: RUN, id: "core" };
        let prior = serde_json::to_value(core.last_answered_advice(&tx)?)?;
        assert_eq!(prior["message"], STEER);
        assert!(prior["event"].as_i64().is_some());
        Ok(())
    })?;
    Ok(())
}

#[tokio::test]
async fn crash_between_queue_and_step_three_delivers_exactly_once() -> Result<()> {
    let journal = journal("steer-crash-before")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let spec = turn(&journal, &user);
    // The daemon stops after step 2's calls commit and before step 3's request: the
    // between-steps cancel check returns before any request transaction.
    let mut adapter = SteerAdapter::new(&journal.db, 4);
    adapter.queue_at.push((1, "advisor".into(), STEER.into()));
    let outcome = drive_cancellable(&journal.db, &registry, &spec, &mut adapter, &|| {
        locked(&journal.db, |db| {
            Ok(db.query_row(
                "SELECT count(*) FROM turn_step_calls WHERE run=?1 AND step=1 AND state=?2",
                params![RUN, crate::turn_steps::CallState::Settled.as_str()],
                |row| row.get::<_, i64>(0),
            )?)
        })
        .is_ok_and(|n| n == 1)
    })
    .await?;
    assert!(matches!(outcome, StepLoopOutcome::Cancelled { .. }));
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM inbox WHERE run=? AND consumed IS NULL")?, 1);
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 0);
    let mut resumed = SteerAdapter::new(&journal.db, 4);
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut resumed).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(occurrences(resumed.request(2), STEER), 1);
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 1);
    assert_eq!(turn_start_mail(&journal.db)?, "[]");
    Ok(())
}

#[tokio::test]
async fn crash_after_step_three_request_resends_identical_bytes_once() -> Result<()> {
    let journal = journal("steer-crash-after")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let spec = turn(&journal, &user);
    let mut adapter = SteerAdapter::new(&journal.db, 4);
    adapter.queue_at.push((1, "advisor".into(), STEER.into()));
    adapter.fail_at = Some(2);
    // A second steer lands while step 3 is in flight, before the crash.
    adapter.queue_at.push((2, "manager".into(), "LATE-steer".into()));
    assert!(drive(&journal.db, &registry, &spec, &mut adapter).await.is_err());
    let sent = adapter.request(2).to_owned();
    assert_eq!(occurrences(&sent, STEER), 1);
    // Resume re-sends step 3 from the journal: same bytes, the late steer is not
    // folded in (the live inbox is never re-read), and it arrives at step 4.
    let mut resumed = SteerAdapter::new(&journal.db, 4);
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut resumed).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(resumed.request(2), sent);
    assert_eq!(occurrences(resumed.request(3), STEER), 1);
    assert_eq!(occurrences(resumed.request(3), "LATE-steer"), 1);
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM inbox WHERE run=? AND consumed IS NULL")?, 0);
    assert_eq!(turn_start_mail(&journal.db)?, "[]");
    Ok(())
}

#[tokio::test]
async fn replay_rebuilds_byte_identical_requests() -> Result<()> {
    let journal = journal("steer-replay")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let spec = turn(&journal, &user);
    let mut adapter = SteerAdapter::new(&journal.db, 5);
    adapter.queue_at.push((0, "advisor".into(), STEER.into()));
    adapter.queue_at.push((2, "manager".into(), "SECOND-steer".into()));
    // Every step's first send crashes after its request committed; between the crash and
    // the resume a fresh row lands in the live inbox.
    let mut crashes = 0;
    for step in 0..5 {
        adapter.fail_at = Some(step);
        if drive(&journal.db, &registry, &spec, &mut adapter).await.is_err() {
            crashes += 1;
            locked(&journal.db, |db| queue(db, "advisor", &format!("PLANTED-{step}-")))?;
        }
    }
    adapter.fail_at = None;
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(crashes, 5);
    for step in 0..5u32 {
        let sends: Vec<&String> = adapter.requests.iter().filter(|(at, _)| *at == step).map(|(_, body)| body).collect();
        assert_eq!(sends.len(), 2, "step {step}: one crashed send and one resend");
        assert_eq!(sends[0], sends[1], "step {step}: the resend is byte-identical");
    }
    // A row planted after step N's request committed first appears in step N+1.
    for step in 0..4u32 {
        let planted = format!("PLANTED-{step}-");
        assert_eq!(occurrences(adapter.request(step), &planted), 0, "{planted} absent from step {step}");
        assert_eq!(occurrences(adapter.request(step + 1), &planted), 1, "{planted} in step {}", step + 1);
    }
    for (needle, first) in [(STEER, 1u32), ("SECOND-steer", 3)] {
        for step in 0..5u32 {
            assert_eq!(occurrences(adapter.request(step), needle), usize::from(step >= first), "{needle} step {step}");
        }
    }
    // The last planted row arrived after the final request: it waits for turn start.
    assert_eq!(occurrences(&turn_start_mail(&journal.db)?, "PLANTED-4-"), 1);
    Ok(())
}

#[tokio::test]
async fn caps_leave_overflow_for_the_next_step() -> Result<()> {
    let journal = journal("steer-caps")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = SteerAdapter::new(&journal.db, 4);
    for n in 0..=STEP_INBOX_MESSAGES {
        adapter.queue_at.push((0, "advisor".into(), format!("COUNT-{n}-")));
    }
    assert!(matches!(
        drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?,
        StepLoopOutcome::Finished(_)
    ));
    assert_eq!(occurrences(adapter.request(1), "COUNT-"), STEP_INBOX_MESSAGES);
    assert_eq!(occurrences(adapter.request(1), &format!("COUNT-{STEP_INBOX_MESSAGES}-")), 0);
    assert_eq!(occurrences(adapter.request(2), &format!("COUNT-{STEP_INBOX_MESSAGES}-")), 1);
    Ok(())
}

#[tokio::test]
async fn byte_cap_keeps_order_and_holds_an_oversized_head() -> Result<()> {
    let journal = journal("steer-bytes")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let third = STEP_INBOX_BYTES * 3 / 8;
    // Raw rows, as composition writes them, to exceed the 2 KiB agent message bound.
    locked(&journal.db, |db| {
        for (seq, text) in [
            (9_001, format!("BIG-A{}", "a".repeat(third))),
            (9_002, format!("BIG-B{}", "b".repeat(third))),
            (9_003, format!("BIG-C{}", "c".repeat(third))),
            (9_004, format!("HUGE{}", "h".repeat(STEP_INBOX_BYTES))),
            (9_005, "AFTER-HUGE".to_owned()),
        ] {
            db.execute("INSERT INTO inbox VALUES(?,?,'core',?,NULL)", rusqlite::params![RUN, seq, text])?;
        }
        Ok(())
    })?;
    let mut adapter = SteerAdapter::new(&journal.db, 4);
    assert!(matches!(
        drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?,
        StepLoopOutcome::Finished(_)
    ));
    let (one, two) = (adapter.request(1), adapter.request(2));
    assert!(one.contains("BIG-A") && one.contains("BIG-B") && !one.contains("BIG-C"), "two fit in step 2");
    assert_eq!(occurrences(two, "BIG-C"), 1);
    assert!(!adapter.request(3).contains("HUGE"), "an over-cap head never enters a step");
    assert!(!adapter.request(3).contains("AFTER-HUGE"), "and nothing skips past it");
    let mail = turn_start_mail(&journal.db)?;
    assert!(mail.contains("HUGE") && mail.contains("AFTER-HUGE"), "turn start still delivers them");
    Ok(())
}

#[tokio::test]
async fn steer_at_turn_end_arrives_at_next_turn_start_once() -> Result<()> {
    let journal = journal("steer-end")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = SteerAdapter::new(&journal.db, 3);
    adapter.queue_at.push((2, "advisor".into(), STEER.into()));
    assert!(matches!(
        drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?,
        StepLoopOutcome::Finished(_)
    ));
    assert!(adapter.requests.iter().all(|(_, body)| !body.contains(STEER)));
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 0);
    assert_eq!(occurrences(&turn_start_mail(&journal.db)?, STEER), 1);
    Ok(())
}

#[tokio::test]
async fn delegate_result_mid_turn_is_delivered_once() -> Result<()> {
    let journal = journal("steer-delegate")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = SteerAdapter::new(&journal.db, 4);
    // `delegation::report_settled` queues `Subagent <id> <outcome>: <result>` through
    // the same `agent.message` + `NodeActor::deliver` path.
    adapter.queue_at.push((0, "scout".into(), "Subagent scout completed: RESULT-map".into()));
    assert!(matches!(
        drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?,
        StepLoopOutcome::Finished(_)
    ));
    assert!(adapter.request(1).contains(r#"\"from\":\"scout\""#));
    let total: usize = (1..4).map(|step| occurrences(adapter.request(step), "RESULT-map")).sum();
    assert_eq!(total, 3, "once per request from step 2 on, as history");
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 1);
    assert_eq!(turn_start_mail(&journal.db)?, "[]", "not re-delivered at the next turn start");
    Ok(())
}

#[tokio::test]
async fn failed_step_request_rolls_the_drain_back() -> Result<()> {
    let journal = journal("steer-rollback")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let spec = turn(&journal, &user);
    locked(&journal.db, |db| queue(db, "advisor", STEER))?;
    let phase = Phase { turn: std::sync::Arc::new(OwnedStepTurn::new(&spec)), registry: registry.clone() };
    let mut adapter = SteerAdapter::new(&journal.db, 4);
    // Step 2 before step 0: the drain runs, then `record_requested` refuses out of order.
    let refused = run_step(&journal.db, &phase, 2, &mut adapter).await;
    assert!(refused.is_err_and(|error| error.to_string().contains("step_out_of_order")));
    assert!(adapter.requests.is_empty());
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 0);
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM inbox WHERE run=? AND consumed IS NULL")?, 1);
    Ok(())
}

#[tokio::test]
async fn side_turn_leaves_its_inbox_for_turn_start() -> Result<()> {
    let journal = journal("steer-side")?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut spec = turn(&journal, &user);
    spec.role = StepRole::Side;
    let mut adapter = SteerAdapter::new(&journal.db, 3);
    adapter.queue_at.push((0, "manager".into(), STEER.into()));
    let _ = drive(&journal.db, &registry, &spec, &mut adapter).await;
    assert!(adapter.requests.len() >= 2, "the side turn took a second step: {}", adapter.requests.len());
    assert!(adapter.requests.iter().all(|(_, body)| !body.contains(STEER)));
    assert_eq!(scalar(&journal.db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 0);
    assert_eq!(occurrences(&turn_start_mail(&journal.db)?, STEER), 1);
    Ok(())
}

/// A requested Core step may have consumed a row before any provider answered.
#[tokio::test]
async fn manager_machinery_mail_requires_the_answered_core_step() -> Result<()> {
    for healthy in [false, true] {
        let journal = journal(if healthy { "manager-mail-control" } else { "manager-mail-fault" })?;
        let delivered = "Alternate decision input: verify the paired rollout.";
        let user = user()?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut adapter = SteerAdapter::new(&journal.db, 2);
        adapter.queue_at.push((0, "advisor".into(), delivered.into()));
        adapter.fail_at = (!healthy).then_some(1);
        let outcome = drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await;
        assert_eq!(outcome.is_ok(), healthy);
        assert!(!adapter.request(0).contains(delivered));
        assert!(adapter.request(1).contains(delivered));
        locked(&journal.db, |db| {
            let tx = db.transaction()?;
            let (message, consumed): (i64, i64) = tx.query_row(
                "SELECT seq,consumed FROM inbox WHERE run=? AND recipient=? AND message=?",
                rusqlite::params![RUN, "core", delivered],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )?;
            let answered: Option<i64> = tx.query_row(
                "SELECT answered_seq FROM turn_steps WHERE run=? AND requested_seq=?",
                rusqlite::params![RUN, consumed],
                |row| row.get(0),
            )?;
            assert_eq!(answered.is_some(), healthy);
            let actor = NodeActor { run: RUN, id: "core" };
            let readback = serde_json::to_value(actor.last_answered_advice(&tx)?)?;
            if healthy {
                assert_eq!(readback["message"], delivered);
                assert_eq!(readback["event"], message);
            } else {
                assert!(readback.is_null());
            }
            Ok(())
        })?;
    }
    Ok(())
}
