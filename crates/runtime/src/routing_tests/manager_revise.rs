//! SYN-6432 / SYN-6435 on the real stack: an owner ask submitted to the Manager is claimed as
//! its input, and a scripted model reply calls `agent_revise` then `agent_rollback` through
//! production `run_steps`. Real journal, production ticker, claim and side-step admission.
//! With an owner-authored entry granting the tools, the revision applies at the next turn
//! boundary (`agent.profile.applied`) and the rollback proposes an approval card; with the
//! shipped entry the same call is `tool_not_granted` and stages nothing.

use anyhow::Result;
use engine_core::input_queue::{Part, Submission};
use engine_core::lifecycle::EntityId;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

use super::manager::{Harness, RUN, ROLE, block_on, configured, configured_with, in_child, run_claimed_input};
use crate::step_loop::StepJournal as _;
use crate::wakes;

const REVISE: &str = r#"{"call_id":"c1","name":"agent_revise","arguments":"{\"agent\":\"manager\",\"revision\":{\"field\":\"prompt\",\"value\":{\"inline\":{\"text\":\"check every minute\"}}},\"reason\":\"owner asked\"}"}"#;
const ROLLBACK: &str = r#"{"call_id":"c1","name":"agent_rollback","arguments":"{\"reason\":\"owner asked to undo\"}"}"#;

/// The shipped agents with the Manager's entry also listing the revise tools (owner-authored).
fn owner_granted() -> Result<Value> {
    let mut agents: Value = serde_json::from_str(include_str!("../profile_agents/agents.default.json"))?;
    let entries = agents.as_array_mut().ok_or_else(|| anyhow::anyhow!("default agents are not a list"))?;
    for entry in entries.iter_mut().filter(|e| e["name"] == ROLE) {
        let tools = entry["tools"].as_array_mut().ok_or_else(|| anyhow::anyhow!("manager tools are not a list"))?;
        tools.extend([json!("agent_revise"), json!("agent_rollback")]);
    }
    Ok(agents)
}

/// Submit an owner ask to the Manager, claim it with a ticker pass at `at_ms` and run the
/// turn with `script`; returns the turn id.
async fn owner_ask(h: &Harness, id: &'static str, at_ms: i64, script: &'static [&'static str]) -> Result<String> {
    h.journal
        .transact(move |db| {
            crate::input_queue::submit(db, RUN, Submission {
                id: EntityId(id.into()),
                target: EntityId(ROLE.into()),
                parts: vec![Part::Text { text: "owner ask".into() }],
                expected_turn_id: None,
                cause_seq: None,
            })?;
            Ok(())
        })
        .await?;
    let fired = wakes::ticker::pass(&h.journal, at_ms).await?;
    Ok(run_claimed_input(&h.journal, fired.claim, script).await?.0)
}

/// `(state, output)` of the turn's first step call.
fn call(reader: &Connection, turn: &str) -> Result<(String, Option<String>)> {
    Ok(reader.query_row(
        "SELECT state,output FROM turn_step_calls WHERE run=? AND turn=? AND call_id='c1'",
        params![RUN, turn],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?)
}

fn count(reader: &Connection, sql: &str) -> Result<i64> {
    Ok(reader.query_row(sql, params![RUN], |r| r.get(0))?)
}

#[test]
fn owner_granted_manager_revises_then_proposes_rollback() -> Result<()> {
    if in_child("journal::routing_tests::manager_revise::owner_granted_manager_revises_then_proposes_rollback")? {
        return Ok(());
    }
    block_on(async {
        let h = configured_with("revise", Some(owner_granted()?))?;
        wakes::ticker::pass(&h.journal, 1_000).await?;
        let first = owner_ask(&h, "ask-revise", 2_000, &[REVISE]).await?;
        let (state, output) = call(&h.reader, &first)?;
        assert_eq!(state, "settled");
        assert_eq!(
            output.as_deref(),
            Some(r#"{"status":"complete","output":{"outcome":"staged","base_version":1,"applies_at":"next_turn_boundary"}}"#)
        );
        // The next Manager turn starts under the revision and journals it once.
        let second = owner_ask(&h, "ask-rollback", 3_000, &[ROLLBACK]).await?;
        let applied: (i64, String, String) = h.reader.query_row(
            "SELECT json_extract(payload,'$.version'),json_extract(payload,'$.change.op'),json_extract(payload,'$.turn')
             FROM events WHERE run=? AND kind='agent.profile.applied'",
            [RUN],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )?;
        assert_eq!(applied, (2, "revise".to_owned(), second.clone()));
        // Rollback keeps its approval gate: the call awaits a card and stages nothing.
        assert_eq!(call(&h.reader, &second)?.0, "awaiting_approval");
        let proposal: String = h.reader.query_row(
            "SELECT body FROM effects WHERE run=? AND id LIKE 'agent-profile-%'",
            [RUN],
            |r| r.get(0),
        )?;
        assert_eq!(serde_json::from_str::<Value>(&proposal)?["tool"], "agent_rollback");
        assert_eq!(count(&h.reader, "SELECT count(*) FROM agent_profile_staged WHERE run=?")?, 0);
        Ok(())
    })
}

#[test]
fn shipped_manager_cannot_revise_live() -> Result<()> {
    // Guard: the step loop admits only `side_tools` (pool ∩ entry tools); listing agent_revise in
    // the shipped Manager entry, or admitting the pool alone, stages this revision.
    if in_child("journal::routing_tests::manager_revise::shipped_manager_cannot_revise_live")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("revise-shipped")?;
        wakes::ticker::pass(&h.journal, 1_000).await?;
        let turn = owner_ask(&h, "ask-revise", 2_000, &[REVISE]).await?;
        assert_eq!(
            call(&h.reader, &turn)?,
            ("settled".to_owned(), Some(r#"{"status":"refused","code":"tool_not_granted"}"#.to_owned()))
        );
        assert_eq!(count(&h.reader, "SELECT count(*) FROM agent_profile_staged WHERE run=?")?, 0);
        Ok(())
    })
}
