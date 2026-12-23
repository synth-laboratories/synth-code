//! Panel agent tools through `ToolRegistry::dispatch`: happy path, refusals and replay.
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface, refused};
use anyhow::Result;
use rusqlite::{Connection, Transaction, params};
use serde::Serialize;
use std::path::PathBuf;

#[expect(
    clippy::disallowed_types,
    reason = "tests read tool replies and fixtures at the JSON wire boundary"
)]
type WireJson = serde_json::Value;

const RUN: &str = "ui-tools-run";
const IDENTITY: &str = "ui-tools-run/turn-1";
const TURN: &str = "turn-1";
const PANEL: &str = "agent.panel_requested";
const STATUS: &str = r#"{"status":{"text":"two jobs","state":"running","watch":["a","b"],"wake_on_settled":false}}"#;

#[derive(Serialize)]
struct Empty {}

struct Journal {
    dir: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn journal(label: &str, grant: bool) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "ui-tools-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let policy = crate::agent_tools::policy_with_side_grant(if grant {
        r#""set_workflow_status", "hide_monitor", "open_side_agent_panel", "ui_manage""#
    } else {
        ""
    })?;
    std::fs::write(dir.join("synth-code.toml"), policy)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    #[cfg(feature = "public-edition")] // lane:pubedition: these runs exercise pack-on mechanics (SYN-6299)
    crate::edition::test_pack_on(&tx, RUN)?;
    tx.commit()?;
    Ok(Journal { dir, db, cause })
}

fn dispatch(tx: &Transaction, cause: i64, call_id: &str, name: &str, arguments: &str) -> Result<ToolDispatch> {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(
        tx,
        &StepContext { run: RUN, identity: IDENTITY, step: 0, turn: TURN, actor: "side", cause },
        &ToolCall { call_id, name, arguments },
    )
}

fn panels(tx: &Transaction) -> Result<Vec<WireJson>> {
    let mut statement = tx.prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?;
    let rows = statement
        .query_map([RUN, PANEL], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    rows.iter().map(|row| Ok(serde_json::from_str(row)?)).collect()
}

const CALLS: [(&str, &str); 3] =
    [("set_workflow_status", STATUS), ("hide_monitor", "{}"), ("open_side_agent_panel", "{}")];

#[test]
fn each_panel_tool_journals_the_fact_the_tui_renders() -> Result<()> {
    let mut journal = journal("happy", true)?;
    let tx = journal.db.transaction()?;
    for (index, (name, args)) in CALLS.iter().enumerate() {
        let dispatch = dispatch(&tx, journal.cause, &format!("c{index}"), name, args)?;
        assert!(matches!(dispatch, ToolDispatch::Completed { .. }), "{name}: {dispatch:?}");
    }
    let facts = panels(&tx)?;
    assert_eq!(facts.len(), 3);
    assert_eq!(facts[0]["panel"], "monitor");
    assert_eq!(
        facts[0]["status"],
        serde_json::json!({"text":"two jobs","state":"running","watch":["a","b"],"wake_on_settled":false})
    );
    assert_eq!(facts[1]["panel"], "monitor");
    // Present and null: `terminal_journal.py` indexes `payload["status"]` and clears on null.
    assert!(facts[1].get("status").is_some_and(WireJson::is_null));
    assert_eq!(facts[2]["panel"], "side_agent");
    for fact in &facts {
        assert!(fact["tool_id"].is_string());
    }
    Ok(())
}

#[test]
fn panel_tools_are_advertised_and_ui_manage_is_not() -> Result<()> {
    // Guard: dropping a tool from `AgentTool::dispatches` unadvertises it; adding `UiManage`
    // advertises a tool with no agent consumer.
    let names: Vec<_> =
        ToolRegistry::new(ToolSurface::WorkspaceAndAgent).definitions()?.into_iter().map(|t| t.name).collect();
    for (name, _) in CALLS {
        assert!(names.contains(&name), "{name}");
    }
    assert!(!names.contains(&"ui_manage"));
    Ok(())
}

#[test]
fn ungranted_panel_tools_refuse_and_journal_nothing() -> Result<()> {
    // Guard: removing the registry's agent-tool grant check lets these journal.
    let mut journal = journal("ungranted", false)?;
    let tx = journal.db.transaction()?;
    for (name, args) in CALLS {
        assert_eq!(dispatch(&tx, journal.cause, "c1", name, args)?, refused(ToolRefusalCode::ToolNotGranted), "{name}");
    }
    assert!(panels(&tx)?.is_empty());
    Ok(())
}

#[test]
fn unknown_fields_and_bad_states_refuse_typed() -> Result<()> {
    // Guard: dropping `deny_unknown_fields` on `NoArgs`/`WorkflowStatus`/`SetWorkflowStatusArgs`
    // accepts these.
    let mut journal = journal("args", true)?;
    let tx = journal.db.transaction()?;
    for (name, args) in [
        ("hide_monitor", r#"{"x":1}"#),
        ("open_side_agent_panel", r#"{"panel":"monitor"}"#),
        ("set_workflow_status", r#"{"status":null,"extra":true}"#),
        ("set_workflow_status", r#"{"status":{"text":"t","state":"running","watch":[],"wake_on_settled":false,"x":1}}"#),
        ("set_workflow_status", r#"{"status":{"text":"t","state":"exploded","watch":[],"wake_on_settled":false}}"#),
        ("set_workflow_status", "{}"),
    ] {
        assert_eq!(
            dispatch(&tx, journal.cause, "c1", name, args)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid),
            "{name} {args}"
        );
    }
    assert!(panels(&tx)?.is_empty());
    Ok(())
}

#[test]
fn settle_wake_request_is_refused_until_a_temper_path_schedules_it() -> Result<()> {
    // Guard: dropping the `wake_on_settled` check journals a monitor promising a wake no one fires.
    let mut journal = journal("wake", true)?;
    let tx = journal.db.transaction()?;
    let args = r#"{"status":{"text":"t","state":"waiting","watch":["a"],"wake_on_settled":true}}"#;
    let dispatch = dispatch(&tx, journal.cause, "c1", "set_workflow_status", args)?;
    assert_eq!(dispatch, refused(ToolRefusalCode::MonitorWakeUnavailable));
    assert_eq!(
        dispatch.settled_output().as_deref(),
        Some(r#"{"status":"refused","code":"monitor_wake_unavailable"}"#)
    );
    assert!(panels(&tx)?.is_empty());
    Ok(())
}

#[test]
fn replayed_panel_calls_return_the_recorded_output_and_journal_once() -> Result<()> {
    // Guard: dropping `once` in `request` journals a second fact on replay.
    let mut journal = journal("replay", true)?;
    let tx = journal.db.transaction()?;
    for (name, args) in CALLS {
        let call_id = format!("replay-{name}");
        let first = dispatch(&tx, journal.cause, &call_id, name, args)?;
        let again = dispatch(&tx, journal.cause, &call_id, name, args)?;
        assert_eq!(first, again, "{name}");
    }
    assert_eq!(panels(&tx)?.len(), 3);
    Ok(())
}
