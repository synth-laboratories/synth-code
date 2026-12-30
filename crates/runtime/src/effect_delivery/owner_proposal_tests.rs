//! Which effects a client may propose for the person, over the same command every client uses.

use crate::domain_refusal::DomainRefusalCode;
use crate::fault::{Refusal, RefusalCode};
use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};

const RUN: &str = "owner-proposal-run";
const REVISION: &str = "0000000000000000000000000000000000000000000000000000000000000000";

fn journal(name: &str) -> Result<(std::path::PathBuf, Connection)> {
    let directory = std::env::temp_dir().join(format!("owner-proposal-{name}-{}", std::process::id()));
    std::fs::create_dir_all(&directory)?;
    let mut db = crate::journal::open(&directory)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?1,'active')", [RUN])?;
    crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.commit()?;
    Ok((directory, db))
}

fn propose(db: &mut Connection, action: &str) -> Result<Value> {
    let content = match action {
        "count_bytes" => "",
        "command_run" => r#"{"command":{"kind":"argv","argv":["true"]},"writes":[],"network":"off"}"#,
        _ => "{}",
    };
    propose_content(db, action, content)
}

fn propose_content(db: &mut Connection, action: &str, content: &str) -> Result<Value> {
    let before = matches!(action, "replace" | "count_bytes").then_some(REVISION);
    let effect = format!("ask-{}", action.replace('_', "-"));
    let request = serde_json::from_value(json!({"version": 1, "run": RUN, "command": {
        "op": "propose", "cause": 1, "action": action, "before": before,
        "effect": effect, "name": format!("{effect}.json"), "content": content,
    }}))?;
    crate::journal::apply(db, request)
}

fn proposals(db: &Connection) -> Result<i64> {
    Ok(db.query_row("SELECT count(*) FROM effects WHERE run=?1", [RUN], |row| row.get(0))?)
}

#[test]
fn a_client_may_ask_for_what_a_person_asks_for_by_hand() -> Result<()> {
    let (directory, mut db) = journal("asked")?;
    let asked = ["create", "replace", "count_bytes", "workspace_compare", "memory_adopt", "command_run"];
    for action in asked {
        propose(&mut db, action)?;
    }
    assert_eq!(proposals(&db)?, i64::try_from(asked.len())?);
    drop(db);
    std::fs::remove_dir_all(directory)?;
    Ok(())
}

#[test]
fn a_command_that_no_view_can_read_leaves_no_card() -> Result<()> {
    let (directory, mut db) = journal("unreadable")?;
    for content in ["text", "{}", r#"{"writes":[],"network":"off"}"#, r#"{"command":{},"writes":[],"network":"maybe"}"#] {
        let Err(error) = propose_content(&mut db, "command_run", content) else {
            anyhow::bail!("{content}: accepted");
        };
        assert!(error.downcast_ref::<Refusal>().is_some(), "{content}: {error:#}");
    }
    assert_eq!(proposals(&db)?, 0);
    drop(db);
    std::fs::remove_dir_all(directory)?;
    Ok(())
}

#[test]
fn an_effect_that_only_a_turn_asks_for_leaves_no_card() -> Result<()> {
    let (directory, mut db) = journal("turn")?;
    for action in [
        "automation", "agent_profile", "monitor_probe", "mcp_call", "plugin_read", "read_external",
        "hillclimb_launch", "glyph_mount", "workspace_evaluate", "enable_pack", "script_launch",
        "box_agent_launch",
    ] {
        let Err(error) = propose(&mut db, action) else {
            anyhow::bail!("{action}: a client's proposal was accepted");
        };
        let code = error.downcast_ref::<Refusal>().map(|refusal| refusal.code);
        assert!(matches!(code, Some(RefusalCode::Domain(DomainRefusalCode::InvalidTargetOrEffect))), "{action}: {error:#}");
    }
    assert_eq!(proposals(&db)?, 0);
    drop(db);
    std::fs::remove_dir_all(directory)?;
    Ok(())
}
