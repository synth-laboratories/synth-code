//! lane:advfail (SYN-6427): a Glyph producer that reports its run failed reads Failed.
use super::*;
use crate::monitors::model::SourceStatus;
use std::io::Write;

const RUN: &str = "advfail-glyph";
const STREAM: &str = "gepa";
const RUN_ID: &str = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b";

fn row(seq: u64, kind: &str, subject: &str, body: Value) -> String {
    format!(
        "{}\n",
        json!({"schema": row::SCHEMA_V2, "run_id": RUN_ID, "producer_id": "p", "epoch": "e", "seq": seq,
               "kind": kind, "subject": subject, "body": body})
    )
}

fn append(path: &Path, text: &str) -> Result<()> {
    std::fs::OpenOptions::new().create(true).append(true).open(path)?.write_all(text.as_bytes())?;
    Ok(())
}

fn status(db: &mut rusqlite::Connection, at: i64) -> Result<SourceStatus> {
    let tx = db.transaction()?;
    pass(&tx, at)?;
    let observed = observe(&tx, RUN, STREAM, u64::try_from(at)?)?.map_err(|refused| anyhow::anyhow!("{refused:?}"))?;
    tx.commit()?;
    Ok(observed.status)
}

#[test]
fn a_failed_run_lifecycle_reads_failed_even_after_the_source_ends() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("advfail-glyph-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let file = dir.join("producer.ndjson");
    {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        register(&tx, RUN, &Registration { stream: STREAM.into(), endpoint: file.clone(), window_ms: None, stall_ms: None })?;
        tx.commit()?;
    }
    append(&file, &row(1, "hillclimb:progress", RUN_ID, json!({"lifecycle": "running"})))?;
    assert_eq!(status(&mut db, 1_000)?, SourceStatus::Running);
    // A non-run subject's progress is not the run's lifecycle.
    append(&file, &row(2, "hillclimb:progress", "candidate-1", json!({"lifecycle": "failed"})))?;
    assert_eq!(status(&mut db, 2_000)?, SourceStatus::Running, "a candidate's lifecycle read as the run's");
    append(&file, &row(3, "hillclimb:progress", RUN_ID, json!({"lifecycle": "failed"})))?;
    append(&file, &row(4, "finalize", RUN_ID, json!({})))?;
    assert_eq!(status(&mut db, 3_000)?, SourceStatus::Failed, "a failed run lifecycle did not read Failed over Ended");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn the_lifecycle_migration_adds_its_column_once() -> Result<()> {
    let mut db = rusqlite::Connection::open_in_memory()?;
    let tx = db.transaction()?;
    tx.execute_batch(SCHEMA)?;
    migrate_lifecycle(&tx)?;
    migrate_lifecycle(&tx)?;
    let columns: i64 =
        tx.query_row("SELECT count(*) FROM pragma_table_info('glyph_sources') WHERE name='lifecycle'", [], |r| r.get(0))?;
    assert_eq!(columns, 1);
    Ok(())
}
