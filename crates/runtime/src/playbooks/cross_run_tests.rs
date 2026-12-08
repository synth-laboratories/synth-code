//! SYN-6432 cross-run survival on a real journal: in run A the Manager's real step loop calls
//! `playbook_append_lesson` citing a journal fact; in run B of the same workspace journal the
//! Manager's assembled context carries that lesson and the turn records the revision it read.

use anyhow::{Context, Result};
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use std::path::PathBuf;
use std::sync::Mutex;

use crate::step_loop::{StepTransport, drive_cancellable};
use crate::step_receipt::StepReceipt;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use crate::turn_context::docs::{DocKind, instructions, record, recorded};

const RUN_A: &str = "playbook-cross-a";
const RUN_B: &str = "playbook-cross-b";
const AGENT: &str = "manager";
const LESSON: &str = "a retry loop steer was heeded within one heartbeat";

#[derive(Serialize)]
struct Empty {}

struct Workspace {
    dir: PathBuf,
    db: Mutex<Connection>,
}

impl Drop for Workspace {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn workspace() -> Result<Workspace> {
    let dir = std::env::temp_dir().join(format!(
        "playbook-cross-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    // The shipped policy: the playbook tools are in `[temper.tools.sideagent]`.
    std::fs::write(dir.join("synth-code.toml"), include_str!("../../synth-code.toml"))?;
    let db = crate::journal::open(&dir)?;
    Ok(Workspace { dir, db: Mutex::new(db) })
}

fn with<R>(workspace: &Workspace, work: impl FnOnce(&mut Connection) -> Result<R>) -> Result<R> {
    let mut db = workspace.db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
    work(&mut db)
}

/// Start `run` with the shipped default agents and open the Manager's turn `turn`, recording
/// its context docs as `step_turn_started` does. Returns the run's `run.started` seq.
fn start(workspace: &Workspace, run: &str, turn: &str) -> Result<i64> {
    with(workspace, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [run])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [run])?;
        let cause = crate::journal::append_test_fact(&tx, run, "run.started", 0, Empty {})?;
        let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
        let agents = crate::profile_agents::defaults().map_err(|refusal| anyhow::anyhow!(refusal.code()))?;
        crate::profile_agents::store::seed(&tx, run, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
        tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,?,?)", params![run, turn, AGENT, cause])?;
        record(&tx, run, turn)?;
        tx.commit()?;
        Ok(cause)
    })
}

/// Step `n` returns `calls[n]` as its function calls (none past the end); records each request.
struct Scripted {
    calls: Vec<String>,
    sent: Vec<String>,
}

impl StepTransport for Scripted {
    async fn send(&mut self, request: &RawValue, key: &str) -> Result<StepReceipt> {
        self.sent.push(request.get().to_owned());
        let step = self.sent.len() - 1;
        let calls = self.calls.get(step).cloned().unwrap_or_default();
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"ok","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

#[derive(Deserialize)]
struct SentRequest {
    instructions: String,
}

/// Drive the Manager's turn through the real step loop; returns the requests it sent.
async fn drive(workspace: &Workspace, run: &str, turn: &str, cause: i64, calls: Vec<String>) -> Result<Vec<SentRequest>> {
    let (role, text) = with(workspace, |db| {
        let role = crate::step_surface::run_step_role(db, run, AGENT)?;
        Ok((role, instructions(db, run, turn, role)?))
    })?;
    let owned = crate::step_surface::step_turn(run, turn, AGENT, role, &text, "Cross-run fixture", cause)?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut transport = Scripted { calls, sent: Vec::new() };
    drive_cancellable(&workspace.db, &registry, &owned.view(), &mut transport, &|| false).await?;
    transport.sent.iter().map(|sent| Ok(serde_json::from_str(sent)?)).collect()
}

fn append_call(cause: i64) -> Result<String> {
    let arguments = serde_json::json!({"agent": AGENT, "text": LESSON, "cites": [cause]}).to_string();
    Ok(serde_json::json!({"call_id": "lesson-1", "name": "playbook_append_lesson", "arguments": arguments}).to_string())
}

/// The playbook doc a turn recorded: `(revision, state)`.
fn playbook_doc(workspace: &Workspace, run: &str, turn: &str) -> Result<(Option<i64>, String)> {
    let docs = with(workspace, |db| recorded(db, run, turn))?;
    let doc = docs.into_iter().find(|doc| doc.kind == DocKind::Playbook).context("no playbook doc recorded")?;
    Ok((doc.revision, doc.state))
}

#[tokio::test]
async fn a_lesson_from_run_a_is_in_run_b_context_with_its_revision_recorded() -> Result<()> {
    let workspace = workspace()?;
    let cause_a = start(&workspace, RUN_A, "a-1")?;
    assert_eq!(playbook_doc(&workspace, RUN_A, "a-1")?, (Some(1), "used".to_owned()), "run A reads the seed");
    let sent_a = drive(&workspace, RUN_A, "a-1", cause_a, vec![append_call(cause_a)?]).await?;
    assert_eq!(sent_a.len(), 2, "the lesson call, then a final step");
    assert!(!sent_a[0].instructions.contains(LESSON), "run A's turn started before the lesson");
    let (author, operation, cites_run): (String, String, String) = with(&workspace, |db| {
        Ok(db.query_row(
            "SELECT author,operation,run FROM playbook_revisions WHERE agent=? AND rev=2",
            [AGENT],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )?)
    })?;
    assert_eq!((author.as_str(), operation.as_str(), cites_run.as_str()), ("agent:manager", "lesson", RUN_A));

    // Run B: a new run in the same workspace journal.
    let cause_b = start(&workspace, RUN_B, "b-1")?;
    // Guard: `store::current` reads the latest revision by agent, never by run.
    assert_eq!(playbook_doc(&workspace, RUN_B, "b-1")?, (Some(2), "used".to_owned()));
    let sent_b = drive(&workspace, RUN_B, "b-1", cause_b, Vec::new()).await?;
    let cited = format!("- [{RUN_A}] {LESSON} (facts: {cause_a})");
    assert!(sent_b[0].instructions.contains(&cited), "run B's assembled context lacks run A's lesson");
    Ok(())
}
