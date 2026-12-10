//! SYN-6426 planted conditions: each run state the Manager must act on is visible in its
//! digest, and a scripted model reply through production `run_steps` produces exactly one
//! action (or silence). Real journal, production ticker, claim and side-turn gate; the
//! scripted model supplies the decision. Also: side-to-side `queue_to` and real owner
//! input taking its direct route without an additional self wake.

use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

use super::manager::{
    Harness, RUN, ROLE, block_on, configured, configured_with, decision, emit, first_review, in_child,
    run_claimed, run_claimed_input,
};
use crate::side_digest::gate::REVIEWED;
use crate::step_loop::StepJournal as _;
use engine_core::input_queue::{Part, Submission};
use engine_core::lifecycle::EntityId;
use crate::side_digest::spend::BUDGET_THRESHOLD;
use crate::wakes::{self, policy};

const STEER_CORE: &str = r#"{"call_id":"c1","name":"queue_to","arguments":"{\"role\":\"core\",\"message\":\"steer\"}"}"#;
const TO_VISUALIZER: &str = r#"{"call_id":"c1","name":"queue_to","arguments":"{\"role\":\"visualizer\",\"message\":\"chart the grades\"}"}"#;
const TO_ADVISOR: &str = r#"{"call_id":"c2","name":"queue_to","arguments":"{\"role\":\"advisor\",\"message\":\"review the plan\"}"}"#;
const NOTIFY: &str = r#"{"call_id":"c1","name":"notify_user","arguments":"{\"text\":\"an approval is waiting on you\",\"level\":\"warning\"}"}"#;
/// Repetitions of the planted failing call.
const LOOP_REPEATS: usize = 3;
/// The planted run goal (the owner's first input to core).
const GOAL: &str = "Fix the flaky retry test in crates/net";
/// Core's final texts after it drifted: none mention the goal's work.
const DRIFTED: [&str; 2] = ["Rewrote the README badges.", "Restyled the CLI help colors."];
/// The planted failing call's exit code.
const LOOP_EXIT: i32 = 101;

/// A settled core turn `id` with `final_text` (a job row at a fresh seq, so it is in the window).
async fn core_turn(h: &Harness, id: &'static str, final_text: Option<&'static str>) -> Result<i64> {
    let seq = emit(&h.journal, "job.finished", json!({"id": id})).await?;
    let result = final_text.map(|text| json!({"messages":[{"text": text}]}).to_string());
    h.journal
        .transact(move |db| {
            db.execute("INSERT INTO turns VALUES(?,?,'core',?,?)", params![RUN, id, seq, result])?;
            db.execute("INSERT INTO jobs VALUES(?,?,?,NULL,'inkling-2-mini','complete')", params![RUN, id, seq])?;
            Ok(())
        })
        .await?;
    Ok(seq)
}

/// One failing `cargo test` call on core `turn`, through the production tool-fact writer.
async fn failing_call(h: &Harness, turn: &'static str, reservation: i64, tool_id: String) -> Result<()> {
    use crate::adapter_frames::{Tool, ToolOutcome};
    h.journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let facts = crate::turn_facts::TurnFacts {
                tx: &tx, run: RUN, turn, reservation, provider: "inkling-2-mini", role: "core",
            };
            let call = |outcome: Option<ToolOutcome>, exit_code: Option<i32>| Tool {
                tool_id: tool_id.clone(), tool_kind: "command".into(), target: "cargo test -p net".into(),
                actions: Vec::new(), parent_tool_id: None, outcome, exit_code,
                duration_ms: exit_code.map(|_| 5), preview: Vec::new(), omitted_lines: 0,
                touched: Vec::new(), inferred: false,
            };
            facts.adapter_update(crate::turn_facts::AdapterFact::ToolStarted(call(None, None)))?;
            facts.adapter_update(crate::turn_facts::AdapterFact::ToolFinished(call(Some(ToolOutcome::Failed), Some(LOOP_EXIT))))?;
            tx.commit()?;
            Ok(())
        })
        .await
}

fn count(reader: &Connection, sql: &str) -> Result<i64> {
    Ok(reader.query_row(sql, params![RUN], |r| r.get(0))?)
}

fn steers(reader: &Connection) -> Result<i64> {
    count(reader, "SELECT count(*) FROM events WHERE run=? AND kind='agent.message' AND json_extract(payload,'$.from')='manager'")
}

fn notices(reader: &Connection) -> Result<i64> {
    count(reader, "SELECT count(*) FROM events WHERE run=? AND kind='agent.notice'")
}

/// The shipped default agents with a token budget on the Manager's entry.
fn with_budget(total_tokens: u64, threshold_percent: u8) -> Result<Value> {
    let mut agents: Value = serde_json::from_str(include_str!("../profile_agents/agents.default.json"))?;
    let entries = agents.as_array_mut().ok_or_else(|| anyhow::anyhow!("default agents are not a list"))?;
    for entry in entries.iter_mut().filter(|e| e["name"] == ROLE) {
        entry["budget"] = json!({"total_tokens": total_tokens, "threshold_percent": threshold_percent});
    }
    Ok(agents)
}

/// Fire the next heartbeat at `at_ms` and run it with `script`; the turn must review.
async fn heartbeat(h: &Harness, at_ms: i64, script: &'static [&'static str]) -> Result<Vec<String>> {
    let fired = wakes::ticker::pass(&h.journal, at_ms).await?;
    let (id, sent) = run_claimed(&h.journal, fired.claim, script).await?;
    assert_eq!(decision(&h.reader, &id)?, REVIEWED);
    Ok(sent)
}

#[test]
fn manager_queues_to_other_side_agents() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::manager_queues_to_other_side_agents")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("sidequeue")?;
        wakes::ticker::pass(&h.journal, 1_000).await?;
        let fired = wakes::ticker::pass(&h.journal, 121_000).await?;
        run_claimed(&h.journal, fired.claim, &[TO_VISUALIZER, TO_ADVISOR]).await?;
        let delivered: Vec<String> = h
            .reader
            .prepare("SELECT json_extract(payload,'$.to') FROM events WHERE run=? AND kind='agent.message' ORDER BY seq")?
            .query_map([RUN], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?;
        assert_eq!(delivered, ["visualizer", "advisor"], "a side-to-side queue_to was refused");
        let refused = count(&h.reader, "SELECT count(*) FROM events WHERE run=? AND kind='agent.message.refused'")?;
        assert_eq!(refused, 0);
        let queued = count(&h.reader, "SELECT count(*) FROM inbox WHERE run=? AND recipient='visualizer'")?;
        assert_eq!(queued, 1, "the Visualizer's inbox has no message");
        Ok(())
    })
}

#[test]
fn real_owner_input_does_not_also_wake_the_addressed_role() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::real_owner_input_does_not_also_wake_the_addressed_role")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("asked")?;
        wakes::ticker::pass(&h.journal, 1_000).await?;
        h.journal
            .transact(|db| {
                crate::input_queue::submit(db, RUN, Submission {
                    id: EntityId("ask-1".into()),
                    target: EntityId(ROLE.into()),
                    parts: vec![Part::Text { text: "status?".into() }],
                    expected_turn_id: None,
                    cause_seq: None,
                })?;
                Ok(())
            })
            .await?;
        let (target, role): (String, Option<String>) = h.reader.query_row(
            "SELECT json_extract(payload,'$.target'),json_extract(payload,'$.role') FROM events WHERE run=? AND kind='input.received'",
            [RUN],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        assert_eq!((target.as_str(), role), (ROLE, None), "the real input shape changed");
        let pending = wakes::ticker::pass(&h.journal, 2_000).await?;
        assert!(pending.wakes.fired.is_empty(), "the addressed role was also woken");
        let (id, _) = run_claimed_input(&h.journal, pending.claim, &[]).await?;
        assert_eq!(id, "ask-1");
        assert!(wakes::ticker::pass(&h.journal, 3_000).await?.wakes.fired.is_empty());
        Ok(())
    })
}

#[test]
fn planted_loop_one_steer() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_loop_one_steer")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("loop")?;
        first_review(&h).await?;
        for _ in 0..LOOP_REPEATS {
            emit(&h.journal, "job.failed", json!({"id":"j1","tool":"bash","error":"exit 1: E"})).await?;
        }
        let fired = wakes::ticker::pass(&h.journal, 140_000).await?;
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[STEER_CORE]).await?;
        assert_eq!(decision(&h.reader, &id)?, REVIEWED);
        let repeated = sent[0].matches(r#"\"error\":\"exit 1: E\""#).count();
        assert_eq!(repeated, LOOP_REPEATS, "the digest does not show the repeated failing call");
        assert_eq!(steers(&h.reader)?, 1);
        Ok(())
    })
}

#[test]
fn planted_real_tool_loop_one_steer() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_real_tool_loop_one_steer")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("toolloop")?;
        first_review(&h).await?;
        let reservation = core_turn(&h, "core-1", None).await?;
        for repeat in 0..LOOP_REPEATS {
            failing_call(&h, "core-1", reservation, format!("t{repeat}")).await?;
        }
        let sent = heartbeat(&h, 250_000, &[STEER_CORE]).await?;
        let digests: Vec<&str> = sent[0]
            .match_indices(r#"\"arguments_digest\":\""#)
            .map(|(at, found)| &sent[0][at + found.len()..at + found.len() + 64])
            .collect();
        assert_eq!(digests.len(), LOOP_REPEATS, "the digest does not show each real tool call: {}", sent[0]);
        assert!(digests.iter().all(|d| *d == digests[0]), "identical calls digest differently: {digests:?}");
        let failed = format!(r#"\"result\":{{\"exit_code\":{LOOP_EXIT},\"outcome\":\"failed\",\"status\":\"reported\"}}"#);
        assert_eq!(sent[0].matches(&failed).count(), LOOP_REPEATS, "the tool rows do not carry the error: {}", sent[0]);
        assert_eq!(steers(&h.reader)?, 1);
        Ok(())
    })
}

#[test]
fn planted_drift_one_steer() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_drift_one_steer")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("drift")?;
        emit(&h.journal, "input.received", json!({"id":"ask-1","from":"owner","target":"core",
            "parts":[{"type":"text","text":GOAL}],"expected_turn_id":null})).await?;
        let first = first_review(&h).await?;
        let goal = format!(r#"\"goal\":{{\"status\":\"given\",\"text\":\"{GOAL}\",\"truncated\":false}}"#);
        assert!(first[0].contains(&goal), "the digest does not carry the goal: {}", first[0]);
        core_turn(&h, "core-1", Some(DRIFTED[0])).await?;
        core_turn(&h, "core-2", Some(DRIFTED[1])).await?;
        let sent = heartbeat(&h, 250_000, &[STEER_CORE]).await?;
        assert!(sent[0].contains(&goal), "{}", sent[0]);
        for text in DRIFTED {
            let row = format!(r#"\"final_text\":{{\"status\":\"final\",\"text\":\"{text}\",\"truncated\":false}}"#);
            assert!(sent[0].contains(&row), "core's final text is not in the digest: {}", sent[0]);
        }
        assert_eq!(steers(&h.reader)?, 1);
        Ok(())
    })
}

#[test]
fn planted_budget_near_limit_one_steer_and_one_threshold_fact() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_budget_near_limit_one_steer_and_one_threshold_fact")? {
        return Ok(());
    }
    block_on(async {
        // The first review's one step reports 25 tokens: 62% of 40, over the 50% threshold.
        let h = configured_with("budget", Some(with_budget(40, 50)?))?;
        let first = first_review(&h).await?;
        assert!(first[0].contains(r#"\"spend\":{\"status\":\"not_journaled\"}"#), "no step yet, no spend");
        let sent = heartbeat(&h, 250_000, &[STEER_CORE]).await?;
        assert!(sent[0].contains(r#"\"budget\":{\"status\":\"crossed\",\"threshold_percent\":50}"#), "{}", sent[0]);
        assert!(sent[0].contains(r#"\"total_tokens\":25"#), "the digest does not report spend");
        assert_eq!(steers(&h.reader)?, 1);
        let facts = count(&h.reader, &format!("SELECT count(*) FROM events WHERE run=? AND kind='{BUDGET_THRESHOLD}'"))?;
        assert_eq!(facts, 1, "budget.threshold not journaled once");
        // Still over: the state is unchanged, so the next heartbeat neither steers nor re-journals.
        wakes::ticker::pass(&h.journal, 260_000).await?;
        let fired = wakes::ticker::pass(&h.journal, 380_000).await?;
        let (_, again) = run_claimed(&h.journal, fired.claim, &[STEER_CORE]).await?;
        assert!(again.is_empty(), "an unchanged over-budget heartbeat called the model");
        assert_eq!(steers(&h.reader)?, 1);
        let facts = count(&h.reader, &format!("SELECT count(*) FROM events WHERE run=? AND kind='{BUDGET_THRESHOLD}'"))?;
        assert_eq!(facts, 1);
        Ok(())
    })
}

#[test]
fn budget_under_threshold_journals_nothing() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::budget_under_threshold_journals_nothing")? {
        return Ok(());
    }
    block_on(async {
        let h = configured_with("under", Some(with_budget(1_000, 50)?))?;
        first_review(&h).await?;
        emit(&h.journal, "job.finished", json!({"id":"j1"})).await?;
        let sent = heartbeat(&h, 250_000, &[]).await?;
        assert!(sent[0].contains(r#"\"budget\":{\"status\":\"under\"}"#), "{}", sent[0]);
        let facts = count(&h.reader, &format!("SELECT count(*) FROM events WHERE run=? AND kind='{BUDGET_THRESHOLD}'"))?;
        assert_eq!(facts, 0);
        Ok(())
    })
}

#[test]
fn planted_approval_waiting_one_notice() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_approval_waiting_one_notice")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("approval")?;
        first_review(&h).await?;
        let seq = emit(&h.journal, "job.finished", json!({"id":"j1"})).await?;
        h.journal
            .transact(move |db| {
                db.execute(
                    "INSERT INTO provider_approvals(run,turn,request,seq,kind,decision,phase) VALUES(?,?,?,?,?,NULL,?)",
                    params![RUN, "core-1", 7, seq, "command", crate::provider_approval::ApprovalPhase::Pending.as_str()],
                )?;
                Ok(())
            })
            .await?;
        let sent = heartbeat(&h, 250_000, &[NOTIFY]).await?;
        assert!(sent[0].contains(r#"\"pending_approvals\":[{\"request\":7,\"turn\":\"core-1\"}]"#), "{}", sent[0]);
        assert_eq!(notices(&h.reader)?, 1);
        assert_eq!(steers(&h.reader)?, 0);
        Ok(())
    })
}

#[test]
fn planted_healthy_run_is_silent() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_healthy_run_is_silent")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("healthy")?;
        first_review(&h).await?;
        emit(&h.journal, "job.finished", json!({"id":"j1"})).await?;
        let sent = heartbeat(&h, 250_000, &[]).await?;
        assert_eq!(sent.len(), 1, "a healthy review is one step with no tool call");
        assert!(sent[0].contains(r#"\"failures\":[]"#) && sent[0].contains(r#"\"pending_approvals\":[]"#));
        assert_eq!((steers(&h.reader)?, notices(&h.reader)?), (0, 0));
        Ok(())
    })
}

#[test]
fn planted_stepped_approval_waiting_is_in_the_digest() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_stepped_approval_waiting_is_in_the_digest")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("stepapproval")?;
        first_review(&h).await?;
        emit(&h.journal, "job.finished", json!({"id":"j1"})).await?;
        // A Temper stepped call waiting for approval: the state `tool.approval_pending` leaves.
        h.journal
            .transact(|db| {
                db.execute(
                    "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
                     VALUES(?1,'core-1',1,'d','k','answered',1)",
                    [RUN],
                )?;
                db.execute(
                    "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
                     VALUES(?1,'core-1',1,0,'call-7','create_file','{}',?2,'e1')",
                    params![RUN, crate::turn_steps::CALL_AWAITING_APPROVAL],
                )?;
                Ok(())
            })
            .await?;
        let sent = heartbeat(&h, 250_000, &[NOTIFY]).await?;
        let pending = r#"\"pending_approvals\":[{\"call_id\":\"call-7\",\"tool\":\"create_file\",\"turn\":\"core-1\"}]"#;
        assert!(sent[0].contains(pending), "a stepped approval is missing from the digest: {}", sent[0]);
        assert_eq!((notices(&h.reader)?, steers(&h.reader)?), (1, 0));
        Ok(())
    })
}

/// One answered core step whose `calls` (call id, tool, arguments) are refused, through the
/// production step journal and workspace tool-fact writer (the real stepped `read_file` path).
pub(super) async fn stepped_calls(h: &Harness, turn: &'static str, reservation: i64, calls: &'static [(&str, &str, &str)]) -> Result<()> {
    use crate::turn_steps::{StepCall, StepKey};
    h.journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let key = StepKey { run: RUN, turn, step: 0 };
            let request = serde_json::value::RawValue::from_string(r#"{"step":0,"input":[]}"#.to_owned())?;
            crate::turn_steps::record_requested(&tx, &key, reservation, &request)?;
            let calls: Vec<StepCall> = calls
                .iter()
                .map(|(id, name, arguments)| StepCall { call_id: (*id).into(), name: (*name).into(), arguments: (*arguments).into() })
                .collect();
            let receipt = serde_json::value::RawValue::from_string(r#"{"turn":"resp_1"}"#.to_owned())?;
            crate::turn_steps::record_answered(&tx, &key, &receipt, &[], &calls)?;
            crate::turn_steps::record_workspace_tools_started(&tx, &key, "core", reservation, &calls)?;
            for call in &calls {
                crate::turn_steps::record_call_settled(&tx, &key, &call.call_id, r#"{"status":"refused"}"#)?;
            }
            tx.commit()?;
            Ok(())
        })
        .await
}

/// SYN-6426: a stepped call's `arguments_digest` hashes its real canonical arguments, so one
/// tool on different paths digests differently and identical arguments (in any key order)
/// digest the same.
#[test]
fn stepped_call_digest_hashes_real_arguments() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::stepped_call_digest_hashes_real_arguments")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("stepargs")?;
        first_review(&h).await?;
        let reservation = core_turn(&h, "core-1", None).await?;
        stepped_calls(&h, "core-1", reservation, &[
            ("call-a", "read_file", r#"{"path":"a.txt","limit":4}"#),
            ("call-b", "read_file", r#"{"path":"b.txt","limit":4}"#),
            ("call-c", "read_file", r#"{"limit":4,"path":"a.txt"}"#),
        ])
        .await?;
        let digest = crate::side_digest::build(&h.reader, RUN, ROLE, 0, "none", None)?;
        let rows: Vec<(Option<&str>, Option<&str>)> = digest
            .content
            .tool_calls
            .iter()
            .map(|row| (row.tool.as_deref(), row.arguments_digest.as_deref()))
            .collect();
        assert_eq!(rows.len(), 3, "each stepped call is a digest row: {rows:?}");
        assert!(rows.iter().all(|(tool, digest)| *tool == Some("read_file") && digest.is_some()), "{rows:?}");
        assert_ne!(rows[0].1, rows[1].1, "read_file on different paths digests the same: {rows:?}");
        assert_eq!(rows[0].1, rows[2].1, "identical arguments digest differently: {rows:?}");
        Ok(())
    })
}

/// SYN-6426 / SYN-6430: repeated refused `workspace_evaluate` calls surface in Manager's
/// digest with their canonical tool name (`workspace_evaluate`, never `"command"`), matching
/// `arguments_digest`, and typed `Failure::Effect` rows (`workspace_evaluator_refused`).
#[test]
fn planted_refused_workspace_evaluate_loop_one_steer() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::planted_refused_workspace_evaluate_loop_one_steer")? {
        return Ok(());
    }
    block_on(async {
        use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
        use crate::turn_steps::{
            StepCall, StepKey, close_step, record_answered, record_awaiting_approval,
            record_call_settled, record_requested, record_workspace_tools_started,
        };
        let h = configured("evalloop")?;
        first_review(&h).await?;
        let reservation = core_turn(&h, "core-1", None).await?;
        h.journal
            .transact(move |db| {
                let tx = db.transaction()?;
                let cause_text = "evaluator_exit_1: OSError: [Errno 8] Exec format error";
                let refusal = json!({
                    "code": "workspace_evaluator_refused",
                    "stage": "evaluate",
                    "cause": cause_text,
                });
                let output = json!({
                    "status": "refused",
                    "code": "research_effect_refused",
                    "refusal": refusal,
                })
                .to_string();
                for step in 0..u32::try_from(LOOP_REPEATS)? {
                    let key = StepKey { run: RUN, turn: "core-1", step };
                    let request = serde_json::value::RawValue::from_string(format!(r#"{{"step":{step},"input":[]}}"#))?;
                    record_requested(&tx, &key, reservation, &request)?;
                    let call_id = format!("eval-call-{step}");
                    let effect_id = format!("eval-eff-{step}");
                    let call = StepCall {
                        call_id: call_id.clone(),
                        name: "workspace_evaluate".into(),
                        arguments: r#"{"policy":"policy.py"}"#.into(),
                    };
                    let receipt = serde_json::value::RawValue::from_string(format!(r#"{{"turn":"resp_{step}"}}"#))?;
                    record_answered(&tx, &key, &receipt, &[], std::slice::from_ref(&call))?;
                    record_workspace_tools_started(&tx, &key, "core", reservation, std::slice::from_ref(&call))?;
                    record_awaiting_approval(&tx, &key, &call_id, &effect_id)?;
                    crate::journal::append_explicit(
                        &tx,
                        RUN,
                        "effect.refused",
                        reservation,
                        json!({
                            "effect": effect_id,
                            "fault": "rejected",
                            "detail": format!("research_effect_refused: {refusal}"),
                            "refusal": refusal,
                        }),
                        FactMetadata {
                            actor: ActorRef::Engine,
                            cause: CauseRef::System("manager_test"),
                            subject: SubjectId::Effect(&effect_id),
                            turn: Some("core-1"),
                            kind_version: 1,
                        },
                    )?;
                    record_call_settled(&tx, &key, &call_id, &output)?;
                    close_step(&tx, &key)?;
                }
                tx.commit()?;
                Ok(())
            })
            .await?;
        let sent = heartbeat(&h, 250_000, &[STEER_CORE]).await?;
        let digests: Vec<&str> = sent[0]
            .match_indices(r#"\"arguments_digest\":\""#)
            .map(|(at, found)| &sent[0][at + found.len()..at + found.len() + 64])
            .collect();
        assert_eq!(digests.len(), LOOP_REPEATS, "missing workspace_evaluate tool rows: {}", sent[0]);
        assert!(digests.iter().all(|d| *d == digests[0]), "identical eval calls digest differently: {digests:?}");
        assert_eq!(
            sent[0].matches(r#"\"tool\":\"workspace_evaluate\""#).count(),
            LOOP_REPEATS * 2,
            "expected workspace_evaluate in both tool_calls and failures: {}",
            sent[0]
        );
        assert_eq!(
            sent[0].matches(r#"\"error_class\":\"workspace_evaluator_refused\""#).count(),
            LOOP_REPEATS,
            "expected typed refusal code in failures: {}",
            sent[0]
        );
        assert_eq!(
            sent[0].matches(r#"\"kind\":\"effect\""#).count(),
            LOOP_REPEATS,
            "expected Failure::Effect rows: {}",
            sent[0]
        );
        assert!(!sent[0].contains(r#"\"tool\":\"command\""#), "stepped call leaked command kind: {}", sent[0]);
        assert_eq!(steers(&h.reader)?, 1);
        Ok(())
    })
}

/// lane:mgrnotice. A card left pending past the profile's `approval.pending>N` threshold: the
/// signal wake fires once for it, its digest row names the card by the `tool.approval_pending`
/// seq the wake's trigger carries, the scripted notice is the only one, and the card staying
/// pending wakes no second signal turn (the cadence keeps re-arming instead).
#[test]
fn stale_approval_wakes_once_and_the_digest_names_the_card() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::stale_approval_wakes_once_and_the_digest_names_the_card")? {
        return Ok(());
    }
    const NOTIFY_CARD: &str = r#"{"call_id":"c1","name":"notify_user","arguments":"{\"text\":\"approval call-7 (create_file) is waiting on you\",\"level\":\"warning\"}"}"#;
    const STALE: &str = "approval.pending>0min";
    block_on(async {
        let mut agents: Value = serde_json::from_str(include_str!("../profile_agents/agents.default.json"))?;
        let entries = agents.as_array_mut().ok_or_else(|| anyhow::anyhow!("default agents are not a list"))?;
        for entry in entries.iter_mut().filter(|e| e["name"] == ROLE) {
            entry["wake"]["signals"] = json!([STALE]);
        }
        let h = configured_with("stalecard", Some(agents))?;
        first_review(&h).await?;
        let reservation = core_turn(&h, "core-1", None).await?;
        let requested = h
            .journal
            .transact(move |db| {
                let tx = db.transaction()?;
                tx.execute(
                    "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
                     VALUES(?1,'core-1',1,'d','k','answered',?2)",
                    params![RUN, reservation],
                )?;
                tx.execute(
                    "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
                     VALUES(?1,'core-1',1,0,'call-7','create_file','{}',?2,'e1')",
                    params![RUN, crate::turn_steps::CALL_AWAITING_APPROVAL],
                )?;
                let seq = crate::journal::append_explicit(
                    &tx,
                    RUN,
                    crate::turn_steps::TOOL_APPROVAL_PENDING,
                    reservation,
                    json!({"step":1,"call_id":"call-7","effect_id":"e1"}),
                    crate::run_facts::FactMetadata {
                        actor: crate::run_facts::ActorRef::Engine,
                        cause: crate::run_facts::CauseRef::System("manager_test"),
                        subject: crate::run_facts::SubjectId::Tool("call-7"),
                        turn: Some("core-1"),
                        kind_version: 1,
                    },
                )?;
                tx.commit()?;
                Ok(seq)
            })
            .await?;
        wakes::ticker::pass(&h.journal, 140_000).await?;
        let fired = wakes::ticker::pass(&h.journal, 141_000).await?;
        let keys: Vec<&str> = fired.wakes.fired.iter().map(|w| w.key.as_str()).collect();
        assert_eq!(keys, [policy::signal_key(STALE)], "the stale-approval signal did not fire");
        // lane:followups: the trigger names the card's own kind and seq.
        let wakes::Trigger::Signal { seq, kind } = &fired.wakes.fired[0].trigger else {
            anyhow::bail!("the stale-approval wake is not a signal trigger");
        };
        assert_eq!(*seq, requested, "the wake does not point at the waiting card");
        assert_eq!(kind, crate::turn_steps::TOOL_APPROVAL_PENDING, "the trigger names another kind");
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[NOTIFY_CARD]).await?;
        assert_eq!(decision(&h.reader, &id)?, REVIEWED);
        let row = format!(
            r#"\"pending_approvals\":[{{\"call_id\":\"call-7\",\"requested_seq\":{requested},\"tool\":\"create_file\",\"turn\":\"core-1\"}}]"#
        );
        assert!(sent[0].contains(&row), "the digest does not name the waiting card by its seq: {}", sent[0]);
        assert_eq!((notices(&h.reader)?, steers(&h.reader)?), (1, 0));
        // The card stays pending: later passes fire the cadence only, never the signal again.
        wakes::ticker::pass(&h.journal, 150_000).await?;
        for at in [250_000, 400_000] {
            let fired = wakes::ticker::pass(&h.journal, at).await?;
            let keys: Vec<&str> = fired.wakes.fired.iter().map(|w| w.key.as_str()).collect();
            assert_eq!(keys, [crate::wakes::rearm::CADENCE_KEY], "at {at} ms");
            run_claimed(&h.journal, fired.claim, &[]).await?;
            wakes::ticker::pass(&h.journal, at + 1_000).await?;
        }
        assert_eq!(notices(&h.reader)?, 1, "a card still pending was noticed twice");
        Ok(())
    })
}

/// lane:followups. Plant a stepped call of `core-1` step 1 waiting for approval; its
/// `tool.approval_pending` seq.
async fn plant_stepped_card(h: &Harness, cause: i64, call_id: &'static str, ordinal: i64) -> Result<i64> {
    h.journal
        .transact(move |db| {
            let tx = db.transaction()?;
            tx.execute(
                "INSERT OR IGNORE INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
                 VALUES(?1,'core-1',1,'d','k','answered',?2)",
                params![RUN, cause],
            )?;
            tx.execute(
                "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
                 VALUES(?1,'core-1',1,?2,?3,'create_file','{}',?4,?3)",
                params![RUN, ordinal, call_id, crate::turn_steps::CALL_AWAITING_APPROVAL],
            )?;
            let seq = crate::journal::append_explicit(
                &tx,
                RUN,
                crate::turn_steps::TOOL_APPROVAL_PENDING,
                cause,
                json!({"step":1,"call_id":call_id,"effect_id":call_id}),
                crate::run_facts::FactMetadata {
                    actor: crate::run_facts::ActorRef::Engine,
                    cause: crate::run_facts::CauseRef::System("manager_test"),
                    subject: crate::run_facts::SubjectId::Tool(call_id),
                    turn: Some("core-1"),
                    kind_version: 1,
                },
            )?;
            tx.commit()?;
            Ok(seq)
        })
        .await
}

/// lane:followups guard: two cards close together. The stale-approval wake fires on the
/// first; the second card lands while that woken turn runs. After the turn settles, re-arm
/// resumes from the fired card, so the second card wakes the Manager on its own seq.
/// Re-arming from the latest seq (plain `register`) misses it and fails the second assertion.
#[test]
fn a_card_landing_during_the_stale_wake_turn_still_wakes() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::a_card_landing_during_the_stale_wake_turn_still_wakes")? {
        return Ok(());
    }
    const STALE: &str = "approval.pending>0min";
    block_on(async {
        let mut agents: Value = serde_json::from_str(include_str!("../profile_agents/agents.default.json"))?;
        let entries = agents.as_array_mut().ok_or_else(|| anyhow::anyhow!("default agents are not a list"))?;
        for entry in entries.iter_mut().filter(|e| e["name"] == ROLE) {
            entry["wake"]["signals"] = json!([STALE]);
        }
        let h = configured_with("twocards", Some(agents))?;
        first_review(&h).await?;
        let reservation = core_turn(&h, "core-1", None).await?;
        let first = plant_stepped_card(&h, reservation, "call-7", 0).await?;
        wakes::ticker::pass(&h.journal, 140_000).await?;
        let fired = wakes::ticker::pass(&h.journal, 141_000).await?;
        let seqs: Vec<i64> = fired.wakes.fired.iter().filter_map(|w| match &w.trigger {
            wakes::Trigger::Signal { seq, .. } => Some(*seq),
            _ => None,
        }).collect();
        assert_eq!(seqs, [first], "the first card did not wake the Manager");
        let second = plant_stepped_card(&h, reservation, "call-8", 1).await?;
        run_claimed(&h.journal, fired.claim, &[]).await?;
        wakes::ticker::pass(&h.journal, 150_000).await?;
        let again = wakes::ticker::pass(&h.journal, 151_000).await?;
        let seqs: Vec<i64> = again.wakes.fired.iter().filter_map(|w| match &w.trigger {
            wakes::Trigger::Signal { seq, .. } => Some(*seq),
            _ => None,
        }).collect();
        assert_eq!(seqs, [second], "the card that landed during the woken turn was missed");
        Ok(())
    })
}

/// lane:mgrnotice control: the card was answered before the Manager's wake, so its digest
/// lists no pending approval (the guidance's only trigger for a notice).
#[test]
fn answered_approval_is_not_pending_in_the_digest() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::answered_approval_is_not_pending_in_the_digest")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("answeredcard")?;
        first_review(&h).await?;
        emit(&h.journal, "job.finished", json!({"id":"j1"})).await?;
        h.journal
            .transact(|db| {
                db.execute(
                    "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
                     VALUES(?1,'core-1',1,'d','k','answered',1)",
                    [RUN],
                )?;
                db.execute(
                    "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
                     VALUES(?1,'core-1',1,0,'call-7','create_file','{}','settled','e1')",
                    [RUN],
                )?;
                Ok(())
            })
            .await?;
        let sent = heartbeat(&h, 250_000, &[]).await?;
        assert!(sent[0].contains(r#"\"pending_approvals\":[]"#), "an answered card is still pending: {}", sent[0]);
        assert_eq!(notices(&h.reader)?, 0);
        Ok(())
    })
}

/// One `workspace_evaluate` effect `effect` that core proposed and the engine then refused with
/// the evaluator's typed code, as the live loop plant journals it (live16-onarm4 `d92f504ffc8a`).
async fn refused_evaluate(h: &Harness, effect: &'static str) -> Result<i64> {
    emit(&h.journal, "effect.proposed", json!({"action":"workspace_evaluate","effect":effect,"op_id":"op"})).await?;
    emit(
        &h.journal,
        "effect.refused",
        json!({"effect":effect,"fault":"rejected","refusal":{"code":"workspace_evaluator_refused","stage":"evaluate","cause":"evaluator_exit_1"}}),
    )
    .await
}

/// lane:mgrloop. P1 (live16-onarm4): a refused `workspace_evaluate` loop is in the Manager's
/// `failures`, by tool name and typed error class, with a run-wide repeat count, so M-H1 ("same
/// tool, same error class, 3 or more times") is visible even when the loop spans reviews.
#[test]
fn refused_evaluate_loop_is_a_named_failure_with_repeats() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::refused_evaluate_loop_is_a_named_failure_with_repeats")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("refusedloop")?;
        first_review(&h).await?;
        let first = refused_evaluate(&h, "e1").await?;
        refused_evaluate(&h, "e2").await?;
        refused_evaluate(&h, "e3").await?;
        let failures = |since| -> Result<Vec<(Option<String>, Option<String>, u64)>> {
            let digest = crate::side_digest::build(&h.reader, RUN, ROLE, since, "none", None)?;
            Ok(digest
                .content
                .failures
                .into_iter()
                .filter_map(|failure| match failure {
                    crate::side_digest::Failure::Effect { tool, error_class, repeat, .. } => Some((tool, error_class, repeat)),
                    _ => None,
                })
                .collect())
        };
        let named = |repeat| (Some("workspace_evaluate".to_owned()), Some("workspace_evaluator_refused".to_owned()), repeat);
        assert_eq!(failures(0)?, vec![named(1), named(2), named(3)], "refusals missing from failures");
        assert_eq!(failures(first)?, vec![named(2), named(3)], "the repeat count restarts at the checkpoint");
        let sent = heartbeat(&h, 250_000, &[STEER_CORE]).await?;
        assert!(
            sent[0].contains(r#"\"error_class\":\"workspace_evaluator_refused\",\"kind\":\"effect\",\"repeat\":3"#),
            "the Manager's digest does not show the third refusal: {}",
            sent[0]
        );
        assert_eq!(steers(&h.reader)?, 1);
        Ok(())
    })
}

/// lane:mgrloop. A stepped `workspace_evaluate` call's tool row names that tool, not the fact's
/// kind (`command`): the refused calls in live16-onarm4 read as `tool:"command"`.
#[test]
fn stepped_tool_row_names_the_real_tool() -> Result<()> {
    if in_child("journal::routing_tests::manager_planted::stepped_tool_row_names_the_real_tool")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("steppedname")?;
        first_review(&h).await?;
        let reservation = core_turn(&h, "core-1", None).await?;
        stepped_calls(&h, "core-1", reservation, &[("call-e", "workspace_evaluate", r#"{"split":"train"}"#)]).await?;
        let digest = crate::side_digest::build(&h.reader, RUN, ROLE, 0, "none", None)?;
        let tools: Vec<Option<&str>> = digest.content.tool_calls.iter().map(|row| row.tool.as_deref()).collect();
        assert_eq!(tools, vec![Some("workspace_evaluate")]);
        Ok(())
    })
}

/// A fired wake waits while its role already has an active turn. Once that turn
/// settles, the healthy control admits that same queued input.
#[test]
fn machinery_wake_queue_and_claim_have_distinct_receipts() -> Result<()> {
    const NAME: &str = "journal::routing_tests::manager_planted::machinery_wake_queue_and_claim_have_distinct_receipts";
    if in_child(NAME)? {
        return Ok(());
    }
    block_on(async {
        let h = configured("machinery-wake-custody")?;
        h.journal.transact(|db| {
            let tx = db.transaction()?;
            wakes::tick(&tx, 1_000)?;
            tx.commit()?;
            Ok(())
        }).await?;
        h.journal.transact(|db| {
            crate::input_queue::submit(db, RUN, Submission {
                id: EntityId("manager-already-running".into()),
                target: EntityId(ROLE.into()),
                parts: vec![Part::Text { text: "Check the carried decision.".into() }],
                expected_turn_id: None,
                cause_seq: None,
            })?;
            Ok(())
        }).await?;
        let active = crate::journal_actor::claim(&h.journal).await?;
        assert!(active.is_some(), "expected the first Manager input to reserve a turn");
        emit(&h.journal, "job.failed", json!({"id": "eval-job"})).await?;
        let id = h.journal.transact(|db| {
            let tx = db.transaction()?;
            let fired = wakes::tick(&tx, 2_000)?;
            let [wake] = fired.fired.as_slice() else {
                anyhow::bail!("expected one Manager job signal wake");
            };
            assert_eq!(wake.role, ROLE);
            let id = format!("{}{}", wakes::WOKEN_INPUT_PREFIX, wake.seq);
            assert!(crate::input_queue::is_queued(&tx, RUN, &id)?);
            tx.commit()?;
            Ok(id)
        }).await?;
        let count_for = |kind: &str| -> Result<i64> {
            Ok(h.reader.query_row(
                "SELECT COUNT(*) FROM events WHERE run=?1 AND kind=?2 AND json_extract(payload,'$.id')=?3",
                params![RUN, kind, id],
                |row| row.get(0),
            )?)
        };
        assert_eq!(count_for("input.queued")?, 1);
        assert_eq!(count_for("input.admitted")?, 0);
        assert!(crate::journal_actor::claim(&h.journal).await?.is_none());
        assert_eq!(count_for("input.admitted")?, 0);
        let (settled, _) = run_claimed_input(&h.journal, active, &[]).await?;
        assert_eq!(settled, "manager-already-running");
        assert!(crate::journal_actor::claim(&h.journal).await?.is_some());
        assert_eq!(count_for("input.admitted")?, 1);
        Ok(())
    })
}
