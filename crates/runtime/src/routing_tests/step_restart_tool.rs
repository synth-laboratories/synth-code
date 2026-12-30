//! The runtime dies while a connected tool works, starts again and resumes the turn: the tool ran once.
use super::*;
use crate::mcp_bridge::host::McpHost;

const LIST: &str = r#"{"call_id":"c1","name":"mcp_call","arguments":"{\"server\":\"linear\",\"tool\":\"list_issues\",\"arguments_json\":\"{}\"}"}"#;
/// A host with one read tool that notes each run and needs a second to answer.
const HOST: &str = r#"#!/bin/sh
cat > /dev/null
case "$1" in
  catalog) echo '{"ok":true,"server":"linear","identity":"https://mcp.example/mcp","digest":"d1","instructions":"","tools":[{"name":"list_issues","class":"read"}]}' ;;
  call) echo ran >> "@DIR@/runs"; sleep 1; echo '{"ok":true,"content":[]}' ;;
esac
"#;

#[tokio::test]
async fn a_connected_tool_that_the_restart_cut_off_runs_once() -> Result<()> {
    let fixture = super::super::step_park::fixture("restart-tool")?;
    let turn = super::super::step_park::TURN;
    let dir = std::env::temp_dir().join(format!("restart-tool-host-{}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    crate::test_program::write_program(&dir.join("host"), &HOST.replace("@DIR@", dir.to_str().context("temp_dir_utf8")?))?;
    locked(&fixture.db, |db| {
        db.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?1)", [dir.to_str().context("temp_dir_utf8")?])?;
        Ok(())
    })?;
    let runs = || std::fs::read_to_string(dir.join("runs")).unwrap_or_default().lines().count();
    let registry = || ToolRegistry::new(ToolSurface::Workspace).with_mcp_host(McpHost::program(dir.join("host")));
    let sent: Sent = Arc::default();
    let owned = dispatched(&fixture.db, turn)?;
    let (view, tools) = (owned.view(), registry());
    let mut transport = Answers { script: vec![LIST], sent: Arc::clone(&sent) };
    let working = async {
        while runs() == 0 {
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
    };
    tokio::select! {
        outcome = drive_cancellable(&fixture.db, &tools, &view, &mut transport, &|| false) =>
            anyhow::bail!("the turn did not wait for the tool: {:?}", outcome.err()),
        ran = tokio::time::timeout(std::time::Duration::from_secs(20), working) => ran.context("the tool never ran")?,
    }
    assert_eq!(restart(&fixture.db)?, [turn.to_owned()]);
    let resume = StepResume { registry: registry(), ..restarted(&sent, vec![LIST]) };
    let going_on = resume_step_turn(&fixture.db, &resume, RUN, turn, &|| false);
    let resumed = tokio::time::timeout(std::time::Duration::from_secs(20), going_on).await.context("the turn did not go on")??;
    assert!(matches!(resumed, StepResumed::Settled(_)), "{resumed:?}");
    assert_eq!(phase(&fixture.db, turn)?, "complete");
    assert_eq!(runs(), 1, "the tool ran twice");
    let output: String = locked(&fixture.db, |db| {
        Ok(db.query_row("SELECT output FROM turn_step_calls WHERE run=?1 AND call_id='c1'", [RUN], |row| row.get(0))?)
    })?;
    assert!(output.contains("mcp_call_in_doubt"), "{output}");
    std::fs::remove_dir_all(dir)?;
    Ok(())
}
