//! SYN-6247: `memory.read.record` journals a pack's memory read, typed refusals otherwise.
use super::{apply, initialize, request};
use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};

const RUN: &str = "routing";
const COMMIT: &str = "0123456789abcdef0123456789abcdef01234567";

fn sha() -> String {
    "ab".repeat(32)
}

fn read(overrides: Value) -> Value {
    let mut body = json!({"op":"memory.read.record","plugin":"tanha","store":"tanha","id":"cost-first",
        "scope":"user","path":"/srv/user/.synth-code/memory/tanha/cost-first.md","commit":COMMIT,
        "sha256":sha(),"turn":null});
    if let (Some(base), Some(extra)) = (body.as_object_mut(), overrides.as_object()) {
        base.extend(extra.clone());
    }
    body
}

fn code(result: Result<Value>) -> String {
    match result {
        Ok(reply) => format!("accepted: {reply}"),
        Err(error) => match error.downcast_ref::<crate::fault::Refusal>() {
            Some(refusal) => format!("{} {}", error, refusal.failed_check),
            None => error.to_string(),
        },
    }
}

#[test]
fn memory_read_record_journals_the_read_and_refuses_typed() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let receipt = request(&mut db, read(json!({})))?;
    let (kind, payload): (String, String) = db.query_row(
        "SELECT kind,payload FROM events WHERE run=? AND seq=?",
        rusqlite::params![RUN, receipt["seq"].as_i64()],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let payload: Value = serde_json::from_str(&payload)?;
    assert_eq!(kind, "memory.read.recorded");
    assert_eq!((payload["path"].as_str(), payload["commit"].as_str()),
               (Some("/srv/user/.synth-code/memory/tanha/cost-first.md"), Some(COMMIT)));
    assert_eq!(payload["sha256"].as_str(), Some(sha().as_str()));
    // A checked-in entry has no memory commit.
    request(&mut db, read(json!({"scope":"checked_in","commit":null})))?;
    for (bad, check) in [
        (json!({"path":"relative/x.md"}), "memory_read_path_absolute"),
        (json!({"commit":"xyz"}), "memory_read_commit_hex"),
        (json!({"commit":null}), "memory_read_commit_present"),
        (json!({"scope":"checked_in"}), "memory_read_checked_in_has_no_commit"),
        (json!({"sha256":"00"}), "memory_read_sha256_hex"),
        (json!({"store":"../etc"}), "memory_read_store_slug"),
        (json!({"turn":"no-such-turn"}), "memory_read_turn_exists"),
    ] {
        let refused = code(request(&mut db, read(bad)));
        assert!(refused.contains("invalid_memory_read") && refused.contains(check), "{check}: {refused}");
    }
    assert!(request(&mut db, read(json!({"extra":1}))).is_err(), "unknown fields must not decode");
    let unknown_run: crate::protocol::Request = serde_json::from_value(json!({
        "version":crate::protocol::WIRE_VERSION, "run":"no-such-run", "command":read(json!({}))
    }))?;
    assert!(code(apply(&mut db, unknown_run)).contains("unknown_run"));
    let journaled: i64 =
        db.query_row("SELECT count(*) FROM events WHERE run=? AND kind='memory.read.recorded'", [RUN], |r| r.get(0))?;
    assert_eq!(journaled, 2);
    Ok(())
}
