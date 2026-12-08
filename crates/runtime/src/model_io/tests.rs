//! Guards of `model_io`: capture on stores both bodies for core and side steps and
//! dedups; capture off stores nothing; the cap stops capture with one typed fact.
use super::*;
use crate::journal::append_test_fact;
use crate::step_loop::{StepLoopOutcome, StepRole, StepTurn, StepTransport, drive_cancellable};
use crate::step_receipt::StepReceipt;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use rusqlite::Connection;
use serde_json::value::RawValue;
use std::path::PathBuf;
use std::sync::Mutex;

const RUN: &str = "capture-run";

#[derive(Serialize)]
struct Empty {}

struct Journal {
    dir: PathBuf,
    db: Mutex<Connection>,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn profile(trace: Option<&str>) -> Result<String> {
    let mut value: serde_json::Value = serde_json::from_str(include_str!("profile.fixture.json"))?;
    if let Some(capture) = trace {
        value["trace"] = serde_json::json!({ "capture": capture });
    }
    Ok(value.to_string())
}

fn journal(label: &str, trace: Option<&str>) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "model-io-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?,?,'r1',?)", params![RUN, cause, profile(trace)?])?;
    tx.commit()?;
    Ok(Journal { dir, db: Mutex::new(db), cause })
}

/// One scripted answer per step; no function calls, so each turn is one step.
struct Adapter {
    sent: usize,
}

impl StepTransport for Adapter {
    async fn send(&mut self, _request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let step = 0;
        self.sent += 1;
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

async fn run_turn(journal: &Journal, turn: &str, actor: &str, role: StepRole) -> Result<()> {
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let spec = StepTurn {
        run: RUN,
        turn,
        actor,
        role,
        provider: crate::roles::DispatchProvider::Inkling,
        model: crate::step_receipt::STEP_MODEL,
        effort: None,
        instructions: role.instructions(),
        user_input: &user,
        cause: journal.cause,
        byte_limit: 64 * 1024,
    };
    let outcome = drive_cancellable(&journal.db, &registry, &spec, &mut Adapter { sent: 0 }, &|| false).await?;
    anyhow::ensure!(matches!(outcome, StepLoopOutcome::Finished(_)), "turn {turn} did not finish");
    Ok(())
}

type Row = (String, u32, Option<String>, Option<String>);

fn rows(journal: &Journal) -> Result<Vec<Row>> {
    journal
        .transact_sync(|db| {
            let mut stmt = db.prepare(
                "SELECT turn,step,request_sha256,response_sha256 FROM step_model_io WHERE run=? ORDER BY turn,step",
            )?;
            let rows = stmt
                .query_map([RUN], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?
                .collect::<rusqlite::Result<Vec<Row>>>()?;
            Ok(rows)
        })
}

impl Journal {
    fn transact_sync<R>(&self, work: impl FnOnce(&mut Connection) -> Result<R>) -> Result<R> {
        let mut db = self.db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
        work(&mut db)
    }
}

fn blob(journal: &Journal, sha: &str) -> Result<Vec<u8>> {
    journal.transact_sync(|db| Ok(db.query_row("SELECT body FROM blobs WHERE sha256=?", [sha], |r| r.get(0))?))
}

#[tokio::test]
async fn capture_full_stores_request_and_response_for_core_and_side_steps() -> Result<()> {
    let journal = journal("full", Some("full"))?;
    run_turn(&journal, "core-1", "core", StepRole::Core).await?;
    run_turn(&journal, "side-1", "side", StepRole::Side).await?;
    let rows = rows(&journal)?;
    assert_eq!(rows.iter().map(|r| (r.0.as_str(), r.1)).collect::<Vec<_>>(), [("core-1", 0), ("side-1", 0)]);
    for (turn, _, request, response) in &rows {
        let request = blob(&journal, request.as_deref().ok_or_else(|| anyhow::anyhow!("{turn}: no request"))?)?;
        let response = blob(&journal, response.as_deref().ok_or_else(|| anyhow::anyhow!("{turn}: no response"))?)?;
        let request: serde_json::Value = serde_json::from_slice(&request)?;
        assert_eq!(request["kind"], "step", "{turn}");
        let response: serde_json::Value = serde_json::from_slice(&response)?;
        assert_eq!(response["messages"][0]["text"], "said 0", "{turn}");
    }
    let side_request: serde_json::Value = serde_json::from_slice(&blob(&journal, rows[1].2.as_deref().unwrap_or_default())?)?;
    assert_eq!(side_request["role"], "side");
    Ok(())
}

#[tokio::test]
async fn capture_off_and_absent_store_nothing() -> Result<()> {
    for trace in [Some("off"), None] {
        let journal = journal("off", trace)?;
        run_turn(&journal, "core-1", "core", StepRole::Core).await?;
        assert!(rows(&journal)?.is_empty(), "{trace:?}");
        let blobs: i64 = journal.transact_sync(|db| Ok(db.query_row("SELECT count(*) FROM blobs", [], |r| r.get(0))?))?;
        assert_eq!(blobs, 0, "{trace:?}");
    }
    Ok(())
}

#[test]
fn identical_bodies_dedup_and_charge_once() -> Result<()> {
    let journal = journal("dedup", Some("full"))?;
    journal.transact_sync(|db| {
        let tx = db.transaction()?;
        let first = capture(&tx, &StepKey { run: RUN, turn: "t", step: 0 }, journal.cause, Body::Request, b"{\"same\":1}")?;
        let again = capture(&tx, &StepKey { run: RUN, turn: "u", step: 0 }, journal.cause, Body::Request, b"{\"same\":1}")?;
        let (Captured::Stored { sha256: a, charged: 10 }, Captured::Stored { sha256: b, charged: 0 }) = (first, again) else {
            anyhow::bail!("expected one charged store and one free dedup");
        };
        assert_eq!(a, b);
        let blobs: i64 = tx.query_row("SELECT count(*) FROM blobs", [], |r| r.get(0))?;
        let used: i64 = tx.query_row("SELECT bytes FROM model_io_capture WHERE run=?", [RUN], |r| r.get(0))?;
        assert_eq!((blobs, used), (1, 10));
        Ok(())
    })
}

#[test]
fn cap_stops_capture_with_one_typed_fact_and_never_fails_the_step() -> Result<()> {
    let journal = journal("cap", Some("full"))?;
    journal.transact_sync(|db| {
        let tx = db.transaction()?;
        let key = |step| StepKey { run: RUN, turn: "t", step };
        let fits = capture_capped_at(&tx, &key(0), journal.cause, Body::Request, b"0123456789", 16)?;
        assert!(matches!(fits, Captured::Stored { charged: 10, .. }));
        let over = capture_capped_at(&tx, &key(1), journal.cause, Body::Request, b"abcdefghij", 16)?;
        assert_eq!(over, Captured::Capped);
        // Once capped, even a body that would fit is not stored.
        let after = capture_capped_at(&tx, &key(2), journal.cause, Body::Response, b"x", 16)?;
        assert_eq!(after, Captured::Capped);
        let facts: Vec<String> = tx
            .prepare("SELECT payload FROM events WHERE run=? AND kind=?")?
            .query_map(params![RUN, CAPTURE_CAPPED], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?;
        let [fact] = facts.as_slice() else { anyhow::bail!("expected one capped fact, saw {facts:?}") };
        let fact: serde_json::Value = serde_json::from_str(fact)?;
        assert_eq!((fact["used_bytes"].as_u64(), fact["attempted_bytes"].as_u64(), fact["max_bytes"].as_u64()), (Some(10), Some(10), Some(16)));
        let stored: i64 = tx.query_row("SELECT count(*) FROM step_model_io WHERE run=?", [RUN], |r| r.get(0))?;
        assert_eq!(stored, 1);
        Ok(())
    })
}

#[test]
fn shipped_cap_is_two_gib() {
    assert_eq!(TRACE_CAPTURE_SCENARIO_BYTES_MAX, 2 * 1024 * 1024 * 1024);
}

#[test]
fn unknown_capture_mode_is_refused_by_the_profile() {
    let raw = profile(Some("partial")).unwrap_or_default();
    assert!(crate::role_migration::profile(&raw).is_err());
}
