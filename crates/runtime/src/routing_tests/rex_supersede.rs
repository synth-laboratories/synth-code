//! A worker observation that arrives after its attempt moved on commits nothing.

use super::{initialize, request};
use crate::rex_custody::delivery::{self, Settled, Step};
use crate::rex_custody::{Observation, SourceView};
use anyhow::{Context, Result, bail};
use rusqlite::Connection;
use serde_json::json;
use std::os::unix::fs::DirBuilderExt;

fn last_seq(db: &Connection) -> Result<u64> {
    Ok(db.query_row(
        "SELECT MAX(seq) FROM events WHERE run='routing'",
        [],
        |row| row.get(0),
    )?)
}

fn observe(step: Step) -> Result<Box<delivery::Pending>> {
    match step {
        Step::Observe(pending) => Ok(pending),
        Step::Settled(_) => bail!("expected a pending Rex observation"),
    }
}

#[test]
fn stale_attempt_observation_is_superseded_without_commit() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    let shape = json!({
        "type":"object","properties":{"count":{"type":"integer"}},
        "required":["count"],"additionalProperties":false
    });
    request(
        &mut db,
        json!({"op":"source.register","plugin":"fixture","source":"fixture-progress",
               "dialect":"progress","dialect_version":1,"schema_ref":"fixture.schema",
               "transport":"push","bounds":{"max_payload_bytes":64},
               "facts":{"settled":shape},
               "streams":{"primary":{"mode":"latest_value","schema":shape}}}),
    )?;
    request(
        &mut db,
        json!({"op":"ui_manage","action":"apply","args":{"expected_revision":0,"changes":[
            {"change":"mount","mount":{"id":"fixture-dock","view_id":"fixture-dock",
             "source_id":"fixture-progress","slot":"right.bottom"}}]}}),
    )?;
    let state = std::env::temp_dir().join(format!("rex-supersede-{}", std::process::id()));
    std::fs::DirBuilder::new().mode(0o700).create(&state)?;
    let target = SourceView {
        revision: None,
        trial: None,
        source_id: "fixture-progress".into(),
        view_id: "fixture-dock".into(),
        session_id: "session:session-1".into(),
        parent_block_id: "block:fixture-1".into(),
        expected_label: "Fixture progress".into(),
    };
    let opened = delivery::open(&mut db, &state, "routing", "open-progress", target, |_, _| Ok(()), &|| {});
    std::fs::remove_dir_all(&state)?;
    let first = observe(opened?)?;
    // A second order observes the same committed attempt before the first settles.
    let stale = observe(delivery::lookup(&db, "routing", "open-progress")?)?;

    let committed = first.settle(
        &mut db,
        Observation::Succeeded {
            block_id: "block:fixture-2".into(),
        },
        &|| {},
    )?;
    let Settled::Committed(receipt) = committed else {
        bail!("the current attempt's observation was not committed");
    };
    let current = serde_json::to_value(receipt)?;
    let cursor = last_seq(&db)?;
    assert_eq!(current["phase"], "succeeded");
    assert_eq!(current["seq"], cursor);

    let late = stale.settle(&mut db, Observation::InDoubt, &|| {})?;
    let Settled::Superseded(receipt) = late else {
        bail!("a stale observation committed");
    };
    assert_eq!(last_seq(&db)?, cursor, "a superseded observation appended a fact");
    assert_eq!(serde_json::to_value(receipt)?, current);
    let phase: String = db
        .query_row(
            "SELECT phase FROM rex_effects WHERE run='routing' AND id='open-progress'",
            [],
            |row| row.get(0),
        )
        .context("rex effect row")?;
    assert_eq!(phase, "succeeded");
    Ok(())
}
