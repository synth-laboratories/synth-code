//! What the owner's cards read of connected tools, and what the owner asks for on them.
use super::tests::*;
use super::*;
use crate::effect_delivery;
use crate::step_loop::StepLoopOutcome;
use serde_json::Value;

const WRITE: &str = r#"{"title":"Fix login"}"#;

fn read(fixture: &Fixture) -> Result<Value> {
    fixture.with_db(|db| Ok(serde_json::to_value(results::read(db, super::tests::RUN, None, None)?)?))
}

fn follow(fixture: &Fixture, call: &str, tool: &str, arguments: &str) -> Result<effect_delivery::ProposalReceipt> {
    // As a client sends it.
    let crate::protocol::Command::McpFollow(asked) = serde_json::from_value(json!({
        "op": "mcp.follow", "at": {"turn": TURN, "call": call}, "tool": tool, "arguments": serde_json::from_str::<Value>(arguments)?,
    }))? else {
        anyhow::bail!("another command");
    };
    fixture.with_db(|db| {
        let tx = db.transaction()?;
        let made = follow::propose(&tx, super::tests::RUN, asked)?;
        tx.commit()?;
        Ok(made)
    })
}

fn one(script: String) -> Adapter {
    Adapter { script: vec![script], requests: Vec::new(), fail_at: None }
}

#[tokio::test]
async fn the_data_of_a_result_is_read_from_the_journal_and_an_old_one_keeps_its_text() -> Result<()> {
    let fixture = Fixture::new("results")?;
    let registry = fixture.registry();
    fixture.mode("rows")?;
    let mut adapter = one(mcp_call("c1", "list_issues", r#"{"team":"ENG"}"#));
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    let hosts = fixture.log().len();
    let shown = read(&fixture)?;
    let call = &shown["calls"][0];
    assert_eq!((&call["state"], &call["server"], &call["tool"]), (&json!("answered"), &json!("linear"), &json!("list_issues")));
    assert_eq!(call["arguments"], json!({"team": "ENG"}));
    assert_eq!(call["answer"], json!({"is_error": false, "structured": {"rows": [{"id": "ENG-1"}, {"id": "ENG-2"}]}, "text": "", "cut": false}));
    assert_eq!(fixture.log().len(), hosts, "a card asked the server");

    let old = Fixture::new("results-old")?;
    assert!(matches!(drive(&old, &old.registry(), &mut one(mcp_call("c1", "list_issues", "{}"))).await?, StepLoopOutcome::Finished(_)));
    let answer = &read(&old)?["calls"][0]["answer"];
    assert_eq!((&answer["structured"], &answer["text"]), (&Value::Null, &json!("SECRET-ISSUE-TEXT ENG-1")));
    Ok(())
}

#[tokio::test]
async fn a_write_waits_for_the_owner_and_a_declined_one_says_so() -> Result<()> {
    let fixture = Fixture::new("results-write")?;
    let registry = fixture.registry();
    let mut adapter = one(mcp_call("c1", "save_issue", WRITE));
    let StepLoopOutcome::AwaitingApproval { effect_ids } = drive(&fixture, &registry, &mut adapter).await? else {
        anyhow::bail!("a write must park on an approval card");
    };
    let call = read(&fixture)?["calls"][0].clone();
    assert_eq!((&call["state"], &call["effect"], &call["answer"]), (&json!("needs_you"), &json!(effect_ids[0]), &Value::Null));
    fixture.with_db(|db| {
        let digest: String = db.query_row("SELECT digest FROM effects WHERE id=?", [&effect_ids[0]], |row| row.get(0))?;
        let tx = db.transaction()?;
        let _ = effect_delivery::deny(&tx, super::tests::RUN, &effect_ids[0], &digest)?;
        Ok(tx.commit()?)
    })?;
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(read(&fixture)?["calls"][0]["state"], "declined");
    Ok(())
}

#[tokio::test]
async fn the_owner_asks_on_a_card_and_nothing_is_sent_before_the_approval() -> Result<()> {
    let fixture = Fixture::new("follow")?;
    let registry = fixture.registry();
    let mut adapter = one(mcp_call("c1", "list_issues", "{}"));
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    let hosts = fixture.log().len();
    // Only a tool of the server and the catalog of that call, and only where a connected tool was called.
    assert!(follow(&fixture, "c1", "drop_everything", "{}").is_err());
    assert!(follow(&fixture, "c9", "save_issue", WRITE).is_err());
    let made = follow(&fixture, "c1", "save_issue", WRITE)?;
    let again = follow(&fixture, "c1", "save_issue", WRITE)?;
    assert_eq!(made.effect, again.effect, "a second press makes a second card");
    // The account of the turn that the card belongs to pays, whoever is signed in when the owner presses.
    let body: String = fixture.with_db(|db| Ok(db.query_row("SELECT body FROM effects WHERE id=?", [&made.effect], |row| row.get(0))?))?;
    let turn: Value = serde_json::from_str(&adapter.requests[0])?;
    assert_eq!(serde_json::from_str::<WriteBody>(&body)?.turn.as_deref(), turn["identity"].as_str());
    let shown = read(&fixture)?;
    assert!(shown.get("next_before").is_none());
    fixture.with_db(|db| {
        let page = |before| -> Result<Value> {
            Ok(serde_json::to_value(results::read(db, super::tests::RUN, before, Some(1))?)?)
        };
        let newest = page(None)?;
        assert_eq!(newest["calls"], json!([shown["calls"][1]]));
        assert_eq!(newest["omitted"], 1);
        let oldest = page(newest["next_before"].as_str())?;
        assert_eq!(oldest["calls"], json!([shown["calls"][0]]));
        assert_eq!(oldest["omitted"], 0);
        assert!(oldest.get("next_before").is_none());
        Ok(())
    })?;
    let asked = &shown["calls"][1];
    assert_eq!((&asked["owner"], &asked["state"], &asked["at"]["call"], &asked["effect"]),
               (&json!(true), &json!("needs_you"), &json!("c1"), &json!(made.effect)));
    assert_eq!(asked["arguments"], json!({"title": "Fix login"}));
    assert_eq!(fixture.log().len(), hosts, "the server was asked before the approval");

    let settle = |phase: &'static str, output: Option<&'static str>, effect: String| fixture.with_db(move |db| {
        db.execute("UPDATE effects SET phase=? WHERE id=?", params![phase, effect])?;
        db.execute("UPDATE file_actions SET output=? WHERE id=?", params![output, effect])?;
        Ok(())
    });
    settle("denied", None, made.effect.clone())?;
    let second = follow(&fixture, "c1", "save_issue", WRITE)?;
    assert_ne!(made.effect, second.effect, "after a No the owner can ask again");
    settle("succeeded", Some(r#"{"ok":true,"is_error":false,"content":[],"structured":{"saved":"ENG-3"}}"#), second.effect.clone())?;
    let shown = read(&fixture)?;
    assert_eq!((&shown["calls"][1]["state"], &shown["calls"][2]["state"]), (&json!("declined"), &json!("answered")));
    assert_eq!(shown["calls"][2]["answer"]["structured"], json!({"saved": "ENG-3"}));
    assert_eq!(follow(&fixture, "c1", "save_issue", WRITE)?.effect, second.effect, "an answer that is there is not asked for again");
    Ok(())
}

/// A client cannot make such a card by itself: the server and the catalog come from the call.
#[test]
fn a_client_cannot_propose_a_connected_tool() -> Result<()> {
    let fixture = Fixture::new("follow-raw")?;
    fixture.with_db(|db| {
        let tx = db.transaction()?;
        let refused = effect_delivery::propose(&tx, super::tests::RUN, ProposalInput {
            cause: 1,
            origin: ProposalOrigin::Owner,
            action: Action::McpCall,
            before: None,
            effect: "mcp-follow-raw".to_owned(),
            name: "mcp-follow-raw.json".to_owned(),
            content: "{}".to_owned(),
        });
        assert!(refused.is_err());
        Ok(())
    })
}

#[tokio::test]
async fn a_large_result_is_cut_and_the_newest_keeps_the_room() -> Result<()> {
    let fixture = Fixture::new("results-room")?;
    let registry = fixture.registry();
    fixture.mode("rows")?;
    let both = format!("{},{}", mcp_call("c1", "list_issues", "{}"), mcp_call("c2", "list_issues", "{}"));
    assert!(matches!(drive(&fixture, &registry, &mut one(both)).await?, StepLoopOutcome::Finished(_)));
    let large = json!({"status": "complete", "output": {"structured": {"note": "x".repeat(200 * 1024)}, "content": []}}).to_string();
    fixture.with_db(|db| Ok(db.execute("UPDATE turn_step_calls SET output=?", [large]).map(|_| ())?))?;
    let shown = read(&fixture)?;
    assert_eq!((&shown["calls"][0]["answer"]["cut"], &shown["calls"][1]["answer"]["cut"]), (&json!(true), &json!(false)));
    assert_eq!(shown["calls"][0]["answer"]["structured"], Value::Null);
    Ok(())
}

#[tokio::test]
async fn asked_by_models_evaluates_event_subqueries_after_limit() -> Result<()> {
    let fixture = Fixture::new("results-plan")?;
    let registry = fixture.registry();
    fixture.mode("rows")?;
    let both = format!("{},{}", mcp_call("c1", "list_issues", "{}"), mcp_call("c2", "list_issues", "{}"));
    assert!(matches!(drive(&fixture, &registry, &mut one(both)).await?, StepLoopOutcome::Finished(_)));
    fixture.with_db(|db| {
        let mut stmt = db.prepare(&format!("EXPLAIN QUERY PLAN {}", results::ASKED_BY_MODELS_SQL))?;
        let plan_lines = stmt
            .query_map(params![super::tests::RUN, i64::MAX, i64::MAX, "", 0_i64, "", 1_usize], |row| {
                row.get::<_, String>(3)
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let plan = plan_lines.join("\n");
        let materialize_pos = plan.find("MATERIALIZE m").ok_or_else(|| anyhow::anyhow!("missing MATERIALIZE m: {plan}"))?;
        let page_pos = plan.find("CO-ROUTINE page").ok_or_else(|| anyhow::anyhow!("missing CO-ROUTINE page: {plan}"))?;
        let events_pos = plan.find("events").ok_or_else(|| anyhow::anyhow!("missing events scan: {plan}"))?;
        assert!(materialize_pos < page_pos && page_pos < events_pos, "events scan must run after page LIMIT: {plan}");

        let full = serde_json::to_value(results::read(db, super::tests::RUN, None, None)?)?;
        let newest = serde_json::to_value(results::read(db, super::tests::RUN, None, Some(1))?)?;
        assert_eq!(newest["calls"], json!([full["calls"][1]]));
        assert_eq!(newest["omitted"], 1);
        assert!(newest["calls"][0]["seq"].is_i64());
        assert!(newest["calls"][0]["began"].is_string());
        assert!(newest["calls"][0]["ended"].is_string());
        let oldest = serde_json::to_value(results::read(db, super::tests::RUN, newest["next_before"].as_str(), Some(1))?)?;
        assert_eq!(oldest["calls"], json!([full["calls"][0]]));
        assert_eq!(oldest["omitted"], 0);
        Ok(())
    })
}
