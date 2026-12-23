//! 05B/09B (qra23, qra39): Core's empty step while its own delegation is pending ends the turn
//! cleanly; an empty step with nothing pending is still the provider fault. The live adapters
//! raise `empty_step_output` before the runtime sees the receipt unless the request says the
//! step is awaiting its subagents, so the transport here behaves like them.

use super::*;

/// Answers every step with no text and no function call, as the adapters do: an unmarked
/// empty answer is `empty_step_output`; a request marked `awaiting_wake` is admitted.
#[derive(Default)]
struct Silent {
    requests: Vec<serde_json::Value>,
}

impl StepTransport for Silent {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let request: serde_json::Value = serde_json::from_str(request.get())?;
        let marked = request["awaiting_wake"] == serde_json::Value::Bool(true);
        self.requests.push(request);
        if !marked {
            anyhow::bail!("step_fault: empty_step_output: response carried no text and no function call");
        }
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_0","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_0","step":0,"messages":[],"usage":{{"input_tokens":20,"output_tokens":0,"total_tokens":20}},"fixture":false,"history_verified":false,"function_calls":[]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

fn fact(journal: &Journal, kind: &str, turn: &str, payload: serde_json::Value) -> Result<i64> {
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        let seq = crate::journal::append_explicit(
            &tx, RUN, kind, journal.cause, payload,
            crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Engine, cause: crate::run_facts::CauseRef::Turn(turn),
                subject: crate::run_facts::SubjectId::Turn(turn), turn: Some(turn), kind_version: 1,
            },
        )?;
        tx.commit()?;
        Ok(seq)
    })
}

/// Core opens a subagent (as Core's delegate call does) and the node reports its status.
fn open_node(journal: &Journal, name: &str, status: &str) -> Result<()> {
    let node_turn = format!("node-{name}");
    fact(journal, "node.opened", TURN, serde_json::json!({"display_name": name, "class": "subagent"}))?;
    fact(journal, "node.status", &node_turn, serde_json::json!({"node": name, "status": status, "turn": node_turn}))?;
    Ok(())
}

/// The node settles: its result is queued in Core's inbox, consumed by Core's step or not yet.
fn settle_node(journal: &Journal, name: &str, consumed: bool) -> Result<()> {
    let node_turn = format!("node-{name}");
    fact(journal, "node.closed", &node_turn, serde_json::json!({"node": name, "status": "completed"}))?;
    let seq = fact(journal, "agent.message", &node_turn, serde_json::json!({
        "from": name, "to": "core", "mode": "queue", "settlement_cause": "completed",
        "summary": format!("Subagent {name} completed: done"),
    }))?;
    locked(&journal.db, |db| {
        db.execute(
            "INSERT INTO inbox(run,seq,recipient,message,consumed) VALUES(?1,?2,'core',?3,?4)",
            rusqlite::params![RUN, seq, format!("Subagent {name} completed: done"), consumed.then_some(seq + 1)],
        )?;
        Ok(())
    })
}

fn kinds(journal: &Journal) -> Result<Vec<String>> {
    locked(&journal.db, |db| Ok(db.prepare("SELECT kind FROM events WHERE run=?1 ORDER BY seq")?
        .query_map([RUN], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?))
}

async fn run(journal: &Journal, transport: &mut Silent) -> Result<StepLoopOutcome> {
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    drive(&journal.db, &registry, &turn(journal, &user), transport).await
}

fn awaiting(journal: &Journal) -> Result<serde_json::Value> {
    let payload: String = locked(&journal.db, |db| Ok(db.query_row(
        "SELECT payload FROM events WHERE run=?1 AND kind=?2", [RUN, crate::awaiting_wake::KIND], |row| row.get(0))?))?;
    Ok(serde_json::from_str(&payload)?)
}

async fn ends_cleanly_awaiting(journal: &Journal, pending: &[&str]) -> Result<()> {
    let mut transport = Silent::default();
    let outcome = run(journal, &mut transport).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "the empty step was not a clean end");
    assert_eq!(transport.requests.len(), 1);
    assert_eq!(transport.requests[0]["awaiting_wake"], true, "the request did not say it awaits its subagents");
    assert_eq!(awaiting(journal)?, serde_json::json!({"step": 0, "pending": pending}));
    assert!(!kinds(journal)?.iter().any(|kind| kind == "message.completed"), "an empty step wrote a message");
    // A client reopening before the Core wake fires reads the waiting fact from history.
    let snapshot = locked(&journal.db, |db| crate::history::snapshot(db, RUN, None, None))?;
    let replayed = serde_json::to_value(&snapshot)?.to_string();
    assert!(replayed.contains(crate::awaiting_wake::KIND), "{replayed}");
    for name in pending {
        assert!(replayed.contains(&format!("\\\"{name}\\\"")) || replayed.contains(&format!("\"{name}\"")), "{name}: {replayed}");
    }
    Ok(())
}

#[tokio::test]
async fn qra23_one_running_subagent_lets_core_end_its_step_empty() -> Result<()> {
    let journal = journal("awaiting-qra23")?;
    open_node(&journal, "sales-review", "pending_init")?;
    fact(&journal, "node.status", "node-sales-review", serde_json::json!({"node": "sales-review", "status": "running"}))?;
    ends_cleanly_awaiting(&journal, &["sales-review"]).await
}

#[tokio::test]
async fn qra39_three_subagents_pending_or_running_let_core_end_its_step_empty() -> Result<()> {
    let journal = journal("awaiting-qra39")?;
    open_node(&journal, "intake", "running")?;
    open_node(&journal, "packing", "running")?;
    open_node(&journal, "returns", "pending_init")?;
    ends_cleanly_awaiting(&journal, &["intake", "packing", "returns"]).await
}

#[tokio::test]
async fn a_settled_subagent_stays_pending_until_its_result_reaches_core() -> Result<()> {
    let journal = journal("awaiting-undelivered")?;
    open_node(&journal, "intake", "running")?;
    open_node(&journal, "packing", "running")?;
    settle_node(&journal, "intake", true)?;
    open_node(&journal, "returns", "running")?;
    // Closed, but its result still waits in Core's inbox: the wake turn delivers it.
    settle_node(&journal, "returns", false)?;
    let mut transport = Silent::default();
    let outcome = run(&journal, &mut transport).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(awaiting(&journal)?, serde_json::json!({"step": 0, "pending": ["packing", "returns"]}));
    Ok(())
}

#[tokio::test]
async fn an_empty_step_once_every_result_was_delivered_is_still_a_fault() -> Result<()> {
    let journal = journal("awaiting-delivered")?;
    open_node(&journal, "intake", "running")?;
    settle_node(&journal, "intake", true)?;
    let mut transport = Silent::default();
    let error = run(&journal, &mut transport).await.err().map(|error| format!("{error:#}")).unwrap_or_default();
    assert!(error.contains("empty_step_output"), "{error}");
    assert_eq!(transport.requests[0].get("awaiting_wake"), None);
    assert!(!kinds(&journal)?.iter().any(|kind| kind == crate::awaiting_wake::KIND));
    Ok(())
}

#[tokio::test]
async fn an_empty_step_with_nothing_pending_is_still_a_fault() -> Result<()> {
    let journal = journal("empty-fault")?;
    let mut transport = Silent::default();
    let error = run(&journal, &mut transport).await.err().map(|error| format!("{error:#}")).unwrap_or_default();
    assert!(error.contains("empty_step_output"), "{error}");
    assert!(!kinds(&journal)?.iter().any(|kind| kind == crate::awaiting_wake::KIND));
    Ok(())
}
