use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::path::PathBuf;

use crate::job_launch_custody::job_identity;
use crate::protocol::Request;

const RUN: &str = "code-stop-owner";
const WORKSPACE: &str = "/owner/workspace";
const OLD: &str = "merchant-transactions-export-2ab4305a";
const SUCCESSOR: &str = "merchant-transactions-export-f7db9ed6";

struct Fixture {
    directory: PathBuf,
    db: Connection,
}

impl Fixture {
    fn new() -> Result<Self> {
        let directory = std::env::temp_dir().join(format!(
            "job-stop-refusal-{}-{}", std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
        ));
        std::fs::create_dir_all(&directory)?;
        let mut db = crate::journal::open(&directory)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?1,'active')", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?1)", [WORKSPACE])?;
        tx.commit()?;
        Ok(Self { directory, db })
    }

    fn apply(&mut self, command: Value) -> Result<Value> {
        let request: Request = serde_json::from_value(json!({"version":2, "run":RUN, "viewer":null, "command":command}))?;
        crate::journal::apply_writer(&mut self.db, request, &crate::surface::Feed::default())?.into_wire()
    }

    fn events(&self, kind: &str) -> Result<Vec<String>> {
        let mut statement = self.db.prepare("SELECT payload FROM events WHERE run=?1 AND kind=?2 ORDER BY seq")?;
        let rows = statement.query_map([RUN, kind], |row| row.get(0))?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }

    fn job_events(&self, job: &str) -> Result<i64> {
        Ok(self.db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND json_extract(payload,'$.job')=?2",
            [RUN, job], |row| row.get(0),
        )?)
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.directory));
    }
}

fn bind(job: &str, operation: &str, witness: u8) -> Value {
    json!({
        "op":"job.launch.bind", "job":job, "operation":operation, "workspace":WORKSPACE,
        "request_sha256":"b".repeat(64), "custody_sha256":format!("{:x}", Sha256::digest([witness; 32])),
    })
}

fn refused(job: &str, operation: &str, request_id: &str) -> Value {
    json!({"op":"job.stop.refused", "job":job, "operation":operation, "reason":"already_finished",
           "request_id":request_id})
}

#[test]
fn a_stop_after_settlement_is_recorded_once_and_live_or_unknown_jobs_are_refused() -> Result<()> {
    let mut fixture = Fixture::new()?;
    let old = job_identity(RUN, WORKSPACE, OLD)?;
    let successor = job_identity(RUN, WORKSPACE, SUCCESSOR)?;
    fixture.apply(bind(&old, OLD, 0x11))?;
    fixture.apply(json!({
        "op":"job.launch.settle", "job":old, "request_sha256":"b".repeat(64), "custody":"11".repeat(32),
        "terminal":{"state":"succeeded", "exit_code":0, "settled_at_ns":1_700_000_000_000_000_001_u64},
    }))?;
    fixture.apply(bind(&successor, SUCCESSOR, 0x22))?;

    assert!(fixture.apply(refused(&"c".repeat(64), OLD, "stop-unknown")).is_err(), "an unknown job was recorded");
    assert!(fixture.apply(refused(&successor, SUCCESSOR, "stop-live")).is_err(), "a live job was recorded");
    assert!(fixture.events(super::KIND)?.is_empty(), "a refused record wrote a fact");
    let successor_before = fixture.job_events(&successor)?;

    let first = fixture.apply(refused(&old, OLD, "stop-1"))?;
    let second = fixture.apply(refused(&old, OLD, "stop-1"))?;
    assert_eq!(first["replayed"], false);
    assert_eq!(second["replayed"], true);
    assert_eq!(first["seq"], second["seq"]);
    let recorded = fixture.events(super::KIND)?;
    assert_eq!(recorded.len(), 1, "the same request was recorded twice");
    let payload: Value = serde_json::from_str(&recorded[0])?;
    assert_eq!(payload, json!({"job": old, "operation": OLD, "reason": "already_finished",
                               "request_id": "stop-1", "actor": "owner"}));
    let mut changed = refused(&old, OLD, "stop-1");
    changed["reason"] = json!("replaced");
    assert!(fixture.apply(changed).is_err(), "a reused request id with another reason was accepted");
    assert_eq!(fixture.job_events(&successor)?, successor_before, "the successor's facts changed");
    Ok(())
}
