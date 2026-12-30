//! A restart while a connected tool was at its host: the tool is not run a second time.
use super::tests::*;
use super::*;
use crate::step_loop::StepLoopOutcome;
use crate::tool_registry::ToolRegistry;
use std::time::Duration;

const LOST: &str = "mcp_call_in_doubt";

/// Drive until the host has the call, and drop the turn there, as a killed runtime does.
async fn killed_at_the_host(fixture: &Fixture, registry: &ToolRegistry, adapter: &mut Adapter, op: &str) -> Result<()> {
    fixture.mode("slow")?;
    let reached = async {
        while !fixture.log().iter().any(|line| line.starts_with(op)) {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    };
    tokio::select! {
        outcome = drive(fixture, registry, adapter) => anyhow::bail!("the turn went on: {:?}", outcome.err()),
        reached = tokio::time::timeout(Duration::from_secs(20), reached) => reached.context("the host never got the call")?,
    }
    fixture.mode("ok")
}

fn restart(fixture: &Fixture) -> Result<()> {
    fixture.with_db(|db| {
        let tx = db.transaction()?;
        lost::settle_interrupted(&tx, super::tests::RUN, TURN)?;
        Ok(tx.commit()?)
    })
}

fn sends(fixture: &Fixture, op: &str) -> usize {
    fixture.log().iter().filter(|line| line.starts_with(op)).count()
}

#[tokio::test]
async fn a_tool_at_its_host_is_lost_once_and_not_run_again() -> Result<()> {
    for (op, call) in [("call", mcp_call("c1", "list_issues", "{}")), ("run", mcp_run("c1", SCRIPT))] {
        let fixture = Fixture::new(&format!("lost-{op}"))?;
        let registry = fixture.registry();
        let mut adapter = Adapter { script: vec![call], requests: Vec::new(), fail_at: None };
        killed_at_the_host(&fixture, &registry, &mut adapter, op).await?;
        // A second restart before the turn went on changes nothing.
        restart(&fixture)?;
        restart(&fixture)?;
        assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)), "{op}");
        assert_eq!(sends(&fixture, op), 1, "{op} ran twice");
        assert!(adapter.requests[1].contains(LOST), "{op}: the model is told: {}", adapter.requests[1]);
        assert_eq!(fixture.count(CALL_SETTLED)?, 1, "{op}: one state");
    }
    Ok(())
}

/// The host takes the calls of a step in turn, so the second was never sent and may still run.
#[tokio::test]
async fn a_call_behind_the_lost_one_runs_once() -> Result<()> {
    let fixture = Fixture::new("lost-first")?;
    let registry = fixture.registry();
    let both = format!("{},{}", mcp_call("c1", "list_issues", "{}"), mcp_call("c2", "list_issues", "{}"));
    let mut adapter = Adapter { script: vec![both], requests: Vec::new(), fail_at: None };
    killed_at_the_host(&fixture, &registry, &mut adapter, "call").await?;
    restart(&fixture)?;
    assert!(matches!(drive(&fixture, &registry, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(sends(&fixture, "call"), 2);
    assert!(adapter.requests[1].contains(LOST) && adapter.requests[1].contains("SECRET-ISSUE-TEXT"));
    Ok(())
}

/// A search has no effect outside the catalog: the restart leaves it to run.
#[tokio::test]
async fn a_search_is_not_lost() -> Result<()> {
    let fixture = Fixture::new("lost-search")?;
    fixture.enable_workspace_server()?;
    let registry = fixture.registry();
    let search = serde_json::json!({"call_id":"c1","name":"mcp_search","arguments":r#"{"query":"issues","server":null}"#}).to_string();
    let mut adapter = Adapter { script: vec![search], requests: Vec::new(), fail_at: None };
    killed_at_the_host(&fixture, &registry, &mut adapter, "search").await?;
    restart(&fixture)?;
    assert_eq!(fixture.count(CALL_SETTLED)?, 0);
    Ok(())
}
