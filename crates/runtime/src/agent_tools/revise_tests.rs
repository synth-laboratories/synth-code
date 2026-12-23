//! SYN-6432 / SYN-6435: live revision is owner-granted. The shipped `[temper.tools.sideagent]`
//! pool holds `agent_revise` and `agent_rollback`, but no shipped entry lists them, so a side step
//! is offered them only when an owner-authored profile entry does. Every test here runs under the
//! shipped policy (no workspace `synth-code.toml`), so reverting the pool line fails them.
use super::*;
use crate::profile_agents::{AgentEntry, ToolCatalog, applied, store};

const REVISE_TOOLS: [&str; 2] = ["agent_revise", "agent_rollback"];
const MANAGER: &str = "manager";

fn catalog() -> ToolCatalog<'static> {
    ToolCatalog::new(crate::tool_registry::catalog_names())
}

/// What an owner authors: the shipped agents, with the Manager's entry also listing the revise tools.
fn owner_granted() -> Result<Vec<AgentEntry>> {
    let mut agents = crate::profile_agents::defaults()?;
    for entry in agents.iter_mut().filter(|entry| entry.name == MANAGER) {
        entry.tools.extend(REVISE_TOOLS.map(String::from));
    }
    Ok(agents)
}

fn seeded(label: &str, agents: &[AgentEntry]) -> Result<Journal> {
    let mut journal = journal(label, None)?;
    let tx = journal.db.transaction()?;
    store::seed(&tx, RUN, agents, &catalog(), &store::ChangeActor::User)?;
    tx.commit()?;
    Ok(journal)
}

fn offered(tx: &Transaction, actor: &str) -> Result<Vec<&'static str>> {
    Ok(registry().side_definitions(tx, RUN, actor)?.into_iter().map(|tool| tool.name).collect())
}

fn staged_rows(tx: &Transaction) -> Result<i64> {
    Ok(tx.query_row("SELECT count(*) FROM agent_profile_staged WHERE run=?", [RUN], |r| r.get(0))?)
}

/// The `change.op` of the `agent.profile.applied` fact for `version`.
fn applied_op(tx: &Transaction, version: i64) -> Result<String> {
    Ok(tx.query_row(
        "SELECT json_extract(payload,'$.change.op') FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.version')=?",
        params![RUN, applied::AGENT_PROFILE_APPLIED, version],
        |r| r.get(0),
    )?)
}

/// A turn boundary on a fresh side turn row; returns the version it runs under.
fn boundary(tx: &Transaction, turn: &str, cause: i64) -> Result<i64> {
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, turn, cause])?;
    let version = store::begin_turn(tx, RUN, turn)?;
    applied::record(tx, RUN, turn)?;
    Ok(version)
}

#[test]
fn owner_granted_entry_revises_live_and_rolls_back_under_approval() -> Result<()> {
    // Guard: dropping the pool line from the shipped `[temper.tools.sideagent]` leaves both tools
    // unoffered and the revise call `tool_not_granted`.
    let mut journal = seeded("revise-owner", &owner_granted()?)?;
    let tx = journal.db.transaction()?;
    let names = offered(&tx, MANAGER)?;
    for tool in REVISE_TOOLS {
        assert!(names.contains(&tool), "{tool} not offered to an owner-granted entry: {names:?}");
    }
    // A self prompt revision is allowed without approval (§0.1) and stages for the next boundary.
    let manager = step(MANAGER, journal.cause);
    let revise = r#"{"agent":"manager","revision":{"field":"prompt","value":{"inline":{"text":"check every minute"}}},"reason":"owner asked"}"#;
    let staged = registry().dispatch(&tx, &manager, &call("r1", "agent_revise", revise))?;
    assert_eq!(
        staged.settled_output().as_deref(),
        Some(r#"{"status":"complete","output":{"outcome":"staged","base_version":1,"applies_at":"next_turn_boundary"}}"#)
    );
    assert_eq!(boundary(&tx, "turn-2", journal.cause)?, 2);
    assert_eq!(applied_op(&tx, 2)?, "revise");
    // Rollback keeps its approval gate: it proposes, stages nothing until the user approves.
    let ToolDispatch::AwaitingApproval { effect_id, digest } =
        registry().dispatch(&tx, &manager, &call("r2", "agent_rollback", r#"{"reason":"owner undo"}"#))?
    else {
        anyhow::bail!("agent_rollback did not await the user's approval");
    };
    assert_eq!(staged_rows(&tx)?, 0);
    crate::effect_delivery::approve(&tx, RUN, &effect_id, &digest)?;
    tx.commit()?;
    let crate::effect_delivery::Step::Perform(pending) = crate::effect_delivery::execute(&mut journal.db, RUN, &effect_id, &|| {})?
    else {
        anyhow::bail!("approved rollback did not dispatch");
    };
    let db = &mut journal.db;
    let _finished = pending.perform(&mut |checkpoint| checkpoint.commit(db, &|| {}))?;
    let tx = journal.db.transaction()?;
    assert_eq!(boundary(&tx, "turn-3", journal.cause)?, 3);
    assert_eq!(applied_op(&tx, 3)?, "rollback");
    let restored = store::active(&tx, RUN)?.ok_or_else(|| anyhow::anyhow!("no active set"))?.agents;
    assert_eq!(Some(restored), store::at(&tx, RUN, 1)?, "rollback did not restore version 1");
    Ok(())
}

#[test]
fn shipped_entries_are_never_offered_live_revision() -> Result<()> {
    // Guard: listing either tool in a shipped entry (agents.default.json), or dropping the
    // `entry.tools` filter in `side_tools`, offers it here. `side_tools` is also what the step
    // loop admits, so an unoffered call is `tool_not_granted` (routing_tests/manager_revise.rs).
    let shipped = crate::profile_agents::defaults()?;
    let mut journal = seeded("revise-shipped", &shipped)?;
    let tx = journal.db.transaction()?;
    let pool = granted(&tx, RUN, MANAGER)?;
    for tool in REVISE_TOOLS {
        assert!(pool.iter().any(|name| name == tool), "{tool} left the sideagent pool");
    }
    for entry in &shipped {
        let effective = side_tools(&tx, RUN, &entry.name)?;
        let names = offered(&tx, &entry.name)?;
        for tool in REVISE_TOOLS {
            assert!(!entry.tools.iter().any(|name| name == tool), "shipped {} lists {tool}", entry.name);
            assert!(!effective.iter().any(|name| name == tool), "{} admits {tool}", entry.name);
            assert!(!names.contains(&tool), "{} is offered {tool}", entry.name);
        }
    }
    Ok(())
}
